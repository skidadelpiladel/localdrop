"""Contained filesystem storage.

No upload code exists yet. ``StorageRoot`` is the single place that turns a
client-supplied filename into an absolute path, and it refuses to leave its
root. Keeping this rule in one tested function is cheaper than auditing it
across every future endpoint.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from localdrop.errors import StorageError
from localdrop.transfers.validation import validate_filename


@dataclass(frozen=True, slots=True)
class StorageRoot:
    """A directory that client-supplied names may never escape."""

    root: Path

    def resolve(self, filename: str) -> Path:
        """Resolve ``filename`` inside the root.

        Raises:
            ValidationError: when the filename itself is unacceptable.
            StorageError: when the resolved path escapes the root (symlinks,
                race conditions or a future bug in validation).
        """
        safe_name = validate_filename(filename)
        root = self.root.resolve()
        candidate = (root / safe_name).resolve()
        if candidate == root or not candidate.is_relative_to(root):
            raise StorageError("resolved path escapes the storage root")
        return candidate
