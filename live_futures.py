#!/usr/bin/env python3
"""
live_futures.py — Ejecución con dinero en Binance Futuros USDⓈ-M para un bot que compra y vende en corto
(Tortuga 30). Es el hermano de live_executor.py (Spot): el bot decide igual que en papel y este módulo solo
manda las órdenes y apunta lo que Binance llenó de verdad.

Por qué Futuros: Tortuga gana en mercado bajista abriendo cortos, y en Binance un corto solo se puede hacer en
Futuros. La idea es usar Futuros para poder ir en corto, NO para multiplicar la apuesta: por defecto 1x.

Modos (variable LIVE_FUTURES del .env):
  demo  → https://demo-fapi.binance.com, dinero falso (llave creada en demo.binance.com). Por defecto.
  real  → https://fapi.binance.com, dinero real. Exige además LIVE_CONFIRM=SI_ES_DINERO_REAL.

Protecciones:
  1. Margen AISLADO en cada par y apalancamiento fijo LIVE_FUTURES_LEVERAGE (por defecto 1; tope duro 3).
  2. Modo de posición "una dirección" (one-way): si la cuenta está en modo cobertura (hedge), no arranca.
  3. Tope de dinero: entre todas las posiciones nunca usa más de LIVE_FUTURES_MAX_USD de margen ni más del
     margen disponible, aunque el bot calcule el riesgo "como si fueran 1000".
  4. Cada posición tiene en Binance un STOP_MARKET "cerrar posición" (órdenes algo, /fapi/v1/algoOrder) que se
     mueve con el trailing: si el VPS se cae, Binance cierra igual. Los cierres del bot van con reduceOnly, así
     que nunca dan la vuelta a una posición.
  5. Solo conoce las rutas de ALLOWED_CALLS. En modo real se niega si la llave permite retirar, transferir,
     Margin u Opciones, si no tiene Futuros o si no está limitada a la IP del VPS.
  6. Al arrancar compara la base con las posiciones de Binance; si no coinciden, pausa el bot y avisa.

Variables del .env:
  LIVE_FUTURES=demo | real
  LIVE_CONFIRM=SI_ES_DINERO_REAL               solo en modo real
  LIVE_FUTURES_API_KEY=...  LIVE_FUTURES_API_SECRET=...
  LIVE_FUTURES_MAX_USD=200                     margen total que puede usar
  LIVE_FUTURES_LEVERAGE=1

Revisión sin órdenes:
  python live_futures.py --env-file .env --check
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from typing import Any, Callable

from binance_account import BinanceError
from live_executor import (CONFIRM_PHRASE, BinanceSpotTrader, LiveOrderSkipped, LiveSafetyError, _f, ceil_step,
                           env_key, floor_step, fmt)
from state_manager import StateManager, _now

log = logging.getLogger("live_futures")

FUT_URLS = {"demo": "https://demo-fapi.binance.com", "real": "https://fapi.binance.com"}
SAPI_URL = "https://api.binance.com"          # permisos de la llave (solo modo real)
MAX_LEVERAGE = 3
QUOTE = "USDT"

FUT_ALLOWED = frozenset({
    ("GET", "/fapi/v1/time"),
    ("GET", "/fapi/v1/exchangeInfo"),
    ("GET", "/fapi/v1/ticker/price"),
    ("GET", "/fapi/v2/balance"),
    ("GET", "/fapi/v2/positionRisk"),
    ("GET", "/fapi/v1/positionSide/dual"),
    ("POST", "/fapi/v1/leverage"),
    ("POST", "/fapi/v1/marginType"),
    ("POST", "/fapi/v1/order"),
    ("GET", "/fapi/v1/order"),
    ("POST", "/fapi/v1/algoOrder"),
    ("GET", "/fapi/v1/algoOrder"),
    ("DELETE", "/fapi/v1/algoOrder"),
    ("GET", "/sapi/v1/account/apiRestrictions"),
})
FUT_PUBLIC = {"/fapi/v1/time", "/fapi/v1/exchangeInfo", "/fapi/v1/ticker/price"}

FORBIDDEN_PERMISSIONS = {
    "enableWithdrawals": "retirar fondos",
    "enableInternalTransfer": "transferir entre cuentas",
    "permitsUniversalTransfer": "transferencias universales",
    "enableMargin": "Margin",
    "enableVanillaOptions": "Opciones",
    "enablePortfolioMarginTrading": "Portfolio Margin",
}


class BinanceFuturesTrader(BinanceSpotTrader):
    URLS = FUT_URLS
    ALLOWED = FUT_ALLOWED
    PUBLIC_PATHS = FUT_PUBLIC
    TIME_PATH = "/fapi/v1/time"
    MODE_HELP = "LIVE_FUTURES debe ser 'demo' o 'real'"

    def __init__(self, api_key: str, api_secret: str, mode: str = "demo", leverage: int = 1, **kw):
        super().__init__(api_key, api_secret, mode, **kw)
        if not 1 <= int(leverage) <= MAX_LEVERAGE:
            raise LiveSafetyError(f"LIVE_FUTURES_LEVERAGE debe estar entre 1 y {MAX_LEVERAGE}.")
        self.leverage = int(leverage)
        self._ready: set[str] = set()

    @classmethod
    def from_env(cls, **kw) -> "BinanceFuturesTrader":
        mode = os.environ.get("LIVE_FUTURES", "demo").strip().lower() or "demo"
        if mode == "real" and os.environ.get("LIVE_CONFIRM", "").strip() != CONFIRM_PHRASE:
            raise LiveSafetyError(f"Modo real sin confirmar: pon LIVE_CONFIRM={CONFIRM_PHRASE} en el .env.")
        key, secret = env_key("LIVE_FUTURES_API_KEY", "LIVE_FUTURES_API_SECRET", mode == "real")
        if not key or not secret:
            raise LiveSafetyError("Falta la llave de Futuros: LIVE_FUTURES_API_KEY y LIVE_FUTURES_API_SECRET "
                                  "(en modo real basta con BINANCE_API_KEY y BINANCE_API_SECRET).")
        lev = int(float(os.environ.get("LIVE_FUTURES_LEVERAGE", "1") or 1))
        return cls(key, secret, mode, leverage=lev, **kw)

    def _base_for(self, path: str) -> str:
        return SAPI_URL if path.startswith("/sapi/") else self.base_url

    # ── Datos ──
    def load_filters(self, symbols: list[str]) -> dict[str, dict]:
        info = self._call("GET", "/fapi/v1/exchangeInfo")
        wanted = set(symbols or [])
        for s in info.get("symbols", []):
            if (wanted and s["symbol"] not in wanted) or s.get("status") != "TRADING" \
                    or s.get("contractType") not in (None, "PERPETUAL") or s.get("quoteAsset") != QUOTE:
                continue
            f = {x["filterType"]: x for x in s.get("filters", [])}
            lot, mlot = f.get("LOT_SIZE", {}), f.get("MARKET_LOT_SIZE", {})
            self._filters[s["symbol"]] = {
                "base": s.get("baseAsset", s["symbol"][:-4]), "quote": QUOTE,
                "step": max(_f(lot.get("stepSize")), _f(mlot.get("stepSize"))) or 0.001,
                "min_qty": max(_f(lot.get("minQty")), _f(mlot.get("minQty"))),
                "tick": _f(f.get("PRICE_FILTER", {}).get("tickSize")) or 0.01,
                "min_notional": _f(f.get("MIN_NOTIONAL", {}).get("notional")) or 5.0,
            }
        return self._filters

    def filters(self, symbol: str) -> dict:
        if symbol not in self._filters:
            self.load_filters([symbol])
        if symbol not in self._filters:
            raise LiveOrderSkipped(f"{symbol} no tiene contrato perpetuo en Binance Futuros {self.mode}.")
        return self._filters[symbol]

    def available(self) -> float:
        for row in self._call("GET", "/fapi/v2/balance"):
            if row.get("asset") == QUOTE:
                return _f(row.get("availableBalance"))
        return 0.0

    def position_amt(self, symbol: str) -> float:
        """Cantidad con signo de la posición abierta en Binance (+ largo, − corto, 0 sin posición)."""
        rows = self._call("GET", "/fapi/v2/positionRisk", {"symbol": symbol})
        return sum(_f(r.get("positionAmt")) for r in rows if r.get("symbol") == symbol)

    def positions(self) -> dict[str, float]:
        return {r["symbol"]: _f(r.get("positionAmt")) for r in self._call("GET", "/fapi/v2/positionRisk")
                if _f(r.get("positionAmt")) != 0}

    def price(self, symbol: str) -> float:
        return _f(self._call("GET", "/fapi/v1/ticker/price", {"symbol": symbol}).get("price"))

    def hedge_mode(self) -> bool:
        return bool(self._call("GET", "/fapi/v1/positionSide/dual").get("dualSidePosition"))

    def prepare(self, symbol: str) -> None:
        """Margen aislado (una vez por par) y apalancamiento fijo. El apalancamiento se vuelve a fijar antes de cada
        apertura porque el módulo manual (manual_futures.py) puede haberlo cambiado en ese par."""
        if symbol not in self._ready:
            try:
                self._call("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"})
            except BinanceError as exc:
                if exc.code != -4046:          # "No need to change margin type": ya estaba aislado
                    raise
        r = self._call("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": self.leverage})
        if int(_f(r.get("leverage"))) != self.leverage:
            raise LiveSafetyError(f"{symbol}: Binance dejó el apalancamiento en {r.get('leverage')}.")
        self._ready.add(symbol)

    # ── Órdenes ──
    def market(self, symbol: str, side: str, qty: float, reduce_only: bool = False) -> dict:
        p = {"symbol": symbol, "side": side, "type": "MARKET", "quantity": fmt(qty), "newOrderRespType": "RESULT"}
        if reduce_only:
            p["reduceOnly"] = "true"
        o = self._call("POST", "/fapi/v1/order", p)
        # Binance a veces responde "FILLED" con executedQty y avgPrice en 0 (pasa en la demo): entonces se
        # consulta la orden hasta tener la cantidad y el precio reales.
        for _ in range(6):
            fill = fut_fill(o)
            if (fill["qty"] > 0 and fill["avg"] > 0) or o.get("status") in ("CANCELED", "EXPIRED", "REJECTED"):
                break
            time.sleep(0.5)
            o = self._call("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": o.get("orderId")})
        return o

    def stop_close(self, symbol: str, side: str, trigger: float, client_id: str) -> dict:
        return self._call("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": "STOP_MARKET",
            "triggerPrice": fmt(trigger), "closePosition": "true", "workingType": "MARK_PRICE",
            "clientAlgoId": client_id})

    def get_algo(self, algo_id: int) -> dict:
        return self._call("GET", "/fapi/v1/algoOrder", {"algoId": algo_id})

    def cancel_algo(self, algo_id: int) -> None:
        try:
            self._call("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id})
        except BinanceError as exc:
            if exc.code not in (-2011, -2013):     # ya no existe
                raise


def fut_fill(order: dict) -> dict:
    qty = _f(order.get("executedQty"))
    avg = _f(order.get("avgPrice"))
    if avg <= 0 and qty > 0:
        avg = _f(order.get("cumQuote")) / qty
    return {"qty": qty, "avg": avg}


class FuturesStateManager(StateManager):
    """StateManager que abre y cierra en Binance Futuros (largos y cortos, margen aislado, sin pasar del tope)."""

    def __init__(self, db_path, initial_balance, params, fee_pct, trader: BinanceFuturesTrader, max_usd: float,
                 notify: Callable[[str], Any] | None = None):
        super().__init__(db_path, initial_balance, params, fee_pct)
        if max_usd <= 0:
            raise LiveSafetyError("LIVE_FUTURES_MAX_USD debe ser mayor que 0.")
        self.trader, self.max_usd = trader, float(max_usd)
        self.notify = notify or (lambda text: None)

    def _stop_key(self, pos_id: int) -> str:
        return f"fut_stop:{pos_id}"

    def _stop_info(self, pos_id: int) -> dict | None:
        raw = self.meta_get(self._stop_key(pos_id))
        return json.loads(raw) if raw else None

    def _forget_stop(self, pos_id: int) -> None:
        self.conn.execute("DELETE FROM runner_meta WHERE key = ?", (self._stop_key(pos_id),))
        self.conn.commit()

    def _alert(self, text: str) -> None:
        log.warning(text)
        try:
            self.notify(text)
        except Exception:
            log.exception("No se pudo enviar el aviso")

    def margin_used(self) -> float:
        return self.open_notional() / self.trader.leverage

    # ── Abrir ──
    def open_position(self, symbol: str, side: str, entry_price: float, stop_loss: float, take_profit: float,
                      breakeven_trigger: float, breakeven_stop_price: float, position_units: float,
                      risk_usd: float, opened_at: Any, regime: str | None = None,
                      risk_mode: str | None = None, trail_atr_mult: float | None = None) -> int:
        if side not in ("LONG", "SHORT"):
            raise LiveOrderSkipped(f"lado desconocido {side}")
        a = self.account()
        if a["status"] == "HALTED" or a["manual_halt"]:
            raise RuntimeError("Cuenta en HALTED: no se pueden abrir posiciones.")
        if self.trader.position_amt(symbol) != 0:
            raise LiveOrderSkipped(f"ya hay una posición de {symbol} en Binance que el bot no apuntó")
        f = self.trader.filters(symbol)
        lev = self.trader.leverage
        room = (self.max_usd - self.margin_used()) * lev
        budget = min(position_units * entry_price, self.trader.available() * 0.95 * lev, room)
        qty = floor_step(budget / entry_price, f["step"])
        if qty < f["min_qty"] or qty * entry_price < f["min_notional"] * 1.02:
            raise LiveOrderSkipped(f"dinero real insuficiente: quiere {position_units * entry_price:.2f} USD, "
                                   f"cabe {budget:.2f} (tope restante {room:.2f}), mínimo de Binance "
                                   f"{max(f['min_notional'], f['min_qty'] * entry_price):.2f}")
        self.trader.prepare(symbol)
        o = self.trader.market(symbol, "BUY" if side == "LONG" else "SELL", qty)
        fill = fut_fill(o)
        if fill["qty"] <= 0 or fill["avg"] <= 0:
            # Sin datos del llenado no se sabe qué quedó abierto: si Binance muestra posición, se cierra ya
            # (antes no había ninguna) para no dejarla sin stop.
            amt = self.trader.position_amt(symbol)
            if amt != 0:
                self.trader.market(symbol, "BUY" if amt < 0 else "SELL", abs(amt), reduce_only=True)
                self._alert(f"⚠️ {symbol}: Binance no confirmó el precio de la orden ({o.get('status')}); "
                            "se cerró la posición para no dejarla sin stop.")
            else:
                self._alert(f"⚠️ {symbol}: Binance no llenó la orden ({o.get('status')}). No se abrió nada.")
            raise LiveOrderSkipped(f"orden sin llenado confirmado: {o.get('status')}")
        d = 1 if side == "LONG" else -1
        if d * (fill["avg"] - stop_loss) <= 0:
            # El precio ya pasó el stop mientras se llenaba: se cierra enseguida para no quedar sin protección.
            self.trader.market(symbol, "SELL" if side == "LONG" else "BUY", fill["qty"], reduce_only=True)
            self._alert(f"⚠️ {symbol}: se llenó en {fill['avg']} ya más allá del stop {stop_loss}; se cerró.")
            raise LiveOrderSkipped("llenado más allá del stop")
        units = fill["qty"]
        try:
            pid = super().open_position(symbol, side, fill["avg"], stop_loss, take_profit, breakeven_trigger,
                                        breakeven_stop_price, units, units * abs(fill["avg"] - stop_loss),
                                        opened_at, regime, risk_mode, trail_atr_mult)
        except Exception:
            self._alert(f"🚨 {symbol}: posición {side} de {units} abierta en Binance pero la base no la apuntó. "
                        "Ciérrala a mano desde la app de Binance.")
            raise
        log.info("REAL FUT %s %s %s @ %.8f (%.2f USD, %dx; señal pedía %.2f USD)", symbol, side, units,
                 fill["avg"], units * fill["avg"], lev, position_units * entry_price)
        try:
            self.sync_stops(symbol)
        except Exception as exc:
            self._alert(f"⚠️ {symbol}: posición abierta pero no pude poner el stop en Binance ({exc}). "
                        "El bot sigue vigilando el stop cada 15 s.")
        return pid

    # ── Cerrar (stop, trailing, toma parcial, IA, cierre manual) ──
    def _book(self, pos: dict, units: float, exit_price: float, reason: str, closed_at: Any,
              also: list[tuple[str, tuple]] = ()) -> dict:
        symbol, side = pos["symbol"], pos["side"]
        f = self.trader.filters(symbol)
        full = units >= pos["position_units"] - 1e-12
        stop = self._stop_info(pos["id"])
        stop_algo = None
        if stop:
            stop_algo = self.trader.get_algo(stop["algoId"])
        amt = abs(self.trader.position_amt(symbol))
        if amt <= 0:
            # Binance ya la cerró (su stop). Precio: el que reporta la orden algo, o el stop de la base.
            px = _f((stop_algo or {}).get("actualPrice")) or pos["stop_loss"]
            exit_price = px
            if not reason.startswith("STOP"):
                reason = "STOP_LOSS_EXCHANGE"
            if stop:
                self._forget_stop(pos["id"])
        else:
            if full and stop:
                self.trader.cancel_algo(stop["algoId"])
                self._forget_stop(pos["id"])
            qty = amt if full else floor_step(min(units, amt), f["step"])
            if qty > 0:
                o = self.trader.market(symbol, "SELL" if side == "LONG" else "BUY", qty, reduce_only=True)
                fill = fut_fill(o)
                if fill["qty"] > 0 and fill["avg"] > 0:
                    exit_price = fill["avg"]
                else:
                    self._alert(f"⚠️ {symbol}: la orden de cierre no se llenó ({o.get('status')}); revisa la app.")
        log.info("REAL FUT %s cierre %s de %s @ %.8f (%s)", symbol, "total" if full else "parcial", units,
                 exit_price, reason)
        return super()._book(pos, units, exit_price, reason, closed_at, also)

    # ── Stop en Binance ──
    def sync_stops(self, symbol: str | None = None) -> list[dict]:
        events = []
        for pos in self.positions(symbol):
            f = self.trader.filters(pos["symbol"])
            amt = self.trader.position_amt(pos["symbol"])
            if amt == 0:                                   # Binance la cerró mientras el bot no miraba
                events.append({"event": "CLOSE", **self.close_position(pos["id"], pos["stop_loss"],
                                                                     "STOP_LOSS", _now())})
                continue
            long_ = pos["side"] == "LONG"
            trigger = floor_step(pos["stop_loss"], f["tick"]) if long_ else ceil_step(pos["stop_loss"], f["tick"])
            info = self._stop_info(pos["id"])
            if info:
                st = str(self.trader.get_algo(info["algoId"]).get("algoStatus", "")).upper()
                if st in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FINISHED", "TRIGGERED"):
                    self._forget_stop(pos["id"])
                    info = None
                elif abs(info["stop"] - trigger) < f["tick"] / 2:
                    continue                               # ya está bien puesto
            price = self.trader.price(pos["symbol"])
            if (long_ and price <= trigger) or (not long_ and price >= trigger):
                continue                                   # ya pasó: lo cierra la vigilancia del bot
            if info:
                self.trader.cancel_algo(info["algoId"])
                self._forget_stop(pos["id"])
            o = self.trader.stop_close(pos["symbol"], "SELL" if long_ else "BUY", trigger,
                                       f"ib{pos['id']}s{int(time.time())}")
            self.meta_set(self._stop_key(pos["id"]), json.dumps({"algoId": o["algoId"], "stop": trigger}))
            log.info("REAL FUT %s: stop en Binance %s (cerrar posición)", pos["symbol"], trigger)
        return events

    def reconcile(self) -> list[str]:
        problems = []
        real = self.trader.positions()
        mine = {p["symbol"]: p for p in self.positions()}
        for s, p in mine.items():
            amt = real.get(s, 0.0)
            want = p["position_units"] * (1 if p["side"] == "LONG" else -1)
            if amt == 0 or (amt > 0) != (want > 0) or abs(abs(amt) - abs(want)) > abs(want) * 0.02:
                problems.append(f"{s}: la base tiene {want:+} y Binance {amt:+}")
        foreign = [f"{s} {amt:+}" for s, amt in real.items() if s not in mine]
        if foreign:      # posiciones abiertas a mano: el bot no las toca, pero conviene saberlo
            self._alert("ℹ️ En tu cuenta de Futuros hay posiciones que no son del bot: " + ", ".join(foreign) +
                        ". El bot no las toca; si abre en ese mismo par, no operará hasta que la cierres.")
        if problems:
            self.set_manual_halt(True, "futuros: la base no coincide con Binance; " + "; ".join(problems),
                                 "live_futures")
            self._alert("🚨 Bot de Futuros en pausa: la base no coincide con Binance. " + "; ".join(problems))
        return problems


def preflight(trader: BinanceFuturesTrader, symbols: list[str]) -> dict:
    out: dict[str, Any] = {"mode": trader.mode, "key": trader.key_hint, "leverage": trader.leverage}
    if trader.mode == "real":
        r = trader._call("GET", "/sapi/v1/account/apiRestrictions")
        bad = [label for k, label in FORBIDDEN_PERMISSIONS.items() if r.get(k)]
        if bad:
            raise LiveSafetyError("La llave tiene permisos que no debe tener: " + ", ".join(bad) +
                                  ". Desactívalos en Binance (Gestión de API).")
        if not r.get("enableFutures"):
            raise LiveSafetyError("La llave no tiene activado 'Enable Futures'.")
        if not r.get("ipRestrict"):
            raise LiveSafetyError("La llave no está limitada a la IP del VPS.")
        out["permissions"] = "ok: Futuros, sin retiros, transferencias, Margin ni Opciones, limitada por IP"
    if trader.hedge_mode():
        raise LiveSafetyError("La cuenta de Futuros está en modo cobertura (Hedge). Cámbiala a 'una dirección' "
                              "(One-way) en la app: Futuros → ⋯ → Preferencias → Modo de posición.")
    filters = trader.load_filters(symbols)
    out["symbols_ok"] = [s for s in symbols if s in filters]
    out["symbols_missing"] = [s for s in symbols if s not in filters]
    out["usdt_available"] = trader.available()
    out["open_positions"] = trader.positions()
    return out


def build_futures_state(cfg, params, notify: Callable[[str], Any] | None = None):
    trader = BinanceFuturesTrader.from_env()
    pre = preflight(trader, cfg.symbols)
    if pre["symbols_missing"]:
        log.warning("Pares sin perpetuo en Binance %s: %s (se omiten)", trader.mode, ",".join(pre["symbols_missing"]))
        cfg.symbols = pre["symbols_ok"]
    max_usd = float(os.environ.get("LIVE_FUTURES_MAX_USD", "0") or 0)
    sm = FuturesStateManager(cfg.db_path, cfg.initial_balance, params, cfg.fee_pct, trader, max_usd, notify)
    log.info("FUTUROS REAL activo: modo %s, llave %s, %dx aislado, tope %.2f USD de margen, disponible %.2f",
             trader.mode, trader.key_hint, trader.leverage, max_usd, pre["usdt_available"])
    return sm, pre


def main(argv: list[str] | None = None) -> int:
    from bot_runner import bot_settings, find_bot
    from notifier import load_env_file
    ap = argparse.ArgumentParser(description="Revisión de la ejecución en Futuros (no opera).")
    ap.add_argument("--env-file", default=".env")
    ap.add_argument("--bots-file", default="deploy/bots_real.json")
    ap.add_argument("--bot", default="tortuga_real")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_env_file(args.env_file)
    cfg, _ = bot_settings(find_bot(args.bot, args.bots_file))
    try:
        pre = preflight(BinanceFuturesTrader.from_env(), cfg.symbols)
    except (LiveSafetyError, BinanceError) as exc:
        print(f"NO LISTO: {exc}")
        return 1
    print(json.dumps(pre, ensure_ascii=False, indent=2))
    print("LISTO para el modo", pre["mode"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
