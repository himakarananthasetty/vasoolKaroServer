"""Shared API response envelope (admin-backend-handoff §3).

Every admin endpoint responds with::

    {"success": true, "message": "...", "data": {...}, "meta": {...}}

``meta`` is only present for paginated lists.
"""

from __future__ import annotations

from typing import Any


def ok(data: Any, message: str = "Data fetched successfully", meta: dict | None = None) -> dict:
    body: dict[str, Any] = {"success": True, "message": message, "data": data}
    if meta is not None:
        body["meta"] = meta
    return body


def page_meta(page: int, page_size: int, total: int) -> dict:
    return {"page": page, "page_size": page_size, "total": total}
