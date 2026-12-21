"""Flight tracker web app for a PiAware / dump1090-fa receiver.

Run:  python3 -m flight_tracker --config config.json
Then open http://<pi>:8090/
Only the Python standard library is used, so nothing needs pip.
"""
import argparse
import datetime as dt
import json
import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .aeroapi import AeroAPI
from .flightaware import Budget, FlightAwareSync
from .ha import HomeAssistant
from .tracker import Tracker

log = logging.getLogger("flight_tracker")
STATIC = os.path.join(os.path.dirname(__file__), "static")

DEFAULT_AIRPORTS = {
    "IAD": {"name": "Dulles", "lat": 38.9445, "lon": -77.4558},
    "DCA": {"name": "Reagan National", "lat": 38.8521, "lon": -77.0377},
    "BWI": {"name": "BWI", "lat": 39.1754, "lon": -76.6683},
}


def load_config(path: str) -> dict:
    with open(path) as f:
        cfg = json.load(f)
    cfg.setdefault("receiver", "http://127.0.0.1:8080/data/aircraft.json")
    cfg.setdefault("poll_seconds", 5)
    cfg.setdefault("listen", {"host": "0.0.0.0", "port": 8090})
    airports = dict(DEFAULT_AIRPORTS)
    airports.update(cfg.get("airports", {}))
    cfg["airports"] = airports
    return cfg


def read_aircraft(source: str) -> dict:
    if source.startswith("http://") or source.startswith("https://"):
        with urllib.request.urlopen(source, timeout=5) as r:
            return json.load(r)
    path = source[5:] if source.startswith("file:") else source
    with open(path) as f:
        return json.load(f)


def parse_expected(text: str, now: Optional[dt.datetime] = None) -> Optional[float]:
    """'9:30 PM', '21:30' or '2026-12-24T21:30' -> epoch seconds (local time)."""
    text = (text or "").strip().upper()
    if not text:
        return None
    now = now or dt.datetime.now()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            pass
    for fmt in ("%I:%M %p", "%I:%M%p", "%I %p", "%H:%M"):
        try:
            t = dt.datetime.strptime(text, fmt).time()
            when = dt.datetime.combine(now.date(), t)
            if when < now - dt.timedelta(hours=3):  # "1:15 AM" typed at 11 PM means tomorrow
                when += dt.timedelta(days=1)
            return when.timestamp()
        except ValueError:
            pass
    raise ValueError(f"couldn't read the time '{text}'; try 9:30 PM or 21:30")


class App:
    def __init__(self, cfg: dict, data_dir: str):
        self.cfg = cfg
        self.ha = HomeAssistant(cfg.get("home_assistant", {}))
        self.aeroapi = AeroAPI.from_config(cfg.get("aeroapi", {}))
        os.makedirs(data_dir, exist_ok=True)
        self.tracker = Tracker(cfg, self.ha.announce_async,
                               store_path=os.path.join(data_dir, "watchlist.json"))
        self.latest = {"now": time.time(), "aircraft": []}
        self._stop = threading.Event()
        fa_cfg = cfg.get("aeroapi", {})
        self.fa_sync: Optional[FlightAwareSync] = None
        if self.aeroapi.enabled:
            budget = Budget(os.path.join(data_dir, "aeroapi_usage.json"),
                            fa_cfg.get("max_calls_per_month", 500))
            self.fa_sync = FlightAwareSync(self.aeroapi, self.tracker, budget, fa_cfg)

    def poll_forever(self):
        while not self._stop.is_set():
            try:
                data = read_aircraft(self.cfg["receiver"])
                self.latest = data
                self.tracker.receiver_ok, self.tracker.receiver_error = True, None
                self.tracker.update(data)
            except Exception as e:
                self.tracker.receiver_ok = False
                self.tracker.receiver_error = f"{time.strftime('%H:%M:%S')} {e}"
                log.warning("receiver read failed: %s", e)
            self._stop.wait(self.cfg["poll_seconds"])

    def state(self) -> dict:
        s = self.tracker.snapshot()
        s["ha_enabled"] = self.ha.enabled
        s["ha_error"] = self.ha.last_error
        s["aeroapi_enabled"] = self.aeroapi.enabled  # never the key itself
        sync = self.fa_sync
        s["aeroapi_error"] = (sync and sync.error) or self.aeroapi.last_error
        s["aeroapi_calls"] = sync.budget.cap - sync.budget.remaining() if sync else None
        s["aeroapi_cap"] = sync.budget.cap if sync else None
        s["default_airport"] = self.cfg.get("default_airport", "IAD")
        return s


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.address_string(), *args)

        def _send(self, code: int, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if self.path == "/api/state":
                return self._send(200, app.state())
            if self.path == "/api/aircraft":
                return self._send(200, app.latest)
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                b = self._body()
                if self.path == "/api/watch":
                    w = app.tracker.add(
                        label=b.get("flight", ""), airport=b.get("airport") or app.cfg.get("default_airport", "IAD"),
                        tail=b.get("tail", ""), hexcode=b.get("hex", ""), who=b.get("who", ""),
                        expected=parse_expected(b.get("expected", "")))
                    if app.fa_sync:
                        app.fa_sync.wake()
                    return self._send(200, {"id": w.id})
                if self.path.startswith("/api/watch/") and self.path.endswith("/mute"):
                    wid = self.path.split("/")[3]
                    with app.tracker.lock:
                        w = app.tracker.watches[wid]
                        w.announce = not w.announce
                    return self._send(200, {"announce": w.announce})
                if self.path == "/api/test-announce":
                    msg = b.get("message") or "This is a test of the flight tracker."
                    app.ha.announce_async(msg)
                    return self._send(200, {"ok": app.ha.enabled})
                self._send(404, {"error": "not found"})
            except (ValueError, KeyError) as e:
                self._send(400, {"error": str(e)})

        def do_DELETE(self):
            if self.path.startswith("/api/watch/"):
                app.tracker.remove(self.path.split("/")[3])
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

    return Handler


def main(argv=None):
    p = argparse.ArgumentParser(description="Home ADS-B flight tracker")
    p.add_argument("--config", default="config.json")
    p.add_argument("--data-dir", default=os.path.expanduser("~/.local/share/flight-tracker"))
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    app = App(cfg, args.data_dir)
    threading.Thread(target=app.poll_forever, daemon=True).start()
    if app.fa_sync:
        threading.Thread(target=app.fa_sync.run_forever, args=(app._stop,), daemon=True).start()
    host, port = cfg["listen"]["host"], cfg["listen"]["port"]
    log.info("flight tracker on http://%s:%s reading %s", host, port, cfg["receiver"])
    ThreadingHTTPServer((host, port), make_handler(app)).serve_forever()


if __name__ == "__main__":
    main()
