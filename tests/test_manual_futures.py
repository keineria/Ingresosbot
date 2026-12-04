"""manual_futures.py: la mesa manual de Futuros contra el Binance Futuros falso de test_live_futures (sin red)."""
import json
import logging
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import manual_futures as mf  # noqa: E402
from state_manager import StateManager  # noqa: E402
from test_live_futures import FakeFutures  # noqa: E402

logging.disable(logging.CRITICAL)


class Fake(FakeFutures):
    """Añade precio de marca en positionRisk y TAKE_PROFIT_MARKET que se dispara al subir (largo) o bajar (corto)."""

    def __call__(self, method, url, headers, timeout):
        status, data = super().__call__(method, url, headers, timeout)
        if "/fapi/v2/positionRisk" in url and status == 200:
            for r in data:
                r["markPrice"] = str(self.prices.get(r["symbol"], 0))
                r["liquidationPrice"] = "0"
        return status, data

    def trigger(self, s, px):
        self.prices[s] = px
        for a in self.algos.values():
            if a["symbol"] != s or a["algoStatus"] != "NEW":
                continue
            t = float(a["triggerPrice"])
            tp = a["orderType"] == "TAKE_PROFIT_MARKET"
            sell = a["side"] == "SELL"
            hit = (px >= t if sell else px <= t) if tp else (px <= t if sell else px >= t)
            if hit and self.pos.get(s):
                self._apply(s, -self.pos[s]["amt"], px)
                a.update(algoStatus="FINISHED", actualOrderId="999", actualPrice=str(px))


class ManualDeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = Fake(usdt=1000.0)
        self.alerts = []
        self.bot_db = Path(self.tmp.name) / "bot.db"
        self.desk = self._desk()

    def tearDown(self):
        self.tmp.cleanup()

    def _desk(self, **kw):
        tr = mf.ManualTrader("k" * 20 + "WXYZ", "s" * 20, "demo", leverage=1, http=self.fake)
        opts = dict(max_usd=100, max_loss=10, max_leverage=2, symbols=["BTCUSDT", "ETHUSDT"],
                    bot_dbs=[self.bot_db], notify=self.alerts.append)
        return mf.ManualDesk(tr, Path(self.tmp.name) / "manual.db", **(opts | kw))

    def order(self, **kw):
        return {"symbol": "BTCUSDT", "side": "LONG", "margin_usd": 50, "leverage": 2, "stop_price": 48000} | kw

    def test_quote_shows_loss_and_sends_no_orders(self):
        q = self.desk.quote(self.order())
        self.assertTrue(q["ok"], q["errors"])
        self.assertEqual(q["qty"], 0.002)                  # 50 × 2 / 50000
        self.assertAlmostEqual(q["loss_at_stop_usd"], 0.002 * 2000 + 100 * 0.0005 + 0.002 * 48000 * 0.0005, places=2)
        self.assertFalse(any(c[2] in ("/fapi/v1/order", "/fapi/v1/algoOrder") and c[0] == "POST" for c in self.fake.calls))

    def test_rules_block_bad_orders(self):
        cases = {
            "debajo": self.order(stop_price=51000),                      # stop de largo encima del precio
            "ruido": self.order(stop_price=49950),
            "liquidar": self.order(stop_price=10000),                    # 2x: liquidación ~25000
            "tope por operación": self.order(margin_usd=100, stop_price=45000),
            "Tope de margen": self.order(margin_usd=150, stop_price=49500),
            "corto, debajo": self.order(tp_price=40000),
        }
        for word, body in cases.items():
            q = self.desk.quote(body)
            self.assertFalse(q["ok"], word)
            self.assertIn(word, " ".join(q["errors"]), word)
        with self.assertRaises(mf.ManualError):
            self.desk.quote(self.order(leverage=3))
        with self.assertRaises(mf.ManualError):
            self.desk.quote(self.order(symbol="PEPEUSDT"))
        with self.assertRaises(mf.ManualError):
            self.desk.open(self.order())                                  # sin confirmar

    def test_open_puts_stop_and_tp_on_binance_and_close_cancels_them(self):
        r = self.desk.open(self.order(tp_price=56000, confirm=True))
        self.assertEqual(self.fake.pos["BTCUSDT"]["amt"], 0.002)
        self.assertEqual((self.fake.margin_type["BTCUSDT"], self.fake.leverage["BTCUSDT"]), ("ISOLATED", 2))
        kinds = sorted(a["orderType"] for a in self.fake.algos.values())
        self.assertEqual(kinds, ["STOP_MARKET", "TAKE_PROFIT_MARKET"])
        st = self.desk.state()
        self.assertEqual(len(st["open"]), 1)
        self.fake.prices["BTCUSDT"] = 51000
        out = self.desk.close(r["id"])
        self.assertEqual(out["reason"], "MANUAL")
        self.assertAlmostEqual(out["pnl_usd"], 0.002 * 1000 - 0.002 * (50000 + 51000) * 0.0005, places=2)
        self.assertNotIn("BTCUSDT", self.fake.pos)
        self.assertTrue(all(a["algoStatus"] == "CANCELED" for a in self.fake.algos.values()))
        self.assertEqual(self.desk.state()["open"], [])

    def test_stop_hit_on_binance_is_recorded_and_tp_cancelled(self):
        self.desk.open(self.order(side="SHORT", stop_price=52000, tp_price=45000, confirm=True))
        self.fake.trigger("BTCUSDT", 52000)
        ev = self.desk.sync()
        self.assertEqual(ev[0]["reason"], "STOP")
        self.assertLess(ev[0]["pnl_usd"], 0)
        tp = [a for a in self.fake.algos.values() if a["orderType"] == "TAKE_PROFIT_MARKET"][0]
        self.assertEqual(tp["algoStatus"], "CANCELED")                   # no queda una orden suelta en BTC
        self.assertTrue(any("tocó el stop" in a for a in self.alerts))

    def test_never_touches_bot_positions(self):
        sm = StateManager(str(self.bot_db), 1000, None, 0.0008)
        sm.open_position("ETHUSDT", "LONG", 2000, 1900, 2300, 2100, 2001, 0.05, 5, "2026-12-04T00:00:00+00:00")
        sm.conn.close()
        q = self.desk.quote(self.order(symbol="ETHUSDT", stop_price=1950, margin_usd=20))
        self.assertIn("Un bot de Futuros", " ".join(q["errors"]))
        # posición abierta desde la app o por otro proceso, sin apuntar en ninguna base
        self.fake.pos["BTCUSDT"] = {"amt": -0.01, "entry": 50000}
        q = self.desk.quote(self.order())
        self.assertIn("no abrió la mesa manual", " ".join(q["errors"]))
        self.assertEqual(self.desk.state()["others"], [{"symbol": "BTCUSDT", "amt": -0.01}])

    def test_stop_rejected_closes_position(self):
        orig = self.fake.__class__.__call__

        def reject_algo(fake, method, url, headers, timeout):
            if "/fapi/v1/algoOrder" in url and method == "POST":
                return 400, {"code": -2021, "msg": "Order would immediately trigger."}
            return orig(fake, method, url, headers, timeout)

        self.desk.trader.http = lambda *a: reject_algo(self.fake, *a)
        with self.assertRaises(mf.ManualError):
            self.desk.open(self.order(confirm=True))
        self.assertNotIn("BTCUSDT", self.fake.pos)

    def test_price_moved_needs_new_confirmation(self):
        with self.assertRaises(mf.ManualError) as cm:
            self.desk.open(self.order(confirm=True, seen_loss_usd=1.0))
        self.assertIn("se movió", str(cm.exception))
        self.assertEqual(self.fake.pos, {})


