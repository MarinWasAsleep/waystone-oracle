"""Measure pricing fidelity on the locally collected listings.

    python -m waystone_oracle.backtest

Listings are hidden in groups, the real pricer estimates them from the others,
and the estimate is compared with the price actually asked. The listings of one
search are always hidden together: they sit at almost the same price, so keeping
some of them would hand the pricer the answer.
The database is only read; no network request is made.

Asking prices are not sales: this measures agreement with the market's asks.
"""

from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
import tempfile
from pathlib import Path
from typing import Any

from waystone_oracle.config import DEFAULT_CONFIG
from waystone_oracle.market_store import MarketStore
from waystone_oracle.models import WaystoneItem, WaystoneStats
from waystone_oracle.pricing import WaystonePricer, tier_for_price_chaos

FOLDS = 10
_STAT_COLUMNS = ("s1", "s2", "s3", "s4", "s5")


class _OfflineClient:
    metadata = None


def _read(db_path: Path) -> list[dict[str, Any]]:
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in connection.execute("SELECT * FROM listings WHERE price_c > 0")
        ]
    finally:
        connection.close()


def _item(row: dict[str, Any]) -> WaystoneItem:
    return WaystoneItem(
        name="backtest",
        base_type="Waystone",
        tier=row["tier"],
        corrupted=bool(row["corrupted"]),
        revives=0 if row["rev0"] else 1,
        stats=WaystoneStats(
            monster_effectiveness=row["s1"],
            item_rarity=row["s2"],
            monster_rarity=row["s3"],
            pack_size=row["s4"],
            waystone_drop_chance=row["s5"],
        ),
    )


def run(
    db_path: Path, *, use_model: bool = True, step: int = 1
) -> list[tuple[float, float, str]]:
    """Return ``(estimate, asked_price, confidence)`` for the hidden listings."""
    rows = _read(db_path)
    if not rows:
        return []
    now = max(r["fetched_at"] for r in rows)
    # One ingest stamps one time: rows sharing it come from the same search.
    searches = sorted({round(r["fetched_at"], 1) for r in rows})
    random.Random(1).shuffle(searches)
    fold_of = {key: index % FOLDS for index, key in enumerate(searches)}
    fold = [fold_of[round(r["fetched_at"], 1)] for r in rows]

    config = dict(DEFAULT_CONFIG)
    config.update(
        auto_currency_rates=False,
        comparables_model_enabled=use_model,
        listing_ttl_minutes=1e6,
    )
    results: list[tuple[float, float, str]] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        for current in range(FOLDS):
            path = Path(directory) / f"fold{current}.db"
            store = MarketStore(path, clock=lambda: now)
            train = [r for r, f in zip(rows, fold) if f != current]
            columns = list(rows[0])
            connection = sqlite3.connect(path)
            connection.executemany(
                f"INSERT INTO listings ({','.join(columns)}) "
                f"VALUES ({','.join('?' * len(columns))})",
                [[r[c] for c in columns] for r in train],
            )
            connection.commit()
            connection.close()
            pricer = WaystonePricer(config, _OfflineClient(), store, clock=lambda: now)
            for index, (row, f) in enumerate(zip(rows, fold)):
                if f != current or index % step:
                    continue
                estimate, _needs_live = pricer.evaluate_local(
                    _item(row), row["league"]
                )
                if estimate.market_price and estimate.market_price > 0:
                    results.append(
                        (
                            float(estimate.market_price),
                            float(row["price_c"]),
                            estimate.confidence_label,
                        )
                    )
            store.close()
    return results


def summarize(results: list[tuple[float, float, str]]) -> dict[str, Any]:
    if not results:
        return {"count": 0}
    thresholds = DEFAULT_CONFIG["thresholds"]
    errors = [abs(math.log(est / asked)) for est, asked, _c in results]
    valuable = [asked >= 20.0 for _e, asked, _c in results]
    found = [est >= 20.0 for est, _a, _c in results]
    both = sum(a and b for a, b in zip(valuable, found))
    by_confidence: dict[str, tuple[int, float]] = {}
    for label in sorted({c for _e, _a, c in results}):
        chosen = [e for e, r in zip(errors, results) if r[2] == label]
        by_confidence[label] = (
            len(chosen),
            sum(e <= math.log(1.25) for e in chosen) / len(chosen),
        )
    return {
        "count": len(results),
        "median_factor": math.exp(statistics.median(errors)),
        "within_25pct": sum(e <= math.log(1.25) for e in errors) / len(errors),
        "same_tier": sum(
            tier_for_price_chaos(est, thresholds)
            == tier_for_price_chaos(asked, thresholds)
            for est, asked, _c in results
        )
        / len(results),
        "gold_found": both / max(1, sum(valuable)),
        "gold_correct": both / max(1, sum(found)),
        "by_confidence": by_confidence,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "cache" / "market.db",
    )
    parser.add_argument("--step", type=int, default=1, help="test one listing in N")
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit(f"Base introuvable : {args.db}")
    for label, use_model in (("Avec modèle", True), ("Sans modèle", False)):
        stats = summarize(run(args.db, use_model=use_model, step=max(1, args.step)))
        if not stats["count"]:
            raise SystemExit("Aucune annonce à évaluer.")
        print(f"\n{label} ({stats['count']} estimations)")
        print(f"  erreur médiane        ×{stats['median_factor']:.2f}")
        print(f"  à ±25 % du prix       {stats['within_25pct']:.0%}")
        print(f"  bon palier de couleur {stats['same_tier']:.0%}")
        print(f"  Or repérés            {stats['gold_found']:.0%}")
        print(f"  Or annoncés exacts    {stats['gold_correct']:.0%}")
        for confidence, (count, good) in stats["by_confidence"].items():
            print(f"  « {confidence} » : {count} cas, {good:.0%} à ±25 %")


if __name__ == "__main__":
    main()
