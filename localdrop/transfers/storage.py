"""Contained transfer storage with exclusive temporary files and atomic publish."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from localdrop.errors import StorageError
from localdrop.transfers.validation import validate_filename


@dataclass(frozen=True, slots=True)
class StorageRoot:
    root: Path

    def resolve(self, filename: str) -> Path:
        safe_name = validate_filename(filename)
        root = self.root.expanduser().resolve()
        candidate = (root / safe_name).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise StorageError("resolved path escapes the storage root")
        return candidate

    def temporary(self, transfer_id: str) -> Path:
        root = self.root.expanduser().resolve()
        path = root / f".{transfer_id}.part"
        if not path.parent.is_relative_to(root):
            raise StorageError("temporary path escapes storage root")
        return path

    def open_temporary(self, transfer_id: str):
        self.root.expanduser().mkdir(parents=True, exist_ok=True)
        if not self.root.expanduser().is_dir():
            raise StorageError("storage root is not a directory")
        return self.temporary(transfer_id).open("xb")

    def finalize(self, transfer_id: str, filename: str) -> Path:
        source, target = self.temporary(transfer_id), self.resolve(filename)
        if target.exists():
            raise StorageError("destination already exists")
        try:
            os.link(source, target)
            source.unlink()
        except OSError as exc:
            raise StorageError("could not atomically finalize transfer") from exc
        return target

    def discard(self, transfer_id: str) -> None:
        self.temporary(transfer_id).unlink(missing_ok=True)
