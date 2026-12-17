"""Shared parsing and validation for store list query parameters.

The store list contract (docs/STORES_BACKEND_API_REQUIREMENTS.md, Part 2)
requires unknown ``sort_by``/``status`` values to fail with ``422`` instead of
being silently ignored, and caps ``search`` at 200 characters.
"""

from __future__ import annotations

from src.core.errors import StoreQueryValidationError

SORT_ORDERS = ("asc", "desc")
MAX_SEARCH_LENGTH = 200


def resolve_sort(
    sort_by: str | None,
    sort_order: str | None,
    allowed: tuple[str, ...],
    default: str,
) -> tuple[str, str]:
    field = (sort_by or "").strip() or default
    if field not in allowed:
        raise StoreQueryValidationError(f"sort_by must be one of {', '.join(allowed)}.")
    order = (sort_order or "desc").strip().lower()
    if order not in SORT_ORDERS:
        raise StoreQueryValidationError("sort_order must be asc or desc.")
    return field, order


def resolve_status(status: str | None, allowed: tuple[str, ...]) -> str | None:
    if status is None or status.strip() == "":
        return None
    value = status.strip().lower()
    if value not in allowed:
        raise StoreQueryValidationError(f"status must be one of {', '.join(allowed)}.")
    return value


def clean_search(search: str | None) -> str:
    value = (search or "").strip()
    if len(value) > MAX_SEARCH_LENGTH:
        raise StoreQueryValidationError(f"search must be {MAX_SEARCH_LENGTH} characters or fewer.")
    return value


def sort_key(value: object) -> tuple[int, object]:
    """None-safe sort key so missing values always sort last."""
    if value is None or value == "":
        return (1, 0)
    return (0, value)
