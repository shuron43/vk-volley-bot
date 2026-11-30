"""Organizer scenarios through the actual HTTP router and card publisher."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from aiohttp.test_utils import TestClient, TestServer
from src import admin_web, scheduler, storage
from src.cards import CardPublisher
from src.storage import Storage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from aiohttp import ClientResponse
    from src.config import Config

_NOW = datetime.datetime(2026, 10, 4, 12, 0)  # noqa: DTZ001
_START = _NOW + datetime.timedelta(hours=7)
_AUTHORITY = "127.0.0.1:8765"
_ORIGIN = f"http://{_AUTHORITY}"


class FixedClock(datetime.datetime):
    @classmethod
    def now(cls, tz: datetime.tzinfo | None = None) -> datetime.datetime:
        return _NOW.replace(tzinfo=tz)


@dataclass
class Organizer:
    client: TestClient
    path: Path
    storage: Storage
    api: MagicMock
    config: Config

    async def submit(
        self,
        start: str = _START.isoformat(timespec="minutes"),
        *,
        origin: str = _ORIGIN,
    ) -> ClientResponse:
        headers = {"Origin": origin} if origin else {}
        return await self.client.post(
            "/", data={"starts_at": start}, headers=headers, allow_redirects=False
        )


@pytest.fixture
async def organizer(
    fake_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Organizer]:
    clock = SimpleNamespace(datetime=FixedClock, timedelta=datetime.timedelta)
    for module in (admin_web, scheduler, storage):
        monkeypatch.setattr(module, "datetime", clock)
    fake_config.collect_weekday = 0
    fake_config.collect_time = "08:00"
    fake_config.event_weekday = 1
    fake_config.event_time = "19:30"
    path = tmp_path / "participants.json"
    store = Storage(path)
    api = MagicMock()
    api.messages.send = AsyncMock(return_value=123)
    api.messages.delete = AsyncMock(return_value=[])
    publisher = CardPublisher(api, fake_config, store)
    async with anyio.create_task_group() as tasks:
        app = admin_web.create_admin_app(fake_config, store, publisher, tasks, 8765)
        async with TestClient(TestServer(app), headers={"Host": _AUTHORITY}) as client:
            try:
                yield Organizer(client, path, store, api, fake_config)
            finally:
                tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_organizer_views_full_registration(organizer: Organizer) -> None:
    # Given: an event with an active entry and a late withdrawal.
    began_at = _NOW - datetime.timedelta(minutes=10)
    assert await organizer.storage.begin_event(began_at, "weekly")
    await organizer.storage.activate_event(123, began_at)
    await organizer.storage.add_friend("Алексей <Друг>")
    await organizer.storage.add_friend("Мария")
    assert await organizer.storage.withdraw_friend("Мария")
    await organizer.storage.close_registration()

    # When: the organizer opens the dashboard.
    response = await organizer.client.get("/")

    # Then: the page shows the final roster and its active count.
    assert response.status == 200
    page = await response.text()
    assert "Запись закрыта" in page
    assert "04.10.2026 в 11:50" in page
    assert "Участники · 1" in page
    assert "Алексей &lt;Друг&gt;" in page
    assert "Мария<small>друг, отписался</small>" in page


@pytest.mark.anyio
async def test_organizer_views_the_next_announcement(organizer: Organizer) -> None:
    # When: the organizer opens the dashboard on Sunday.
    response = await organizer.client.get("/")

    # Then: the next announcement shows its Monday and Tuesday dates.
    page = await response.text()
    assert '<dd id="weekly-announcement">05.10.2026 в 08:00</dd>' in page
    assert '<dd id="weekly-start">06.10.2026 в 19:30</dd>' in page


@pytest.mark.anyio
async def test_organizer_views_an_announcement_pending_vk(organizer: Organizer) -> None:
    # Given: a request is durably waiting for its VK card.
    await organizer.storage.add_friend("Участник прошлой тренировки")
    assert await organizer.storage.begin_event(_START, "manual")

    # When: the organizer opens the dashboard.
    response = await organizer.client.get("/")

    # Then: the new training is shown as publishing without the old roster.
    page = await response.text()
    assert "Публикуется" in page
    assert "Участник прошлой тренировки" not in page


@pytest.mark.anyio
async def test_organizer_opens_a_manual_event(organizer: Organizer) -> None:
    # Given: VK has not yet acknowledged the publication.
    vk_ready = anyio.Event()

    async def send(**_kwargs: object) -> int:
        await vk_ready.wait()
        return 123

    organizer.api.messages.send.side_effect = send

    # When: the organizer submits the training time.
    with anyio.fail_after(5):
        response = await organizer.submit()
    assert response.status == 303
    assert response.headers["Location"] == "/"
    assert (await Storage(organizer.path).snapshot()).state == "opening"
    changed = await organizer.storage.schedule_change_event()
    vk_ready.set()

    # Then: VK receives the new registration and reopening the store retains it.
    with anyio.fail_after(5):
        await changed.wait()
    saved = await Storage(organizer.path).snapshot()
    assert saved.state == "open"
    assert saved.event_starts_at == _START
    assert saved.event_source == "manual"
    assert saved.status_message_id == 123
    organizer.api.messages.send.assert_awaited_once()
    card = organizer.api.messages.send.await_args.kwargs
    assert card["peer_ids"] == [organizer.config.chat_peer_id]
    assert "Начало: 19:00" in card["message"]
    assert "запись открыта" in card["message"]


@pytest.mark.anyio
async def test_organizer_leaves_existing_registration_in_place(
    organizer: Organizer,
) -> None:
    # Given: another event is already accepting participants.
    assert await organizer.storage.begin_event(_START, "weekly")
    await organizer.storage.activate_event(123, _START)
    await organizer.storage.add_friend("Мария")
    before = await Storage(organizer.path).snapshot()

    # When: the organizer submits a different start time.
    response = await organizer.submit("2026-10-04T20:00")

    # Then: the request is refused without replacing the existing registration.
    assert response.status == 400
    assert "активное событие" in await response.text()
    assert await Storage(organizer.path).snapshot() == before
    organizer.api.messages.send.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("start", "error"),
    [
        ("завтра", "Укажите дату и время начала"),
        ("2026-10-04T10:00", "должно быть в будущем"),
        ("2026-10-05T08:00", "пересекается со следующим еженедельным анонсом"),
    ],
)
async def test_organizer_receives_a_start_time_error(
    organizer: Organizer, start: str, error: str
) -> None:
    response = await organizer.submit(start)

    assert response.status == 400
    assert error in await response.text()
    assert not organizer.path.exists()


@pytest.mark.anyio
async def test_organizer_sees_a_failed_save(organizer: Organizer) -> None:
    # Given: the target path cannot be replaced with the saved file.
    organizer.path.mkdir()

    # When: the organizer submits a valid training time.
    response = await organizer.submit()

    # Then: the form reports the save failure and the publication never starts.
    assert response.status == 500
    assert "Не удалось сохранить тренировку" in await response.text()
    assert await organizer.storage.registration_state() == "closed"
    organizer.api.messages.send.assert_not_awaited()


@pytest.mark.anyio
async def test_dashboard_rejects_a_non_loopback_authority(organizer: Organizer) -> None:
    response = await organizer.client.get("/", headers={"Host": "external.example"})

    assert response.status == 403


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["http://external.example", ""])
async def test_dashboard_rejects_cross_origin_submission(
    organizer: Organizer, origin: str
) -> None:
    response = await organizer.submit(origin=origin)

    assert response.status == 403
    assert not organizer.path.exists()
    organizer.api.messages.send.assert_not_awaited()
