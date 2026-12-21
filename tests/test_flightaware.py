import datetime as dt
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from flight_tracker.aeroapi import AeroAPIError
from flight_tracker.flightaware import Budget, FlightAwareSync, next_check, parse_time, pick_flight
from flight_tracker.tracker import Tracker, Watch

IAD = (38.9445, -77.4558)
CFG = {"airports": {"IAD": {"name": "Dulles", "lat": IAD[0], "lon": IAD[1]}}, "tracking": {}}
NOW = 1_800_000_000.0  # fixed clock for the tests
H = 3600


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flight(dest="IAD", sched_on=NOW + 2 * H, est_on=None, sched_off=NOW - H, actual_off=None,
           actual_on=None, reg="N320NB", atc="UAL1234", fid="UAL1234-1", cancelled=False, diverted=False):
    """Shaped like an item of the spec's /flights/{ident} 'flights' array."""
    return {
        "ident": "UAL1234", "ident_icao": "UAL1234", "atc_ident": atc, "fa_flight_id": fid,
        "registration": reg, "status": "En Route / On Time", "cancelled": cancelled, "diverted": diverted,
        "origin": {"code": "KBOS", "code_iata": "BOS", "code_icao": "KBOS", "city": "Boston", "name": "Logan Intl"},
        "destination": {"code": "K" + dest, "code_iata": dest, "code_icao": "K" + dest, "city": "x"},
        "scheduled_off": iso(sched_off), "scheduled_out": iso(sched_off - 600),
        "actual_off": actual_off and iso(actual_off),
        "scheduled_on": iso(sched_on), "estimated_on": est_on and iso(est_on),
        "actual_on": actual_on and iso(actual_on),
    }


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def flights(self, ident, **params):
        self.calls.append((ident, params))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return {"flights": r}


def setup(*responses, cap=100, cfg=None):
    spoken = []
    t = Tracker(CFG, spoken.append)
    client = FakeClient(*responses)
    sync = FlightAwareSync(client, t, Budget(None, cap), cfg)
    return t, sync, client, spoken


class Picking(unittest.TestCase):
    def test_parse_time(self):
        self.assertEqual(parse_time(iso(NOW)), NOW)
        self.assertIsNone(parse_time(None))
        self.assertIsNone(parse_time("garbage"))

    def test_picks_next_arrival_at_this_airport(self):
        fs = [flight(dest="ORD", sched_on=NOW + H, fid="ord"),
              flight(sched_on=NOW - 20 * H, actual_on=NOW - 20 * H, fid="yesterday"),
              flight(sched_on=NOW + 26 * H, fid="tomorrow"),
              flight(sched_on=NOW + 2 * H, fid="today")]
        self.assertEqual(pick_flight(fs, "IAD", NOW)["fa_flight_id"], "today")

    def test_landed_only_falls_back_to_nearest(self):
        fs = [flight(sched_on=NOW - 5 * H, actual_on=NOW - 5 * H, fid="a"),
              flight(sched_on=NOW - 30 * H, actual_on=NOW - 30 * H, fid="b")]
        self.assertEqual(pick_flight(fs, "IAD", NOW)["fa_flight_id"], "a")

    def test_no_match(self):
        self.assertIsNone(pick_flight([flight(dest="ORD")], "IAD", NOW))


