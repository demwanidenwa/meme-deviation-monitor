import contextlib
import io
import unittest

import monitor as m


def fresh(coin="BTC"):
    st = m.new_state()
    cs = st["coins"][coin]
    cs["seeded"] = True
    cs["closes"] = [100.0, 100.0, 100.0, 100.0, 100.0]
    cs["bucket"] = m.current_bucket_ms()
    return st, cs


def step(st, coin, dev_target_price, dry=True):
    """Feed a mid; closes are all 100 so mid chosen to produce a deviation."""
    bucket = st["coins"][coin]["bucket"]
    with contextlib.redirect_stdout(io.StringIO()):
        m.evaluate_coin(st, coin, dev_target_price, {}, None, dry, False, bucket)
    return st.get("dry_signals", [])


def mid_for_dev(dev_pct, base=100.0):
    # ma = (4*base + mid)/5 ; dev = (mid-ma)/ma*100
    # solve mid: let d = dev/100; mid - d*(4*base+mid)/5 = (4*base)/5 * d ... 
    d = dev_pct / 100.0
    # mid*(1 - d/5) = d*4*base/5 + ... derive: mid - ma = d*ma -> mid = ma(1+d)
    # ma = (4b+mid)/5 -> 5*mid = (4b+mid)(1+d) -> mid*(5-1-d) = 4b(1+d)
    return 4 * base * (1 + d) / (4 - d)


