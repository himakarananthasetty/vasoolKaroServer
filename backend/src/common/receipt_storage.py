"""Secure local-filesystem storage abstraction for receipt evidence images."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from src.core.config import get_settings
from src.core.errors import NotFound, ValidationError

STORAGE_ROOT_ERROR = "Invalid receipt image storage reference."


class ReceiptImageStorage:
    """Stores receipt image bytes outside the database under an opaque key.

    The database only persists the relative storage key and metadata. Keys are
    generated server-side and resolved strictly inside the configured root.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def _resolve(self, storage_key: str) -> Path:
        key_path = Path(storage_key)
        if key_path.is_absolute() or ".." in key_path.parts or not key_path.parts:
            raise ValidationError(STORAGE_ROOT_ERROR)
        target = (self.root / key_path).resolve()
        try:
            target.relative_to(self.root)
        except ValueError as exc:
            raise ValidationError(STORAGE_ROOT_ERROR) from exc
        return target

    def save(self, content: bytes, *, suffix: str, subdir: str | None = None) -> str:
        name = f"{uuid.uuid4().hex}{suffix}"
        storage_key = f"{subdir}/{name}" if subdir else name
        target = self._resolve(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return storage_key

    def path_for(self, storage_key: str) -> Path:
        target = self._resolve(storage_key)
        if not target.is_file():
            raise NotFound("Receipt image is not available.")
        return target

    def delete(self, storage_key: str) -> None:
        try:
            target = self._resolve(storage_key)
            target.unlink(missing_ok=True)
        except (OSError, ValidationError):
            pass


def get_receipt_image_storage() -> ReceiptImageStorage:
    settings = get_settings()
    return ReceiptImageStorage(settings.receipt_image_dir)
