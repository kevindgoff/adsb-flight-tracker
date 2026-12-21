"""Fill in and follow watched flights from FlightAware AeroAPI.

While a flight is not yet on the receiver, this looks it up on FlightAware:
origin, the tail number and the callsign it really flies under (United
Express flights broadcast SkyWest's or Republic's), FlightAware's arrival
estimate, and takeoff, delays, cancellation and diversion. Once the receiver
hears the flight, the receiver takes over and no more calls are made.

Every call is billed, so all calls go through a monthly cap (Budget), and
each flight is checked only as often as its stage needs (next_check).
"""
import datetime as dt
import json
import logging
import os
import threading
import time
from typing import List, Optional

from .aeroapi import AeroAPI, AeroAPIError
from .nnumber import n_to_icao
from .tracker import Tracker, Watch

log = logging.getLogger(__name__)

MIN = 60
HOUR = 3600


def parse_time(s: Optional[str]) -> Optional[float]:
    """AeroAPI ISO 8601 time ('2026-12-20T23:05:00Z') -> epoch seconds."""
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def hhmm(t: float) -> str:
    return time.strftime("%-I:%M %p", time.localtime(t))


class Budget:
    """Counts AeroAPI calls per calendar month and stops at the cap."""

    def __init__(self, path: Optional[str], cap: int):
        self.path = path
        self.cap = int(cap)
        self._lock = threading.Lock()
        self.month, self.calls = self._this_month(), 0
        if path:
            try:
                with open(path) as f:
                    d = json.load(f)
                if d.get("month") == self.month:
                    self.calls = int(d.get("calls", 0))
            except (OSError, ValueError, AttributeError):
                pass

    @staticmethod
    def _this_month(now: Optional[float] = None) -> str:
        return time.strftime("%Y-%m", time.localtime(now))

    def _roll(self, now: Optional[float]):
        m = self._this_month(now)
        if m != self.month:
            self.month, self.calls = m, 0

    def remaining(self, now: Optional[float] = None) -> int:
        with self._lock:
            self._roll(now)
            return max(0, self.cap - self.calls)

    def take(self, now: Optional[float] = None) -> bool:
        """Reserve one call. False when this month's cap is used up."""
        with self._lock:
            self._roll(now)
            if self.calls >= self.cap:
                return False
            self.calls += 1
            self._save()
            return True

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"month": self.month, "calls": self.calls}, f)
        os.replace(tmp, self.path)


def _dest_matches(flight: dict, airport: str) -> bool:
    d = flight.get("destination") or {}
    codes = {(d.get(k) or "").upper() for k in ("code", "code_iata", "code_icao", "code_lid")}
    return airport.upper() in codes


def pick_flight(flights: List[dict], airport: str, now: float) -> Optional[dict]:
    """The flight to `airport` that is next to arrive (or arriving now)."""
    mine = [f for f in flights if _dest_matches(f, airport)]
    upcoming = [f for f in mine if not f.get("actual_on")
                and (parse_time(f.get("scheduled_on")) or 0) >= now - 3 * HOUR]
    if upcoming:
        return min(upcoming, key=lambda f: parse_time(f.get("scheduled_on")))
    timed = [f for f in mine if parse_time(f.get("scheduled_on"))]
    if timed:
        return min(timed, key=lambda f: abs(parse_time(f["scheduled_on"]) - now))
    return None


def next_check(w: Watch, now: float) -> Optional[float]:
    """When to ask FlightAware again; None means stop."""
    if w.cancelled or w.state not in ("waiting", "lost"):
        return None
    if not w.departed_at:
        out = w.fa_out
        if out is None:
            return now + HOUR
        if out - now > 3 * HOUR:
            return out - 2 * HOUR            # one look a couple of hours before departure
        if now < out + 10 * MIN:
            return min(now + HOUR, out + 10 * MIN)  # catch the takeoff
        return now + 30 * MIN                # late leaving the gate
    if w.fa_eta and w.fa_eta - now > HOUR:
        return now + 30 * MIN
    return now + 15 * MIN


