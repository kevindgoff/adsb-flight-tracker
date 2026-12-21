"""FlightAware AeroAPI client with careful handling of the API key.

The key is a paid credential, so:
  * it is never put in config.json, on the command line, in the web UI or in logs;
  * it is read from (first match wins)
      1. a systemd credential: $CREDENTIALS_DIRECTORY/aeroapi_key (LoadCredential=),
      2. the AEROAPI_KEY environment variable (handy for a quick test),
      3. a key file, by default ~/.config/flight-tracker/aeroapi_key,
         which must not be readable by group or others (chmod 600);
  * it is only ever sent over HTTPS to aeroapi.flightaware.com, in the
    x-apikey header the AeroAPI spec defines, and redirects are refused so
    the header can't be forwarded to another host;
  * repr()/str() of the key and every error message are redacted.

Store or check a key from a shell (the prompt doesn't echo, so the key stays
out of your shell history):
    python3 -m flight_tracker.aeroapi set-key
    python3 -m flight_tracker.aeroapi check
"""
import argparse
import getpass
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

log = logging.getLogger(__name__)

BASE_URL = "https://aeroapi.flightaware.com/aeroapi"
ENV_VAR = "AEROAPI_KEY"
CREDENTIAL_NAME = "aeroapi_key"
DEFAULT_KEY_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "flight-tracker", "aeroapi_key")

# Printable ASCII, no spaces: anything else could split or inject HTTP headers.
_KEY_RE = re.compile(r"^[\x21-\x7e]{16,256}$")


class KeySetupError(ValueError):
    """The key couldn't be loaded safely. The message never contains the key."""


class AeroAPIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ApiKey:
    """Holds the key; prints as a mask so it can't leak through logs or tracebacks."""
    __slots__ = ("_value", "source")

    def __init__(self, value: str, source: str):
        value = (value or "").strip()
        if not _KEY_RE.match(value):
            raise KeySetupError(f"AeroAPI key from {source} doesn't look like a key "
                            "(expected 16-256 printable characters, no spaces)")
        self._value = value
        self.source = source

    def reveal(self) -> str:
        return self._value

    def __repr__(self):
        return f"<ApiKey ****{self._value[-4:]} from {self.source}>"

    __str__ = __repr__

    def __reduce__(self):  # refuse pickling/copying into other stores
        raise TypeError("ApiKey can't be pickled")


def _read_private_file(path: str) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise
    except OSError as e:  # e.g. a symlink (O_NOFOLLOW) or no permission
        raise KeySetupError(f"can't open key file {path}: {e.strerror}") from None
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise KeySetupError(f"key file {path} is not a regular file")
        if st.st_mode & 0o077:
            raise KeySetupError(f"key file {path} is readable by other users; "
                            f"run: chmod 600 {path}")
        if hasattr(os, "getuid") and st.st_uid not in (os.getuid(), 0):
            raise KeySetupError(f"key file {path} is owned by another user")
        return f.read()


def load_key(cfg: Optional[dict] = None, environ=None) -> Optional[ApiKey]:
    """Find the key. Returns None if none is set up; raises KeySetupError if one is
    set up but unsafe or malformed."""
    cfg = cfg or {}
    environ = os.environ if environ is None else environ
    if "key" in cfg:
        raise KeySetupError('don\'t put the AeroAPI key in config.json; remove "key" and '
                        "run: python3 -m flight_tracker.aeroapi set-key")

    cred_dir = environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        path = os.path.join(cred_dir, CREDENTIAL_NAME)
        try:
            return ApiKey(_read_private_file(path), "systemd credential")
        except FileNotFoundError:
            pass

    if environ.get(ENV_VAR):
        return ApiKey(environ[ENV_VAR], f"${ENV_VAR}")

    path = os.path.expanduser(cfg.get("key_file") or DEFAULT_KEY_FILE)
    try:
        return ApiKey(_read_private_file(path), path)
    except FileNotFoundError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code,
                                     f"redirect to {newurl} refused", headers, fp)


