#!/usr/bin/env python3
"""
pullback_lab.py — Laboratorio de "rebotes a la EMA a favor de la tendencia" en velas de 15 min y 1 h.

Pregunta: los rebotes en lateral ya se descartaron (range_lab.py, 312 variantes, 0 positivas) y la compra de caídas
también (intraday_lab.py, 0/80). Este laboratorio mide las DOS cosas que esas pruebas nunca cambiaron:

  1. Costo. Antes todo pagaba comisión de Spot por orden de mercado (0,08-0,1% por lado). Aquí la entrada y la toma
     de ganancia son ÓRDENES LÍMITE en Futuros USDⓈ-M SIN apalancamiento (1x): comisión de creador ~0,02%. El stop y
     la salida por tiempo sí pagan comisión de tomador (0,05%) más deslizamiento. También se cobra funding.
  2. Dirección. Se opera A FAVOR de la tendencia de 4 h en los dos sentidos: comprar el retroceso a la EMA (o a la
     banda) cuando la tendencia de 4 h sube, y vender en corto el rebote cuando baja. Los cortos son SOLO PAPEL.

Una orden límite no se llena siempre: solo cuenta si el precio la ATRAVIESA (pasa 0,03% más allá del límite). Así el
laboratorio sufre lo mismo que la vida real: se llenan sobre todo las que siguen en contra.

Cuenta única de 500 USD, con las 3 capas del proyecto:
  * Capa 1  3 pérdidas seguidas → 15 velas sin operar; 2 seguidas → riesgo a la mitad (1,5% → 0,75%); caída del día
            ≥ 3% → sin operar hasta el día siguiente (UTC); caída total ≥ 20% → el bot se apaga.
  * Capa 2  Régimen de 4 h (velas YA cerradas): "estricto" = cierre > EMA200 y EMA20 > EMA50 (bajista al revés);
            "suave" = cierre > EMA50. Zona sin FOMO opcional: RSI14 entre 46 y 64 en largos (36-54 en cortos).
            Nivel de entrada: EMA20, EMA50 o banda de Bollinger (20, 2) de la vela de entrada, a ≤ 2 ATR del cierre.
  * Capa 3  SL = entrada ∓ k·ATR14, TP = entrada ± m·ATR14, salida por tiempo. Riesgo 1,5% (0,75% con 2 pérdidas),
            máx. 30% del saldo por moneda, máx. 3 posiciones (las órdenes pendientes cuentan), 85% del saldo en total,
            máx. 8 entradas por día. Sin apalancamiento: la suma de posiciones nunca pasa del saldo.

Método (sin mirar el futuro al elegir), el mismo de los laboratorios anteriores y más exigente:
  1. Rejilla de variantes evaluada SOLO en la primera mitad (entrenamiento). También se miden validación y completo
     de TODAS, para contar con honestidad cuántas ganan.
  2. Las 5 mejores del entrenamiento se miden en 20 grupos aleatorios de 20 monedas, con costos de estrés
     (comisiones × 1,5 y deslizamiento × 2) y con costos de Spot (para ver cuánto pesa la comisión).
  3. Pasa si: entrenamiento > 0, validación > 0, completo > 0, ≥ 15 de 20 grupos > 0, caída máxima < 20%,
     ≥ 40 operaciones y sigue > 0 con costos de estrés.

Uso (en el VPS, como usuario ingresosbot, desde /opt/Ingresosbot; reutiliza las velas del Cazador):
  python hunter_lab.py download --csv-dir data/cazador/velas            # pone al día las velas de 15 min
  nice python pullback_lab.py run --csv-dir data/cazador/velas --out-dir data/rebotes/informes --workers 1
  python pullback_lab.py run ... --intervals 1h --costos spot --lados largo    # solo compras en Spot
"""

from __future__ import annotations

import argparse
import itertools
import json
import multiprocessing as mp
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

import quant_core_engine as q
from hunter_lab import UNIVERSE, _ts, load, subsets

MIN_NOTIONAL = 5.0
FILL_THROUGH = 0.0003          # la orden límite se llena solo si el precio pasa 0,03% más allá
BAR_HOURS = {"15m": 0.25, "1h": 1.0}
BARS_PER_DAY = {"15m": 96, "1h": 24}

