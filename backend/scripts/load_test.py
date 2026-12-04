"""Reproducible load profile. Measures real latency/throughput; prints results.

Usage: python scripts/load_test.py --base-url http://localhost:8000 --token <jwt> --concurrency 16 --duration 10

Requires a running app + seeded data. Records actual p50/p95/p99, error rate.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time

import httpx

SCENARIOS = {
    "me": ("GET", "/api/v1/me", None),
    "offers": ("GET", "/api/v1/offers?page_size=20", None),
    "wallet_balance": ("GET", "/api/v1/wallet/balance", None),
    "admin_dashboard": ("GET", "/api/v1/admin/dashboard/overview", None),
    "admin_customers": ("GET", "/api/v1/admin/customers?page_size=20", None),
}


async def run(base_url: str, token: str, concurrency: int, duration: float, scenario: str) -> dict:
    method, path, body = SCENARIOS[scenario]
    headers = {"Authorization": f"Bearer {token}"}
    latencies: list[float] = []
    errors = 0
    completed = 0
    end = time.perf_counter() + duration

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:

        async def worker():
            nonlocal errors, completed
            while time.perf_counter() < end:
                t0 = time.perf_counter()
                try:
                    r = await client.request(method, path, json=body, headers=headers)
                    if r.status_code >= 400:
                        errors += 1
                except Exception:  # noqa: BLE001
                    errors += 1
                latencies.append((time.perf_counter() - t0) * 1000.0)
                completed += 1

        await asyncio.gather(*[worker() for _ in range(concurrency)])

    latencies.sort()

    def pct(p: float) -> float:
        return latencies[min(len(latencies) - 1, int(p * len(latencies)))] if latencies else 0.0

    return {
        "scenario": scenario,
        "concurrency": concurrency,
        "duration_s": duration,
        "requests": completed,
        "rps": completed / duration if duration else 0,
        "errors": errors,
        "error_rate": errors / completed if completed else 0,
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "p99_ms": pct(0.99),
        "mean_ms": statistics.fmean(latencies) if latencies else 0,
    }


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--token", required=True)
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--scenario", choices=list(SCENARIOS) + ["all"], default="all")
    args = ap.parse_args()
    scenarios = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    for sc in scenarios:
        result = await run(args.base_url, args.token, args.concurrency, args.duration, sc)
        print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))
