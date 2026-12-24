"""Caja que rinde (live_executor.EarnCash): USDT quieto en Simple Earn Flexible, rescatado antes de comprar."""
import logging
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import live_executor as lx  # noqa: E402
from test_live_executor import FakeBinance, open_eth, trend_params  # noqa: E402

logging.disable(logging.CRITICAL)


class FakeEarn(FakeBinance):
    """FakeBinance + Simple Earn Flexible de USDT (el rescate llega a Spot al instante)."""

    def __init__(self, usdt=0.0, earn=0.0, fail_redeem=False, **kw):
        super().__init__(usdt, **kw)
        self.earn, self.fail_redeem = earn, fail_redeem

    def __call__(self, method, url, headers, timeout):
        import urllib.parse
        u = urllib.parse.urlparse(url)
        p = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path.startswith("/sapi/v1/simple-earn/flexible/"):
            self.calls.append((method, u.path, p))
            what = u.path.rsplit("/", 1)[1]
            if what == "list":
                return 200, {"rows": [{"asset": "USDT", "productId": "USDT001", "minPurchaseAmount": "0.1",
                                       "latestAnnualPercentageRate": "0.02", "canPurchase": True,
                                       "canRedeem": True}], "total": 1}
            if what == "position":
                return 200, {"rows": [{"asset": "USDT", "productId": "USDT001", "totalAmount": str(self.earn)}]}
            amount = float(p["amount"])
            if what == "subscribe":
                self.bal["USDT"][0] -= amount
                self.earn += amount
                return 200, {"purchaseId": 1, "success": True}
            if what == "redeem":
                if self.fail_redeem:
                    return 400, {"code": -6018, "msg": "Asset not enough"}
                self.earn -= amount
                self.bal["USDT"][0] += amount
                return 200, {"redeemId": 1, "success": True}
        return super().__call__(method, url, headers, timeout)


def make(usdt=0.0, earn=200.0, max_usd=200.0, mode="real", **kw):
    fake = FakeEarn(usdt, earn, **kw)
    now = [1_800_000_000.0]
    trader = lx.BinanceSpotTrader("k" * 20 + "ABCD", "s" * 20, mode, http=fake, clock=lambda: now[0])
    cash = lx.EarnCash(trader, keep_usd=5.0, every_s=3600, sleep=lambda s: None, clock=lambda: now[0])
    alerts = []
    sm = lx.LiveStateManager(":memory:", 1000.0, trend_params(), 0.1, trader, max_usd, notify=alerts.append,
                             earn=cash)
    return sm, fake, now, alerts


class TestEarnCash(unittest.TestCase):
    def test_sweep_keeps_buffer_and_waits_between_sweeps(self):
        sm, fake, now, _ = make(usdt=120.456, earn=0.0)
        self.assertAlmostEqual(sm.earn_sweep(), 115.45)
        self.assertAlmostEqual(fake.bal["USDT"][0], 5.006, places=6)
        sub = [p for m, path, p in fake.calls if path.endswith("/subscribe")][0]
        self.assertEqual((sub["autoSubscribe"], sub["sourceAccount"], sub["productId"]), ("false", "SPOT", "USDT001"))
        fake.bal["USDT"][0] += 50
        self.assertEqual(sm.earn_sweep(), 0.0)          # aún no pasa la hora
        now[0] += 3601
        self.assertAlmostEqual(sm.earn_sweep(), 50.0, places=2)

    def test_small_leftover_is_not_moved(self):
        sm, fake, _, _ = make(usdt=5.8, earn=0.0)
        self.assertEqual(sm.earn_sweep(), 0.0)
        self.assertFalse([c for c in fake.calls if c[1].endswith("/subscribe")])

    def test_buy_redeems_from_earn_first(self):
        sm, fake, _, _ = make(usdt=0.0, earn=500.0, max_usd=200.0)
        open_eth(sm)                                     # pide 300 USD; el tope real es 200
        pos = sm.positions()[0]
        self.assertLessEqual(pos["position_units"] * 2000.0, 200.0)
        self.assertGreater(pos["position_units"] * 2000.0, 190.0)
        red = [float(p["amount"]) for m, path, p in fake.calls if path.endswith("/redeem")]
        self.assertEqual(len(red), 1)
        self.assertAlmostEqual(red[0], 206.13, places=2)  # (200 / 0.98) × 1,01, en centavos
        self.assertGreater(fake.earn, 290.0)             # el resto sigue rindiendo

    def test_no_redeem_when_spot_has_enough(self):
        sm, fake, _, _ = make(usdt=300.0, earn=100.0)
        open_eth(sm)
        self.assertFalse([c for c in fake.calls if c[1].endswith("/redeem")])

    def test_failed_redeem_alerts_and_skips_if_spot_is_short(self):
        sm, fake, _, alerts = make(usdt=1.0, earn=500.0, fail_redeem=True)
        with self.assertRaises(lx.LiveOrderSkipped):
            open_eth(sm)
        self.assertTrue(any("Simple Earn" in a for a in alerts))
        self.assertEqual(sm.positions(), [])

    def test_env_switch(self):
        fake = FakeEarn(0.0, 0.0)
        real = lx.BinanceSpotTrader("k" * 24, "s" * 20, "real", http=fake)
        test = lx.BinanceSpotTrader("k" * 24, "s" * 20, "testnet", http=fake)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(lx.earn_from_env(real))      # apagada si no se pide
        with mock.patch.dict(os.environ, {"LIVE_EARN": "on", "LIVE_EARN_KEEP_USD": "10"}, clear=True):
            self.assertIsNone(lx.earn_from_env(test))      # la testnet no tiene Earn
            cash = lx.earn_from_env(real)
            self.assertIsInstance(cash, lx.EarnCash)
            self.assertEqual(cash.keep, 10.0)

    def test_without_earn_nothing_changes(self):
        fake = FakeBinance(200.0)
        trader = lx.BinanceSpotTrader("k" * 24, "s" * 20, "testnet", http=fake, clock=lambda: 1_800_000_000.0)
        sm = lx.LiveStateManager(":memory:", 1000.0, trend_params(), 0.1, trader, 200.0)
        self.assertEqual(sm.earn_sweep(), 0.0)
        open_eth(sm)
        self.assertFalse([c for c in fake.calls if "simple-earn" in c[1]])


if __name__ == "__main__":
    unittest.main()
