import unittest

from flight_tracker.airlines import to_callsign
from flight_tracker.app import parse_expected
from flight_tracker.nnumber import n_to_icao
from flight_tracker.tracker import Tracker

IAD = (38.9445, -77.4558)
CFG = {"airports": {"IAD": {"name": "Dulles", "lat": IAD[0], "lon": IAD[1]}}, "tracking": {}}


def plane(hex_, flight=None, nm_south=0.0, alt=10000, gs=250, seen=1):
    a = {"hex": hex_, "lat": IAD[0] - nm_south / 60.0, "lon": IAD[1], "alt_baro": alt,
         "gs": gs, "track": 0, "seen": seen, "seen_pos": seen}
    if flight:
        a["flight"] = flight.ljust(8)
    return a


class NNumber(unittest.TestCase):
    def test_known(self):
        self.assertEqual(n_to_icao("N1"), "a00001")
        self.assertEqual(n_to_icao("N99999"), "adf7c7")
        self.assertEqual(n_to_icao("N320NB"), "a36f7e")

    def test_invalid(self):
        for bad in ("N0", "NABC", "N12IO", "N123456", "G-EUPT"):
            self.assertIsNone(n_to_icao(bad), bad)


class Airlines(unittest.TestCase):
    def test_callsigns(self):
        self.assertEqual(to_callsign("UA1234"), "UAL1234")
        self.assertEqual(to_callsign("dl 567"), "DAL567")
        self.assertEqual(to_callsign("B6 0123"), "JBU123")
        self.assertEqual(to_callsign("UAL2268"), "UAL2268")
        self.assertIsNone(to_callsign("hello"))


class StateMachine(unittest.TestCase):
    def setUp(self):
        self.said = []
        self.t = Tracker(CFG, self.said.append)

    def feed(self, now, *planes):
        self.t.update({"now": now, "aircraft": list(planes)}, now=now)

    def test_callsign_arrival(self):
        w = self.t.add("UA1234", who="Sam")
        self.feed(1000, plane("a1b2c3", "UAL1234", nm_south=45, alt=12000, gs=300))
        self.assertEqual(w.state, "in_range")
        self.assertIn("Sam's flight, United 1234 is in range", self.said[0])
        self.assertEqual(w.hex, "a1b2c3")  # learned the airframe
        # callsign disappears but hex keeps matching
        self.feed(1300, plane("a1b2c3", None, nm_south=30, alt=8000, gs=250))
        self.assertTrue(any("minutes from landing" in s for s in self.said))
        self.feed(1500, plane("a1b2c3", None, nm_south=4, alt=1200, gs=140))
        self.assertEqual(w.state, "final")
        self.feed(1520)            # not heard yet long enough
        self.assertEqual(w.state, "final")
        self.feed(1560)            # 60 s gone on short final -> landed
        self.assertEqual(w.state, "landed")
        self.assertIn("has landed at Dulles", self.said[-1])
        self.assertEqual(len([s for s in self.said if "landed" in s]), 1)

    def test_tail_only(self):
        w = self.t.add("DL567", tail="N320NB", who="Alex")
        self.assertEqual(w.hex, "a36f7e")
        self.feed(2000, plane("a36f7e", None, nm_south=6.7, alt=2350, gs=155))
        self.assertEqual(w.state, "final")
        # in range at under 10 min: one announcement, not two
        self.assertEqual(len(self.said), 1)

    def test_lost_then_back(self):
        w = self.t.add("UA2268")
        self.feed(0, plane("abcdef", "UAL2268", nm_south=120, alt=30000, gs=450))
        self.feed(400)
        self.assertEqual(w.state, "lost")
        self.feed(500, plane("abcdef", "UAL2268", nm_south=60, alt=20000, gs=400))
        self.assertEqual(w.state, "in_range")
        self.assertEqual(len(self.said), 1)  # "back in range" is logged, not spoken

    def test_stale_entry_ignored(self):
        w = self.t.add("UA1")
        self.feed(0, plane("aaaaaa", "UAL1", nm_south=20, seen=120))
        self.assertEqual(w.state, "waiting")

    def test_ground_report(self):
        w = self.t.add("UA5")
        self.feed(0, plane("bbbbbb", "UAL5", nm_south=0.5, alt="ground", gs=20))
        self.assertEqual(w.state, "landed")

    def test_mute(self):
        w = self.t.add("UA7")
        w.announce = False
        self.feed(0, plane("cccccc", "UAL7", nm_south=50))
        self.assertEqual(self.said, [])
        self.assertTrue(w.log)

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            self.t.add("hello")
        with self.assertRaises(ValueError):
            self.t.add("UA1", airport="XXX")


class Expected(unittest.TestCase):
    def test_parse(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 20, 18, 0)
        self.assertEqual(dt.datetime.fromtimestamp(parse_expected("9:30 PM", now)), dt.datetime(2026, 12, 20, 21, 30))
        self.assertEqual(dt.datetime.fromtimestamp(parse_expected("01:15", now)), dt.datetime(2026, 12, 21, 1, 15))
        self.assertIsNone(parse_expected("", now))
        with self.assertRaises(ValueError):
            parse_expected("soon", now)


if __name__ == "__main__":
    unittest.main()
