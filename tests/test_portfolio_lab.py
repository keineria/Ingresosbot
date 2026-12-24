import pandas as pd
import pytest

import portfolio_lab as pl


def _curve(vals, start="2026-01-30"):
    return pd.Series(vals, index=pd.date_range(start, periods=len(vals), freq="D", tz="UTC"), dtype=float)


def test_invested_fraction_counts_days_inside_trade():
    eq = _curve([100.0] * 5)
    trades = [{"opened_at": "2026-01-31T00:00:00+00:00", "closed_at": "2026-02-02T00:00:00+00:00",
               "entry_price": 10.0, "position_units": 5.0}]
    frac = pl.invested_fraction(trades, eq)
    assert list(frac.round(2)) == [0.0, 0.5, 0.5, 0.0, 0.0]


def test_combine_equal_parts_earn_and_contrib():
    a, b = _curve([100, 110, 110]), _curve([100, 100, 100])
    flat = {k: pd.Series(0.0, index=a.index) for k in ("a", "b")}
    out, added = pl.combine({"a": a, "b": b}, flat, 500.0)
    assert out.iloc[1] == pytest.approx(525.0)          # mitad sube 10%
    assert added == 500.0
    out, added = pl.combine({"a": b, "b": b}, flat, 500.0, earn_apy=36.5, contrib=50.0)
    # 1%/10 por día sobre todo el capital quieto; el 1-feb entra el aporte
    assert added == 550.0
    assert out.iloc[0] == pytest.approx(500 * 1.001)
    assert out.iloc[2] == pytest.approx((500 * 1.001 ** 2 + 50) * 1.001)


def test_monthly_stats_with_contrib_hides_month_fields():
    row = pl.monthly_stats(_curve([500, 520, 560]), "x", added=550.0)
    assert row["ganancia"] == 10.0 and "meses_ganan" not in row
