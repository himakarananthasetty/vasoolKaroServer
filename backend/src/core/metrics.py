"""Minimal process metrics (Prometheus text exposition at /metrics).

Counters are process-local; for multi-worker production, scrape every worker
or push to an external collector. No secrets/PII are recorded.
"""

from __future__ import annotations

from collections import defaultdict
from threading import Lock

_lock = Lock()
_counters: dict[str, int] = defaultdict(int)


def inc(name: str, labels: dict | None = None, n: int = 1) -> None:
    key = name
    if labels:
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
