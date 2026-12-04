"""live_executor.py: órdenes reales en Binance Spot, probadas contra un Binance falso (sin red)."""
import json
import logging
import sys
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import quant_core_engine as q  # noqa: E402
import live_executor as lx  # noqa: E402
from bot_runner import bot_settings, find_bot  # noqa: E402

logging.disable(logging.CRITICAL)
FEE = 0.001


class FakeBinance:
    """Lo justo de la API de Spot: filtros, saldo, órdenes a mercado (llenan al precio actual con comisión en la
    moneda comprada) y STOP_LOSS_LIMIT que llena cuando el test llama a trigger_stops()."""

    def __init__(self, usdt=200.0, prices=None, perms=None):
        self.prices = prices or {"ETHUSDT": 2000.0, "BTCUSDT": 50000.0}
        self.bal = {"USDT": [usdt, 0.0]}
        self.orders: dict[int, dict] = {}
        self.next_id = 1
        self.calls: list[tuple[str, str, dict]] = []
        self.perms = perms or {"enableReading": True, "enableSpotAndMarginTrading": True, "ipRestrict": True,
                               "enableWithdrawals": False}

    def _asset(self, a):
        return self.bal.setdefault(a, [0.0, 0.0])

    def __call__(self, method, url, headers, timeout):
        u = urllib.parse.urlparse(url)
        p = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        self.calls.append((method, u.path, p))
        path = u.path
        if path == "/api/v3/time":
            return 200, {"serverTime": 1_800_000_000_000}
        if path == "/api/v3/exchangeInfo":
            syms = json.loads(p["symbols"]) if "symbols" in p else list(self.prices)
            out = []
            for s in syms:
                if s not in self.prices:
                    continue
                step = "0.0001" if s == "ETHUSDT" else "0.00001"
                out.append({"symbol": s, "status": "TRADING", "baseAsset": s[:-4], "quoteAsset": "USDT",
                            "filters": [{"filterType": "LOT_SIZE", "stepSize": step, "minQty": step},
                                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                                        {"filterType": "NOTIONAL", "minNotional": "5"}]})
            return 200, {"symbols": out}
        if path == "/api/v3/ticker/price":
            return 200, {"symbol": p["symbol"], "price": str(self.prices[p["symbol"]])}
        if path == "/api/v3/account":
            return 200, {"balances": [{"asset": a, "free": str(f), "locked": str(l)} for a, (f, l) in self.bal.items()]}
        if path == "/sapi/v1/account/apiRestrictions":
            return 200, self.perms
        if path == "/api/v3/order" and method == "POST":
            return self._new_order(p)
        if path == "/api/v3/order" and method == "GET":
            return 200, self.orders[int(p["orderId"])]
        if path == "/api/v3/order" and method == "DELETE":
            o = self.orders.get(int(p["orderId"]))
            if not o or o["status"] != "NEW":
                return 400, {"code": -2011, "msg": "Unknown order sent."}
            o["status"] = "CANCELED"
            base = self._asset(o["symbol"][:-4])
            base[0] += float(o["origQty"])
            base[1] -= float(o["origQty"])
            return 200, o
        return 404, {"msg": "?"}

    def _fill(self, oid, symbol, side, qty, px, otype):
        base_a = symbol[:-4]
        base, usdt = self._asset(base_a), self._asset("USDT")
        if side == "BUY":
            usdt[0] -= qty * px
            base[0] += qty * (1 - FEE)
            fills = [{"price": str(px), "qty": str(qty), "commission": str(qty * FEE), "commissionAsset": base_a}]
        else:
            usdt[0] += qty * px * (1 - FEE)
            fills = [{"price": str(px), "qty": str(qty), "commission": str(qty * px * FEE), "commissionAsset": "USDT"}]
        o = {"orderId": oid, "symbol": symbol, "side": side, "type": otype, "status": "FILLED",
             "origQty": str(qty), "executedQty": str(qty), "cummulativeQuoteQty": str(qty * px), "fills": fills}
        self.orders[oid] = o
        return o

    def _new_order(self, p):
        oid, self.next_id = self.next_id, self.next_id + 1
        s, side, qty = p["symbol"], p["side"], float(p["quantity"])
        if p["type"] == "MARKET":
            if side == "SELL" and self._asset(s[:-4])[0] < qty - 1e-12:
                return 400, {"code": -2010, "msg": "Account has insufficient balance for requested action."}
            return 200, self._fill(oid, s, side, qty, self.prices[s], "MARKET")
        if p["type"] == "STOP_LOSS_LIMIT":
            base = self._asset(s[:-4])
            if base[0] < qty - 1e-12:
                return 400, {"code": -2010, "msg": "insufficient balance"}
            base[0] -= qty
            base[1] += qty
            o = {"orderId": oid, "symbol": s, "side": side, "type": "STOP_LOSS_LIMIT", "status": "NEW",
                 "origQty": str(qty), "executedQty": "0", "cummulativeQuoteQty": "0", "fills": [],
                 "stopPrice": p["stopPrice"], "price": p["price"]}
            self.orders[oid] = o
            return 200, o
        return 400, {"msg": "tipo no soportado"}

    def trigger_stops(self, symbol, px):
        for o in self.orders.values():
            if o["symbol"] == symbol and o["type"] == "STOP_LOSS_LIMIT" and o["status"] == "NEW" \
                    and px <= float(o["stopPrice"]):
                qty = float(o["origQty"])
                base = self._asset(symbol[:-4])
                base[1] -= qty
                self._asset("USDT")[0] += qty * px * (1 - FEE)
                o.update(status="FILLED", executedQty=str(qty), cummulativeQuoteQty=str(qty * px),
                         fills=[{"commission": str(qty * px * FEE), "commissionAsset": "USDT"}])

    def open_stops(self):
        return [o for o in self.orders.values() if o["type"] == "STOP_LOSS_LIMIT" and o["status"] == "NEW"]


