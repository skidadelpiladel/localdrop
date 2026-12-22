"""In-memory, device-owned transfer state machine."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from itertools import islice
from pathlib import Path

from localdrop.errors import StorageError, TransferError
from localdrop.transfers.storage import StorageRoot
from localdrop.transfers.validation import new_transfer_id, validate_filename, validate_transfer_id


class TransferStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    COMPLETED = "completed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class Transfer:
    id: str
    sender_id: str
    receiver_id: str
    filename: str
    size_bytes: int
    status: TransferStatus = TransferStatus.PENDING


class TransferManager:
    def __init__(
        self,
        storage: StorageRoot,
        *,
        max_file_size: int = 2_147_483_648,
        max_pending_per_device: int = 8,
        max_concurrent: int = 4,
        max_storage_bytes: int = 10_737_418_240,
    ) -> None:
        self.storage = storage
        self.max_file_size = max_file_size
        self.max_pending_per_device = max_pending_per_device
        self.max_concurrent = max_concurrent
        self.max_storage_bytes = max_storage_bytes
        self.transfers: dict[str, Transfer] = {}
        self.uploading: set[str] = set()
        self._lock = asyncio.Lock()

    async def offer(
        self, sender_id: str, receiver_id: str, filename: object, size_bytes: int
    ) -> Transfer:
        name = validate_filename(filename)
        if (
            sender_id == receiver_id
            or not isinstance(size_bytes, int)
            or isinstance(size_bytes, bool)
            or size_bytes < 0
        ):
            raise TransferError("invalid transfer offer")
        if size_bytes > self.max_file_size:
            raise TransferError("offered file exceeds configured size limit")
        async with self._lock:
            pending = sum(
                t.status is TransferStatus.PENDING and t.receiver_id == receiver_id
                for t in self.transfers.values()
            )
            if pending >= self.max_pending_per_device:
                raise TransferError("pending offer limit reached")
            reserved = sum(
                item.size_bytes
                for item in self.transfers.values()
                if item.status not in {TransferStatus.REJECTED, TransferStatus.CANCELLED}
            )
            if reserved + size_bytes > self.max_storage_bytes:
                raise TransferError("storage limit reached")
            transfer_id = new_transfer_id()
            while transfer_id in self.transfers:
                transfer_id = new_transfer_id()
            transfer = Transfer(transfer_id, sender_id, receiver_id, name, size_bytes)
            self.transfers[transfer_id] = transfer
            return transfer

    async def approve(self, transfer_id: str, receiver_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, receiver_id, "receiver")
            if transfer.status is not TransferStatus.PENDING:
                raise TransferError("transfer is not awaiting approval")
            active = sum(t.status is TransferStatus.APPROVED for t in self.transfers.values())
            if active >= self.max_concurrent:
                raise TransferError("concurrent transfer limit reached")
            transfer.status = TransferStatus.APPROVED
            return transfer

    async def inspect(self, transfer_id: str, receiver_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, receiver_id, "receiver")
            if transfer.status not in {TransferStatus.PENDING, TransferStatus.APPROVED}:
                raise TransferError("transfer is no longer available")
            return transfer

    async def list_for(self, device_id: str, *, limit: int = 100) -> list[Transfer]:
        async with self._lock:
            return list(
                islice(
                    (
                        item
                        for item in reversed(self.transfers.values())
                        if item.sender_id == device_id or item.receiver_id == device_id
                    ),
                    limit,
                )
            )

    async def begin_upload(self, transfer_id: str, sender_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, sender_id, "sender")
            if transfer.status is not TransferStatus.APPROVED:
                raise TransferError("transfer has not been approved")
            if transfer_id in self.uploading:
                raise TransferError("upload is already in progress")
            self.uploading.add(transfer_id)
            return transfer

    async def upload_failed(self, transfer_id: str) -> None:
        async with self._lock:
            self.uploading.discard(transfer_id)
            self.storage.discard(transfer_id)

    async def reject(self, transfer_id: str, receiver_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, receiver_id, "receiver")
            if transfer.status is not TransferStatus.PENDING:
                raise TransferError("transfer is not awaiting approval")
            transfer.status = TransferStatus.REJECTED
            self.storage.discard(transfer_id)
            return transfer

    async def cancel(self, transfer_id: str, sender_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, sender_id, "sender")
            if transfer_id in self.uploading:
                raise TransferError("upload is in progress")
            if transfer.status not in {TransferStatus.PENDING, TransferStatus.APPROVED}:
                raise TransferError("transfer cannot be cancelled")
            transfer.status = TransferStatus.CANCELLED
            self.storage.discard(transfer_id)
            return transfer

    async def complete(self, transfer_id: str, actor_id: str) -> Transfer:
        async with self._lock:
            transfer = self._owned(transfer_id, actor_id, "sender")
            if transfer.status is not TransferStatus.APPROVED:
                raise TransferError("transfer was not approved")
            try:
                self.storage.finalize(
                    transfer.id, transfer.filename, expected_size=transfer.size_bytes
                )
            except StorageError as exc:
                raise TransferError("transfer file could not be finalized") from exc
            transfer.status = TransferStatus.COMPLETED
            self.uploading.discard(transfer_id)
            return transfer

    async def completed_file(self, transfer_id: str, receiver_id: str) -> tuple[Transfer, Path]:
        async with self._lock:
            transfer = self._owned(transfer_id, receiver_id, "receiver")
            if transfer.status is not TransferStatus.COMPLETED:
                raise TransferError("transfer is not complete")
            path = self.storage.resolve(transfer.filename)
            try:
                valid = path.is_file() and path.stat().st_size == transfer.size_bytes
            except OSError:
                valid = False
            if not valid:
                raise TransferError("completed file is unavailable")
            return transfer, path

    def _owned(self, transfer_id: str, actor_id: str, role: str) -> Transfer:
        transfer_id = validate_transfer_id(transfer_id)
        transfer = self.transfers.get(transfer_id)
        expected = None if transfer is None else getattr(transfer, f"{role}_id")
        if expected != actor_id:
            raise TransferError("transfer not found")
        return transfer
