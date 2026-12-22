"""Contained transfer storage with exclusive temporary files and atomic publish."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from localdrop.errors import StorageError
from localdrop.transfers.validation import validate_filename, validate_transfer_id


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
        transfer_id = validate_transfer_id(transfer_id)
        root = self.root.expanduser().resolve()
        path = root / f".{transfer_id}.part"
        if not path.parent.is_relative_to(root):
            raise StorageError("temporary path escapes storage root")
        return path

    def open_temporary(self, transfer_id: str):
        transfer_id = validate_transfer_id(transfer_id)
        self.root.expanduser().mkdir(parents=True, exist_ok=True)
        if not self.root.expanduser().is_dir():
            raise StorageError("storage root is not a directory")
        return self.temporary(transfer_id).open("xb")

    def finalize(
        self, transfer_id: str, filename: str, *, expected_size: int | None = None
    ) -> Path:
        transfer_id = validate_transfer_id(transfer_id)
        source, target = self.temporary(transfer_id), self.resolve(filename)
        if expected_size is not None:
            try:
                source_stat = source.lstat()
                if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size != expected_size:
                    raise StorageError("temporary file size does not match transfer offer")
            except OSError as exc:
                raise StorageError("temporary transfer file is unavailable") from exc
        if target.exists():
            raise StorageError("destination already exists")
        try:
            os.link(source, target, follow_symlinks=False)
            published = target.lstat()
            if not stat.S_ISREG(published.st_mode) or (
                expected_size is not None and published.st_size != expected_size
            ):
                target.unlink()
                raise StorageError("published file does not match transfer offer")
            source.unlink()
        except OSError as exc:
            raise StorageError("could not atomically finalize transfer") from exc
        return target

    def discard(self, transfer_id: str) -> None:
        transfer_id = validate_transfer_id(transfer_id)
        self.temporary(transfer_id).unlink(missing_ok=True)
