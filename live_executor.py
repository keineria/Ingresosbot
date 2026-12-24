#!/usr/bin/env python3
"""
live_executor.py — Ejecución con dinero en Binance SPOT para UN bot de solo compras (Trend Rider).

Qué hace: el bot sigue decidiendo igual que en papel (Capa 1 → 2 → 3 de quant_core_engine). Este módulo solo
cambia el último paso: cuando el bot abre o cierra una posición, manda la orden a Binance y apunta en la base el
precio y la cantidad que Binance llenó de verdad. Además deja en Binance una orden stop de respaldo por si el VPS
se cae: si el servidor no responde, Binance vende igual cuando el precio toca el stop.

Modos (variable LIVE_TRADING del .env):
  testnet  → https://testnet.binance.vision, dinero falso. Es el modo por defecto y el primero que hay que probar.
  real     → https://api.binance.com, dinero real. Exige además LIVE_CONFIRM=SI_ES_DINERO_REAL.

Protecciones, en este orden:
  1. Solo compras en Spot (sin cortos, sin apalancamiento, sin Futuros ni Margin). Un SHORT se rechaza.
  2. Solo puede llamar a las rutas de ALLOWED_CALLS: precios, saldo, crear, consultar y cancelar órdenes.
     No conoce ninguna ruta de retiros ni de transferencias.
  3. En modo real, antes de arrancar pregunta a Binance qué permisos tiene la llave y se niega si permite retirar,
     transferir, Margin o Futuros, o si no está limitada a la IP del VPS.
  4. Tope duro de dinero: nunca compromete más de LIVE_MAX_USD (p. ej. 200) entre todas las posiciones, ni más
     del USDT libre que haya en la cuenta, aunque el bot calcule el riesgo "como si fueran 1000".
  5. Al arrancar compara la base con el saldo real; si falta una moneda que la base cree tener, pone el bot en
     pausa (kill switch) y avisa. Con el kill switch puesto el bot no abre nada nuevo.

"Como si fueran 1000": la ficha del bot en deploy/bots.json tiene balance 1000. El bot calcula el riesgo sobre ese
saldo (1,5% = 15 USD por operación), pero la compra real nunca pasa del tope del punto 4. Las ganancias y
pérdidas que se apuntan son las reales, así que balance_de_la_base − 800 = lo que vale tu cuenta real.

Variables del .env (las llaves nunca se imprimen):
  LIVE_TRADING=testnet | real
  LIVE_CONFIRM=SI_ES_DINERO_REAL        solo en modo real
  LIVE_API_KEY=...  LIVE_API_SECRET=...  llave de testnet; en modo real, si están vacías, se usa la llave
                                        única BINANCE_API_KEY (ver docs/DINERO_REAL.md)
  LIVE_MAX_USD=200                      tope total comprometido
  LIVE_STOP_SLIP_PCT=1.0                el stop de respaldo vende hasta 1% por debajo del stop (stop-limit)
  LIVE_EARN=on                          "caja que rinde" (apagada si falta): el USDT quieto va a Simple Earn
                                        Flexible y se rescata solo antes de cada compra. Solo en modo real
                                        (la testnet no tiene Earn). Ver EarnCash.
  LIVE_EARN_KEEP_USD=5                  USDT que siempre queda en Spot
  LIVE_EARN_EVERY_MIN=60                cada cuánto se guarda en Earn el USDT que sobra

Prueba rápida (no opera, solo revisa llave, permisos, saldo y pares):
  python live_executor.py --env-file .env --check
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import sys
import time
import urllib.error
import urllib.parse
from typing import Any, Callable

import quant_core_engine as q
from binance_account import BinanceError, _http, explain_error
from state_manager import StateManager, _now

log = logging.getLogger("live_executor")

URLS = {"testnet": "https://testnet.binance.vision", "real": "https://api.binance.com"}
CONFIRM_PHRASE = "SI_ES_DINERO_REAL"
RECV_WINDOW_MS = 10_000
QUOTE = "USDT"

# Las únicas rutas que este módulo puede llamar. Ninguna retira ni transfiere fondos.
ALLOWED_CALLS = frozenset({
    ("GET", "/api/v3/time"),
    ("GET", "/api/v3/exchangeInfo"),
    ("GET", "/api/v3/ticker/price"),
    ("GET", "/api/v3/account"),
    ("GET", "/api/v3/openOrders"),
    ("GET", "/api/v3/order"),
    ("POST", "/api/v3/order"),
    ("DELETE", "/api/v3/order"),
    ("GET", "/sapi/v1/account/apiRestrictions"),
    # Caja que rinde: mover USDT entre Spot y Simple Earn Flexible de la MISMA cuenta (no sale de Binance).
    ("GET", "/sapi/v1/simple-earn/flexible/list"),
    ("GET", "/sapi/v1/simple-earn/flexible/position"),
    ("POST", "/sapi/v1/simple-earn/flexible/subscribe"),
    ("POST", "/sapi/v1/simple-earn/flexible/redeem"),
})
PUBLIC = {"/api/v3/time", "/api/v3/exchangeInfo", "/api/v3/ticker/price"}

# Permisos que la llave de operar NO debe tener (modo real).
FORBIDDEN_PERMISSIONS = {
    "enableWithdrawals": "retirar fondos",
    "enableInternalTransfer": "transferir entre cuentas",
    "permitsUniversalTransfer": "transferencias universales",
    "enableMargin": "Margin",
    "enableVanillaOptions": "Opciones",
    "enablePortfolioMarginTrading": "Portfolio Margin",
}

HttpFn = Callable[[str, str, dict, float], tuple[int, object]]


class LiveOrderSkipped(RuntimeError):
    """La señal es válida pero no hay dinero real suficiente para una orden (o es menor que el mínimo de Binance)."""


class LiveSafetyError(RuntimeError):
    """Configuración insegura: el bot no debe arrancar."""


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def env_key(key_var: str, secret_var: str, real: bool) -> tuple[str, str]:
    """La llave del bot. En modo real, si no hay una propia, usa la llave única de la cuenta (BINANCE_API_KEY), la
    misma del panel. Las de prueba (testnet / demo) siempre son aparte: Binance no acepta la real ahí."""
    key, secret = os.environ.get(key_var, "").strip(), os.environ.get(secret_var, "").strip()
    if real and not key and not secret:
        key, secret = os.environ.get("BINANCE_API_KEY", "").strip(), os.environ.get("BINANCE_API_SECRET", "").strip()
    return key, secret


def floor_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    n = math.floor(value / step + 1e-9)
    return round(n * step, 12)


def ceil_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    n = math.ceil(value / step - 1e-9)
    return round(n * step, 12)


def fmt(x: float) -> str:
    """Número para la API de Binance, sin notación científica."""
    return f"{x:.10f}".rstrip("0").rstrip(".") or "0"


# ════════════════════════════════════════════════════════════════════════════
# Cliente de Binance Spot
# ════════════════════════════════════════════════════════════════════════════
class BinanceSpotTrader:
    # Lo que cambia entre Spot y Futuros (live_futures.BinanceFuturesTrader hereda y cambia solo esto).
    URLS = URLS
    ALLOWED = ALLOWED_CALLS
    PUBLIC_PATHS = PUBLIC
    TIME_PATH = "/api/v3/time"
    MODE_HELP = "LIVE_TRADING debe ser 'testnet' o 'real'"

    def __init__(self, api_key: str, api_secret: str, mode: str = "testnet", http: HttpFn = _http,
                 clock: Callable[[], float] = time.time, timeout: float = 10.0):
        if mode not in self.URLS:
            raise LiveSafetyError(f"{self.MODE_HELP} (recibido {mode!r}).")
        if not api_key or not api_secret:
            raise LiveSafetyError("Faltan LIVE_API_KEY y LIVE_API_SECRET en el .env.")
        self.mode = mode
        self.base_url = self.URLS[mode]
        self._key, self._secret = api_key.strip(), api_secret.strip().encode()
        self.http, self.clock, self.timeout = http, clock, timeout
        self._offset_ms: int | None = None
        self._filters: dict[str, dict] = {}
        self._earn_products: dict[str, dict] = {}

    @classmethod
    def from_env(cls, **kw) -> "BinanceSpotTrader":
        mode = os.environ.get("LIVE_TRADING", "testnet").strip().lower() or "testnet"
        if mode == "real" and os.environ.get("LIVE_CONFIRM", "").strip() != CONFIRM_PHRASE:
            raise LiveSafetyError(f"Modo real sin confirmar: pon LIVE_CONFIRM={CONFIRM_PHRASE} en el .env.")
        key, secret = env_key("LIVE_API_KEY", "LIVE_API_SECRET", mode == "real")
        return cls(key, secret, mode, **kw)

    @property
    def key_hint(self) -> str:
        return "···" + self._key[-4:]

    def _now_ms(self) -> int:
        return int(self.clock() * 1000) + (self._offset_ms or 0)

    def _base_for(self, path: str) -> str:
        return self.base_url

    def _call(self, method: str, path: str, params: dict | None = None, _retry: bool = True):
        if (method, path) not in self.ALLOWED:
            raise PermissionError(f"{method} {path} no está permitido en {type(self).__name__}.")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {}
        if path not in self.PUBLIC_PATHS:
            if self._offset_ms is None:
                server = self._call("GET", self.TIME_PATH)
                self._offset_ms = int(server["serverTime"]) - int(self.clock() * 1000)
            params |= {"recvWindow": RECV_WINDOW_MS, "timestamp": self._now_ms()}
            query = urllib.parse.urlencode(params)
            query += "&signature=" + hmac.new(self._secret, query.encode(), hashlib.sha256).hexdigest()
            headers["X-MBX-APIKEY"] = self._key
        else:
            query = urllib.parse.urlencode(params)
        url = self._base_for(path) + path + ("?" + query if query else "")
        try:
            status, data = self.http(method, url, headers, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BinanceError(f"No se pudo conectar con Binance: {getattr(exc, 'reason', exc)}") from None
        if status == 200:
            return data
        code = data.get("code") if isinstance(data, dict) else None
        msg = str(data.get("msg", "")) if isinstance(data, dict) else str(data)[:200]
        if code == -1021 and _retry and path not in self.PUBLIC_PATHS:
            self._offset_ms = None
            return self._call(method, path, {k: v for k, v in params.items()
                                             if k not in ("timestamp", "recvWindow", "signature")}, _retry=False)
        raise BinanceError(explain_error(status, code, msg), status, code)

    # ── Datos ──
    def load_filters(self, symbols: list[str]) -> dict[str, dict]:
        info = self._call("GET", "/api/v3/exchangeInfo",
                          {"symbols": json.dumps(symbols, separators=(",", ":"))} if symbols else None)
        for s in info.get("symbols", []):
            if s.get("status") != "TRADING":
                continue
            f = {x["filterType"]: x for x in s.get("filters", [])}
            notional = f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}
            self._filters[s["symbol"]] = {
                "base": s["baseAsset"], "quote": s["quoteAsset"],
                "step": _f(f.get("LOT_SIZE", {}).get("stepSize")) or 1e-8,
                "min_qty": _f(f.get("LOT_SIZE", {}).get("minQty")),
                "tick": _f(f.get("PRICE_FILTER", {}).get("tickSize")) or 1e-8,
                "min_notional": _f(notional.get("minNotional")) or 5.0,
            }
        return self._filters

    def filters(self, symbol: str) -> dict:
        if symbol not in self._filters:
            self.load_filters([symbol])
        if symbol not in self._filters:
            raise LiveOrderSkipped(f"{symbol} no se puede operar en Binance {self.mode}.")
        return self._filters[symbol]

    def balances(self) -> dict[str, tuple[float, float]]:
        r = self._call("GET", "/api/v3/account", {"omitZeroBalances": "true"})
        return {b["asset"]: (_f(b.get("free")), _f(b.get("locked"))) for b in r.get("balances", [])}

    def free(self, asset: str) -> float:
        return self.balances().get(asset, (0.0, 0.0))[0]

    def price(self, symbol: str) -> float:
        return _f(self._call("GET", "/api/v3/ticker/price", {"symbol": symbol}).get("price"))

    def permissions(self) -> dict:
        return self._call("GET", "/sapi/v1/account/apiRestrictions")

    # ── Órdenes ──
    def market_buy(self, symbol: str, qty: float) -> dict:
        return self._call("POST", "/api/v3/order", {"symbol": symbol, "side": "BUY", "type": "MARKET",
                                                    "quantity": fmt(qty), "newOrderRespType": "FULL"})

    def market_sell(self, symbol: str, qty: float) -> dict:
        return self._call("POST", "/api/v3/order", {"symbol": symbol, "side": "SELL", "type": "MARKET",
                                                    "quantity": fmt(qty), "newOrderRespType": "FULL"})

    def stop_sell(self, symbol: str, qty: float, stop: float, limit: float, client_id: str) -> dict:
        return self._call("POST", "/api/v3/order", {
            "symbol": symbol, "side": "SELL", "type": "STOP_LOSS_LIMIT", "timeInForce": "GTC",
            "quantity": fmt(qty), "stopPrice": fmt(stop), "price": fmt(limit), "newClientOrderId": client_id})

    def get_order(self, symbol: str, order_id: int) -> dict:
        return self._call("GET", "/api/v3/order", {"symbol": symbol, "orderId": order_id})

    def cancel(self, symbol: str, order_id: int) -> dict | None:
        try:
            return self._call("DELETE", "/api/v3/order", {"symbol": symbol, "orderId": order_id})
        except BinanceError as exc:
            if exc.code == -2011:          # ya no existe (llenada o cancelada)
                return None
            raise


    # ── Simple Earn Flexible (caja que rinde) ──
    def earn_product(self, asset: str) -> dict:
        """Producto flexible del activo: {'productId', 'min', 'apr', 'canPurchase', 'canRedeem'}."""
        cache = self._earn_products
        if asset not in cache:
            rows = self._call("GET", "/sapi/v1/simple-earn/flexible/list", {"asset": asset}).get("rows", [])
            row = next((r for r in rows if r.get("asset") == asset), None)
            if not row:
                raise BinanceError(f"Binance no ofrece {asset} en Simple Earn Flexible.")
            cache[asset] = {"productId": row["productId"], "min": _f(row.get("minPurchaseAmount")),
                            "apr": _f(row.get("latestAnnualPercentageRate")),
                            "canPurchase": bool(row.get("canPurchase", True)),
                            "canRedeem": bool(row.get("canRedeem", True))}
        return cache[asset]

    def earn_balance(self, asset: str) -> float:
        rows = self._call("GET", "/sapi/v1/simple-earn/flexible/position", {"asset": asset}).get("rows", [])
        return sum(_f(r.get("totalAmount")) for r in rows if r.get("asset") == asset)

    def earn_subscribe(self, asset: str, amount: float) -> dict:
        # autoSubscribe=false: Binance no debe barrer el Spot por su cuenta; lo decide EarnCash.
        return self._call("POST", "/sapi/v1/simple-earn/flexible/subscribe", {
            "productId": self.earn_product(asset)["productId"], "amount": fmt(amount),
            "autoSubscribe": "false", "sourceAccount": "SPOT"})

    def earn_redeem(self, asset: str, amount: float) -> dict:
        return self._call("POST", "/sapi/v1/simple-earn/flexible/redeem", {
            "productId": self.earn_product(asset)["productId"], "amount": fmt(amount), "destAccount": "SPOT"})


class EarnCash:
    """Caja que rinde: el USDT que el bot no usa espera en Simple Earn Flexible en vez de quedarse quieto en Spot.

    - sweep(): como mucho cada `every_s`, guarda en Earn el USDT libre de Spot que pase de `keep_usd`.
    - ensure_free(need): antes de una compra, si en Spot no alcanza, rescata de Earn lo que falte (el rescate
      flexible llega a Spot al instante) y espera a verlo en el saldo.
    Nunca saca dinero de Binance: solo lo mueve entre Spot y Earn de la misma cuenta. Si Earn falla, el bot sigue
    con lo que haya en Spot (y avisa), como sin caja."""

    def __init__(self, trader: BinanceSpotTrader, keep_usd: float = 5.0, every_s: float = 3600.0,
                 asset: str = QUOTE, sleep: Callable[[float], Any] = time.sleep, clock: Callable[[], float] = time.time):
        self.trader, self.keep, self.every, self.asset = trader, max(float(keep_usd), 0.0), float(every_s), asset
        self.sleep, self.clock = sleep, clock
        self._last_sweep = 0.0

    def balance(self) -> float:
        return self.trader.earn_balance(self.asset)

    def sweep(self, force: bool = False) -> float:
        """Guarda en Earn el sobrante. Devuelve lo guardado (0 si no tocaba o no hacía falta)."""
        now = self.clock()
        if not force and now - self._last_sweep < self.every:
            return 0.0
        self._last_sweep = now
        prod = self.trader.earn_product(self.asset)
        if not prod["canPurchase"]:
            return 0.0
        amount = math.floor((self.trader.free(self.asset) - self.keep) * 100) / 100   # centavos
        if amount <= 0 or amount < max(prod["min"], 1.0):
            return 0.0
        self.trader.earn_subscribe(self.asset, amount)
        log.info("Caja que rinde: %.2f %s a Simple Earn Flexible (APR %.2f%%)", amount, self.asset, prod["apr"] * 100)
        return amount

    def ensure_free(self, need: float, wait_s: int = 10) -> float:
        """Deja al menos `need` USDT libres en Spot si Earn lo permite. Devuelve el USDT libre que queda."""
        free = self.trader.free(self.asset)
        if free >= need:
            return free
        if not self.trader.earn_product(self.asset)["canRedeem"]:
            return free
        amount = min(math.ceil((need - free) * 1.01 * 100) / 100, math.floor(self.balance() * 1e8) / 1e8)
        if amount <= 0:
            return free
        self.trader.earn_redeem(self.asset, amount)
        log.info("Caja que rinde: rescato %.2f %s de Earn para comprar", amount, self.asset)
        for _ in range(max(wait_s, 1)):
            free = self.trader.free(self.asset)
            if free >= need - 0.01:
                break
            self.sleep(1)
        return free


def earn_from_env(trader: BinanceSpotTrader) -> EarnCash | None:
    """EarnCash si LIVE_EARN=on y el modo es real; None en cualquier otro caso (sin caja)."""
    if os.environ.get("LIVE_EARN", "").strip().lower() not in ("on", "1", "true", "si", "sí"):
        return None
    if trader.mode != "real":
        log.info("LIVE_EARN=on ignorado: la testnet de Binance no tiene Simple Earn")
        return None
    return EarnCash(trader, float(os.environ.get("LIVE_EARN_KEEP_USD", "5") or 5),
                    float(os.environ.get("LIVE_EARN_EVERY_MIN", "60") or 60) * 60)


def fill_summary(order: dict, base_asset: str) -> dict:
    """Cantidad neta recibida/entregada y precio medio de una orden llenada (respuesta FULL o consulta)."""
    qty = _f(order.get("executedQty"))
    quote = _f(order.get("cummulativeQuoteQty"))
    fee_base = sum(_f(f.get("commission")) for f in order.get("fills", []) if f.get("commissionAsset") == base_asset)
    fee_quote = sum(_f(f.get("commission")) for f in order.get("fills", []) if f.get("commissionAsset") == QUOTE)
    return {"qty": qty, "net_qty": max(qty - fee_base, 0.0), "quote": quote,
            "avg": quote / qty if qty > 0 else 0.0, "fee_base": fee_base, "fee_quote": fee_quote}


# ════════════════════════════════════════════════════════════════════════════
# Base del bot con órdenes reales
# ════════════════════════════════════════════════════════════════════════════
class LiveStateManager(StateManager):
    """StateManager que, además de apuntar, compra y vende en Binance Spot.

    - open_position(): compra a mercado ANTES de apuntar, y apunta el precio y la cantidad llenados.
    - _book(): todo cierre (stop, trailing, toma parcial, IA, cierre manual) pasa por aquí: primero cancela el stop
      de respaldo (o, si Binance ya lo llenó, usa ese precio), luego vende a mercado y apunta la venta real.
    - sync_stops(): en cada vigilancia deja en Binance un stop-limit con la cantidad y el stop de la base.
    """

    def __init__(self, db_path, initial_balance, params, fee_pct, trader: BinanceSpotTrader,
                 max_usd: float, stop_slip_pct: float = 1.0, notify: Callable[[str], Any] | None = None,
                 earn: EarnCash | None = None):
        super().__init__(db_path, initial_balance, params, fee_pct)
        if params.allow_short or getattr(params, "trend_allow_short", False):
            raise LiveSafetyError("La ejecución real es solo de compras: apaga allow_short y trend_allow_short.")
        if params.max_leverage != 1.0:
            raise LiveSafetyError("La ejecución real es Spot: max_leverage debe ser 1.0.")
        if max_usd <= 0:
            raise LiveSafetyError("LIVE_MAX_USD debe ser mayor que 0.")
        self.trader, self.max_usd, self.stop_slip = trader, float(max_usd), stop_slip_pct / 100.0
        self.notify = notify or (lambda text: None)
        self.earn = earn

    # ── Utilidades ──
    def _stop_key(self, pos_id: int) -> str:
        return f"live_stop:{pos_id}"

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

    # ── Abrir ──
    def open_position(self, symbol: str, side: str, entry_price: float, stop_loss: float, take_profit: float,
                      breakeven_trigger: float, breakeven_stop_price: float, position_units: float,
                      risk_usd: float, opened_at: Any, regime: str | None = None,
                      risk_mode: str | None = None, trail_atr_mult: float | None = None) -> int:
        if side != "LONG":
            raise LiveOrderSkipped("ejecución real solo de compras (Spot): SHORT ignorado")
        a = self.account()
        if a["status"] == "HALTED" or a["manual_halt"]:
            raise RuntimeError("Cuenta en HALTED: no se pueden abrir posiciones.")
        f = self.trader.filters(symbol)
        room = self.max_usd - self.open_notional()
        free_usdt = self._free_for(min(position_units * entry_price, room) / 0.98)
        budget = min(position_units * entry_price, free_usdt * 0.98, room)
        qty = floor_step(budget / entry_price, f["step"])
        if qty < f["min_qty"] or qty * entry_price < f["min_notional"] * 1.05:
            raise LiveOrderSkipped(f"dinero real insuficiente: quiere {position_units * entry_price:.2f} USD, "
                                   f"USDT libre {free_usdt:.2f}, tope restante {room:.2f}, "
                                   f"mínimo de Binance {f['min_notional']:.2f}")
        order = self.trader.market_buy(symbol, qty)
        fill = fill_summary(order, f["base"])
        if fill["net_qty"] <= 0 or fill["avg"] <= 0:
            self._alert(f"⚠️ {symbol}: Binance no llenó la compra ({order.get('status')}). No se abrió nada.")
            raise LiveOrderSkipped(f"compra no llenada: {order.get('status')}")
        units = fill["net_qty"]
        real_risk = max(units * (fill["avg"] - stop_loss), 0.0)
        try:
            pid = super().open_position(symbol, side, fill["avg"], stop_loss, take_profit, breakeven_trigger,
                                        breakeven_stop_price, units, real_risk, opened_at, regime, risk_mode,
                                        trail_atr_mult)
        except Exception:
            self._alert(f"🚨 {symbol}: se compraron {units} en Binance pero la base no pudo apuntarlo. "
                        "Revisa a mano: la moneda está en la cuenta sin stop del bot.")
            raise
        self.meta_set(f"live_open:{pid}", json.dumps({"orderId": order.get("orderId"), "qty": units,
                                                      "avg": fill["avg"], "quote": fill["quote"]}))
        log.info("REAL %s: compra %s @ %.8f (%.2f USD; señal pedía %.2f USD)", symbol, units, fill["avg"],
                 fill["quote"], position_units * entry_price)
        try:
            self.sync_stops(symbol)
        except Exception as exc:
            self._alert(f"⚠️ {symbol}: compra hecha pero no pude poner el stop de respaldo en Binance ({exc}). "
                        "El bot sigue vigilando el stop cada 15 s.")
        return pid

    def _free_for(self, need: float) -> float:
        """USDT libre en Spot para una compra de `need`; con la caja que rinde, antes rescata lo que falte."""
        if self.earn is not None and need > 0:
            try:
                return self.earn.ensure_free(need)
            except Exception as exc:
                self._alert(f"⚠️ No pude rescatar USDT de Simple Earn ({exc}). Compro con lo que haya en Spot.")
        return self.trader.free(QUOTE)

    def earn_sweep(self) -> float:
        """Llamada en cada vigilancia; la caja decide si ya toca guardar el sobrante en Earn."""
        if self.earn is None:
            return 0.0
        try:
            return self.earn.sweep()
        except Exception as exc:
            log.warning("Caja que rinde: no pude guardar en Earn (%s)", exc)
            return 0.0

    # ── Cerrar (todo cierre pasa por aquí) ──
    def _book(self, pos: dict, units: float, exit_price: float, reason: str, closed_at: Any,
              also: list[tuple[str, tuple]] = ()) -> dict:
        symbol = pos["symbol"]
        f = self.trader.filters(symbol)
        stop = self._stop_info(pos["id"])
        stop_fill = None
        if stop:
            o = self.trader.get_order(symbol, stop["orderId"])
            if o.get("status") in ("FILLED", "PARTIALLY_FILLED"):
                stop_fill = fill_summary(o, f["base"])
            if o.get("status") not in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
                self.trader.cancel(symbol, stop["orderId"])
            self._forget_stop(pos["id"])
        sold_qty, quote = 0.0, 0.0
        if stop_fill and stop_fill["qty"] > 0:
            sold_qty, quote = stop_fill["qty"], stop_fill["quote"]
            reason = reason if reason.startswith("STOP") else f"{reason}_EXCHANGE_STOP"
        remaining = max(units - sold_qty, 0.0)
        if remaining > 0:
            have = self.trader.free(f["base"])
            qty = floor_step(min(remaining, have), f["step"])
            px = exit_price if exit_price > 0 else self.trader.price(symbol)
            if qty >= f["min_qty"] and qty * px >= f["min_notional"]:
                fill = fill_summary(self.trader.market_sell(symbol, qty), f["base"])
                sold_qty += fill["qty"]
                quote += fill["quote"]
            elif qty > 0:
                log.info("REAL %s: quedan %s sin vender (menos que el mínimo de Binance)", symbol, qty)
        if sold_qty > 0:
            exit_price = quote / sold_qty
        else:
            self._alert(f"⚠️ {symbol}: el bot cerró la posición ({reason}) pero no había saldo que vender en "
                        "Binance. Se apunta al precio del bot; revisa la cuenta.")
        log.info("REAL %s: venta %s @ %.8f (%s)", symbol, sold_qty, exit_price, reason)
        trade = super()._book(pos, units, exit_price, reason, closed_at, also)
        if units < pos["position_units"] - 1e-12:      # toma parcial: el resto necesita un stop nuevo
            try:
                self.sync_stops(symbol)
            except Exception as exc:
                self._alert(f"⚠️ {symbol}: no pude reponer el stop de respaldo tras la venta parcial ({exc}).")
        return trade

    # ── Stop de respaldo en Binance ──
    def sync_stops(self, symbol: str | None = None) -> list[dict]:
        """Cada posición tiene en Binance un STOP_LOSS_LIMIT con su cantidad y su stop. Si Binance ya lo llenó
        (el VPS no vio el toque), cierra la posición en la base con ese precio."""
        events = []
        for pos in self.positions(symbol):
            f = self.trader.filters(pos["symbol"])
            info = self._stop_info(pos["id"])
            if info:
                o = self.trader.get_order(pos["symbol"], info["orderId"])
                st = o.get("status")
                if st == "FILLED":
                    events.append({"event": "CLOSE", **self.close_position(pos["id"], pos["stop_loss"],
                                                                         "STOP_LOSS", _now())})
                    continue
                if st in ("CANCELED", "EXPIRED", "REJECTED"):
                    self._forget_stop(pos["id"])
                    info = None
            stop_px = floor_step(pos["stop_loss"], f["tick"])
            qty = floor_step(pos["position_units"], f["step"])
            if info and abs(info["stop"] - stop_px) < f["tick"] / 2 and abs(info["qty"] - qty) < f["step"] / 2:
                continue                                       # ya está bien puesto
            if qty < f["min_qty"] or qty * stop_px < f["min_notional"]:
                continue                                       # demasiado pequeño: lo vigila solo el bot
            if info:
                self.trader.cancel(pos["symbol"], info["orderId"])
                self._forget_stop(pos["id"])
            price = self.trader.price(pos["symbol"])
            if price <= stop_px:                               # ya está por debajo: lo cierra la vigilancia del bot
                continue
            limit = floor_step(stop_px * (1 - self.stop_slip), f["tick"])
            o = self.trader.stop_sell(pos["symbol"], qty, stop_px, limit, f"ib{pos['id']}s{int(time.time())}")
            self.meta_set(self._stop_key(pos["id"]), json.dumps({"orderId": o["orderId"], "stop": stop_px,
                                                                 "qty": qty}))
            log.info("REAL %s: stop de respaldo %s @ %s (límite %s)", pos["symbol"], qty, stop_px, limit)
        return events

    # ── Al arrancar ──
    def reconcile(self) -> list[str]:
        """Compara la base con el saldo real. Si falta moneda, activa el kill switch (no abre nada nuevo)."""
        problems = []
        bal = self.trader.balances()
        for pos in self.positions():
            f = self.trader.filters(pos["symbol"])
            free, locked = bal.get(f["base"], (0.0, 0.0))
            if free + locked < pos["position_units"] * 0.98:
                problems.append(f"{pos['symbol']}: la base tiene {pos['position_units']} y Binance {free + locked}")
        if problems:
            self.set_manual_halt(True, "live: la base no coincide con Binance; " + "; ".join(problems), "live_executor")
            self._alert("🚨 Bot real en pausa: la base no coincide con Binance. " + "; ".join(problems))
        return problems


def preflight(trader: BinanceSpotTrader, symbols: list[str]) -> dict:
    """Revisión antes de operar: llave, permisos (modo real), saldo y pares disponibles. No crea órdenes."""
    out: dict[str, Any] = {"mode": trader.mode, "key": trader.key_hint}
    if trader.mode == "real":
        r = trader.permissions()
        bad = [label for k, label in FORBIDDEN_PERMISSIONS.items() if r.get(k)]
        if bad:
            raise LiveSafetyError("La llave tiene permisos que no debe tener: " + ", ".join(bad) +
                                  ". Desactívalos en Binance (Gestión de API) y vuelve a intentar.")
        if not r.get("enableSpotAndMarginTrading"):
            raise LiveSafetyError("La llave no tiene activado 'Enable Spot & Margin Trading'.")
        if not r.get("ipRestrict"):
            raise LiveSafetyError("La llave no está limitada a la IP del VPS. Actívalo en Binance (Gestión de API).")
        out["permissions"] = "ok: operar Spot, sin retiros ni transferencias, limitada por IP"
    filters = trader.load_filters(symbols)
    out["symbols_ok"] = [s for s in symbols if s in filters]
    out["symbols_missing"] = [s for s in symbols if s not in filters]
    bal = trader.balances()
    out["usdt_free"] = bal.get(QUOTE, (0.0, 0.0))[0]
    if earn_from_env(trader) is not None:
        prod = trader.earn_product(QUOTE)
        out["earn"] = {"usdt_en_earn": trader.earn_balance(QUOTE), "apr_pct": round(prod["apr"] * 100, 2),
                       "keep_usd": float(os.environ.get("LIVE_EARN_KEEP_USD", "5") or 5)}
    return out


def build_live_state(cfg, params, notify: Callable[[str], Any] | None = None):
    """Crea el cliente y la base real a partir del .env. Lanza LiveSafetyError si algo no es seguro."""
    trader = BinanceSpotTrader.from_env()
    pre = preflight(trader, cfg.symbols)
    if pre["symbols_missing"]:
        log.warning("Pares sin mercado en Binance %s: %s (se omiten)", trader.mode, ",".join(pre["symbols_missing"]))
        cfg.symbols = pre["symbols_ok"]
    max_usd = float(os.environ.get("LIVE_MAX_USD", "0") or 0)
    earn = earn_from_env(trader)
    sm = LiveStateManager(cfg.db_path, cfg.initial_balance, params, cfg.fee_pct, trader, max_usd,
                          float(os.environ.get("LIVE_STOP_SLIP_PCT", "1.0") or 1.0), notify, earn)
    log.info("EJECUCIÓN REAL activa: modo %s, llave %s, tope %.2f USD, USDT libre %.2f%s",
             trader.mode, trader.key_hint, max_usd, pre["usdt_free"],
             f", caja que rinde: {pre['earn']['usdt_en_earn']:.2f} USDT en Earn" if earn else "")
    return sm, pre


def main(argv: list[str] | None = None) -> int:
    from bot_runner import bot_settings, find_bot
    from notifier import load_env_file
    ap = argparse.ArgumentParser(description="Revisión de la ejecución real (no opera).")
    ap.add_argument("--env-file", default=".env")
    ap.add_argument("--bots-file", default="deploy/bots_real.json")
    ap.add_argument("--bot", default="trend_real")
    ap.add_argument("--check", action="store_true", help="Revisa llave, permisos, saldo y pares, y termina")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_env_file(args.env_file)
    cfg, _ = bot_settings(find_bot(args.bot, args.bots_file))
    try:
        trader = BinanceSpotTrader.from_env()
        pre = preflight(trader, cfg.symbols)
    except (LiveSafetyError, BinanceError) as exc:
        print(f"NO LISTO: {exc}")
        return 1
    print(json.dumps(pre, ensure_ascii=False, indent=2))
    print("LISTO para el modo", pre["mode"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
