"""Route diagnostics for WaystoneOracle.

Usage:
    python -m waystone_oracle.diagnostics [--app-dir DIR] [--timeout SECONDS]

Sends one lightweight GET /data/leagues request through every configured route
(direct connection or each HTTP proxy from `egress_routes`) and reports whether
Cloudflare lets it through, the latency, and any rate-limit / proxy error.
"""

from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

from waystone_oracle.config import load_config
from waystone_oracle.rate_limiter import EgressPool, build_egress_pool
from waystone_oracle.trade_client import TRADE2_API_BASE, Trade2ApiError, Trade2Client

_CRED_RE = re.compile(r"//[^/@]+@")


def _mask_proxy(proxy: str | None) -> str:
    if not proxy:
        return "direct"
    return _CRED_RE.sub("//***@", proxy)


def test_routes(app_dir: Path, timeout: float = 10.0) -> int:
    config = load_config(app_dir / "config.json")
    cache_dir = app_dir / "cache"
    limiter = build_egress_pool(config, cache_dir)
    client = Trade2Client(config, cache_dir, rate_limiter=limiter)

    if isinstance(limiter, EgressPool):
        targets: list[tuple[str | None, str | None]] = [
            (route.route_id, limiter.proxy_for(route.route_id)) for route in limiter.routes
        ]
    else:
        targets = [(None, None)]

    url = f"{TRADE2_API_BASE}/data/leagues"
    print(f"Test de {len(targets)} route(s) sur {url} (attente max {timeout:.0f}s)...")
    failures = 0
    for route_id, proxy in targets:
        label = route_id if route_id is not None else "direct"
        started = time.monotonic()
        try:
            payload = client._request_json(
                "GET",
                url,
                policy="data",
                pinned_route=route_id,
                max_wait_seconds=timeout,
            )
        except Trade2ApiError as exc:
            failures += 1
            elapsed_ms = int((time.monotonic() - started) * 1000)
            print(f"  [KO] {label:<12} {_mask_proxy(proxy):<40} {elapsed_ms:>5} ms -> {exc}")
            continue
        elapsed_ms = int((time.monotonic() - started) * 1000)
        leagues = payload.get("result") or []
        league_names = ", ".join(
            str(x.get("id")) for x in leagues[:2] if isinstance(x, dict) and x.get("id")
        )
        print(
            f"  [OK] {label:<12} {_mask_proxy(proxy):<40} {elapsed_ms:>5} ms"
            f" -> HTTP 200 ({len(leagues)} ligues: {league_names})"
        )

    if limiter is not None:
        print(f"Résumé : {limiter.status_summary('search')}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Teste chaque route egress (IP directe ou proxy) contre l'API trade2."
    )
    parser.add_argument(
        "--app-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Dossier contenant config.json et cache/ (défaut: racine du projet).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Attente maximale par route en secondes (défaut: 10).",
    )
    args = parser.parse_args(argv)
    return test_routes(args.app_dir, timeout=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