class Merging(unittest.TestCase):
    def test_fills_tail_hex_and_alt_callsign(self):
        t, sync, client, _ = setup([flight(reg="N320NB", atc="SKW5432")])
        w = t.add("UA1234")
        self.assertEqual(sync.step(NOW), 1)
        self.assertEqual(client.calls[0], ("UAL1234", {"ident_type": "designator"}))
        self.assertEqual((w.tail, w.hex, w.alt_callsign), ("N320NB", "a36f7e", "SKW5432"))
        self.assertEqual(w.origin["code"], "BOS")
        self.assertEqual(w.fa_flight_id, "UAL1234-1")
        self.assertEqual(w.fa_eta, NOW + 2 * H)

    def test_typed_tail_kept(self):
        t, sync, _, _ = setup([flight(reg="N999ZZ")])
        w = t.add("UA1234", tail="N320NB")
        sync.step(NOW)
        self.assertEqual((w.tail, w.hex), ("N320NB", "a36f7e"))

    def test_follows_fa_flight_id_after_first_lookup(self):
        t, sync, client, _ = setup([flight()], [flight()])
        w = t.add("UA1234")
        sync.step(NOW)
        w.fa_next_check = NOW
        sync.step(NOW + 1)
        self.assertEqual(client.calls[1], ("UAL1234-1", {"ident_type": "fa_flight_id"}))

    def test_tail_only_uses_registration(self):
        t, sync, client, _ = setup([flight()])
        t.add("", tail="N320NB")
        sync.step(NOW)
        self.assertEqual(client.calls[0], ("N320NB", {"ident_type": "registration"}))

    def test_tracker_matches_alt_callsign(self):
        t, sync, _, _ = setup([flight(reg=None, atc="SKW5432")])
        w = t.add("UA1234")
        sync.step(NOW)
        t.update({"now": NOW + 10, "aircraft": [
            {"hex": "abc123", "flight": "SKW5432 ", "lat": IAD[0] - 1, "lon": IAD[1],
             "alt_baro": 10000, "gs": 300, "seen": 1, "seen_pos": 1}]}, now=NOW + 10)
        self.assertEqual(w.state, "in_range")
        self.assertEqual(w.hex, "abc123")


class Events(unittest.TestCase):
    def texts(self, w):
        return [e["text"] for e in w.log]

    def test_nothing_spoken_on_first_lookup(self):
        t, sync, _, spoken = setup([flight(actual_off=NOW - 30 * 60, est_on=NOW + 3 * H)])
        w = t.add("UA1234")
        sync.step(NOW)
        self.assertEqual(spoken, [])
        self.assertTrue(any("took off" in x for x in self.texts(w)))
        self.assertTrue(any("late" in x for x in self.texts(w)))

    def test_takeoff_then_delay_growth_announced_once_each(self):
        t, sync, _, spoken = setup(
            [flight()],
            [flight(actual_off=NOW, est_on=NOW + 2 * H)],
            [flight(actual_off=NOW, est_on=NOW + 2 * H + 20 * 60)],
            [flight(actual_off=NOW, est_on=NOW + 2 * H + 25 * 60)],   # grew 5: quiet
            [flight(actual_off=NOW, est_on=NOW + 2 * H + 40 * 60)])   # grew 20: speak
        w = t.add("UA1234")
        for i in range(5):
            w.fa_next_check = None
            sync.step(NOW + i)
        self.assertEqual(sum("took off" in s for s in spoken), 1)
        self.assertEqual(sum("late" in s for s in spoken), 2)

    def test_cancelled_stops_checking(self):
        t, sync, client, spoken = setup([flight()], [flight(cancelled=True)])
        w = t.add("UA1234")
        sync.step(NOW)
        w.fa_next_check = None
        sync.step(NOW + 1)
        self.assertTrue(w.cancelled)
        self.assertIsNone(w.fa_next_check)
        self.assertEqual(sum("cancelled" in s for s in spoken), 1)
        self.assertEqual(sync.step(NOW + 10 * H), 0)
        self.assertIsNone(t.snapshot(NOW)["watches"][0]["countdown_s"])

    def test_diverted(self):
        t, sync, _, spoken = setup([flight()], [flight(), flight(diverted=True)])
        w = t.add("UA1234")
        sync.step(NOW)
        w.fa_next_check = None
        sync.step(NOW + 1)
        self.assertTrue(w.diverted)
        self.assertTrue(any("diverted" in s for s in spoken))

    def test_announce_settings_respected(self):
        t, sync, _, spoken = setup([flight()], [flight(cancelled=True)],
                                   cfg={"announce": {"cancelled": False}})
        w = t.add("UA1234")
        sync.step(NOW)
        w.fa_next_check = None
        sync.step(NOW + 1)
        self.assertTrue(w.cancelled)
        self.assertEqual(spoken, [])

    def test_landed_per_flightaware_only_when_following(self):
        t, sync, _, _ = setup([flight(sched_on=NOW - H, actual_on=NOW - H)])
        w = t.add("UA1234")
        sync.step(NOW)          # first look finds an old landed flight: don't call it landed
        self.assertEqual(w.state, "waiting")
        t, sync, _, _ = setup([flight()], [flight(actual_off=NOW, actual_on=NOW + H)])
        w = t.add("UA1234")
        sync.step(NOW)
        w.fa_next_check = None
        sync.step(NOW + H + 60)
        self.assertEqual(w.state, "landed")
        self.assertEqual(w.landed_at, NOW + H)


