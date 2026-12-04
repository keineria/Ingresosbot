"""Laboratorio de rebotes a la EMA (pullback_lab.py) con velas sintéticas: nada sale a internet."""
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pullback_lab as pl  # noqa: E402

SYMS = ["BTCUSDT", "AAAUSDT", "BBBUSDT", "CCCUSDT"]


def synth(n: int, seed: int, drift: float = 0.0, start="2023-06-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    r = rng.normal(drift, 0.003, n)
    c = 100 * np.exp(np.cumsum(r))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.0015, n)))
    low = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.0015, n)))
    t = pd.date_range(start, periods=n, freq="15min", tz="UTC")
    return pd.DataFrame({"time": t, "open": o, "high": h, "low": low, "close": c,
                         "volume": rng.lognormal(10, 0.3, n)})


def market(days=300, interval="15m", drift=0.0) -> pl.Market:
    return pl.Market({s: synth(96 * days, k + 1, drift) for k, s in enumerate(SYMS)}, interval)


class TestRegime(unittest.TestCase):
    def test_regime_uses_only_closed_4h_bars(self):
        d = synth(96 * 120, 3)
        times = pd.DatetimeIndex(d.time)
        off = pd.Timedelta(minutes=15)
        a = pl.regime_4h(d, times, off)
        # cambiar el futuro (después de la vela i) no puede cambiar el régimen en i
        i = 96 * 100
        d2 = d.copy()
        d2.loc[i + 1:, ["open", "high", "low", "close"]] *= 1.5
        b = pl.regime_4h(d2, times, off)
        for k in a:
            np.testing.assert_array_equal(a[k][:i + 1], b[k][:i + 1])


class TestSimulation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = market()
        cls.v = pl.Variant(interval="15m", entry="ema20", regime="suave", rsi_zone=False, sl_atr=1.0, tp_atr=1.0)

    def test_runs_and_respects_basics(self):
        r = pl.simulate(self.m, self.v, 500.0, t_from="2023-10-01")
        self.assertGreater(r["trades"], 20)
        self.assertLessEqual(r["fill_rate_pct"], 100.0)
        self.assertGreater(r["fees_usd"], 0)
        self.assertAlmostEqual(r["final_balance"], 500.0 * (1 + r["return_pct"] / 100), places=6)

    def test_higher_costs_never_help(self):
        a = pl.simulate(self.m, self.v, 500.0, t_from="2023-10-01")
        b = pl.simulate(self.m, replace(self.v, costs="spot"), 500.0, t_from="2023-10-01")
        self.assertLess(b["final_balance"], a["final_balance"])

    def test_long_only_has_no_shorts(self):
        r = pl.simulate(self.m, replace(self.v, sides="largo"), 500.0, t_from="2023-10-01", keep_trades=True)
        self.assertEqual(r["pnl_corto"], 0.0)
        if r["trades"]:
            self.assertTrue((r["trades_df"].side == "LARGO").all())

    def test_trades_follow_limit_and_risk_rules(self):
        r = pl.simulate(self.m, self.v, 500.0, t_from="2023-10-01", keep_trades=True)
        df = r["trades_df"]
        self.assertTrue(set(df.reason) <= {"SL", "TP", "TIEMPO", "FIN"})
        # nunca más de 3 posiciones abiertas a la vez
        ev = pd.concat([pd.Series(1, index=df.opened), pd.Series(-1, index=df.closed + pd.Timedelta(seconds=1))])
        self.assertLessEqual(ev.sort_index().cumsum().max(), 3)

    def test_no_edge_random_walk_does_not_pass(self):
        res = pl.run_interval(self.m, "2023-10-01", 500.0, 1, "futuros", ("largo", "ambos"), top=2)
        self.assertEqual(len(res["table"]), 96)
        self.assertFalse(any(f["passed"] for f in res["finals"]))

    def test_report_and_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv = Path(tmp) / "velas"
            csv.mkdir()
            for k, s in enumerate(SYMS):
                synth(96 * 120, k + 1).to_csv(csv / f"{s}_15m.csv", index=False)
            out = Path(tmp) / "inf"
            md = pl.run(str(csv), SYMS, ["1h"], str(out), "2023-08-01", 500.0, 1, "futuros", ("largo",))
            self.assertIn("Veredicto", md)
            self.assertTrue((out / "informe_rebotes.md").exists())
            self.assertTrue((out / "variantes_1h.csv").exists())


if __name__ == "__main__":
    unittest.main()
