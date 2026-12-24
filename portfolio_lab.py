"""¿Cuánto ingreso dan los bots mes a mes y cuánto mejora juntarlos en una sola cuenta?

Corre cada bot de deploy/bots.json con su regla real (backtester.run_portfolio_backtest: Capa 1 → 2 → 3, comisión
0,08% y deslizamiento 0,02% por orden) y mide lo que importa para "ingresos constantes": cuántos meses ganan, el mes
típico (mediana), el peor mes, cuánto tiempo pasa sin marcar un nuevo máximo y qué parte del capital queda quieta en
dólares. Después junta los bots en una sola cuenta repartida en partes iguales (se rebalancea cada mes) y suma, si se
pide, el rendimiento del dinero quieto en Simple Earn Flexible (--earn-apy) y un aporte mensual (--contrib).

Uso (CSV <PAR>_4h.csv / <PAR>_1d.csv en --csv-dir, p. ej. bajados con intraday_lab.py download):
    python portfolio_lab.py --csv-dir data/lab4/velas --bots oficial,trend,tortuga --out-md data/ingresos.md
    python portfolio_lab.py --csv-dir ... --bots trend,tortuga --earn-apy 3 --contrib 50 --since 2026-01-01
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

import backtester as bt
import quant_core_engine as q

_DEPLOY = next((d for d in (Path(__file__).parent / "deploy", Path.cwd() / "deploy") if d.is_dir()), Path("deploy"))


def bot_cards(ids: list[str]) -> list[dict]:
    cards = {b["id"]: b for b in json.loads((_DEPLOY / "bots.json").read_text(encoding="utf-8"))}
    missing = [i for i in ids if i not in cards]
    if missing:
        raise SystemExit(f"No están en deploy/bots.json: {', '.join(missing)}")
    bad = [i for i in ids if cards[i].get("dynamic_symbols")]
    if bad:
        raise SystemExit(f"{', '.join(bad)} eligen sus monedas solos; este laboratorio solo mide bots con pares fijos")
    return [cards[i] for i in ids]


def _params(card: dict) -> q.Params:
    return q.Params(**json.loads((_DEPLOY / Path(card["params"]).name).read_text(encoding="utf-8")))


def _run(job: tuple) -> tuple[str, dict]:
    card, csv_dir, since, balance = job
    data = {s: q.load_csv(Path(csv_dir) / f"{s}_{card['interval']}.csv") for s in card["symbols"]
            if (Path(csv_dir) / f"{s}_{card['interval']}.csv").exists()}
    if not data:
        raise SystemExit(f"Faltan velas de {card['id']} ({card['interval']}) en {csv_dir}")
    return card["id"], bt.run_portfolio_backtest(data, _params(card), bt.BacktestConfig(initial_balance=balance),
                                                 trade_from=since)


def invested_fraction(trades: list[dict], equity: pd.Series) -> pd.Series:
    """Parte del capital dentro de posiciones, por día (con el tamaño de entrada; 0 = todo en dólares)."""
    days = equity.index
    inv = np.zeros(len(days))
    for t in trades:
        a, b = (pd.Timestamp(t[k]) for k in ("opened_at", "closed_at"))
        a, b = (x.tz_localize("UTC") if x.tzinfo is None else x for x in (a, b))
        inv[(days >= a.floor("D")) & (days < b.floor("D"))] += t["entry_price"] * t["position_units"]
    return pd.Series(np.clip(inv / equity.values, 0, 1), index=days)


def combine(curves: dict[str, pd.Series], invested: dict[str, pd.Series], balance: float, earn_apy: float = 0.0,
            contrib: float = 0.0) -> tuple[pd.Series, float]:
    """Una cuenta repartida en partes iguales entre los bots, rebalanceada el primer día de cada mes (ahí entra el
    aporte). El dinero que cada bot tiene quieto rinde earn_apy % al año. Devuelve (valor diario, total aportado)."""
    idx = None
    for c in curves.values():
        idx = c.index if idx is None else idx.intersection(c.index)
    keys = list(curves)
    rets = np.column_stack([curves[k].loc[idx].pct_change().fillna(0).values for k in keys])
    idle = np.column_stack([(1 - invested[k].reindex(idx).fillna(0)).values for k in keys])
    w = np.full(len(keys), 1 / len(keys))
    vals, added, month, out = balance * w, balance, idx[0].month, []
    for i, t in enumerate(idx):
        if t.month != month:
            month = t.month
            vals = (vals.sum() + contrib) * w
            added += contrib
        vals = vals * (1 + rets[i]) + vals * idle[i] * earn_apy / 100 / 365
        out.append(vals.sum())
    return pd.Series(out, index=idx), added


def monthly_stats(curve: pd.Series, name: str, added: float | None = None) -> dict:
    """Mes a mes sobre el valor diario. Con aportes (added) solo cuentan aportado, ganancia y caída: el aporte
    inflaría los meses ganadores."""
    m = curve.resample("ME").last()
    m0 = pd.concat([pd.Series([curve.iloc[0]], index=[curve.index[0]]), m])
    r = (m0.pct_change().dropna() * 100)
    peak = curve.cummax()
    under = curve < peak
    runs = (under != under.shift()).cumsum()
    years = max((curve.index[-1] - curve.index[0]).days / 365.25, 1 / 12)
    first, last = curve.iloc[0], curve.iloc[-1]
    row = {"cuenta": name, "inicio": round(float(first), 2), "final": round(float(last), 2),
           "anual_pct": round(((last / first) ** (1 / years) - 1) * 100, 1) if added is None else None,
           "caida_max_pct": round(float(((peak - curve) / peak).max() * 100), 1),
           "meses_ganan": f"{int((r > 0.05).sum())}/{len(r)}", "meses_quietos": int((r.abs() <= 0.05).sum()),
           "mes_mediano_pct": round(float(r.median()), 2), "mes_medio_pct": round(float(r.mean()), 2),
           "peor_mes_pct": round(float(r.min()), 1), "mejor_mes_pct": round(float(r.max()), 1),
           "dias_sin_maximo": int(under.groupby(runs).sum().max() or 0)}
    if added is not None:
        row = {k: row[k] for k in ("cuenta", "inicio", "final", "caida_max_pct")}
        row["aportado"] = round(added, 2)
        row["ganancia"] = round(float(last - added), 2)
    return row


def markdown(rows: list[dict], corr: pd.DataFrame, idle: dict[str, float], title: str) -> str:
    cols = list(dict.fromkeys(k for r in rows for k in r))
    lines = [f"# {title}", "", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join("—" if r.get(c) is None else str(r.get(c)) for c in cols) + " |" for r in rows]
    lines += ["", "Capital quieto en dólares (promedio): " + ", ".join(f"{k} {v:.0f}%" for k, v in idle.items()), "",
              "Correlación de los retornos mensuales (1 = se mueven igual; juntar bots muy parecidos no reparte "
              "el riesgo):", "", "| | " + " | ".join(corr.columns) + " |", "|" + "---|" * (len(corr.columns) + 1)]
    lines += [f"| {k} | " + " | ".join(f"{v:.2f}" for v in row) + " |" for k, row in corr.iterrows()]
    return "\n".join(lines) + "\n"


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv-dir", required=True)
    ap.add_argument("--bots", default="oficial,trend,tortuga", help="ids de deploy/bots.json separados por coma")
    ap.add_argument("--since", default="2022-01-01", help="Fecha desde la que se opera")
    ap.add_argument("--balance", type=float, default=500.0)
    ap.add_argument("--earn-apy", type=float, default=0.0, help="Rendimiento anual %% del dinero quieto (Earn)")
    ap.add_argument("--contrib", type=float, default=0.0, help="Aporte en USD el primer día de cada mes")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out-md")
    a = ap.parse_args(argv)
    cards = bot_cards([x.strip() for x in a.bots.split(",") if x.strip()])
    with ProcessPoolExecutor(a.workers) as ex:
        res = dict(ex.map(_run, [(c, a.csv_dir, a.since, a.balance) for c in cards]))
    curves = {k: r["equity"].resample("D").last().ffill() for k, r in res.items()}
    invested = {k: invested_fraction(res[k]["trades"], curves[k]) for k in curves}
    rows = [monthly_stats(c, k) for k, c in curves.items()]
    if len(curves) > 1:
        rows.append(monthly_stats(combine(curves, invested, a.balance)[0], "juntos (partes iguales)"))
    if a.earn_apy or a.contrib:
        curve, added = combine(curves, invested, a.balance, a.earn_apy, a.contrib)
        rows.append(monthly_stats(curve, f"juntos + Earn {a.earn_apy:g}% + aporte {a.contrib:g}/mes",
                                  added if a.contrib else None))
    corr = pd.DataFrame({k: c.resample("ME").last().pct_change() for k, c in curves.items()}).dropna().corr()
    idle = {k: float((1 - v).mean() * 100) for k, v in invested.items()}
    last = max(c.index[-1] for c in curves.values())
    md = markdown(rows, corr, idle, f"Ingreso mes a mes · {a.balance:g} USD · {a.since} → {last:%Y-%m-%d}")
    print(md)
    if a.out_md:
        Path(a.out_md).write_text(md, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
