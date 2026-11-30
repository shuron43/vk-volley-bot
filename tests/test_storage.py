"""Storage persistence and concurrency tests."""

from __future__ import annotations

import asyncio
import datetime
import os
from functools import partial
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Literal, assert_never

import pytest
from src.storage import Storage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

type _Mutation = Literal[
    "add_user",
    "withdraw_user",
    "add_friend",
    "withdraw_friend",
    "remove_by_name",
    "clear",
]

_STARTS_AT = datetime.datetime(2099, 9, 22, 19, 30)  # noqa: DTZ001


@pytest.mark.anyio
async def test_storage_round_trip_when_entries_are_added(tmp_path: Path) -> None:
    """Given persisted entries, reloading restores both entry types."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)

    # When
    assert await storage.add_user(1, "Alice") is True
    await storage.add_friend("Bob")

    # Then
    entries = await Storage(path).list_entries()
    assert [entry.kind for entry in entries] == ["user", "friend"]
    assert [entry.name for entry in entries] == ["Alice", "Bob"]


@pytest.mark.anyio
async def test_storage_loads_legacy_participants_as_closed(tmp_path: Path) -> None:
    """Given legacy JSON, loading supplies closed lifecycle defaults."""
    # Given
    path = tmp_path / "participants.json"
    path.write_text(
        '{"participants": [{"kind": "user", "vk_id": 1, "name": "Alice"}]}',
        encoding="utf-8",
    )

    # When
    storage = Storage(path)

    # Then
    assert await storage.registration_state() == "closed"
    assert (await storage.snapshot()).status_message_id is None
    assert [entry.name for entry in await storage.list_entries()] == ["Alice"]


@pytest.mark.anyio
async def test_storage_preserves_opening_for_recovery(tmp_path: Path) -> None:
    """An interrupted opening remains pending without clearing entries."""
    # Given
    path = tmp_path / "participants.json"
    path.write_text(
        """{
  "participants": [{"kind": "friend", "name": "Bob"}],
  "registration_state": "opening",
  "status_message_id": null
}""",
        encoding="utf-8",
    )

    # When
    storage = Storage(path)

    # Then
    assert await storage.registration_state() == "opening"
    assert await storage.active_collection() is None
    assert [entry.name for entry in await storage.list_entries()] == ["Bob"]


@pytest.mark.anyio
@pytest.mark.parametrize("finish_opening", [False, True])
async def test_guarded_registration_rejects_previous_collection(
    tmp_path: Path, finish_opening: bool
) -> None:
    storage = Storage(tmp_path / "participants.json")
    assert await storage.begin_event(_STARTS_AT, "weekly")
    await storage.activate_event(1, _STARTS_AT)
    collection = await storage.active_collection()
    assert collection is not None
    await storage.close_registration()
    next_start = _STARTS_AT + datetime.timedelta(days=7)
    assert await storage.begin_event(next_start, "weekly")
    if finish_opening:
        await storage.activate_event(2, next_start)
    with pytest.raises(ValueError, match="сбор изменился"):
        await storage.add_user(1, "Alice", expected_collection=collection)
    with pytest.raises(ValueError, match="сбор изменился"):
        await storage.add_friend("Bob", expected_collection=collection)
    assert await storage.list_entries() == []


@pytest.mark.anyio
async def test_opening_identifier_survives_restart_and_mutations(
    tmp_path: Path,
) -> None:
    path = tmp_path / "participants.json"
    storage = Storage(path)
    collection = (await storage.snapshot()).collection_id
    assert await storage.begin_event(_STARTS_AT, "weekly")
    random_id = await storage.announcement_random_id()
    assert random_id is not None
    await storage.clear()
    await storage.set_status_message_id(2)
    restored = Storage(path)
    assert await restored.announcement_random_id() == random_id
    await restored.activate_event(3, _STARTS_AT)
    assert await restored.active_collection() != collection
    assert await restored.announcement_random_id() is None


@pytest.mark.anyio
async def test_storage_activates_pending_event_as_open(tmp_path: Path) -> None:
    """Given prior entries, starting a collection atomically clears and opens it."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)
    await storage.add_friend("Bob")
    assert await storage.begin_event(_STARTS_AT, "weekly")

    # When
    await storage.activate_event(123, _STARTS_AT)

    # Then
    assert await storage.list_entries() == []
    assert await storage.registration_state() == "open"
    assert await storage.active_collection() is not None
    assert (await storage.snapshot()).status_message_id == 123