class Countdown(unittest.TestCase):
    def test_flightaware_eta_used_while_waiting(self):
        t, sync, _, _ = setup([flight(est_on=NOW + 90 * 60)])
        t.add("UA1234", expected=NOW + 4 * H)
        sync.step(NOW)
        d = t.snapshot(NOW)["watches"][0]
        self.assertEqual((d["countdown_s"], d["countdown_source"]), (90 * 60, "flightaware"))


class Errors(unittest.TestCase):
    def test_not_found_backs_off_6h(self):
        t, sync, _, _ = setup(AeroAPIError(404, "AeroAPI HTTP 404"))
        w = t.add("UA1234")
        sync.step(NOW)
        self.assertIn("no UAL1234", w.fa_error)
        self.assertEqual(w.fa_next_check, NOW + 6 * H)

    def test_bad_key_pauses_everything(self):
        t, sync, client, _ = setup(AeroAPIError(401, "AeroAPI rejected the key"))
        t.add("UA1234")
        t.add("DL567")
        sync.step(NOW)
        self.assertTrue(sync.paused)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(sync.step(NOW + 10 * H), 0)

    def test_rate_limit_waits_5_min(self):
        t, sync, client, _ = setup(AeroAPIError(429, "slow down"), [flight()])
        t.add("UA1234")
        sync.step(NOW)
        self.assertEqual(sync.step(NOW + 60), 0)
        self.assertEqual(sync.step(NOW + 301), 1)

    def test_cap_stops_calls(self):
        t, sync, client, _ = setup([flight()], cap=1)
        t.add("UA1234")
        t.add("DL567")
        self.assertEqual(sync.step(NOW), 1)
        self.assertIn("cap", sync.error)


class Budgeting(unittest.TestCase):
    def test_persists_and_rolls_over(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "usage.json")
            b = Budget(p, 2)
            jan = time.mktime((2027, 1, 15, 12, 0, 0, 0, 0, -1))
            feb = time.mktime((2027, 2, 15, 12, 0, 0, 0, 0, -1))
            self.assertTrue(b.take(jan))
            self.assertTrue(b.take(jan))
            self.assertFalse(b.take(jan))
            with open(p) as f:
                self.assertEqual(json.load(f)["calls"], 2)
            self.assertTrue(b.take(feb))
            self.assertEqual(b.remaining(feb), 1)

    def test_loads_this_months_count(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "usage.json")
            Budget(p, 5).take()
            self.assertEqual(Budget(p, 5).remaining(), 4)


class Schedule(unittest.TestCase):
    def w(self, **kw):
        return Watch(label="UA1234", **kw)

    def test_far_departure_waits_until_2h_before(self):
        self.assertEqual(next_check(self.w(fa_out=NOW + 10 * H), NOW), NOW + 8 * H)

    def test_near_departure_catches_takeoff(self):
        self.assertEqual(next_check(self.w(fa_out=NOW + 20 * 60), NOW), NOW + 30 * 60)

    def test_in_air(self):
        self.assertEqual(next_check(self.w(departed_at=NOW, fa_eta=NOW + 3 * H), NOW), NOW + 30 * 60)
        self.assertEqual(next_check(self.w(departed_at=NOW, fa_eta=NOW + 40 * 60), NOW), NOW + 15 * 60)

    def test_stops_when_on_receiver(self):
        self.assertIsNone(next_check(self.w(state="in_range", departed_at=NOW), NOW))


class OldWatchlist(unittest.TestCase):
    def test_loads_without_new_fields(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "watchlist.json")
            with open(p, "w") as f:
                json.dump([{"label": "UA1234", "airport": "IAD", "callsign": "UAL1234", "id": "abc"}], f)
            t = Tracker(CFG, lambda m: None, store_path=p)
            self.assertIn("abc", t.watches)
            self.assertIsNone(t.watches["abc"].fa_eta)


if __name__ == "__main__":
    unittest.main()
