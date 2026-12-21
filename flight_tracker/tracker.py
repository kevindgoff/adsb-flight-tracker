"""Watch list and the per-flight state machine.

States: waiting -> in_range -> final -> landed, with lost when an aircraft
drops off the receiver away from the airport (it can come back).

Landing is inferred like this: the aircraft was on short
final near the airport and then stopped being heard (the receiver loses it
below the tree line), or it reports being on the ground.
"""
import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Callable, Dict, List, Optional

from .airlines import to_callsign
from .nnumber import n_to_icao

SPOKEN_AIRLINE = {
    "UAL": "United", "DAL": "Delta", "AAL": "American", "SWA": "Southwest",
    "JBU": "JetBlue", "ASA": "Alaska", "NKS": "Spirit", "FFT": "Frontier",
    "AAY": "Allegiant", "SKW": "SkyWest", "RPA": "Republic", "EDV": "Endeavor",
    "ENY": "Envoy", "JIA": "PSA", "ACA": "Air Canada", "BAW": "British Airways",
    "DLH": "Lufthansa", "AFR": "Air France", "KLM": "KLM", "VIR": "Virgin Atlantic",
}

COMPASS = ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"]


def haversine_nm(lat1, lon1, lat2, lon2) -> float:
    r = 3440.065  # earth radius, nautical miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def compass(deg: float) -> str:
    return COMPASS[int((deg + 22.5) // 45) % 8]


@dataclass
class Watch:
    label: str                       # what was typed, e.g. "UA1234"
    airport: str = "IAD"
    callsign: Optional[str] = None   # "UAL1234"
    tail: Optional[str] = None       # "N320NB"
    hex: Optional[str] = None        # "a36f7e"
    who: Optional[str] = None        # "Sam", used in announcements
    expected: Optional[float] = None  # scheduled/estimated arrival, epoch seconds
    announce: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    added: float = field(default_factory=time.time)
    state: str = "waiting"
    fired: List[str] = field(default_factory=list)  # alerts already sent
    last: Optional[dict] = None       # last good position fix
    last_heard: Optional[float] = None
    eta: Optional[float] = None       # epoch seconds, estimated touchdown
    landed_at: Optional[float] = None
    log: List[dict] = field(default_factory=list)
    # filled in from FlightAware AeroAPI (flightaware.py), when a key is set up
    alt_callsign: Optional[str] = None   # what it really broadcasts, e.g. SKW5432 for UA5432
    fa_flight_id: Optional[str] = None
    origin: Optional[dict] = None        # {"code", "city", "name"}
    fa_status: Optional[str] = None      # FlightAware's words, e.g. "En Route / Delayed"
    fa_eta: Optional[float] = None       # FlightAware's runway arrival estimate
    fa_out: Optional[float] = None       # expected takeoff
    scheduled_on: Optional[float] = None
    departed_at: Optional[float] = None
    cancelled: bool = False
    diverted: bool = False
    fa_checked: Optional[float] = None
    fa_next_check: Optional[float] = None
    fa_error: Optional[str] = None
    fa_delay_reported: Optional[float] = None  # seconds late when last reported

    def spoken(self) -> str:
        if self.callsign and self.callsign[:3] in SPOKEN_AIRLINE:
            name = f"{SPOKEN_AIRLINE[self.callsign[:3]]} {self.callsign[3:]}"
        else:
            name = self.label
        return f"{self.who}'s flight, {name}" if self.who else name


class Tracker:
    def __init__(self, cfg: dict, announce: Callable[[str], None],
                 store_path: Optional[str] = None):
        self.cfg = cfg
        self.airports: Dict[str, dict] = cfg["airports"]
        t = cfg.get("tracking", {})
        self.alert_minutes: List[int] = sorted(t.get("announce_minutes_out", [10]), reverse=True)
        self.announce_in_range = t.get("announce_in_range", True)
        self.announce_landed = t.get("announce_landed", True)
        self.final_nm = t.get("final_nm", 8)
        self.final_alt = t.get("final_alt_ft", 3000)
        self.stale_s = t.get("stale_seconds", 30)
        self.landed_after_s = t.get("landed_after_seconds", 45)
        self.lost_after_s = t.get("lost_after_seconds", 300)
        self.approach_pad_min = t.get("approach_pad_minutes", 2)
        self.status_every_s = t.get("status_every_minutes", 5) * 60
        self.keep_landed_s = t.get("keep_landed_minutes", 60) * 60
        self._announce = announce
        self.store_path = store_path
        self.lock = threading.Lock()
        self.watches: Dict[str, Watch] = {}
        self.receiver_ok = False
        self.receiver_error: Optional[str] = None
        self.aircraft_count = 0
        self._load()

    # ---- watch list -------------------------------------------------
    def add(self, label: str, airport: str = "IAD", tail: str = "", hexcode: str = "",
            who: str = "", expected: Optional[float] = None) -> Watch:
        airport = (airport or "IAD").upper()
        if airport not in self.airports:
            raise ValueError(f"unknown airport {airport}; add it to config.json")
        callsign = to_callsign(label) if label else None
        hx = (hexcode or "").strip().lower() or (n_to_icao(tail) if tail else None)
        if not callsign and not hx:
            raise ValueError("give a flight number like UA1234, or a US tail number or hex code")
        w = Watch(label=(label or tail or hexcode).upper(), airport=airport, callsign=callsign,
                  tail=(tail or "").upper() or None, hex=hx, who=who or None, expected=expected)
        self._event(w, "Watching " + w.spoken() + (f" (callsign {callsign})" if callsign else "")
                    + (f", hex {hx}" if hx else ""))
        with self.lock:
            self.watches[w.id] = w
            self._save()
        return w

    def remove(self, wid: str):
        with self.lock:
            self.watches.pop(wid, None)
            self._save()

    # ---- main loop step ---------------------------------------------
    def update(self, data: dict, now: Optional[float] = None):
        """Feed one aircraft.json document."""
        now = now if now is not None else data.get("now", time.time())
        planes = data.get("aircraft", [])
        by_hex = {a["hex"].lower(): a for a in planes if "hex" in a}
        by_call = {a["flight"].strip().upper(): a for a in planes if a.get("flight")}
        with self.lock:
            self.aircraft_count = len(planes)
            for w in list(self.watches.values()):
                if w.state == "landed":
                    if now - (w.landed_at or now) > self.keep_landed_s:
                        del self.watches[w.id]
                    continue
                a = (by_hex.get(w.hex) if w.hex else None) \
                    or (by_call.get(w.callsign) if w.callsign else None) \
                    or (by_call.get(w.alt_callsign) if w.alt_callsign else None)
                if a and w.hex is None:
                    w.hex = a["hex"].lower()  # remember airframe in case callsign drops
                fresh = a is not None and a.get("seen", 0) <= self.stale_s and "lat" in a \
                    and a.get("seen_pos", 0) <= self.stale_s
                if fresh:
                    self._on_fix(w, a, now)
                else:
                    self._on_missing(w, now)
            self._save()

    def _on_fix(self, w: Watch, a: dict, now: float):
        ap = self.airports[w.airport]
        dist = haversine_nm(ap["lat"], ap["lon"], a["lat"], a["lon"])
        direction = compass(bearing_deg(ap["lat"], ap["lon"], a["lat"], a["lon"]))
        alt = a.get("alt_baro")
        on_ground = alt == "ground"
        alt_ft = 0 if on_ground else (alt if isinstance(alt, (int, float)) else None)
        gs = a.get("gs")
        heard = now - a.get("seen", 0)
        prev_report = (w.last or {}).get("reported", 0)
        w.last = {"lat": a["lat"], "lon": a["lon"], "alt": alt_ft, "gs": gs,
                  "track": a.get("track"), "rate": a.get("baro_rate"),
                  "dist": round(dist, 1), "dir": direction, "time": heard,
                  "reported": prev_report}
        w.last_heard = heard
        if gs and gs > 50 and not on_ground:
            w.eta = heard + (dist / gs) * 3600 + self.approach_pad_min * 60 * min(1, dist / 15)

        where = f"{dist:.0f} miles {direction} of {ap.get('name', w.airport)}"
        alt_txt = "on the ground" if on_ground else (f"at {alt_ft:,.0f} feet" if alt_ft is not None else "")
        mins = max(0, round((w.eta - now) / 60)) if w.eta else None

        if w.state in ("waiting", "lost"):
            first = w.state == "waiting"
            w.state = "in_range"
            msg = f"{w.spoken()} is {'in range' if first else 'back in range'}, {where} {alt_txt}"
            if mins is not None:
                msg += f", about {mins} minutes out"
            if first:
                self._event(w, msg + ".", speak=self.announce_in_range, key="in_range")
                # don't also fire a "10 minutes out" alert in the same breath
                for m in self.alert_minutes:
                    if mins is not None and mins <= m and f"min{m}" not in w.fired:
                        w.fired.append(f"min{m}")
            else:
                self._event(w, msg + ".")
            w.last["reported"] = now

        for m in self.alert_minutes:
            key = f"min{m}"
            if mins is not None and mins <= m and key not in w.fired and dist > 1:
                self._event(w, f"{w.spoken()} is about {mins} minutes from landing, {where}.",
                            speak=True, key=key)
                w.last["reported"] = now

        if not on_ground and alt_ft is not None and dist <= self.final_nm and alt_ft <= self.final_alt \
                and w.state != "final":
            w.state = "final"
            self._event(w, f"{w.spoken()} is on final approach, {where} {alt_txt}.")

        if on_ground and dist <= 3:
            self._landed(w, heard, "reports on the ground")
            return

        if now - w.last.get("reported", 0) >= self.status_every_s:
            eta_txt = f", landing about {time.strftime('%-I:%M %p', time.localtime(w.eta))}" if w.eta else ""
            self._event(w, f"{w.spoken()}: {where} {alt_txt}{eta_txt}.")
            w.last["reported"] = now

    def _on_missing(self, w: Watch, now: float):
        if w.last_heard is None:
            return
        gone = now - w.last_heard
        if w.state == "final" and gone >= self.landed_after_s:
            last = w.last or {}
            gs = max(last.get("gs") or 130, 100)
            touchdown = w.last_heard + (last.get("dist", 0) / gs) * 3600
            self._landed(w, touchdown, "dropped off the receiver on short final")
        elif w.state == "in_range" and gone >= self.lost_after_s:
            w.state = "lost"
            self._event(w, f"Lost {w.spoken()} on the receiver; last heard "
                           f"{(w.last or {}).get('dist', '?')} miles out. Still watching.")

    def _landed(self, w: Watch, at: float, how: str):
        w.state = "landed"
        w.landed_at = at
        w.eta = None
        hhmm = time.strftime("%-I:%M %p", time.localtime(at))
        ap = self.airports[w.airport].get("name", w.airport)
        self._event(w, f"{w.spoken()} has landed at {ap}, about {hhmm}.",
                    speak=self.announce_landed, key="landed", detail=how)

    # ---- helpers ----------------------------------------------------
    def _event(self, w: Watch, text: str, speak: bool = False, key: Optional[str] = None,
               detail: Optional[str] = None):
        if key:
            if key in w.fired:
                return
            w.fired.append(key)
        w.log.append({"t": time.time(), "text": text, "detail": detail, "spoken": bool(speak and w.announce)})
        w.log = w.log[-60:]
        if speak and w.announce:
            self._announce(text)

    def snapshot(self, now: Optional[float] = None) -> dict:
        now = now or time.time()
        with self.lock:
            out = []
            for w in sorted(self.watches.values(),
                            key=lambda x: (x.cancelled, x.eta or x.fa_eta or x.expected or 9e12)):
                d = asdict(w)
                if w.eta:
                    target, source = w.eta, "receiver"
                elif w.fa_eta and w.state in ("waiting", "lost") and not w.cancelled:
                    target, source = w.fa_eta, "flightaware"
                elif w.expected and w.state == "waiting" and not w.cancelled:
                    target, source = w.expected, "schedule"
                else:
                    target, source = None, None
                d["countdown_s"] = round(target - now) if target else None
                d["countdown_source"] = source
                d["spoken_name"] = w.spoken()
                out.append(d)
            return {"now": now, "receiver_ok": self.receiver_ok, "receiver_error": self.receiver_error,
                    "aircraft": self.aircraft_count, "watches": out,
                    "airports": self.airports}

    def _save(self):
        if not self.store_path:
            return
        tmp = self.store_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump([asdict(w) for w in self.watches.values()], f)
        os.replace(tmp, self.store_path)

    def _load(self):
        if not self.store_path:
            return
        try:
            with open(self.store_path) as f:
                for d in json.load(f):
                    w = Watch(**d)
                    self.watches[w.id] = w
        except FileNotFoundError:
            pass
        except Exception:
            pass  # a bad file shouldn't stop the app; start empty
