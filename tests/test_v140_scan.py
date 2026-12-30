"""Regression tests for the 1.4.0 scan / config / parser fixes."""

from __future__ import annotations

import json

from waystone_oracle import config as cfgmod
from waystone_oracle.inventory_scan import InventoryHoverScanner
from waystone_oracle.parser import parse_waystone_clipboard

WAYSTONE = """Item Class: Waystones
Rarity: Rare
Test
Waystone (Tier 15)
--------
Pack Size: +10% (augmented)
--------
Twice Corrupted
"""


class _World:
    def __init__(self) -> None:
        self.time = 0.0
        self.cursor = (0, 0)
        self.seq = 1
        self.sent: list[tuple[int, int]] = []
        self.busy = False

    def scanner(self) -> InventoryHoverScanner:
        scanner = InventoryHoverScanner(
            clock=lambda: self.time,
            cursor_provider=lambda: self.cursor,
            foreground_checker=lambda: True,
            send_copy=lambda: self.sent.append(self.cursor),
            clipboard_sequence=lambda: self.seq,
            clipboard_text=lambda: "",
            input_busy=lambda: self.busy,
        )
        scanner.enable()
        scanner.tick()
        return scanner

    def hold(self, scanner: InventoryHoverScanner, seconds: float) -> None:
        for _ in range(int(seconds / 0.04)):
            self.time += 0.04
            scanner.tick()


def test_empty_slot_is_retried_only_once() -> None:
    world = _World()
    scanner = world.scanner()
    world.cursor = (100, 100)
    world.hold(scanner, 30.0)
    assert len(world.sent) == 2
    assert scanner.timeout_streak == 1


def test_other_slot_waits_for_late_copy() -> None:
    world = _World()
    scanner = world.scanner()
    world.cursor = (100, 100)
    world.hold(scanner, 0.08)
    world.cursor = (200, 100)
    world.hold(scanner, 0.2)
    assert world.sent == [(100, 100)]
    world.seq += 1  # the late copy lands while no copy is pending
    world.hold(scanner, 0.08)
    assert world.sent == [(100, 100), (200, 100)]


def test_no_injection_while_user_holds_keys() -> None:
    world = _World()
    scanner = world.scanner()
    world.busy = True
    world.cursor = (100, 100)
    world.hold(scanner, 1.0)
    assert world.sent == []
    world.busy = False
    world.hold(scanner, 0.08)
    assert world.sent == [(100, 100)]


def test_twice_corrupted_and_poe1_map() -> None:
    item = parse_waystone_clipboard(WAYSTONE)
    assert item is not None and item.corrupted
    assert all("corrupted" not in m.lower() for m in item.explicit_mods)
    poe1 = "Item Class: Maps\nRarity: Rare\nX\nBeach Map\n--------\nMap Tier: 16\n"
    assert parse_waystone_clipboard(poe1) is None


def test_config_bom_negative_coords_and_broken_backup(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"account_name": "a", "stash": {"x": -1900, "y": -700}}),
        encoding="utf-8-sig",
    )
    cfg = cfgmod.load_config(path)
    assert (cfg["account_name"], cfg["stash"]["x"], cfg["stash"]["y"]) == ("a", -1900, -700)
    path.write_text("{broken", encoding="utf-8")
    cfgmod.load_config(path)
    backups = list(tmp_path.glob("config.json.broken-*"))
    assert backups and backups[0].read_text(encoding="utf-8") == "{broken"