# Costos por lado. maker = orden límite que espera en el libro; taker = orden de mercado (stop, tiempo).
COSTS = {
    "futuros": {"maker": 0.0002, "taker": 0.0005, "slip": 0.0003, "funding_8h": 0.0001},
    "estres": {"maker": 0.0003, "taker": 0.00075, "slip": 0.0006, "funding_8h": 0.0002},
    "spot": {"maker": 0.001, "taker": 0.001, "slip": 0.0005, "funding_8h": 0.0},
}


@dataclass(frozen=True)
class Variant:
    interval: str = "15m"
    entry: str = "ema20"          # ema20 | ema50 | banda
    regime: str = "estricto"      # estricto | suave
    rsi_zone: bool = True         # RSI14 46-64 (largo) / 36-54 (corto) al poner la orden
    sl_atr: float = 1.0
    tp_atr: float = 1.0
    sides: str = "ambos"          # largo | ambos
    max_bars: int = 16
    max_dist_atr: float = 2.0
    risk_pct: float = 1.5
    max_pos_pct: float = 30.0
    max_open: int = 3
    max_trades_day: int = 8
    kill_dd_pct: float = 20.0
    costs: str = "futuros"

    def label(self) -> str:
        z = " rsi" if self.rsi_zone else ""
        return (f"{self.interval} {self.entry} {self.regime}{z} sl{self.sl_atr:g} tp{self.tp_atr:g} "
                f"{self.sides} {self.max_bars}v")


# ════════════════════════════════════════════════════════════════════════════
# DATOS
# ════════════════════════════════════════════════════════════════════════════
def resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = df.set_index("time").resample(rule, label="left", closed="left")
    out = pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(),
                        "close": g.close.last(), "volume": g.volume.sum()}).dropna()
    return out.reset_index()


def regime_4h(d15: pd.DataFrame, times: pd.DatetimeIndex, close_offset: pd.Timedelta) -> dict[str, np.ndarray]:
    """Régimen de 4 h conocido al CIERRE de cada vela de entrada (solo velas de 4 h ya cerradas)."""
    h4 = resample(d15, "4h")
    c = h4.close
    e20, e50, e200 = q.ema(c, 20), q.ema(c, 50), q.ema(c, 200)
    reg = pd.DataFrame({
        "up_estricto": (c > e200) & (e20 > e50), "dn_estricto": (c < e200) & (e20 < e50),
        "up_suave": c > e50, "dn_suave": c < e50,
    }).astype(float)
    reg.loc[e200.isna(), ["up_estricto", "dn_estricto"]] = 0.0
    reg.loc[e50.isna(), ["up_suave", "dn_suave"]] = 0.0
    reg["key"] = h4.time + pd.Timedelta(hours=4)                    # momento en que la vela de 4 h ya cerró
    left = pd.DataFrame({"key": times + close_offset})
    m = pd.merge_asof(left, reg.sort_values("key"), on="key", direction="backward").fillna(0.0)
    return {k: m[k].to_numpy() > 0 for k in ("up_estricto", "dn_estricto", "up_suave", "dn_suave")}