@pytest.mark.anyio
async def test_event_lifecycle_persists_start_and_closes_without_clearing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "participants.json"
    storage = Storage(path)
    starts_at = datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001
    assert await storage.begin_event(starts_at, "weekly") is True
    await storage.activate_event(123, starts_at)
    await storage.add_friend("Bob")

    assert await storage.close_registration() is True

    restored = Storage(path)
    assert await restored.registration_state() == "closed"
    assert await restored.event_details() == (starts_at, "weekly")
    assert [entry.name for entry in await restored.list_entries()] == ["Bob"]
    assert await restored.close_registration() is False


@pytest.mark.anyio
async def test_begin_event_rejects_overlapping_registration(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "participants.json")
    first = datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001
    second = datetime.datetime(2026, 9, 23, 20, 0)  # noqa: DTZ001
    assert await storage.begin_event(first, "manual") is True
    assert await storage.begin_event(second, "weekly") is False
    await storage.activate_event(1, first)
    assert await storage.begin_event(second, "weekly") is False
    assert await storage.event_details() == (first, "manual")


@pytest.mark.anyio
async def test_late_activation_cannot_reopen_closed_event(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "participants.json")
    starts_at = datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001
    assert await storage.begin_event(starts_at, "manual")
    await storage.close_registration()
    with pytest.raises(ValueError, match="сбор изменился"):
        await storage.activate_event(123, starts_at)
    assert await storage.registration_state() == "closed"


@pytest.mark.anyio
async def test_storage_persists_status_message_id(tmp_path: Path) -> None:
    """Given a status message update, reloading returns the saved identifier."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)

    # When
    await storage.set_status_message_id(456)

    # Then
    assert (await Storage(path).snapshot()).status_message_id == 456


@pytest.mark.anyio
async def test_snapshot_returns_one_consistent_lifecycle_view(tmp_path: Path) -> None:
    path = tmp_path / "participants.json"
    storage = Storage(path)
    starts_at = datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001
    assert await storage.begin_event(starts_at, "manual")
    await storage.activate_event(123, starts_at, conversation_message_id=45)
    await storage.add_friend("Bob")

    snapshot = await storage.snapshot()

    assert [entry.name for entry in snapshot.participants] == ["Bob"]
    assert snapshot.state == "open"
    assert snapshot.status_message_id == 123
    assert snapshot.status_conversation_message_id == 45
    assert snapshot.event_starts_at == starts_at
    assert snapshot.event_source == "manual"


@pytest.mark.anyio
async def test_missing_deadline_recovery_closes_without_clearing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "participants.json"
    path.write_text(
        '{"participants": [{"kind": "friend", "name": "Bob"}], '
        '"registration_state": "open", "status_message_id": 123}',
        encoding="utf-8",
    )
    storage = Storage(path)

    assert await storage.close_missing_deadline() is True

    restored = Storage(path)
    assert await restored.registration_state() == "closed"
    assert [entry.name for entry in await restored.list_entries()] == ["Bob"]
    assert await restored.close_missing_deadline() is False


@pytest.mark.anyio
async def test_storage_preserves_lifecycle_when_activation_save_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a failed collection start, live and saved state remain unchanged."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)
    await storage.add_friend("Bob")
    assert await storage.begin_event(_STARTS_AT, "weekly")
    original = path.read_text(encoding="utf-8")

    def fail_replace(self: Path, _target: Path) -> Path:
        message = "cannot replace"
        raise OSError(message)

    monkeypatch.setattr(Path, "replace", fail_replace)

    # When / Then
    with pytest.raises(OSError, match="cannot replace"):
        await storage.activate_event(123, _STARTS_AT)

    assert [entry.name for entry in await storage.list_entries()] == ["Bob"]
    assert await storage.registration_state() == "opening"
    assert (await storage.snapshot()).status_message_id is None
    assert path.read_text(encoding="utf-8") == original
    persisted = Storage(path)
    assert [entry.name for entry in await persisted.list_entries()] == ["Bob"]
    assert await persisted.registration_state() == "opening"


@pytest.mark.anyio
async def test_storage_preserves_original_when_atomic_replace_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given a replace failure, the original persisted JSON remains intact."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)
    assert await storage.add_user(1, "Alice") is True
    original = path.read_text(encoding="utf-8")

    def fail_replace(self: Path, _target: Path) -> Path:
        message = "cannot replace"
        raise OSError(message)

    monkeypatch.setattr(Path, "replace", fail_replace)

    # When / Then
    with pytest.raises(OSError, match="cannot replace"):
        await storage.add_friend("Bob")

    assert path.read_text(encoding="utf-8") == original


@pytest.mark.anyio
async def test_storage_cleans_temp_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed atomic replace leaves neither a partial file nor a temp file."""
    path = tmp_path / "participants.json"
    storage = Storage(path)
    assert await storage.add_user(1, "Alice") is True
    original = path.read_text(encoding="utf-8")

    def fail_replace(self: Path, _target: Path) -> Path:
        message = "cannot replace"
        raise OSError(message)

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="cannot replace"):
        await storage.add_friend("Bob")

    assert path.read_text(encoding="utf-8") == original
    with os.scandir(tmp_path) as entries:
        assert [entry.name for entry in entries if entry.name.endswith(".tmp")] == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.anyio