def trend_params(**kw):
    p = q.Params(strategy="trend", trend_allow_short=False, allow_short=False, trend_sl_atr_mult=2.0,
                 trail_atr_mult=5.0, max_position_pct=30.0, price_tick=0.01, **kw)
    return p


def make(usdt=200.0, max_usd=200.0, balance=1000.0, p=None, mode="testnet", perms=None):
    fake = FakeBinance(usdt, perms=perms)
    trader = lx.BinanceSpotTrader("k" * 20 + "ABCD", "s" * 20, mode, http=fake, clock=lambda: 1_800_000_000.0)
    sm = lx.LiveStateManager(":memory:", balance, p or trend_params(), 0.1, trader, max_usd)
    return sm, fake


def open_eth(sm, entry=2000.0, stop=1900.0, units=0.15):
    """Como lo pediría el motor con 1000 virtuales: 300 USD (30% de 1000) con stop a 1900."""
    return sm.open_position("ETHUSDT", "LONG", entry, stop, 0.0, 0.0, 0.0, units, units * (entry - stop),
                            "2026-12-03T00:00:00+00:00", trail_atr_mult=5.0)


class TestLiveExecutor(unittest.TestCase):
    def test_only_whitelisted_calls(self):
        sm, _ = make()
        with self.assertRaises(PermissionError):
            sm.trader._call("POST", "/sapi/v1/capital/withdraw/apply", {"coin": "USDT"})

    def test_refuses_shorts_and_leverage(self):
        fake = FakeBinance()
        tr = lx.BinanceSpotTrader("key", "secret", "testnet", http=fake)
        with self.assertRaises(lx.LiveSafetyError):
            lx.LiveStateManager(":memory:", 1000, q.Params(strategy="trend", allow_short=True), 0.1, tr, 200)
        with self.assertRaises(lx.LiveSafetyError):
            lx.LiveStateManager(":memory:", 1000, trend_params(max_leverage=2.0), 0.1, tr, 200)
        sm, _ = make()
        with self.assertRaises(lx.LiveOrderSkipped):
            sm.open_position("ETHUSDT", "SHORT", 2000, 2100, 0, 0, 0, 0.1, 10, "2026-12-03")

    def test_real_mode_needs_confirmation(self):
        import os
        os.environ.update(LIVE_TRADING="real", LIVE_API_KEY="k", LIVE_API_SECRET="s", LIVE_CONFIRM="")
        try:
            with self.assertRaises(lx.LiveSafetyError):
                lx.BinanceSpotTrader.from_env()
        finally:
            for k in ("LIVE_TRADING", "LIVE_API_KEY", "LIVE_API_SECRET", "LIVE_CONFIRM"):
                os.environ.pop(k, None)

    def test_preflight_real_checks_permissions(self):
        for bad in ({"enableWithdrawals": True}, {"ipRestrict": False}, {"enableVanillaOptions": True},
                    {"enableSpotAndMarginTrading": False}):
            perms = {"enableReading": True, "enableSpotAndMarginTrading": True, "ipRestrict": True} | bad
            fake = FakeBinance(perms=perms)
            tr = lx.BinanceSpotTrader("key", "secret", "real", http=fake)
            with self.assertRaises(lx.LiveSafetyError, msg=str(bad)):
                lx.preflight(tr, ["ETHUSDT"])
        tr = lx.BinanceSpotTrader("key", "secret", "real", http=FakeBinance())
        out = lx.preflight(tr, ["ETHUSDT", "PAXGUSDT"])
        self.assertEqual((out["symbols_ok"], out["symbols_missing"], out["usdt_free"]), (["ETHUSDT"], ["PAXGUSDT"], 200.0))

    def test_open_is_capped_by_real_money_and_places_backup_stop(self):
        sm, fake = make()
        pid = open_eth(sm)                         # el motor pide 300 USD; solo hay 200 reales
        pos = sm.positions()[0]
        self.assertEqual(pos["id"], pid)
        self.assertAlmostEqual(pos["entry_price"], 2000.0)
        self.assertLessEqual(pos["position_units"] * 2000.0, 200.0)
        self.assertAlmostEqual(pos["position_units"], 0.098 * (1 - FEE), places=8)   # 0.98 × 200 / 2000
        self.assertAlmostEqual(pos["risk_usd"], pos["position_units"] * 100.0, places=6)
        stops = fake.open_stops()
        self.assertEqual(len(stops), 1)
        self.assertEqual((float(stops[0]["stopPrice"]), float(stops[0]["price"])), (1900.0, 1881.0))
        self.assertLess(fake.bal["USDT"][0], 5.0)

    def test_max_usd_cap_and_min_notional(self):
        sm, _ = make(usdt=1000.0, max_usd=50.0)
        open_eth(sm)
        self.assertLessEqual(sm.open_notional(), 50.0)
        with self.assertRaises(lx.LiveOrderSkipped):      # el tope ya está usado
            sm.open_position("BTCUSDT", "LONG", 50000, 48000, 0, 0, 0, 0.006, 12, "2026-12-03", trail_atr_mult=5.0)

    def test_stop_hit_seen_by_bot_cancels_backup_and_sells(self):
        sm, fake = make()
        open_eth(sm)
        units = sm.positions()[0]["position_units"]
        fake.prices["ETHUSDT"] = 1890.0
        ev = sm.update_price("ETHUSDT", 1890.0, "2026-12-04T00:00:00+00:00")
        self.assertEqual(ev[0]["event"], "CLOSE")
        self.assertEqual(sm.positions(), [])
        self.assertEqual(fake.open_stops(), [])
        sells = [o for o in fake.orders.values() if o["side"] == "SELL" and o["type"] == "MARKET"]
        self.assertEqual(len(sells), 1)
        self.assertAlmostEqual(float(sells[0]["executedQty"]), lx.floor_step(units, 0.0001))
        t = sm.trades()[-1]
        self.assertEqual((t["result"], t["exit_price"]), ("LOSS", 1890.0))
        self.assertLess(sm.account()["balance"], 1000.0)
        self.assertGreater(sm.account()["balance"], 985.0)    # pérdida real ~11 USD, no 15

    def test_backup_stop_filled_while_bot_was_away(self):
        sm, fake = make()
        open_eth(sm)
        fake.prices["ETHUSDT"] = 1899.0
        fake.trigger_stops("ETHUSDT", 1899.0)          # Binance vendió; el bot no lo vio
        ev = sm.sync_stops()
        self.assertEqual([e["event"] for e in ev], ["CLOSE"])
        self.assertEqual(sm.positions(), [])
        self.assertFalse([o for o in fake.orders.values() if o["side"] == "SELL" and o["type"] == "MARKET"])
        self.assertAlmostEqual(sm.trades()[-1]["exit_price"], 1899.0)

    def test_trailing_moves_backup_stop(self):
        sm, fake = make()
        open_eth(sm)
        sm.apply_trailing("ETHUSDT", "2026-12-04T00:00:00+00:00", 2400.0, 2300.0, 50.0)   # SL = 2400 - 5×50 = 2150
        fake.prices["ETHUSDT"] = 2350.0
        sm.sync_stops()
        stops = fake.open_stops()
        self.assertEqual(len(stops), 1)
        self.assertEqual(float(stops[0]["stopPrice"]), 2150.0)

    def test_partial_take_profit_sells_a_third_and_rearms_stop(self):
        sm, fake = make(p=trend_params(trend_partial_at_r=2.0, trend_partial_pct=33.0))
        open_eth(sm)
        before = sm.positions()[0]["position_units"]
        fake.prices["ETHUSDT"] = 2200.0                # +2R (riesgo 100 por unidad)
        sm.update_price("ETHUSDT", 2200.0, "2026-12-05T00:00:00+00:00")
        pos = sm.positions()[0]
        self.assertAlmostEqual(pos["position_units"], before * 0.67, places=8)
        stops = fake.open_stops()
        self.assertEqual(len(stops), 1)
        self.assertAlmostEqual(float(stops[0]["origQty"]), lx.floor_step(pos["position_units"], 0.0001))
        self.assertEqual(sm.trades()[-1]["exit_reason"], "PARTIAL_TP")

    def test_reconcile_halts_when_coins_are_missing(self):
        sm, fake = make()
        open_eth(sm)
        for o in fake.open_stops():                    # alguien vendió a mano desde la app
            o["status"] = "CANCELED"
        fake.bal["ETH"] = [0.0, 0.0]
        self.assertTrue(sm.reconcile())
        self.assertTrue(sm.account()["manual_halt"])

    def test_repo_real_bot_card(self):
        b = find_bot("trend_real", ROOT / "deploy" / "bots_real.json")
        cfg, p = bot_settings(b, no_short=True)
        self.assertTrue(b["live"])
        self.assertEqual((cfg.initial_balance, cfg.interval, p.strategy, p.max_leverage, p.allow_short,
                          p.trend_allow_short), (1000.0, "4h", "trend", 1.0, False, False))
        self.assertTrue((ROOT / "deploy" / "ingresosbot-real.service").exists())


if __name__ == "__main__":
    unittest.main()
