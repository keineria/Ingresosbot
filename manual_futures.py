#!/usr/bin/env python3
"""
manual_futures.py — Mesa manual de Binance Futuros USDⓈ-M: tú eliges la moneda, largo o corto, el monto, el
apalancamiento y el stop; el panel muestra cuánto pierdes si toca el stop ANTES de mandar nada.

Está separada de los bots:
  - Guarda sus operaciones en su propia base (data/manual_futures.db). Solo cierra lo que ella abrió.
  - No abre en una moneda donde ya hay una posición en Binance que no es suya (por ejemplo de Tortuga Futuros) ni
    en una moneda que un bot de Futuros tiene apuntada como abierta. Binance (modo "una dirección") junta en una
    sola posición todo lo de una moneda, así que mezclarlas haría que un cierre tocara la del otro.
  - Sus órdenes de stop / toma de ganancia llevan el prefijo "man" y se cancelan en cuanto su posición se cierra,
    para que una orden suelta nunca cierre una posición del bot que se abra después en esa moneda.

Protecciones (todas se pueden bajar en el .env, ninguna subir por encima del tope duro):
  1. Stop obligatorio, puesto en Binance como STOP_MARKET "cerrar posición" (precio de marca). Si Binance no acepta
     el stop, la posición se cierra enseguida: nunca queda una posición manual sin stop.
  2. Pérdida máxima por operación (MANUAL_FUTURES_MAX_LOSS_USD, 10 por defecto), contando comisiones.
  3. Margen total de las operaciones manuales (MANUAL_FUTURES_MAX_USD, 100 por defecto).
  4. Apalancamiento MANUAL_FUTURES_MAX_LEVERAGE (2 por defecto; tope duro 3). Margen AISLADO siempre.
  5. El stop debe quedar bastante antes del precio de liquidación.
  6. Modo demo por defecto (demo-fapi.binance.com, dinero de práctica). Real exige MANUAL_FUTURES=real y
     LIVE_CONFIRM=SI_ES_DINERO_REAL.

Variables del .env:
  MANUAL_FUTURES=demo | real | off             por defecto demo
  LIVE_FUTURES_API_KEY / LIVE_FUTURES_API_SECRET   la misma llave de Futuros del bot (demo o real)
  MANUAL_FUTURES_MAX_USD=100  MANUAL_FUTURES_MAX_LOSS_USD=10  MANUAL_FUTURES_MAX_LEVERAGE=2
  MANUAL_FUTURES_SYMBOLS=BTCUSDT,ETHUSDT,...    monedas que aparecen en el formulario

Revisión sin órdenes:  python manual_futures.py --env-file .env
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from binance_account import BinanceError
from live_executor import CONFIRM_PHRASE, LiveSafetyError, _f, ceil_step, env_key, floor_step, fmt
from live_futures import MAX_LEVERAGE, BinanceFuturesTrader, fut_fill
from state_manager import _now

log = logging.getLogger("manual_futures")

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "manual_futures.db"
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "LINKUSDT",
                   "AVAXUSDT", "LTCUSDT", "TRXUSDT", "PAXGUSDT"]
TAKER_FEE = 0.0005          # 0,05% por lado (Binance Futuros sin descuento); la pérdida mostrada lo incluye
MIN_STOP_PCT = 0.2          # un stop a menos de 0,2% se dispararía con el ruido
LIQ_SAFETY = 0.6            # el stop debe estar a menos del 60% de la distancia a la liquidación
CLIENT_PREFIX = "man"

SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    mode         TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    side         TEXT NOT NULL CHECK (side IN ('LONG', 'SHORT')),
    leverage     INTEGER NOT NULL,
    qty          REAL NOT NULL,
    entry_price  REAL NOT NULL,
    stop_price   REAL NOT NULL,
    tp_price     REAL,
    stop_algo    INTEGER,
    tp_algo      INTEGER,
    margin_usd   REAL NOT NULL,
    risk_usd     REAL NOT NULL,
    note         TEXT,
    status       TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
    opened_at    TEXT NOT NULL,
    exit_price   REAL,
    exit_reason  TEXT,
    pnl_usd      REAL,
    fees_usd     REAL,
    closed_at    TEXT
);
"""