async def test_storage_data_file_is_private(tmp_path: Path) -> None:
    """The durable file is created readable only by its owner."""
    path = tmp_path / "participants.json"
    storage = Storage(path)

    await storage.add_user(1, "Alice")

    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "mutation",
    [
        "add_user",
        "withdraw_user",
        "add_friend",
        "withdraw_friend",
        "remove_by_name",
        "clear",
    ],
)
@pytest.mark.anyio
async def test_storage_preserves_live_state_when_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: _Mutation,
) -> None:
    """A failed durable write leaves both live and persisted state unchanged."""
    # Given: two persisted entries and a failing atomic replacement
    path = tmp_path / "participants.json"
    storage = Storage(path)
    assert await storage.begin_event(_STARTS_AT, "weekly")
    await storage.activate_event(123, _STARTS_AT)
    assert await storage.add_user(1, "Alice") is True
    await storage.add_friend("Bob")

    def fail_replace(self: Path, _target: Path) -> Path:
        message = "cannot replace"
        raise OSError(message)

    monkeypatch.setattr(Path, "replace", fail_replace)
    operation: Callable[[], Awaitable[object]]
    match mutation:
        case "add_user":
            operation = partial(storage.add_user, 2, "Carol")
        case "withdraw_user":
            operation = partial(storage.withdraw_user, 1)
        case "add_friend":
            operation = partial(storage.add_friend, "Carol")
        case "withdraw_friend":
            operation = partial(storage.withdraw_friend, "Bob")
        case "remove_by_name":
            operation = partial(storage.remove_by_name, "Alice")
        case "clear":
            operation = storage.clear
        case unreachable:
            assert_never(unreachable)

    # When: any mutating operation cannot persist its candidate state
    with pytest.raises(OSError, match="cannot replace"):
        await operation()

    # Then: neither the live object nor a fresh reader observes the mutation
    live_entries = await storage.list_entries()
    persisted_entries = await Storage(path).list_entries()
    assert [entry.name for entry in live_entries] == ["Alice", "Bob"]
    assert [entry.name for entry in persisted_entries] == ["Alice", "Bob"]


@pytest.mark.anyio
async def test_storage_serializes_concurrent_mutations(tmp_path: Path) -> None:
    """Given concurrent writes, every entry persists without corruption."""
    # Given
    path = tmp_path / "participants.json"
    storage = Storage(path)

    # When
    results = await asyncio.gather(
        *(storage.add_user(vk_id, f"User {vk_id}") for vk_id in range(1, 21))
    )

    # Then
    assert all(results)
    entries = await Storage(path).list_entries()
    assert len(entries) == 20
    assert {entry.vk_id for entry in entries if entry.kind == "user"} == set(
        range(1, 21)
    )