class Market:
    """Matrices tiempo × moneda con todo lo que no depende de la variante (se calcula una vez)."""

    def __init__(self, data15: dict[str, pd.DataFrame], interval: str):
        self.interval = interval
        self.symbols = list(data15)
        rule = {"15m": "15min", "1h": "1h"}[interval]
        frames = {s: (d if interval == "15m" else resample(d, rule)) for s, d in data15.items()}
        idx = pd.DatetimeIndex(sorted(set().union(*(d.time for d in frames.values()))))
        self.time = idx
        keys = ("open", "high", "low", "close", "atr", "ema20", "ema50", "bb_lo", "bb_hi", "rsi",
                "up_estricto", "dn_estricto", "up_suave", "dn_suave")
        cols = {k: [] for k in keys}
        off = pd.Timedelta(hours=BAR_HOURS[interval])
        for s in self.symbols:
            d = frames[s].reset_index(drop=True)
            di = d.set_index("time")
            c = d.close
            mid, sd = c.rolling(20).mean(), c.rolling(20).std(ddof=0)
            ser = {"open": d.open, "high": d.high, "low": d.low, "close": c,
                   "atr": q.atr(d.high, d.low, c, 14), "ema20": q.ema(c, 20), "ema50": q.ema(c, 50),
                   "bb_lo": mid - 2 * sd, "bb_hi": mid + 2 * sd, "rsi": q.rsi(c, 14)}
            for k, v in ser.items():
                cols[k].append(pd.Series(np.asarray(v, float), index=di.index))
            reg = regime_4h(data15[s], di.index, off)
            for k, v in reg.items():
                cols[k].append(pd.Series(v.astype(float), index=di.index))
        for k, series in cols.items():
            m = pd.concat(series, axis=1, keys=self.symbols).reindex(idx)
            arr = m.to_numpy(float)
            if k.startswith(("up_", "dn_")):
                arr = np.nan_to_num(arr) > 0
            setattr(self, k, arr)
        self.day = pd.factorize(idx.floor("D"))[0]

    def levels(self, v: Variant) -> tuple[np.ndarray, np.ndarray]:
        if v.entry == "banda":
            return self.bb_lo, self.bb_hi
        e = self.ema20 if v.entry == "ema20" else self.ema50
        return e, e

    def signals(self, v: Variant) -> tuple[np.ndarray, np.ndarray]:
        """(largo, corto): al cierre de t se deja una orden límite en el nivel para la vela t+1."""
        lo_lvl, hi_lvl = self.levels(v)
        c, a, r = self.close, self.atr, self.rsi
        up = getattr(self, f"up_{v.regime}")
        dn = getattr(self, f"dn_{v.regime}")
        with np.errstate(invalid="ignore"):
            lng = up & (c > lo_lvl) & ((c - lo_lvl) <= v.max_dist_atr * a) & (a > 0)
            sht = dn & (c < hi_lvl) & ((hi_lvl - c) <= v.max_dist_atr * a) & (a > 0)
            if v.rsi_zone:
                lng &= (r >= 46) & (r <= 64)
                sht &= (r >= 36) & (r <= 54)
        if v.sides == "largo":
            sht = np.zeros_like(sht)
        return lng, sht


