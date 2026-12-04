"""live_futures.py: Tortuga en Binance Futuros, probada contra un Binance Futuros falso (sin red)."""
import json
import logging
import os
import sys
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import quant_core_engine as q  # noqa: E402
import live_futures as lf  # noqa: E402
from bot_runner import bot_settings, find_bot  # noqa: E402

logging.disable(logging.CRITICAL)


class FakeFutures:
    """Lo justo de USDⓈ-M: filtros, saldo, posiciones one-way, órdenes a mercado (reduceOnly), margen aislado,
    apalancamiento y STOP_MARKET "cerrar posición" por /fapi/v1/algoOrder que llena con trigger()."""

    def __init__(self, usdt=200.0, prices=None, perms=None, hedge=False, thin_ack=0):
        self.thin_ack = thin_ack                # respuestas "FILLED" sin cantidad ni precio (como la demo)
        self.prices = prices or {"BTCUSDT": 50000.0, "ETHUSDT": 2000.0}
        self.wallet = usdt
        self.pos: dict[str, dict] = {}          # symbol -> {"amt", "entry"}
        self.algos: dict[int, dict] = {}
        self.orders: dict[int, dict] = {}
        self.leverage: dict[str, int] = {}
        self.margin_type: dict[str, str] = {}
        self.hedge = hedge
        self.next_id = 1
        self.calls = []
        self.perms = perms or {"enableReading": True, "enableFutures": True, "ipRestrict": True,
                               "enableSpotAndMarginTrading": True, "enableWithdrawals": False}

    def margin(self):
        return sum(abs(p["amt"]) * p["entry"] / self.leverage.get(s, 20) for s, p in self.pos.items())

    def __call__(self, method, url, headers, timeout):
        u = urllib.parse.urlparse(url)
        p = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        self.calls.append((method, u.netloc, u.path, p))
        path = u.path
        if path == "/fapi/v1/time":
            return 200, {"serverTime": 1_800_000_000_000}
        if path == "/fapi/v1/exchangeInfo":
            return 200, {"symbols": [{
                "symbol": s, "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT",
                "baseAsset": s[:-4],
                "filters": [{"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"}]} for s in self.prices]}
        if path == "/fapi/v1/ticker/price":
            return 200, {"symbol": p["symbol"], "price": str(self.prices[p["symbol"]])}
        if path == "/fapi/v2/balance":
            return 200, [{"asset": "USDT", "balance": str(self.wallet),
                          "availableBalance": str(self.wallet - self.margin())}]
        if path == "/fapi/v2/positionRisk":
            syms = [p["symbol"]] if "symbol" in p else list(self.prices)
            return 200, [{"symbol": s, "positionAmt": str(self.pos.get(s, {}).get("amt", 0.0))} for s in syms]
        if path == "/fapi/v1/positionSide/dual":
            return 200, {"dualSidePosition": self.hedge}
        if path == "/fapi/v1/marginType":
            if self.margin_type.get(p["symbol"]) == p["marginType"]:
                return 400, {"code": -4046, "msg": "No need to change margin type."}
            self.margin_type[p["symbol"]] = p["marginType"]
            return 200, {"code": 200, "msg": "success"}
        if path == "/fapi/v1/leverage":
            self.leverage[p["symbol"]] = int(p["leverage"])
            return 200, {"symbol": p["symbol"], "leverage": int(p["leverage"])}
        if path == "/fapi/v1/order" and method == "POST":
            return self._market(p)
        if path == "/fapi/v1/order" and method == "GET":
            o = self.orders[int(p["orderId"])]
            if self.thin_ack > 1:
                self.thin_ack -= 1
                return 200, o | {"executedQty": "0", "avgPrice": "0.00", "cumQuote": "0"}
            return 200, o
        if path == "/fapi/v1/algoOrder" and method == "POST":
            aid, self.next_id = self.next_id, self.next_id + 1
            self.algos[aid] = {"algoId": aid, "symbol": p["symbol"], "side": p["side"], "orderType": p["type"],
                               "triggerPrice": p["triggerPrice"], "closePosition": p.get("closePosition") == "true",
                               "workingType": p.get("workingType"), "algoStatus": "NEW", "actualOrderId": "",
                               "actualPrice": "0"}
            return 200, self.algos[aid]
        if path == "/fapi/v1/algoOrder" and method == "GET":
            return 200, self.algos[int(p["algoId"])]
        if path == "/fapi/v1/algoOrder" and method == "DELETE":
            a = self.algos.get(int(p["algoId"]))
            if not a or a["algoStatus"] != "NEW":
                return 400, {"code": -2011, "msg": "Unknown order sent."}
            a["algoStatus"] = "CANCELED"
            return 200, {"algoId": a["algoId"], "code": "200", "msg": "success"}
        if path == "/sapi/v1/account/apiRestrictions":
            return 200, self.perms
        return 404, {"msg": "?"}

    def _apply(self, s, signed_qty, px):
        cur = self.pos.get(s, {"amt": 0.0, "entry": px})
        new = round(cur["amt"] + signed_qty, 9)
        if cur["amt"] != 0 and (cur["amt"] > 0) != (signed_qty > 0):     # reduce: realiza PnL
            closed = min(abs(signed_qty), abs(cur["amt"]))
            self.wallet += closed * (px - cur["entry"]) * (1 if cur["amt"] > 0 else -1)
        if new == 0:
            self.pos.pop(s, None)
        else:
            self.pos[s] = {"amt": new, "entry": cur["entry"] if cur["amt"] else px}

    def _market(self, p):
        s, side, qty = p["symbol"], p["side"], float(p["quantity"])
        signed = qty if side == "BUY" else -qty
        if p.get("reduceOnly") == "true":
            amt = self.pos.get(s, {}).get("amt", 0.0)
            if amt == 0 or (amt > 0) == (signed > 0):
                return 400, {"code": -2022, "msg": "ReduceOnly Order is rejected."}
            signed = max(-abs(amt), min(abs(amt), signed))
        oid, self.next_id = self.next_id, self.next_id + 1
        px = self.prices[s]
        self._apply(s, signed, px)
        o = {"orderId": oid, "symbol": s, "side": side, "status": "FILLED", "executedQty": str(abs(signed)),
             "avgPrice": str(px), "cumQuote": str(abs(signed) * px), "reduceOnly": p.get("reduceOnly") == "true"}
        self.orders[oid] = o
        if self.thin_ack:
            return 200, o | {"executedQty": "0", "avgPrice": "0.00", "cumQuote": "0"}
        return 200, o

    def trigger(self, s, px):
        self.prices[s] = px
        for a in self.algos.values():
            if a["symbol"] != s or a["algoStatus"] != "NEW":
                continue
            t = float(a["triggerPrice"])
            if (a["side"] == "SELL" and px <= t) or (a["side"] == "BUY" and px >= t):
                amt = self.pos.get(s, {}).get("amt", 0.0)
                self._apply(s, -amt, px)
                a.update(algoStatus="FINISHED", actualOrderId="999", actualPrice=str(px))

    def open_algos(self, s=None):
        return [a for a in self.algos.values() if a["algoStatus"] == "NEW" and (s is None or a["symbol"] == s)]


