"""Home Assistant announcements over the REST API.

Raises the speakers to the announce volume, announces on the voice
satellites, waits, then puts each speaker back to the level it had before.
Needs a long-lived access token (HA profile page > Security).
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional

log = logging.getLogger(__name__)


class HomeAssistant:
    def __init__(self, cfg: dict):
        self.url = (cfg.get("url") or "").rstrip("/")
        self.token = cfg.get("token") or ""
        self.satellites: List[str] = cfg.get("satellites", [])
        self.media_players: List[str] = cfg.get("media_players", [])
        self.announce_volume: float = float(cfg.get("announce_volume", 0.8))
        self.restore_after_s: float = float(cfg.get("restore_after_seconds", 12))
        # levels to put back if a speaker's current volume can't be read
        self.usual_volumes: Dict[str, float] = cfg.get("usual_volumes", {})
        self.enabled = bool(self.url and self.token and self.satellites)
        self._lock = threading.Lock()  # one announcement at a time
        self.last_error: Optional[str] = None

    def _call(self, method: str, path: str, body: Optional[dict] = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None

    def _volumes(self) -> Dict[str, float]:
        levels = {}
        for ent in self.media_players:
            try:
                st = self._call("GET", f"/api/states/{ent}")
                v = st.get("attributes", {}).get("volume_level")
                if v is not None:
                    levels[ent] = float(v)
            except Exception as e:  # keep going; we just won't restore this one
                log.warning("could not read volume of %s: %s", ent, e)
        return levels

    def _set_volume(self, ent: str, level: float):
        self._call("POST", "/api/services/media_player/volume_set",
                   {"entity_id": ent, "volume_level": round(level, 2)})

    def announce(self, message: str) -> bool:
        """Blocking. Returns True if HA accepted the announcement."""
        if not self.enabled:
            log.info("HA disabled; would announce: %s", message)
            return False
        with self._lock:
            before = self._volumes()
            for ent in self.media_players:
                if ent not in before and ent in self.usual_volumes:
                    before[ent] = float(self.usual_volumes[ent])
            ok = False
            try:
                for ent in self.media_players:
                    self._set_volume(ent, self.announce_volume)
                self._call("POST", "/api/services/assist_satellite/announce",
                           {"entity_id": self.satellites, "message": message})
                ok = True
                self.last_error = None
                time.sleep(self.restore_after_s)
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.last_error = f"{time.strftime('%H:%M')} {e}"
                log.error("announce failed: %s", e)
            finally:
                for ent, level in before.items():
                    try:
                        self._set_volume(ent, level)
                    except Exception as e:
                        self.last_error = f"{time.strftime('%H:%M')} restore {ent}: {e}"
                        log.error("could not restore %s to %.2f: %s", ent, level, e)
            return ok

    def announce_async(self, message: str):
        threading.Thread(target=self.announce, args=(message,), daemon=True).start()
