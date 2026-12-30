from __future__ import annotations

from types import SimpleNamespace

from waystone_oracle import ui_theme
from waystone_oracle.gui import compact_stats
from waystone_oracle.pricing import _blocked_reason, needs_online_check


def test_scan_summary_says_what_was_really_checked() -> None:
    text = ui_theme.scan_summary(
        {"total": 246, "verified": 0, "uncertain": 129, "blocked": "réessayez."}
    )
    assert "0 vérifiée(s) en ligne" in text
    assert "246 estimée(s)" in text
    assert "interrompue : réessayez." in text
    assert "129 restent à vérifier" in text
    assert ui_theme.scan_summary(None) == ""


def test_blocked_reason_gives_the_waiting_time() -> None:
    assert "10 min" in _blocked_reason(RuntimeError("blocked:600"))


def test_first_steps_mention_the_account_only_when_missing() -> None:
    assert "compte" in ui_theme.first_steps("")
    assert "compte" not in ui_theme.first_steps("Demo#0000")


def test_table_stats_are_compact() -> None:
    assert compact_stats("Eff +13% | IIR +23%") == "Eff 13 · IIR 23"


def test_next_batch_skips_waystones_already_searched() -> None:
    fresh = SimpleNamespace(unverified=True, live_results=[], reason="Peu fiable")
    searched = SimpleNamespace(unverified=True, live_results=[object()], reason="")
    empty = SimpleNamespace(unverified=True, live_results=[], reason="vérif live vide")
    assert needs_online_check(fresh)
    assert not needs_online_check(searched)
    assert not needs_online_check(empty)