# ════════════════════════════════════════════════════════════════════════════
# SIMULACIÓN DE LA CUENTA
# ════════════════════════════════════════════════════════════════════════════
def simulate(m: Market, v: Variant, balance: float = 500.0, t_from=None, t_to=None, cols=None,
             keep_trades: bool = False) -> dict:
    cost = COSTS[v.costs]
    MK, TK, SL_, FUND = cost["maker"], cost["taker"], cost["slip"], cost["funding_8h"]
    lng, sht = m.signals(v)
    lo_lvl, hi_lvl = m.levels(v)
    if cols is not None:
        mask = np.zeros(lng.shape[1], bool)
        mask[list(cols)] = True
        lng, sht = lng & mask[None, :], sht & mask[None, :]
    o, h, l, c, a = m.open, m.high, m.low, m.close, m.atr
    T = len(m.time)
    lo = 0 if t_from is None else int(m.time.searchsorted(_ts(t_from)))
    hi = T if t_to is None else int(m.time.searchsorted(_ts(t_to)))
    bar_h = BAR_HOURS[m.interval]
    start_bal = bal = peak = balance
    day_cur, day_peak, day_halt, trades_day = None, bal, False, 0
    losses, halt_until, killed, killed_at = 0, -1, False, None
    pos: dict[int, dict] = {}
    pend: dict[int, dict] = {}
    trades, fees, fills_tried = [], 0.0, 0
    eq_peak, max_dd = bal, 0.0
    side_pnl = {"LARGO": 0.0, "CORTO": 0.0}

    def close_pos(s, t, px, why, fee_rate):
        nonlocal bal, fees, losses, halt_until, day_halt, killed, killed_at, peak
        p = pos.pop(s)
        sign = 1 if p["side"] == "LARGO" else -1
        gross = sign * p["qty"] * (px - p["entry"])
        fee = p["fee_in"] + fee_rate * p["qty"] * px
        fund = FUND * p["qty"] * p["entry"] * max(1, t - p["t_in"] + 1) * bar_h / 8.0
        pnl = gross - fee - fund
        bal += pnl
        fees += fee + fund
        side_pnl[p["side"]] += pnl
        losses = 0 if pnl > 0 else losses + 1
        if keep_trades:
            trades.append({"symbol": m.symbols[s], "side": p["side"], "opened": m.time[p["t_in"]],
                           "closed": m.time[t], "entry": p["entry"], "exit": px, "pnl": pnl, "reason": why,
                           "fees": fee + fund})
        else:
            trades.append(pnl)
        peak = max(peak, bal)
        if losses >= 3:
            halt_until, losses = t + 15, 0
        if (day_peak - bal) / day_peak * 100 >= 3.0:
            day_halt = True
        if not killed and (peak - bal) / peak * 100 >= v.kill_dd_pct:
            killed, killed_at = True, m.time[t]

    for t in range(lo, hi):
        if m.day[t] != day_cur:
            day_cur, day_peak, day_halt, trades_day = m.day[t], bal, False, 0
        last = t == hi - 1
        # 1) salidas de lo abierto antes de esta vela
        for s in list(pos):
            p = pos[s]
            if np.isnan(l[t, s]):
                continue
            if p["side"] == "LARGO":
                if o[t, s] <= p["sl"]:
                    close_pos(s, t, o[t, s] * (1 - SL_), "SL", TK)
                elif l[t, s] <= p["sl"]:
                    close_pos(s, t, p["sl"] * (1 - SL_), "SL", TK)
                elif h[t, s] >= p["tp"] * (1 + FILL_THROUGH):
                    close_pos(s, t, max(p["tp"], o[t, s]), "TP", MK)
                elif t - p["t_in"] >= v.max_bars or last:
                    close_pos(s, t, c[t, s] * (1 - SL_), "TIEMPO" if not last else "FIN", TK)
            else:
                if o[t, s] >= p["sl"]:
                    close_pos(s, t, o[t, s] * (1 + SL_), "SL", TK)
                elif h[t, s] >= p["sl"]:
                    close_pos(s, t, p["sl"] * (1 + SL_), "SL", TK)
                elif l[t, s] <= p["tp"] * (1 - FILL_THROUGH):
                    close_pos(s, t, min(p["tp"], o[t, s]), "TP", MK)
                elif t - p["t_in"] >= v.max_bars or last:
                    close_pos(s, t, c[t, s] * (1 + SL_), "TIEMPO" if not last else "FIN", TK)
        # 2) órdenes límite que se dejaron al cierre de t-1: ¿se llenan en esta vela?
        for s, od in list(pend.items()):
            del pend[s]
            if killed or np.isnan(l[t, s]) or s in pos or trades_day >= v.max_trades_day:
                continue
            fills_tried += 1
            L = od["limit"]
            if od["side"] == "LARGO":
                if l[t, s] >= L * (1 - FILL_THROUGH):
                    continue
                px = min(L, o[t, s])
            else:
                if h[t, s] <= L * (1 + FILL_THROUGH):
                    continue
                px = max(L, o[t, s])
            qty = od["notional"] / L
            pos[s] = {"side": od["side"], "t_in": t, "entry": px, "qty": qty, "sl": od["sl"], "tp": od["tp"],
                      "fee_in": MK * qty * px}
            trades_day += 1
            # en la misma vela solo se mira el stop (no sabemos el orden de máximo y mínimo: lo prudente)
            if od["side"] == "LARGO" and l[t, s] <= od["sl"]:
                close_pos(s, t, od["sl"] * (1 - SL_), "SL", TK)
            elif od["side"] == "CORTO" and h[t, s] >= od["sl"]:
                close_pos(s, t, od["sl"] * (1 + SL_), "SL", TK)
        day_peak = max(day_peak, bal)
        # 3) caída máxima marcada a mercado
        eq = bal
        for s, p in pos.items():
            if not np.isnan(c[t, s]):
                eq += (1 if p["side"] == "LARGO" else -1) * p["qty"] * (c[t, s] - p["entry"])
        eq_peak = max(eq_peak, eq)
        max_dd = max(max_dd, (eq_peak - eq) / eq_peak * 100)
        # 4) nuevas órdenes límite para la vela t+1
        if last or killed or day_halt or t <= halt_until or trades_day >= v.max_trades_day:
            continue
        free = v.max_open - len(pos)
        if free <= 0:
            continue
        cand = []
        for side, sig, lvl in (("LARGO", lng, lo_lvl), ("CORTO", sht, hi_lvl)):
            for s in np.flatnonzero(sig[t]):
                if s in pos or np.isnan(o[t + 1, s]):
                    continue
                cand.append((abs(c[t, s] - lvl[t, s]) / a[t, s], s, side))
        if not cand:
            continue
        cand.sort()
        used = sum(p["qty"] * p["entry"] for p in pos.values())
        rp = v.risk_pct / 2 if losses == 2 else v.risk_pct
        taken = set()
        for _, s, side in cand:
            if len(taken) >= free or s in taken:
                continue
            L = lo_lvl[t, s] if side == "LARGO" else hi_lvl[t, s]
            d = v.sl_atr * a[t, s]
            sl = L - d if side == "LARGO" else L + d
            tp = L + v.tp_atr * a[t, s] if side == "LARGO" else L - v.tp_atr * a[t, s]
            if L <= 0 or sl <= 0 or tp <= 0:
                continue
            notional = min(bal * v.max_pos_pct / 100, bal * rp / 100 / (d / L), bal * 0.85 - used)
            if notional < MIN_NOTIONAL:
                continue
            used += notional
            taken.add(s)
            pend[s] = {"side": side, "limit": L, "sl": sl, "tp": tp, "notional": notional}
    pnls = np.array([tr["pnl"] if keep_trades else tr for tr in trades], float)
    wins, loss = pnls[pnls > 0].sum(), -pnls[pnls < 0].sum()
    out = {"return_pct": (bal / start_bal - 1) * 100, "max_dd_pct": max_dd, "trades": len(pnls),
           "win_rate_pct": float((pnls > 0).mean() * 100) if len(pnls) else 0.0,
           "profit_factor": float(wins / loss) if loss > 0 else (float("inf") if wins > 0 else 0.0),
           "fees_usd": fees, "final_balance": bal, "killed_at": str(killed_at) if killed else "",
           "fill_rate_pct": len(pnls) / fills_tried * 100 if fills_tried else 0.0,
           "pnl_largo": side_pnl["LARGO"], "pnl_corto": side_pnl["CORTO"]}
    if keep_trades:
        out["trades_df"] = pd.DataFrame(trades)
    return out