class WebTest(unittest.TestCase):
    def test_endpoints_need_key_and_return_errors_as_text(self):
        import quant_core_engine as q
        import web_server as ws
        from bot_runner import RunnerConfig
        from notifier import Notifier
        key = "clave-de-prueba-0123456789"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = Fake(usdt=1000.0)
        tr = mf.ManualTrader("k" * 24, "s" * 20, "demo", leverage=1, http=fake)
        desk = mf.ManualDesk(tr, Path(tmp.name) / "m.db", symbols=["BTCUSDT"])
        cfg = RunnerConfig(["BTCUSDT"], "1h", str(Path(tmp.name) / "t.db"), 1000.0)
        app = ws.DashboardApp(cfg, q.Params(), key, Notifier(None), price_source=lambda s: 50000.0)
        srv = ws.build_server(app, "127.0.0.1", 0, manual=desk)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def call(path, body=None, key=key):
            req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                         method="GET" if body is None else "POST",
                                         headers={"X-Access-Key": key, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        self.assertEqual(call("/api/manual-futures", key="mala")[0], 401)
        st, data = call("/api/manual-futures")
        self.assertEqual((st, data["mode"]), (200, "demo"))
        st, data = call("/api/manual-futures/open", {"symbol": "BTCUSDT", "side": "LONG", "margin_usd": 20,
                                                     "leverage": 1, "stop_price": 51000, "confirm": True})
        self.assertEqual(st, 400)
        self.assertIn("debajo", data["error"])
        st, data = call("/api/manual-futures/open", {"symbol": "BTCUSDT", "side": "LONG", "margin_usd": 60,
                                                     "leverage": 1, "stop_price": 49000, "confirm": True})
        self.assertEqual(st, 200, data)
        st, data = call("/api/manual-futures/close", {"id": data["id"]})
        self.assertEqual((st, data["reason"]), (200, "MANUAL"))


if __name__ == "__main__":
    unittest.main()