class AeroAPI:
    def __init__(self, key: Optional[ApiKey], timeout: float = 20, base_url: str = BASE_URL):
        if not base_url.startswith("https://"):
            raise ValueError("AeroAPI base URL must be https")
        self._key = key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.last_error: Optional[str] = None
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "AeroAPI":
        cfg = cfg or {}
        try:
            key = load_key(cfg)
        except KeySetupError as e:
            log.error("AeroAPI disabled: %s", e)
            client = cls(None)
            client.last_error = str(e)
            return client
        if key:
            log.info("AeroAPI key loaded (%s)", key)
        return cls(key, timeout=float(cfg.get("timeout_seconds", 20)))

    @property
    def enabled(self) -> bool:
        return self._key is not None

    def _scrub(self, text: str) -> str:
        if self._key:
            text = text.replace(self._key.reveal(), "****")
        return text

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        """GET an AeroAPI path such as '/flights/UAL1234'. Use quote() on
        anything user-typed that goes into the path."""
        if not self._key:
            raise AeroAPIError(0, "no AeroAPI key set up")
        if (not path.startswith("/") or "//" in path
                or any(seg in (".", "..") for seg in path.split("?")[0].split("/"))):
            raise ValueError(f"bad AeroAPI path {path!r}")
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None})
        req = urllib.request.Request(url, headers={
            "x-apikey": self._key.reveal(),
            "Accept": "application/json; charset=UTF-8",
            "User-Agent": "home-flight-tracker",
        })
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read() or b"{}")
            self.last_error = None
            return data
        except urllib.error.HTTPError as e:
            err = self._http_error(e)
        except (urllib.error.URLError, OSError, ValueError) as e:
            err = AeroAPIError(0, self._scrub(f"AeroAPI request failed: {e}"))
        with self._lock:
            self.last_error = f"{time.strftime('%H:%M')} {err}"
        raise err

    def _http_error(self, e: urllib.error.HTTPError) -> AeroAPIError:
        if e.code in (401, 403):
            msg = "AeroAPI rejected the key (check it on the AeroAPI portal)"
        elif e.code == 429:
            msg = "AeroAPI rate limit hit; slow down"
        else:
            msg = f"AeroAPI HTTP {e.code}"
            try:  # spec: {title, reason, detail, status}
                body = json.loads(e.read() or b"{}")
                detail = body.get("detail") or body.get("title")
                if detail:
                    msg += f": {detail}"
            except (ValueError, OSError, AttributeError):
                pass
        return AeroAPIError(e.code, self._scrub(msg))

    # --- a few endpoints from the spec ---------------------------------
    def flights(self, ident: str, **params) -> dict:
        return self.get("/flights/" + quote(ident), params)

    def usage(self) -> dict:
        return self.get("/account/usage")


def quote(segment: str) -> str:
    """Make user input safe to use as one path segment."""
    segment = (segment or "").strip()
    if not segment:
        raise ValueError("empty identifier")
    return urllib.parse.quote(segment, safe="")


def save_key(value: str, path: str = DEFAULT_KEY_FILE) -> str:
    """Write the key to path with mode 600, atomically."""
    key = ApiKey(value, "input")  # validates
    path = os.path.expanduser(path)
    d = os.path.dirname(path) or "."
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".aeroapi_key.")  # created 0600
    try:
        with os.fdopen(fd, "w") as f:
            f.write(key.reveal() + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m flight_tracker.aeroapi",
                                description="Store or check the FlightAware AeroAPI key")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set-key", help="prompt for the key and save it (chmod 600)")
    s.add_argument("--file", default=DEFAULT_KEY_FILE)
    c = sub.add_parser("check", help="test the key against /account/usage")
    c.add_argument("--file", default=None)
    args = p.parse_args(argv)

    if args.cmd == "set-key":
        value = getpass.getpass("AeroAPI key (not shown): ")
        try:
            path = save_key(value, args.file)
        except KeySetupError as e:
            sys.exit(str(e))
        print(f"saved to {path} (mode 600)")
        return

    cfg = {"key_file": args.file} if args.file else {}
    try:
        key = load_key(cfg)
    except KeySetupError as e:
        sys.exit(str(e))
    if not key:
        sys.exit("no AeroAPI key found; run: python3 -m flight_tracker.aeroapi set-key")
    print(f"using {key}")
    try:
        u = AeroAPI(key).usage()
    except AeroAPIError as e:
        sys.exit(str(e))
    print(f"key works: {u.get('total_calls', 0)} calls in the last year, "
          f"cost ${u.get('total_cost', 0):.2f}")


if __name__ == "__main__":
    main()