# ════════════════════════════════════════════════════════════════════════════
# REJILLA, VALIDACIÓN E INFORME
# ════════════════════════════════════════════════════════════════════════════
def grid(interval: str, costs: str = "futuros", sides=("largo", "ambos")) -> list[Variant]:
    """3 niveles × 2 regímenes × RSI sí/no × 2 stops × 2 metas × lados = 96 por marco de tiempo."""
    max_bars = 16 if interval == "15m" else 24          # 4 h en 15m, 1 día en 1h
    out = []
    for e, rg, z, sl, tp, sd in itertools.product(("ema20", "ema50", "banda"), ("estricto", "suave"),
                                                  (True, False), (1.0, 2.0), (1.0, 2.0), sides):
        out.append(Variant(interval=interval, entry=e, regime=rg, rsi_zone=z, sl_atr=sl, tp_atr=tp, sides=sd,
                           max_bars=max_bars, costs=costs))
    return out


def score(r: dict) -> float:
    if r["trades"] < 60:
        return -1e9
    return r["return_pct"] / max(r["max_dd_pct"], 5.0)


_M: Market | None = None


def _init(m):
    global _M
    _M = m


def _task(args):
    kind, v, kw = args
    return kind, v, kw.get("cols"), simulate(_M, v, **kw)


def _map(ex, jobs):
    return list(ex.map(_task, jobs, chunksize=2)) if ex else [_task(j) for j in jobs]


