import asyncio
from pathlib import Path

import pytest

from localdrop.errors import StorageError, TransferError, ValidationError
from localdrop.transfers import StorageRoot, TransferManager, TransferStatus


def test_storage_rejects_traversal_and_malicious_names(tmp_path: Path) -> None:
    storage = StorageRoot(tmp_path / "inbox")
    for name in ("../escape", "a/b", r"..\escape", "..", "CON.txt"):
        with pytest.raises(ValidationError):
            storage.resolve(name)


def test_storage_temp_is_exclusive_and_finalization_is_atomic(tmp_path: Path) -> None:
    storage = StorageRoot(tmp_path / "inbox")
    transfer_id = "a" * 22
    with storage.open_temporary(transfer_id) as stream:
        stream.write(b"whole file")
    with pytest.raises(FileExistsError):
        storage.open_temporary(transfer_id)
    target = storage.finalize(transfer_id, "safe.txt")
    assert target.read_bytes() == b"whole file"
    assert not storage.temporary(transfer_id).exists()
    with pytest.raises(StorageError):
        storage.finalize(transfer_id, "safe.txt")


def test_storage_validates_ids_at_every_boundary(tmp_path: Path) -> None:
    storage = StorageRoot(tmp_path / "inbox")
    outside = tmp_path / "escape.part"
    outside.write_bytes(b"keep")
    malformed = ("../escape", "../../escape", "x", "a" * 65, "bad/id")
    for transfer_id in malformed:
        with pytest.raises(ValidationError):
            storage.temporary(transfer_id)
        with pytest.raises(ValidationError):
            storage.open_temporary(transfer_id)
        with pytest.raises(ValidationError):
            storage.finalize(transfer_id, "safe.txt")
        with pytest.raises(ValidationError):
            storage.discard(transfer_id)
    assert outside.read_bytes() == b"keep"
    assert not (tmp_path / "safe.txt").exists()
    assert not (tmp_path / "inbox").exists()


def test_transfer_requires_receiver_approval_and_checks_ownership(tmp_path: Path) -> None:
    async def run() -> None:
        manager = TransferManager(StorageRoot(tmp_path), max_concurrent=1)
        first = await manager.offer("sender", "receiver", "report.txt", 4)
        with pytest.raises(TransferError):
            await manager.complete(first.id, "sender")
        with pytest.raises(TransferError):
            await manager.approve(first.id, "other")
        with manager.storage.open_temporary(first.id) as stream:
            stream.write(b"data")
        assert (await manager.approve(first.id, "receiver")).status is TransferStatus.APPROVED
        assert (await manager.complete(first.id, "sender")).status is TransferStatus.COMPLETED

    asyncio.run(run())


def test_complete_requires_existing_correctly_sized_temporary_file(tmp_path: Path) -> None:
    async def run() -> None:
        manager = TransferManager(StorageRoot(tmp_path))
        missing = await manager.offer("sender", "receiver", "missing.txt", 3)
        await manager.approve(missing.id, "receiver")
        with pytest.raises(TransferError):
            await manager.complete(missing.id, "sender")
        assert missing.status is TransferStatus.APPROVED
        assert not (tmp_path / "missing.txt").exists()

        wrong_size = await manager.offer("sender", "receiver", "wrong.txt", 3)
        await manager.approve(wrong_size.id, "receiver")
        with manager.storage.open_temporary(wrong_size.id) as stream:
            stream.write(b"no")
        with pytest.raises(TransferError):
            await manager.complete(wrong_size.id, "sender")
        assert wrong_size.status is TransferStatus.APPROVED
        assert not (tmp_path / "wrong.txt").exists()

        interrupted = await manager.offer("sender", "receiver", "partial.txt", 3)
        await manager.approve(interrupted.id, "receiver")
        with manager.storage.open_temporary(interrupted.id) as stream:
            stream.write(b"x")
        with pytest.raises(TransferError):
            await manager.complete(interrupted.id, "sender")
        assert interrupted.status is TransferStatus.APPROVED
        assert not (tmp_path / "partial.txt").exists()

    asyncio.run(run())


def test_transfer_limits_and_duplicate_identifier_guard(tmp_path: Path, monkeypatch) -> None:
    async def run() -> None:
        manager = TransferManager(
            StorageRoot(tmp_path), max_file_size=10, max_pending_per_device=1, max_concurrent=1
        )
        ids = iter(("x" * 22, "x" * 22, "y" * 22))
        monkeypatch.setattr("localdrop.transfers.manager.new_transfer_id", lambda: next(ids))
        first = await manager.offer("s1", "r", "one", 10)
        assert first.id == "x" * 22
        with pytest.raises(TransferError):
            await manager.offer("s2", "r", "two", 1)
        with pytest.raises(TransferError):
            await manager.offer("s2", "r2", "two", 11)
        second = await manager.offer("s2", "r2", "two", 1)
        assert second.id == "y" * 22
        await manager.approve(first.id, "r")
        with pytest.raises(TransferError):
            await manager.approve(second.id, "r2")

    asyncio.run(run())
