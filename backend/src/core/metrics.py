"""Minimal process metrics (Prometheus text exposition at /metrics).

Counters are process-local; for multi-worker production, scrape every worker
or push to an external collector. No secrets/PII are recorded.
"""

from __future__ import annotations

import os
from collections import defaultdict
from threading import Lock

_lock = Lock()
_counters: dict[str, int] = defaultdict(int)

# Per-worker label so a multi-worker deployment scraping EVERY worker can sum
# correctly and never double-count. No PII/financial data.
WORKER_ID = os.environ.get("WORKER_ID") or f"pid-{os.getpid()}"


def inc(name: str, labels: dict | None = None, n: int = 1) -> None:
    key = name
    labels = dict(labels or {})
    labels["worker"] = WORKER_ID
    key = name + "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"
    with _lock:
        _counters[key] += n


def snapshot() -> dict[str, int]:
    with _lock:
        return dict(_counters)


def prometheus_text() -> str:
    lines = []
    for key, val in sorted(snapshot().items()):
        metric, _, lbl = key.partition("{")
        lines.append(f"{metric} {val}" + ((" {" + lbl) if lbl else ""))
    return "\n".join(lines) + "\n"