def run_interval(m: Market, trade_from: str, balance: float, workers: int, costs: str, sides, top: int = 5) -> dict:
    t0, t1 = _ts(trade_from), m.time[-1]
    mid = t0 + (t1 - t0) / 2
    variants = grid(m.interval, costs, sides)
    ex = None
    if workers > 1:
        ex = ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("fork"), initializer=_init,
                                 initargs=(m,))
    else:
        _init(m)
    try:
        jobs = []
        for v in variants:
            jobs += [("train", v, {"balance": balance, "t_from": t0, "t_to": mid}),
                     ("valid", v, {"balance": balance, "t_from": mid}),
                     ("full", v, {"balance": balance, "t_from": t0})]
        res = _map(ex, jobs)
        table = {}
        for kind, v, _, r in res:
            table.setdefault(v, {})[kind] = r
        ranked = sorted(variants, key=lambda v: -score(table[v]["train"]))
        best = ranked[:top]
        jobs = []
        for v in best:
            jobs.append(("estres", replace(v, costs="estres"), {"balance": balance, "t_from": t0}))
            jobs.append(("spot", replace(v, costs="spot"), {"balance": balance, "t_from": t0}))
            for g in subsets(len(m.symbols)):
                jobs.append(("group", v, {"balance": balance, "t_from": t0, "cols": tuple(g)}))
        res2 = _map(ex, jobs)
    finally:
        if ex:
            ex.shutdown()
    finals = []
    for v in best:
        tb = table[v]
        st = next(x[3] for x in res2 if x[0] == "estres" and replace(x[1], costs=v.costs) == v)
        sp = next(x[3] for x in res2 if x[0] == "spot" and replace(x[1], costs=v.costs) == v)
        gs = [x[3]["return_pct"] for x in res2 if x[0] == "group" and x[1] == v]
        npos = sum(g > 0 for g in gs)
        fu = tb["full"]
        passed = (tb["train"]["return_pct"] > 0 and tb["valid"]["return_pct"] > 0 and fu["return_pct"] > 0
                  and npos >= 15 and fu["max_dd_pct"] < 20 and fu["trades"] >= 40 and st["return_pct"] > 0)
        finals.append({"variant": v, "train": tb["train"], "valid": tb["valid"], "full": fu, "estres": st,
                       "spot": sp, "groups_pos": npos, "groups_n": len(gs),
                       "groups_median": float(np.median(gs)) if gs else 0.0, "passed": passed})
    return {"interval": m.interval, "mid": mid, "t0": t0, "t1": t1, "table": table, "finals": finals}


def _f(x: float, d: int = 1) -> str:
    return "∞" if x == float("inf") else f"{x:+.{d}f}"