class FlightAwareSync:
    def __init__(self, client: AeroAPI, tracker: Tracker, budget: Budget, cfg: Optional[dict] = None):
        cfg = cfg or {}
        self.client = client
        self.tracker = tracker
        self.budget = budget
        self.delay_alert_s = float(cfg.get("delay_alert_minutes", 15)) * MIN
        ann = cfg.get("announce", {})
        self.speak = {k: bool(ann.get(k, True)) for k in ("departed", "delayed", "cancelled", "diverted")}
        self.error: Optional[str] = None
        self.paused = False          # set on a rejected key; cleared by restarting
        self._backoff_until = 0.0    # after a 429
        self._wake = threading.Event()

    # ---- thread ------------------------------------------------------
    def wake(self):
        self._wake.set()

    def run_forever(self, stop: threading.Event):
        while not stop.is_set():
            try:
                self.step()
            except Exception:  # never let a surprise kill the thread
                log.exception("FlightAware sync step failed")
            self._wake.wait(60)
            self._wake.clear()

    # ---- one pass ----------------------------------------------------
    def _ident(self, w: Watch):
        if w.fa_flight_id:
            return w.fa_flight_id, {"ident_type": "fa_flight_id"}
        if w.callsign:
            return w.callsign, {"ident_type": "designator"}
        if w.tail:
            return w.tail, {"ident_type": "registration"}
        return None, None

    def step(self, now: Optional[float] = None) -> int:
        """Look up every watch that is due. Returns how many calls were made."""
        now = now if now is not None else time.time()
        if self.paused or now < self._backoff_until:
            return 0
        with self.tracker.lock:
            due = []
            for w in self.tracker.watches.values():
                ident, params = self._ident(w)
                if ident and w.state in ("waiting", "lost") and not w.cancelled \
                        and (w.fa_next_check is None or w.fa_next_check <= now):
                    due.append((w.id, ident, params))
        calls = 0
        for wid, ident, params in due:
            if not self.budget.take(now):
                self.error = f"monthly cap of {self.budget.cap} FlightAware calls reached"
                break
            calls += 1
            try:
                data = self.client.flights(ident, **params)
            except AeroAPIError as e:
                self._on_error(wid, ident, e, now)
                if self.paused or now < self._backoff_until:
                    break
                continue
            self.error = None
            with self.tracker.lock:
                w = self.tracker.watches.get(wid)
                if w is not None:
                    self.merge(w, data.get("flights") or [], now)
                self.tracker._save()
        return calls

    def _on_error(self, wid: str, ident: str, e: AeroAPIError, now: float):
        log.warning("FlightAware lookup of %s failed: %s", ident, e)
        if e.status in (401, 403):
            self.paused = True
            self.error = f"{e}; restart the app after fixing the key"
            return
        if e.status == 429:
            self._backoff_until = now + 5 * MIN
            self.error = str(e)
            return
        with self.tracker.lock:
            w = self.tracker.watches.get(wid)
            if w is None:
                return
            if e.status in (400, 404):
                w.fa_error = f"FlightAware has no {ident} around now"
                w.fa_next_check = now + 6 * HOUR
            else:  # network trouble: try again soon
                w.fa_error = str(e)
                w.fa_next_check = now + 5 * MIN

    # ---- applying a result (tracker.lock held) ------------------------
    def merge(self, w: Watch, flights: List[dict], now: float):
        f = pick_flight(flights, w.airport, now)
        first = w.fa_checked is None
        following = w.fa_flight_id is not None
        w.fa_checked = now
        if f is None:
            w.fa_error = f"FlightAware has no {w.label} to {w.airport} in the next 2 days"
            w.fa_next_check = now + 6 * HOUR
            return
        w.fa_error = None
        say = self.tracker._event
        name = w.spoken()

        # fill in what wasn't typed
        reg = (f.get("registration") or "").upper() or None
        if reg and not w.tail:
            w.tail = reg
            if not w.hex:
                w.hex = n_to_icao(reg)
        atc = (f.get("atc_ident") or "").upper() or None
        if atc and atc != w.callsign:
            w.alt_callsign = atc

        o = f.get("origin") or {}
        w.origin = {"code": o.get("code_iata") or o.get("code"), "city": o.get("city"),
                    "name": o.get("name")} if o else None
        w.fa_flight_id = f.get("fa_flight_id") or w.fa_flight_id
        w.fa_status = f.get("status")
        w.scheduled_on = parse_time(f.get("scheduled_on"))
        w.fa_eta = parse_time(f.get("estimated_on")) or w.scheduled_on
        w.fa_out = parse_time(f.get("estimated_off") or f.get("estimated_out")
                              or f.get("scheduled_off") or f.get("scheduled_out"))
        departed = parse_time(f.get("actual_off"))
        landed = parse_time(f.get("actual_on"))
        cancelled = bool(f.get("cancelled"))
        diverted = any(x.get("diverted") for x in flights
                       if x.get("fa_flight_id") == w.fa_flight_id)
        from_txt = (w.origin or {}).get("city") or (w.origin or {}).get("code") or "its origin"

        if first:
            bits = [f"from {from_txt}"]
            if w.fa_eta:
                bits.append(f"due about {hhmm(w.fa_eta)}")
            if reg:
                bits.append(f"tail {reg}")
            if w.alt_callsign:
                bits.append(f"flies as {w.alt_callsign}")
            say(w, f"FlightAware: {w.label} " + ", ".join(bits) + ".")

        speak = not first  # you're at the screen when you add it; don't talk over that
        if cancelled:
            w.cancelled = True
            say(w, f"{name} has been cancelled.", speak=speak and self.speak["cancelled"],
                key="fa_cancelled")
        if diverted and not w.diverted:
            w.diverted = True
            say(w, f"{name} has been diverted.", speak=speak and self.speak["diverted"],
                key="fa_diverted")
        if departed and not w.departed_at:
            w.departed_at = departed
            eta = f"; FlightAware expects it about {hhmm(w.fa_eta)}" if w.fa_eta else ""
            say(w, f"{name} took off from {from_txt} at {hhmm(departed)}{eta}.",
                speak=speak and self.speak["departed"], key="fa_departed")
        if w.fa_eta and w.scheduled_on and not cancelled:
            late = w.fa_eta - w.scheduled_on
            last = w.fa_delay_reported
            if late >= self.delay_alert_s and (last is None or late >= last + self.delay_alert_s):
                w.fa_delay_reported = late
                say(w, f"{name} is running about {round(late / MIN)} minutes late; "
                       f"now due about {hhmm(w.fa_eta)}.",
                    speak=speak and self.speak["delayed"])
        if landed and following and w.state in ("waiting", "lost"):
            self.tracker._landed(w, landed, "per FlightAware")
        w.fa_next_check = next_check(w, now)