@pytest.mark.anyio
async def test_storage_returns_a_list_copy(tmp_path: Path) -> None:
    """Given a returned list is mutated, storage keeps its own entries."""
    # Given
    storage = Storage(tmp_path / "participants.json")
    assert await storage.add_user(1, "Alice") is True
    entries = await storage.list_entries()

    # When
    _ = entries.pop()

    # Then
    assert len(await storage.list_entries()) == 1


@pytest.mark.anyio
async def test_cancelled_write_cannot_overwrite_next_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "participants.json"
    storage = Storage(path)
    first_at_replace = asyncio.Event()
    finish_first = Event()
    loop = asyncio.get_running_loop()
    replace = Path.replace

    def pause_first(source: Path, target: Path) -> Path:
        if "First" in source.read_text(encoding="utf-8") and not finish_first.is_set():
            loop.call_soon_threadsafe(first_at_replace.set)
            if not finish_first.wait(timeout=3):
                message = "Timed out waiting to replace the first snapshot"
                raise TimeoutError(message)
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", pause_first)
    first = asyncio.create_task(storage.add_friend("First"))
    try:
        await asyncio.wait_for(first_at_replace.wait(), timeout=2)
        first.cancel()
        second = asyncio.create_task(storage.add_friend("Second"))
        await asyncio.sleep(0)
        assert not first.done()
        assert not second.done()
    finally:
        finish_first.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second

    entries = await storage.list_entries()
    assert [entry.name for entry in entries] == ["First", "Second"]
    assert await Storage(path).list_entries() == entries


@pytest.mark.anyio
async def test_storage_rejects_name_exceeding_max_length(tmp_path: Path) -> None:
    """Given a name longer than the limit, adding raises ValueError."""
    storage = Storage(tmp_path / "participants.json")
    long_name = "A" * 101

    with pytest.raises(ValueError, match="Name exceeds"):
        await storage.add_friend(long_name)


@pytest.mark.anyio
async def test_storage_rejects_non_positive_vk_id(tmp_path: Path) -> None:
    """Given a non-positive VK ID, adding a user is refused without a write."""
    storage = Storage(tmp_path / "participants.json")

    with pytest.raises(ValueError, match="VK ID"):
        await storage.add_user(0, "Alice")
    with pytest.raises(ValueError, match="VK ID"):
        await storage.add_user(-1, "Alice")

    assert await storage.list_entries() == []


@pytest.mark.anyio
async def test_storage_retains_legacy_vk_id(tmp_path: Path) -> None:
    path = tmp_path / "participants.json"
    path.write_text(
        '{"participants": [{"kind": "user", "vk_id": 0, "name": "Alice"}]}',
        encoding="utf-8",
    )

    storage = Storage(path)
    await storage.add_friend("Bob")
    assert [entry.name for entry in await Storage(path).list_entries()] == [
        "Alice",
        "Bob",
    ]


@pytest.mark.anyio
async def test_storage_rejects_user_when_entry_limit_reached(tmp_path: Path) -> None:
    """Given the participant list is full, adding a user raises ValueError."""
    storage = Storage(tmp_path / "participants.json")
    for i in range(100):
        await storage.add_friend(f"Friend{i}")

    with pytest.raises(ValueError, match="Participant limit"):
        await storage.add_user(999, "Overflow")


@pytest.mark.anyio
async def test_storage_rejects_friend_when_entry_limit_reached(tmp_path: Path) -> None:
    """Given the participant list is full, adding a friend raises ValueError."""
    storage = Storage(tmp_path / "participants.json")
    for i in range(100):
        await storage.add_friend(f"Friend{i}")

    with pytest.raises(ValueError, match="Participant limit"):
        await storage.add_friend("Overflow")


@pytest.mark.anyio
async def test_storage_remove_by_name_removes_user_or_friend(
    tmp_path: Path,
) -> None:
    """remove_by_name deletes the first entry matching the name."""
    storage = Storage(tmp_path / "participants.json")
    await storage.add_user(1, "Alice")
    await storage.add_friend("Bob")

    assert await storage.remove_by_name("Alice") is True
    entries = await storage.list_entries()
    assert [e.name for e in entries] == ["Bob"]

    assert await storage.remove_by_name("Bob") is True
    assert await storage.list_entries() == []

    assert await storage.remove_by_name("Charlie") is False