def report_md(results: list[dict], balance: float, n_symbols: int, costs: str) -> str:
    c = COSTS[costs]
    L = ["# Laboratorio de rebotes a la EMA a favor de la tendencia", "",
         f"Cuenta única de {balance:,.0f} USD sobre {n_symbols} monedas. Costos '{costs}': orden límite "
         f"{c['maker'] * 100:.3f}%, orden de mercado {c['taker'] * 100:.3f}% + deslizamiento {c['slip'] * 100:.2f}%, "
         f"funding {c['funding_8h'] * 100:.3f}% cada 8 h. Sin apalancamiento. Riesgo 1,5%, máx. 3 posiciones, "
         "30% por moneda, Capa 1 completa y apagado al -20%. Los cortos son solo papel (exigen Futuros).", "",
         "Pasa si: entrenamiento, validación y completo > 0, al menos 15 de 20 grupos > 0, caída máxima < 20%, "
         "al menos 40 operaciones y sigue > 0 con costos de estrés. Las 5 finalistas se eligieron solo con el "
         "entrenamiento.", ""]
    any_pass = False
    for r in results:
        tab = r["table"]
        n = len(tab)
        cnt = {k: sum(tab[v][k]["return_pct"] > 0 for v in tab) for k in ("train", "valid", "full")}
        both = sum(tab[v]["train"]["return_pct"] > 0 and tab[v]["valid"]["return_pct"] > 0 for v in tab)
        L += [f"## Velas de {r['interval']}", "",
              f"Entrenamiento {r['t0']:%Y-%m-%d} → {r['mid']:%Y-%m-%d} · validación {r['mid']:%Y-%m-%d} → "
              f"{r['t1']:%Y-%m-%d} · {n} variantes.", "",
              f"Positivas: entrenamiento {cnt['train']}/{n}, validación {cnt['valid']}/{n}, completo "
              f"{cnt['full']}/{n}, en las dos mitades {both}/{n}.", "",
              "| Variante | Entren. % | Valid. % | Completo % | Caída máx. % | Ops | Acierto % | PF | Llenado % | "
              "Largos USD | Cortos USD | Comis. USD | Estrés % | Spot % | Grupos > 0 | ¿Pasa? |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for f in r["finals"]:
            fu = f["full"]
            any_pass |= f["passed"]
            off = f" (apagado {fu['killed_at'][:10]})" if fu["killed_at"] else ""
            L.append(f"| {f['variant'].label()} | {_f(f['train']['return_pct'])} | {_f(f['valid']['return_pct'])} | "
                     f"{_f(fu['return_pct'])}{off} | {fu['max_dd_pct']:.1f} | {fu['trades']} | "
                     f"{fu['win_rate_pct']:.0f} | {fu['profit_factor']:.2f} | {fu['fill_rate_pct']:.0f} | "
                     f"{fu['pnl_largo']:+.0f} | {fu['pnl_corto']:+.0f} | {fu['fees_usd']:.0f} | "
                     f"{_f(f['estres']['return_pct'])} | {_f(f['spot']['return_pct'])} | "
                     f"{f['groups_pos']}/{f['groups_n']} | {'SÍ' if f['passed'] else 'no'} |")
        top_full = sorted(tab, key=lambda v: -tab[v]["full"]["return_pct"])[:3]
        L += ["", "Las 3 mejores del periodo completo (vistas DESPUÉS, solo como pista, no cuentan para pasar):", ""]
        for v in top_full:
            t = tab[v]
            L.append(f"- {v.label()}: entren. {_f(t['train']['return_pct'])}%, valid. {_f(t['valid']['return_pct'])}%,"
                     f" completo {_f(t['full']['return_pct'])}%, caída {t['full']['max_dd_pct']:.1f}%, "
                     f"{t['full']['trades']} ops")
        L.append("")
    L += ["## Veredicto", "",
          ("Al menos una variante pasa todas las condiciones: vale la pena un bot en papel con ella (nunca dinero "
           "real sin semanas de papel)." if any_pass else
           "Ninguna variante pasa todas las condiciones: los rebotes cortos a la EMA tampoco tienen ventaja "
           "después de costos. No se construye bot."), ""]
    return "\n".join(L)


def run(csv_dir: str, symbols, intervals, out_dir: str, trade_from: str, balance: float, workers: int,
        costs: str, sides) -> str:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    data15 = load(csv_dir, symbols, "15m")
    results = []
    for iv in intervals:
        m = Market(data15, iv)
        print(f"[run] {iv}: {len(m.symbols)} monedas, {len(m.time):,} velas", file=sys.stderr)
        r = run_interval(m, trade_from, balance, workers, costs, sides)
        results.append(r)
        rows = []
        for v, t in r["table"].items():
            row = {"label": v.label(), **asdict(v)}
            for k in ("train", "valid", "full"):
                row.update({f"{k}_{x}": y for x, y in t[k].items()})
            rows.append(row)
        pd.DataFrame(rows).to_csv(Path(out_dir) / f"variantes_{iv}.csv", index=False)
        if r["finals"]:
            full = simulate(m, r["finals"][0]["variant"], balance, t_from=trade_from, keep_trades=True)
            full["trades_df"].to_csv(Path(out_dir) / f"operaciones_mejor_{iv}.csv", index=False)
        md = report_md(results, balance, len(m.symbols), costs)
        (Path(out_dir) / "informe_rebotes.md").write_text(md, encoding="utf-8")   # se guarda tras cada marco
    best = [f for r in results for f in r["finals"] if f["passed"]]
    if best:
        best.sort(key=lambda f: -score(f["full"]))
        (Path(out_dir) / "rebotes_params_candidato.json").write_text(
            json.dumps(asdict(best[0]["variant"]), indent=2), encoding="utf-8")
    return md


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Laboratorio de rebotes a la EMA a favor de la tendencia (15m/1h).")
    ap.add_argument("mode", choices=("run",))
    ap.add_argument("--csv-dir", default="data/cazador/velas")
    ap.add_argument("--out-dir", default="data/rebotes/informes")
    ap.add_argument("--symbols", default=",".join(UNIVERSE))
    ap.add_argument("--intervals", default="1h,15m")
    ap.add_argument("--trade-from", default="2024-01-01")
    ap.add_argument("--balance", type=float, default=500.0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--costos", default="futuros", choices=("futuros", "spot"))
    ap.add_argument("--lados", default="largo,ambos", help="largo | ambos | largo,ambos")
    a = ap.parse_args(argv)
    symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    sides = tuple(x.strip() for x in a.lados.split(",") if x.strip())
    print(run(a.csv_dir, symbols, [x.strip() for x in a.intervals.split(",")], a.out_dir, a.trade_from,
              a.balance, a.workers, a.costos, sides))
    return 0


if __name__ == "__main__":
    sys.exit(main())