def tortuga(**kw):
    return q.Params(strategy="trend", trend_allow_short=True, trend_sl_atr_mult=3.0, trail_atr_mult=5.0,
                    price_tick=0.1, **kw)


def make(usdt=200.0, max_usd=200.0, lev=1, mode="demo", perms=None, hedge=False, p=None):
    fake = FakeFutures(usdt, perms=perms, hedge=hedge)
    tr = lf.BinanceFuturesTrader("k" * 20 + "WXYZ", "s" * 20, mode, leverage=lev, http=fake,
                                 clock=lambda: 1_800_000_000.0)
    sm = lf.FuturesStateManager(":memory:", 1000.0, p or tortuga(), 0.05, tr, max_usd)
    return sm, fake


def short_btc(sm, entry=50000.0, stop=53000.0, units=0.017):
    """Como lo pediría el motor con 1000 virtuales: 850 USD (85% de 1000), corto con stop a 53.000."""
    return sm.open_position("BTCUSDT", "SHORT", entry, stop, 0.0, 0.0, 0.0, units, units * (stop - entry),
                            "2026-12-04T00:00:00+00:00", trail_atr_mult=5.0)


class TestLiveFutures(unittest.TestCase):
    def test_only_whitelisted_calls(self):
        sm, _ = make()
        for m, path in (("POST", "/sapi/v1/capital/withdraw/apply"), ("POST", "/fapi/v1/positionSide/dual"),
                        ("POST", "/api/v3/order")):
            with self.assertRaises(PermissionError, msg=path):
                sm.trader._call(m, path, {})

    def test_leverage_limits_and_real_confirmation(self):
        for bad in (0, 4, 20):
            with self.assertRaises(lf.LiveSafetyError):
                lf.BinanceFuturesTrader("k", "s", "demo", leverage=bad, http=FakeFutures())
        os.environ.update(LIVE_FUTURES="real", LIVE_FUTURES_API_KEY="k", LIVE_FUTURES_API_SECRET="s",
                          LIVE_CONFIRM="")
        try:
            with self.assertRaises(lf.LiveSafetyError):
                lf.BinanceFuturesTrader.from_env()
        finally:
            for k in ("LIVE_FUTURES", "LIVE_FUTURES_API_KEY", "LIVE_FUTURES_API_SECRET", "LIVE_CONFIRM"):
                os.environ.pop(k, None)

    def test_one_key_for_everything_in_real_mode(self):
        env = {"BINANCE_API_KEY": "llave-unica-1234", "BINANCE_API_SECRET": "secreto", "LIVE_CONFIRM": "SI_ES_DINERO_REAL"}
        os.environ.update(env | {"LIVE_FUTURES": "real"})
        try:
            self.assertEqual(lf.BinanceFuturesTrader.from_env(http=FakeFutures()).key_hint, "···1234")
            os.environ["LIVE_FUTURES"] = "demo"           # la demo nunca usa la llave real
            with self.assertRaises(lf.LiveSafetyError):
                lf.BinanceFuturesTrader.from_env(http=FakeFutures())
            import live_executor as lx
            os.environ["LIVE_TRADING"] = "real"
            self.assertEqual(lx.BinanceSpotTrader.from_env().key_hint, "···1234")
        finally:
            for k in list(env) + ["LIVE_FUTURES", "LIVE_TRADING"]:
                os.environ.pop(k, None)

    def test_preflight(self):
        for bad in ({"enableWithdrawals": True}, {"enableVanillaOptions": True}, {"ipRestrict": False},
                    {"enableFutures": False}, {"enableMargin": True}):
            perms = {"enableReading": True, "enableFutures": True, "ipRestrict": True} | bad
            tr = lf.BinanceFuturesTrader("k", "s", "real", http=FakeFutures(perms=perms))
            with self.assertRaises(lf.LiveSafetyError, msg=str(bad)):
                lf.preflight(tr, ["BTCUSDT"])
        with self.assertRaises(lf.LiveSafetyError):
            lf.preflight(lf.BinanceFuturesTrader("k", "s", "demo", http=FakeFutures(hedge=True)), ["BTCUSDT"])
        fake = FakeFutures()
        tr = lf.BinanceFuturesTrader("k", "s", "real", http=fake)
        out = lf.preflight(tr, ["BTCUSDT", "PAXGUSDT"])
        self.assertEqual((out["symbols_ok"], out["symbols_missing"], out["usdt_available"]),
                         (["BTCUSDT"], ["PAXGUSDT"], 200.0))
        hosts = {(c[2], c[1]) for c in fake.calls}
        self.assertIn(("/sapi/v1/account/apiRestrictions", "api.binance.com"), hosts)
        self.assertIn(("/fapi/v1/exchangeInfo", "fapi.binance.com"), hosts)
        demo = FakeFutures()
        lf.preflight(lf.BinanceFuturesTrader("k", "s", "demo", http=demo), ["BTCUSDT"])
        self.assertEqual({c[1] for c in demo.calls}, {"demo-fapi.binance.com"})

    def test_short_capped_isolated_1x_with_exchange_stop(self):
        sm, fake = make()
        short_btc(sm)                                    # quiere 850 USD; caben 200 × 0,95 = 190
        pos = sm.positions()[0]
        self.assertEqual((pos["side"], pos["entry_price"]), ("SHORT", 50000.0))
        self.assertAlmostEqual(pos["position_units"], 0.003)
        self.assertEqual(fake.pos["BTCUSDT"]["amt"], -0.003)
        self.assertEqual((fake.margin_type["BTCUSDT"], fake.leverage["BTCUSDT"]), ("ISOLATED", 1))
        algos = fake.open_algos("BTCUSDT")
        self.assertEqual(len(algos), 1)
        a = algos[0]
        self.assertEqual((a["side"], a["orderType"], a["closePosition"], float(a["triggerPrice"]), a["workingType"]),
                         ("BUY", "STOP_MARKET", True, 53000.0, "MARK_PRICE"))
        self.assertAlmostEqual(pos["risk_usd"], 0.003 * 3000.0)

    def test_leverage_2x_uses_more_notional_same_margin_cap(self):
        sm, fake = make(lev=2)
        short_btc(sm)
        self.assertAlmostEqual(sm.positions()[0]["position_units"], 0.007)   # 200 × 0,95 × 2 = 380 → 0,007
        self.assertEqual(fake.leverage["BTCUSDT"], 2)
        self.assertLessEqual(sm.margin_used(), 200.0)

    def test_margin_cap_blocks_second_position(self):
        sm, _ = make(usdt=1000.0, max_usd=100.0)
        short_btc(sm)
        self.assertLessEqual(sm.margin_used(), 100.0)
        with self.assertRaises(lf.LiveOrderSkipped):
            sm.open_position("ETHUSDT", "LONG", 2000, 1800, 0, 0, 0, 0.3, 60, "2026-12-04", trail_atr_mult=5.0)

    def test_bot_stop_closes_with_reduce_only_and_cancels_exchange_stop(self):
        sm, fake = make()
        short_btc(sm)
        fake.prices["BTCUSDT"] = 53100.0
        ev = sm.update_price("BTCUSDT", 53100.0, "2026-12-05T00:00:00+00:00")
        self.assertEqual(ev[0]["event"], "CLOSE")
        self.assertEqual((sm.positions(), fake.pos), ([], {}))
        self.assertEqual(fake.open_algos(), [])
        closes = [o for o in fake.orders.values() if o["reduceOnly"]]
        self.assertEqual(len(closes), 1)
        t = sm.trades()[-1]
        self.assertEqual((t["side"], t["result"], t["exit_price"]), ("SHORT", "LOSS", 53100.0))
        self.assertAlmostEqual(sm.account()["balance"], 1000 - 0.003 * 3100 - 0.003 * (50000 + 53100) * 0.0005, 6)

    def test_exchange_stop_while_bot_was_away(self):
        sm, fake = make()
        short_btc(sm)
        fake.trigger("BTCUSDT", 53050.0)
        ev = sm.sync_stops()
        self.assertEqual([e["event"] for e in ev], ["CLOSE"])
        self.assertEqual(sm.positions(), [])
        self.assertFalse([o for o in fake.orders.values() if o["reduceOnly"]])   # no mandó otra orden
        self.assertAlmostEqual(sm.trades()[-1]["exit_price"], 53050.0)

    def test_trailing_moves_exchange_stop(self):
        sm, fake = make()
        short_btc(sm)
        sm.apply_trailing("BTCUSDT", "2026-12-06T00:00:00+00:00", 46000.0, 44000.0, 500.0)  # SL = 44000 + 2500
        fake.prices["BTCUSDT"] = 45000.0
        sm.sync_stops()
        algos = fake.open_algos("BTCUSDT")
        self.assertEqual(len(algos), 1)
        self.assertEqual(float(algos[0]["triggerPrice"]), 46500.0)

    def test_partial_take_profit_keeps_exchange_stop(self):
        sm, fake = make(p=tortuga(trend_partial_at_r=2.0, trend_partial_pct=33.0))
        sm.open_position("ETHUSDT", "LONG", 2000.0, 1900.0, 0, 0, 0, 0.09, 9.0, "2026-12-04", trail_atr_mult=5.0)
        fake.prices["ETHUSDT"] = 2200.0
        sm.update_price("ETHUSDT", 2200.0, "2026-12-05T00:00:00+00:00")
        self.assertAlmostEqual(sm.positions()[0]["position_units"], 0.09 * 0.67, places=9)
        self.assertAlmostEqual(fake.pos["ETHUSDT"]["amt"], 0.09 - 0.029, places=9)
        self.assertEqual(len(fake.open_algos("ETHUSDT")), 1)      # el stop "cerrar posición" sigue puesto
        self.assertEqual(sm.trades()[-1]["exit_reason"], "PARTIAL_TP")

    def test_filled_ack_without_quantity_is_looked_up(self):
        """La demo responde FILLED con executedQty 0: el bot consulta la orden y abre con el precio real."""
        sm, fake = make()
        fake.thin_ack = 2                       # la respuesta y la primera consulta llegan vacías
        self.addCleanup(setattr, lf.time, "sleep", lf.time.sleep); lf.time.sleep = lambda s: None
        pid = short_btc(sm, units=0.003)
        self.assertTrue(pid)
        self.assertAlmostEqual(fake.pos["BTCUSDT"]["amt"], -0.003)
        self.assertEqual(len(fake.open_algos("BTCUSDT")), 1)

    def test_unconfirmed_fill_closes_the_naked_position(self):
        """Si Binance nunca confirma el llenado pero hay posición, se cierra: nunca queda sin stop."""
        sm, fake = make()
        fake.thin_ack = 99
        self.addCleanup(setattr, lf.time, "sleep", lf.time.sleep); lf.time.sleep = lambda s: None
        with self.assertRaises(lf.LiveOrderSkipped):
            short_btc(sm, units=0.003)
        self.assertNotIn("BTCUSDT", fake.pos)
        self.assertEqual(sm.positions("BTCUSDT"), [])

    def test_reconcile(self):
        sm, fake = make()
        short_btc(sm)
        self.assertEqual(sm.reconcile(), [])
        fake.pos.pop("BTCUSDT")                    # cerrada a mano desde la app
        fake.pos["ETHUSDT"] = {"amt": 0.05, "entry": 2000.0}
        self.assertEqual(len(sm.reconcile()), 1)      # la de ETH (a mano) solo avisa
        self.assertTrue(sm.account()["manual_halt"])

    def test_repo_futures_bot_card(self):
        b = find_bot("tortuga_real", ROOT / "deploy" / "bots_real.json")
        cfg, p = bot_settings(b)
        self.assertEqual(b["live"], "futures")
        self.assertEqual((cfg.initial_balance, cfg.interval, p.strategy, p.trend_allow_short, p.donchian_len),
                         (1000.0, "1d", "trend", True, 30))
        self.assertTrue((ROOT / "deploy" / "ingresosbot-real-futuros.service").exists())


if __name__ == "__main__":
    unittest.main()