class Reversal(unittest.TestCase):
    def test_mid_helper(self):
        cs = m.default_coin_state()
        cs["closes"] = [100.0] * 5
        for d in (-7, -3, 0.5, 3, 6.2):
            _, dev = m.live_ma(cs, mid_for_dev(d))
            self.assertAlmostEqual(dev, d, places=6)

    def test_short_arm_then_return_fires(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(3.5))
        self.assertFalse(cs["armed_short"])
        self.assertEqual(st.get("dry_signals", []), [])  # no immediate entry at 3.5%
        step(st, "BTC", mid_for_dev(5.5))
        self.assertTrue(cs["armed_short"])
        step(st, "BTC", mid_for_dev(6.4))
        self.assertAlmostEqual(cs["armed_peak_dev"], 6.4, places=6)
        sigs = step(st, "BTC", mid_for_dev(4.2))
        self.assertEqual([s["signal"] for s in sigs], ["open_short"])
        self.assertEqual(sigs[0]["timeframe"], "15m")
        self.assertAlmostEqual(sigs[0]["armed_peak_dev"], 6.4, places=6)
        self.assertFalse(cs["armed_short"])
        # does not re-fire while staying in zone
        sigs = step(st, "BTC", mid_for_dev(3.0))
        self.assertEqual(len(sigs), 1)

    def test_exactly_5_pct_boundary(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(5.0))
        self.assertFalse(cs["armed_short"])  # must exceed +5
        step(st, "BTC", mid_for_dev(5.01))
        self.assertTrue(cs["armed_short"])
        sigs = step(st, "BTC", mid_for_dev(5.0))  # back to exactly 5 -> entry
        self.assertEqual([s["signal"] for s in sigs], ["open_short"])

    def test_short_run_through_to_tp_zone_cancels(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(6.0))
        self.assertTrue(cs["armed_short"])
        sigs = step(st, "BTC", mid_for_dev(0.8))
        self.assertEqual(sigs, [])
        self.assertFalse(cs["armed_short"])
        sigs = step(st, "BTC", mid_for_dev(3.0))  # later bounce up: not armed -> no entry
        self.assertEqual(sigs, [])

    def test_long_arm_then_return_fires(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(-5.6))
        self.assertTrue(cs["armed_long"])
        step(st, "BTC", mid_for_dev(-7.1))
        self.assertAlmostEqual(cs["armed_peak_dev"], -7.1, places=6)
        sigs = step(st, "BTC", mid_for_dev(-4.0))
        self.assertEqual([s["signal"] for s in sigs], ["open_long"])
        self.assertAlmostEqual(sigs[0]["armed_peak_dev"], -7.1, places=6)
        self.assertIsNone(cs["armed_peak_dev"])

    def test_long_run_through_cancels(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(-6.0))
        sigs = step(st, "BTC", mid_for_dev(-0.5))
        self.assertEqual(sigs, [])
        self.assertFalse(cs["armed_long"])

    def test_flip_short_to_long(self):
        st, cs = fresh()
        step(st, "BTC", mid_for_dev(6.0))
        step(st, "BTC", mid_for_dev(-6.0))
        self.assertFalse(cs["armed_short"])
        self.assertTrue(cs["armed_long"])
        sigs = step(st, "BTC", mid_for_dev(-3.0))
        self.assertEqual([s["signal"] for s in sigs], ["open_long"])

    def test_pons_short_skipped_long_allowed(self):
        self.assertIn("PONS", m.COINS)
        st, cs = fresh("PONS")
        step(st, "PONS", mid_for_dev(6.0))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.evaluate_coin(st, "PONS", mid_for_dev(3.0), {}, None, True, False, cs["bucket"])
        self.assertEqual(st.get("dry_signals", []), [])
        self.assertIn("long-only filter", buf.getvalue())
        step(st, "PONS", mid_for_dev(-6.0))
        sigs = step(st, "PONS", mid_for_dev(-3.0))
        self.assertEqual([s["signal"] for s in sigs], ["open_long"])

    def test_entry_gate_closed(self):
        st, cs = fresh()
        old = m.ALLOW_NEW_ENTRIES
        m.ALLOW_NEW_ENTRIES = False
        try:
            step(st, "BTC", mid_for_dev(6.0))
            sigs = step(st, "BTC", mid_for_dev(3.0))
        finally:
            m.ALLOW_NEW_ENTRIES = old
        self.assertEqual(sigs, [])

    def test_exits(self):
        st, cs = fresh()
        cs["position"] = "short"
        cs["entry_price"] = 100.0
        sigs = step(st, "BTC", 105.0)
        self.assertEqual([s["signal"] for s in sigs], ["close_sl"])
        self.assertIsNone(sigs[0]["armed_peak_dev"])
        st, cs = fresh()
        cs["position"] = "long"
        cs["entry_price"] = 100.0
        sigs = step(st, "BTC", 95.0)
        self.assertEqual([s["signal"] for s in sigs], ["close_sl"])
        st, cs = fresh()
        cs["position"] = "long"
        cs["entry_price"] = 100.0
        sigs = step(st, "BTC", mid_for_dev(0.5))
        self.assertEqual([s["signal"] for s in sigs], ["close_tp"])
        st, cs = fresh()
        cs["position"] = "short"
        cs["entry_price"] = 100.0
        sigs = step(st, "BTC", mid_for_dev(3.0))
        self.assertEqual(sigs, [])

    def test_bucket_roll(self):
        st, cs = fresh()
        b = cs["bucket"]
        cs["last_mid"] = 101.0
        with contextlib.redirect_stdout(io.StringIO()):
            m.roll_bucket("BTC", cs, b + m.INTERVAL_MS)
        self.assertEqual(cs["closes"], [100.0, 100.0, 100.0, 100.0, 101.0])
        self.assertEqual(cs["bucket"], b + m.INTERVAL_MS)
        # live MA uses last 4 completed closes + mid
        ma, dev = m.live_ma(cs, 101.0)
        self.assertAlmostEqual(ma, (100 + 100 + 100 + 101 + 101) / 5)
        # skipped bucket -> reload flag
        cs["last_mid"] = 102.0
        m.roll_bucket("BTC", cs, b + 3 * m.INTERVAL_MS)
        self.assertIsNone(cs["bucket"])

    def test_seed_arm(self):
        cs = m.default_coin_state()
        cs["closes"] = [100.0, 100.0, 100.0, 100.0, 108.0]
        cs["prev_dev"] = m.bar_deviation(cs["closes"])
        self.assertGreater(cs["prev_dev"], 5.0)
        with contextlib.redirect_stdout(io.StringIO()):
            m.arm_from_prev_dev("BTC", cs)
            self.assertTrue(cs["armed_short"])
            # live already back within 1% -> cancel
            m.disarm_if_already_returned("BTC", cs, 100.0)
        self.assertFalse(cs["armed_short"])
        cs["closes"] = [100.0, 100.0, 100.0, 100.0, 92.0]
        cs["prev_dev"] = m.bar_deviation(cs["closes"])
        with contextlib.redirect_stdout(io.StringIO()):
            m.arm_from_prev_dev("BTC", cs)
        self.assertTrue(cs["armed_long"])

    def test_coins(self):
        self.assertEqual(len(m.COINS), 100)
        self.assertEqual(len(set(m.COINS)), 100)
        self.assertEqual(m.INTERVAL_MS, 900000)
        self.assertEqual((m.SL_LONG_MULT, m.SL_SHORT_MULT), (0.95, 1.05))


if __name__ == "__main__":
    unittest.main(verbosity=2)