class ManualError(ValueError):
    """Pedido rechazado por una regla de la mesa manual (el mensaje se muestra tal cual en el panel)."""


class ManualTrader(BinanceFuturesTrader):
    """El mismo cliente de Futuros del bot, con el apalancamiento elegido en cada operación."""

    def set_leverage(self, symbol: str, leverage: int) -> None:
        self.leverage = int(leverage)
        self.prepare(symbol)                     # margen aislado + apalancamiento (y comprueba lo que quedó)

    def position_rows(self) -> dict[str, dict]:
        return {r["symbol"]: r for r in self._call("GET", "/fapi/v2/positionRisk") if _f(r.get("positionAmt")) != 0}

    def take_profit(self, symbol: str, side: str, trigger: float, client_id: str) -> dict:
        return self._call("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": "TAKE_PROFIT_MARKET",
            "triggerPrice": fmt(trigger), "closePosition": "true", "workingType": "MARK_PRICE",
            "clientAlgoId": client_id})


def _int_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return float(default)


def bot_futures_dbs(bots_file: str | Path) -> list[Path]:
    """Bases de los bots que operan en Futuros ("live": "futures"): sus monedas abiertas quedan bloqueadas."""
    try:
        bots = json.loads(Path(bots_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for b in bots if isinstance(bots, list) else []:
        if isinstance(b, dict) and b.get("live") == "futures" and b.get("db"):
            p = Path(b["db"])
            out.append(p if p.is_absolute() else ROOT / p)
    return out


class ManualDesk:
    def __init__(self, trader: ManualTrader | None, db_path: str | Path = DEFAULT_DB, *, max_usd: float = 100.0,
                 max_loss: float = 10.0, max_leverage: int = 2, symbols: list[str] | None = None,
                 bot_dbs: list[Path] | None = None, notify: Callable[[str], Any] | None = None,
                 problem: str | None = None):
        self.trader = trader
        self.problem = problem
        self.max_usd = max(0.0, float(max_usd))
        self.max_loss = max(0.0, float(max_loss))
        self.max_leverage = max(1, min(MAX_LEVERAGE, int(max_leverage)))
        self.symbols = symbols or list(DEFAULT_SYMBOLS)
        self.bot_dbs = bot_dbs or []
        self.notify = notify or (lambda text: None)
        self.lock = threading.RLock()
        self.db_path = Path(db_path)
        self.conn = None
        if trader:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    @classmethod
    def from_env(cls, bots_file: str | Path = ROOT / "deploy" / "bots_real.json",
                 notify: Callable[[str], Any] | None = None, **kw) -> "ManualDesk":
        mode = (os.environ.get("MANUAL_FUTURES", "demo").strip().lower() or "demo")
        opts = dict(max_usd=_int_env("MANUAL_FUTURES_MAX_USD", 100), max_loss=_int_env("MANUAL_FUTURES_MAX_LOSS_USD", 10),
                    max_leverage=int(_int_env("MANUAL_FUTURES_MAX_LEVERAGE", 2)), bot_dbs=bot_futures_dbs(bots_file),
                    notify=notify)
        syms = [s.strip().upper() for s in os.environ.get("MANUAL_FUTURES_SYMBOLS", "").split(",") if s.strip()]
        if syms:
            opts["symbols"] = syms
        db = os.environ.get("MANUAL_FUTURES_DB") or DEFAULT_DB
        if mode in ("off", "no", "0"):
            return cls(None, db, problem="La mesa manual está apagada (MANUAL_FUTURES=off).", **opts)
        try:
            if mode not in ("demo", "real"):
                raise LiveSafetyError("MANUAL_FUTURES debe ser demo, real u off.")
            if mode == "real" and os.environ.get("LIVE_CONFIRM", "").strip() != CONFIRM_PHRASE:
                raise LiveSafetyError(f"Modo real sin confirmar: pon LIVE_CONFIRM={CONFIRM_PHRASE} en el .env.")
            key, secret = env_key("LIVE_FUTURES_API_KEY", "LIVE_FUTURES_API_SECRET", mode == "real")
            if not key or not secret:
                raise LiveSafetyError("Falta la llave de Futuros (LIVE_FUTURES_API_KEY y LIVE_FUTURES_API_SECRET).")
            trader = ManualTrader(key, secret, mode, leverage=1, **kw)
        except LiveSafetyError as exc:
            return cls(None, db, problem=str(exc), **opts)
        return cls(trader, db, **opts)

    # ── utilidades ──
    def _alert(self, text: str) -> None:
        log.warning(text)
        try:
            self.notify(text)
        except Exception:
            log.exception("No se pudo enviar el aviso")

    def _open_rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM manual_trades WHERE status='OPEN' AND mode=? ORDER BY id", (self.trader.mode,))]

    def _bot_symbols(self) -> set[str]:
        out: set[str] = set()
        for p in self.bot_dbs:
            if not p.exists():
                continue
            try:
                c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
                out |= {r[0] for r in c.execute("SELECT symbol FROM open_positions")}
                c.close()
            except sqlite3.Error:
                log.warning("No pude leer %s", p)
        return out

    def margin_used(self) -> float:
        return sum(r["margin_usd"] for r in self._open_rows())

    def _get(self, trade_id: int) -> dict:
        r = self.conn.execute("SELECT * FROM manual_trades WHERE id=?", (trade_id,)).fetchone()
        if not r:
            raise ManualError("Esa operación no existe.")
        return dict(r)

    def _need(self) -> None:
        if not self.trader:
            raise ManualError(self.problem or "La mesa manual no está configurada.")

    # ── cálculo previo (no manda órdenes) ──
    def quote(self, body: dict) -> dict:
        self._need()
        symbol = str(body.get("symbol", "")).upper().strip()
        side = str(body.get("side", "")).upper().strip()
        try:
            margin = float(body.get("margin_usd"))
            lev = int(body.get("leverage", 1))
            stop = float(body.get("stop_price"))
        except (TypeError, ValueError):
            raise ManualError("Escribe el monto, el apalancamiento y el precio del stop con números.") from None
        tp_raw = body.get("tp_price")
        tp = float(tp_raw) if tp_raw not in (None, "", 0, "0") else None
        if symbol not in self.symbols:
            raise ManualError(f"{symbol or 'Esa moneda'} no está en la lista de la mesa manual.")
        if side not in ("LONG", "SHORT"):
            raise ManualError("Elige largo (sube) o corto (baja).")
        if not 1 <= lev <= self.max_leverage:
            raise ManualError(f"El apalancamiento debe estar entre 1x y {self.max_leverage}x.")
        if margin <= 0 or not math.isfinite(margin):
            raise ManualError("El monto debe ser mayor que 0.")
        if not math.isfinite(stop) or stop <= 0:
            raise ManualError("El stop es obligatorio.")

        t = self.trader
        f = t.filters(symbol)
        price = t.price(symbol)
        d = 1 if side == "LONG" else -1
        stop = floor_step(stop, f["tick"]) if d == 1 else ceil_step(stop, f["tick"])
        if tp is not None:
            tp = ceil_step(tp, f["tick"]) if d == 1 else floor_step(tp, f["tick"])
        notional = margin * lev
        qty = floor_step(notional / price, f["step"])
        notional = qty * price
        margin_real = notional / lev
        stop_pct = d * (price - stop) / price * 100
        loss = qty * abs(price - stop) + notional * TAKER_FEE + qty * stop * TAKER_FEE
        liq = price * (1 - d / lev) if lev > 1 else (0.0 if d == 1 else price * 2)
        errors, warnings = [], []
        if stop_pct <= 0:
            errors.append(f"El stop de un {'largo' if d == 1 else 'corto'} va {'debajo' if d == 1 else 'encima'} "
                          f"del precio actual ({fmt(price)}).")
        elif stop_pct < MIN_STOP_PCT:
            errors.append(f"El stop está a {stop_pct:.2f}% del precio: muy cerca, se dispararía solo con el ruido "
                          f"(mínimo {MIN_STOP_PCT}%).")
        elif stop_pct >= 100 / lev * LIQ_SAFETY:
            errors.append(f"Con {lev}x Binance liquidaría cerca de {fmt(round(liq, 2))}, antes o muy cerca del stop. "
                          "Acerca el stop o baja el apalancamiento.")
        if tp is not None and d * (tp - price) <= 0:
            errors.append("La toma de ganancia de un largo va encima del precio; la de un corto, debajo.")
        if qty < f["min_qty"] or notional < f["min_notional"] * 1.02:
            errors.append(f"Muy poco para Binance: la posición mínima en {symbol} es de unos "
                          f"{max(f['min_notional'] * 1.02, f['min_qty'] * price):.2f} USD (monto × apalancamiento).")
        if loss > self.max_loss:
            fit = margin * self.max_loss / loss if loss > 0 else 0
            errors.append(f"Si toca el stop perderías {loss:.2f} USD y el tope por operación es {self.max_loss:.2f}. "
                          f"Baja el monto a {math.floor(fit * 100) / 100:.2f} USD o acerca el stop.")
        used = self.margin_used()
        if used + margin_real > self.max_usd + 1e-9:
            errors.append(f"Tope de margen manual: ya usas {used:.2f} de {self.max_usd:.2f} USD; "
                          f"caben {max(0.0, self.max_usd - used):.2f} más.")
        avail = t.available()
        if margin_real > avail * 0.95:
            errors.append(f"En la cuenta de Futuros ({t.mode}) hay {avail:.2f} USDT libres; no alcanza.")
        if symbol in self._bot_symbols():
            errors.append(f"Un bot de Futuros tiene {symbol} abierta. La mesa manual no opera esa moneda hasta "
                          "que el bot la cierre.")
        elif any(r["symbol"] == symbol for r in self._open_rows()):
            errors.append(f"Ya tienes una operación manual abierta en {symbol}. Ciérrala antes de abrir otra.")
        elif t.position_amt(symbol) != 0:
            errors.append(f"En Binance ya hay una posición de {symbol} que no abrió la mesa manual (del bot o de la "
                          "app). No se mezclan.")
        if tp is None:
            warnings.append("Sin toma de ganancia: solo saldrá por el stop o cuando pulses Cerrar.")
        if lev > 1:
            warnings.append(f"Con {lev}x, un movimiento de {100 / lev:.0f}% en contra liquidaría el margen; el stop "
                            "sale antes.")
        gain = None if tp is None else qty * abs(tp - price) - notional * TAKER_FEE - qty * tp * TAKER_FEE
        return {"ok": not errors, "errors": errors, "warnings": warnings, "mode": t.mode, "symbol": symbol,
                "side": side, "leverage": lev, "price": price, "qty": qty, "notional_usd": round(notional, 2),
                "margin_usd": round(margin_real, 2), "stop_price": stop, "stop_pct": round(stop_pct, 2),
                "tp_price": tp, "loss_at_stop_usd": round(loss, 2), "gain_at_tp_usd": None if gain is None else round(gain, 2),
                "liquidation_approx": round(liq, 6), "max_loss_usd": self.max_loss,
                "margin_left_usd": round(max(0.0, self.max_usd - used), 2), "available_usdt": round(avail, 2)}

    # ── abrir ──
    def open(self, body: dict) -> dict:
        self._need()
        if body.get("confirm") is not True:
            raise ManualError("Falta confirmar la operación.")
        with self.lock:
            self.sync()
            qt = self.quote(body)
            if not qt["ok"]:
                raise ManualError(" ".join(qt["errors"]))
            seen = body.get("seen_loss_usd")
            if seen is not None and qt["loss_at_stop_usd"] > float(seen) * 1.25 + 0.5:
                raise ManualError(f"El precio se movió: ahora perderías {qt['loss_at_stop_usd']:.2f} USD si toca el stop "
                                  f"(viste {float(seen):.2f}). Revisa y confirma de nuevo.")
            t, s, side, d = self.trader, qt["symbol"], qt["side"], (1 if qt["side"] == "LONG" else -1)
            if t.hedge_mode():
                raise ManualError("Tu cuenta de Futuros está en modo cobertura (Hedge). Cámbiala a 'una dirección' "
                                  "(One-way) en la app: Futuros → ⋯ → Preferencias → Modo de posición.")
            t.set_leverage(s, qt["leverage"])
            o = t.market(s, "BUY" if d == 1 else "SELL", qt["qty"])
            fill = fut_fill(o)
            if fill["qty"] <= 0 or fill["avg"] <= 0:
                amt = t.position_amt(s)
                if amt != 0:
                    t.market(s, "BUY" if amt < 0 else "SELL", abs(amt), reduce_only=True)
                raise ManualError(f"Binance no confirmó la orden ({o.get('status')}); no quedó nada abierto.")
            entry, qty = fill["avg"], fill["qty"]
            stamp = int(time.time())
            if d * (entry - qt["stop_price"]) <= 0:
                t.market(s, "SELL" if d == 1 else "BUY", qty, reduce_only=True)
                raise ManualError(f"Se llenó en {fmt(entry)}, ya más allá del stop; se cerró enseguida.")
            try:
                st = t.stop_close(s, "SELL" if d == 1 else "BUY", qt["stop_price"], f"{CLIENT_PREFIX}{stamp}s")
            except BinanceError as exc:
                c = t.market(s, "SELL" if d == 1 else "BUY", qty, reduce_only=True)
                self._alert(f"⚠️ Mesa manual {s}: Binance no aceptó el stop ({exc}); se cerró la posición "
                            f"(salida {fmt(fut_fill(c)['avg'])}).")
                raise ManualError(f"Binance no aceptó el stop ({exc}). Se cerró la posición para no dejarla sin stop.")
            tp_id, warn = None, []
            if qt["tp_price"] is not None:
                try:
                    tp_id = t.take_profit(s, "SELL" if d == 1 else "BUY", qt["tp_price"], f"{CLIENT_PREFIX}{stamp}t")["algoId"]
                except BinanceError as exc:
                    warn.append(f"La toma de ganancia no se pudo poner ({exc}); el stop sí está puesto.")
            risk = qty * abs(entry - qt["stop_price"]) + qty * (entry + qt["stop_price"]) * TAKER_FEE
            cur = self.conn.execute(
                "INSERT INTO manual_trades (mode, symbol, side, leverage, qty, entry_price, stop_price, tp_price, "
                "stop_algo, tp_algo, margin_usd, risk_usd, note, opened_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.mode, s, side, qt["leverage"], qty, entry, qt["stop_price"], qt["tp_price"], st["algoId"], tp_id,
                 qty * entry / qt["leverage"], risk, str(body.get("note") or "")[:200], _now()))
            self.conn.commit()
            tid = cur.lastrowid
            self._alert(f"✋ Mesa manual ({t.mode}): {'LARGO' if d == 1 else 'CORTO'} {s} {fmt(qty)} @ {fmt(entry)} "
                        f"{qt['leverage']}x, stop {fmt(qt['stop_price'])}"
                        + (f", TP {fmt(qt['tp_price'])}" if qt["tp_price"] else "") + f". Pérdida máx ≈ {risk:.2f} USD.")
            return {"ok": True, "id": tid, "entry_price": entry, "qty": qty, "risk_usd": round(risk, 2),
                    "warnings": warn}

    # ── cerrar a mano ──
    def close(self, trade_id: int) -> dict:
        self._need()
        with self.lock:
            tr = self._get(int(trade_id))
            if tr["status"] != "OPEN" or tr["mode"] != self.trader.mode:
                raise ManualError("Esa operación ya está cerrada.")
            t, s, d = self.trader, tr["symbol"], (1 if tr["side"] == "LONG" else -1)
            # Primero se cierra y después se cancelan el stop y el TP (_settle): si el cierre falla, el stop sigue.
            amt = t.position_amt(s)
            if amt == 0 or (amt > 0) != (d > 0):
                return self._settle(tr, *self._exit_from_algos(tr))
            qty = min(abs(amt), tr["qty"])
            try:
                o = t.market(s, "SELL" if d == 1 else "BUY", qty, reduce_only=True)
            except BinanceError:
                if t.position_amt(s) == 0:              # el stop o el TP se disparó justo en ese momento
                    return self._settle(tr, *self._exit_from_algos(tr))
                raise
            fill = fut_fill(o)
            if fill["qty"] <= 0:
                raise ManualError(f"Binance no llenó el cierre ({o.get('status')}). Revisa la app de Binance.")
            return self._settle(tr, fill["avg"], "MANUAL")

    def _exit_from_algos(self, tr: dict) -> tuple[float, str]:
        for aid, reason, ref in ((tr["stop_algo"], "STOP", tr["stop_price"]), (tr["tp_algo"], "TP", tr["tp_price"])):
            if not aid:
                continue
            try:
                a = self.trader.get_algo(aid)
            except BinanceError:
                continue
            if str(a.get("algoStatus", "")).upper() in ("FINISHED", "TRIGGERED") or _f(a.get("actualPrice")) > 0:
                return (_f(a.get("actualPrice")) or ref), reason
        return tr["stop_price"], "EXTERNO"

    def _settle(self, tr: dict, exit_price: float, reason: str) -> dict:
        d = 1 if tr["side"] == "LONG" else -1
        fees = tr["qty"] * (tr["entry_price"] + exit_price) * TAKER_FEE
        pnl = d * (exit_price - tr["entry_price"]) * tr["qty"] - fees
        self.conn.execute("UPDATE manual_trades SET status='CLOSED', exit_price=?, exit_reason=?, pnl_usd=?, "
                          "fees_usd=?, closed_at=? WHERE id=?", (exit_price, reason, pnl, fees, _now(), tr["id"]))
        self.conn.commit()
        for aid in (tr["stop_algo"], tr["tp_algo"]):      # nunca dejar órdenes sueltas en esa moneda
            if aid:
                try:
                    self.trader.cancel_algo(aid)
                except BinanceError as exc:
                    self._alert(f"⚠️ Mesa manual {tr['symbol']}: no pude cancelar la orden {aid} ({exc}); "
                                "cancélala en la app de Binance.")
        names = {"STOP": "tocó el stop", "TP": "tocó la toma de ganancia", "MANUAL": "la cerraste",
                 "EXTERNO": "se cerró fuera del panel"}
        self._alert(f"{'✅' if pnl >= 0 else '🔻'} Mesa manual ({tr['mode']}): {tr['symbol']} {names.get(reason, reason)} "
                    f"en {fmt(exit_price)}. Resultado ≈ {pnl:+.2f} USD.")
        return {"ok": True, "id": tr["id"], "exit_price": exit_price, "reason": reason, "pnl_usd": round(pnl, 2)}

    # ── vigilancia: posiciones que Binance cerró (stop / TP) ──
    def sync(self) -> list[dict]:
        if not self.trader:
            return []
        out = []
        with self.lock:
            rows = self._open_rows()
            if not rows:
                return out
            real = self.trader.position_rows()
            for tr in rows:
                amt = _f(real.get(tr["symbol"], {}).get("positionAmt"))
                if amt == 0 or (amt > 0) != (tr["side"] == "LONG"):
                    out.append(self._settle(tr, *self._exit_from_algos(tr)))
        return out

    # ── panel ──
    def state(self) -> dict:
        base = {"configured": bool(self.trader), "problem": self.problem, "symbols": self.symbols,
                "max_usd": self.max_usd, "max_loss_usd": self.max_loss, "max_leverage": self.max_leverage}
        if not self.trader:
            return base
        base["mode"] = self.trader.mode
        try:
            self.sync()
            real = self.trader.position_rows()
            avail = self.trader.available()
        except (BinanceError, PermissionError) as exc:
            return base | {"error": str(exc), "open": [], "history": self._history()}
        mine = set()
        opened = []
        for tr in self._open_rows():
            r = real.get(tr["symbol"], {})
            mine.add(tr["symbol"])
            mark = _f(r.get("markPrice"))
            d = 1 if tr["side"] == "LONG" else -1
            opened.append({k: tr[k] for k in ("id", "symbol", "side", "leverage", "qty", "entry_price", "stop_price",
                                              "tp_price", "margin_usd", "risk_usd", "opened_at", "note")}
                          | {"mark_price": mark or None, "liquidation_price": _f(r.get("liquidationPrice")) or None,
                             "pnl_usd": round(d * (mark - tr["entry_price"]) * tr["qty"], 2) if mark else
                             _f(r.get("unRealizedProfit"))})
        others = [{"symbol": s, "amt": _f(r.get("positionAmt"))} for s, r in real.items() if s not in mine]
        hist = self._history()
        return base | {"available_usdt": round(avail, 2), "margin_used_usd": round(self.margin_used(), 2),
                       "open": opened, "others": others, "history": hist,
                       "realized_pnl_usd": round(sum(h["pnl_usd"] or 0 for h in hist), 2),
                       "bot_symbols": sorted(self._bot_symbols())}

    def _history(self, limit: int = 30) -> list[dict]:
        if not self.conn:
            return []
        return [dict(r) for r in self.conn.execute(
            "SELECT id, mode, symbol, side, leverage, qty, entry_price, exit_price, exit_reason, pnl_usd, opened_at, "
            "closed_at FROM manual_trades WHERE status='CLOSED' AND mode=? ORDER BY id DESC LIMIT ?",
            (self.trader.mode if self.trader else "", limit))]


def start_watcher(desk: ManualDesk, every_s: float = 20.0) -> threading.Thread | None:
    """Hilo que revisa cada 20 s si Binance cerró una posición manual, para cancelar la orden sobrante y avisar."""
    if not desk.trader:
        return None

    def loop():
        while True:
            try:
                desk.sync()
            except Exception as exc:
                log.warning("Mesa manual: revisión falló: %s", exc)
            time.sleep(every_s)

    th = threading.Thread(target=loop, name="manual-futures", daemon=True)
    th.start()
    return th


def main(argv: list[str] | None = None) -> int:
    from notifier import load_env_file
    ap = argparse.ArgumentParser(description="Revisión de la mesa manual de Futuros (no opera).")
    ap.add_argument("--env-file", default=".env")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    load_env_file(args.env_file)
    desk = ManualDesk.from_env()
    if not desk.trader:
        print("NO LISTA:", desk.problem)
        return 1
    try:
        if desk.trader.hedge_mode():
            print("NO LISTA: la cuenta de Futuros está en modo cobertura (Hedge); cámbiala a 'una dirección'.")
            return 1
        st = desk.state()
    except (BinanceError, LiveSafetyError) as exc:
        print("NO LISTA:", exc)
        return 1
    print(json.dumps({k: st.get(k) for k in ("mode", "available_usdt", "max_usd", "max_loss_usd", "max_leverage",
                                              "margin_used_usd", "others", "bot_symbols", "error")},
                     ensure_ascii=False, indent=2))
    print("LISTA en modo", st["mode"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
