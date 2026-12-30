from __future__ import annotations

from pathlib import Path

from waystone_oracle import backtest, comparables_model as cm

NOW = 1_000_000.0


def _samples(n: int = 30, *, price: float = 10.0, stats=(20, 20, 20, 10, 90), age=0.0):
    return [
        cm.Sample(f"seller{i}", price, 15, stats, NOW - age) for i in range(n)
    ]


def _run(samples, stats=(20, 20, 20, 10, 90), **kw):
    return cm.estimate(15, stats, samples, NOW, min_listings=3, **kw)


def test_close_comparables_give_a_sure_price() -> None:
    result = _run(_samples())
    assert result is not None
    assert result.price == result.quick_sell == 10.0 or abs(result.price - 10.0) < 1e-9
    assert result.level == cm.SURE


def test_no_estimate_without_enough_data_or_without_a_close_neighbour() -> None:
    assert cm.estimate(15, (20, 20, 20, 10, 90), _samples(), NOW) is None
    assert _run(_samples(), stats=(90, 90, 90, 60, 200)) is None


def test_one_seller_counts_once() -> None:
    flood = [cm.Sample("troll", 500.0, 15, (20, 20, 20, 10, 90), NOW)] * 50
    result = _run(flood + _samples(7))
    assert result is not None
    assert abs(result.price - 10.0) < 1e-9


def test_disagreeing_or_old_comparables_are_not_sure() -> None:
    mixed = _samples(4) + [
        cm.Sample(f"x{i}", 80.0, 15, (20, 20, 20, 10, 90), NOW) for i in range(4)
    ]
    result = _run(mixed)
    assert result is not None and result.level == cm.WEAK
    assert result.quick_sell <= result.price
    assert result.low <= result.price <= result.high
    old = _run(_samples(age=48 * 3600.0))
    assert old is not None and old.level == cm.FAIR


def test_backtest_summary_counts_valuable_items() -> None:
    stats = backtest.summarize([(25.0, 30.0, "Fiable"), (5.0, 5.0, "Fiable")])
    assert stats["gold_found"] == 1.0
    assert stats["by_confidence"]["Fiable"] == (2, 1.0)
    assert backtest.summarize([]) == {"count": 0}
