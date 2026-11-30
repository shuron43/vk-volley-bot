"""Unit tests for bot presentation helpers."""

from __future__ import annotations

import datetime
import json
import secrets
from unittest.mock import AsyncMock, MagicMock

import pytest
from src.bot import (
    _admin_help_text,
    extract_friend_name,
    help_text,
    parse_event_start,
    setup_handlers,
)
from src.cards import CardPublisher
from src.config import Config
from src.formatting import format_entries, format_registration_card
from src.keyboard import build_inline_keyboard
from src.storage import FriendEntry, Storage, UserEntry
from vkbottle import GroupEventType
from vkbottle.bot import Bot, Message, MessageEvent


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ([], "Пока никто не записался."),
        (
            [UserEntry(kind="user", vk_id=1, name="Алексей")],
            "Список участников:\n1. Алексей",
        ),
        (
            [FriendEntry(kind="friend", name="Андрей")],
            "Список участников:\n1. Андрей (друг)",
        ),
        (
            [
                UserEntry(kind="user", vk_id=1, name="Алексей"),
                FriendEntry(kind="friend", name="Андрей"),
            ],
            "Список участников:\n1. Алексей\n2. Андрей (друг)",
        ),
    ],
)
def test_format_entries_when_entries_vary(
    entries: list[UserEntry | FriendEntry], expected: str
) -> None:
    # Given: stored participant entries of each supported kind.
    # When: the list presentation is built.
    actual = format_entries(entries)

    # Then: the user-visible list text matches the existing contract.
    assert actual == expected


def test_registration_card_truncates_overflowing_lists() -> None:
    entries = [
        FriendEntry(kind="friend", name=f"{index:03d}" + "X" * 97)
        for index in range(100)
    ]

    text = format_registration_card(entries, "open", None)

    assert len(text) <= 4096
    assert "Участники: 100" in text
    assert "000" in text
    assert "099" not in text
    assert "…и ещё" in text


def test_registration_card_keeps_all_entries_that_fit_vk_limit() -> None:
    entries = [FriendEntry(kind="friend", name="X" * 100)] * 35
    entries.append(FriendEntry(kind="friend", name="Y" * 85))

    text = format_registration_card(entries, "open", None)

    assert len(text) == 4050
    assert text.endswith("36. " + "Y" * 85 + " (друг)")


def test_help_text_when_requested() -> None:
    # Given: no external dependencies.
    # When: the help presentation is built.
    text = help_text()

    # Then: it gives lifecycle-aware guidance without treating bare + as signup.
    assert "записаться" in text
    assert "после анонса" in text
    assert "+ Имя" in text
    assert "пока запись открыта" in text
    assert "не добавит вас" in text
    assert "отписаться" in text
    assert "- Имя" in text
    assert "список" in text
    assert "помощь" in text


def test_registration_card_contains_event_details_and_participants() -> None:
    starts_at = datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001

    text = format_registration_card(
        [UserEntry(kind="user", vk_id=1, name="Алексей")],
        "open",
        starts_at,
    )

    assert "запись открыта" in text
    assert "22 сентября 2026" in text
    assert "Начало: 19:30" in text
    assert "Запись закроется автоматически в 19:30" in text
    assert "Участники: 1" in text
    assert "1. Алексей" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("+ Name", "Name"),
        ("+   Name  ", "Name"),
        ("- Name", "Name"),
        ("-   Name  ", "Name"),
        ("+", ""),
    ],
)
def test_extract_friend_name_when_command_contains_sign(
    text: str, expected: str
) -> None:
    # Given: a friend command with a plus or minus sign.
    # When: the name is extracted.
    actual = extract_friend_name(text)

    # Then: whitespace and the command sign are excluded.
    assert actual == expected


def test_card_keyboard_when_serialized_has_three_actions() -> None:
    # Given: participants are already visible in the event card.
    # When: the inline keyboard is built.
    keyboard = json.loads(build_inline_keyboard())

    # Then: only signup, withdrawal, and help are available as callback buttons.
    assert keyboard["inline"] is True
    buttons = [button for row in keyboard["buttons"] for button in row]
    actions = [button["action"] for button in buttons]
    assert len(actions) == 3
    for label in ("записаться", "отписаться", "помощь"):
        assert any(label in action["label"].casefold() for action in actions)
    assert all(action["type"] == "callback" for action in actions)


def test_admin_help_text_contains_commands() -> None:
    """Admin help lists every documented admin command."""
    text = _admin_help_text()
    assert "очистить" in text
    assert "сбросить" in text
    assert "убрать" in text
    assert "удалить" in text
    assert "создать событие" in text
    assert "статус события" in text


@pytest.mark.parametrize(
    "text",
    [
        "создать событие 22.09.2026 19:30",
        "Создать событие 22.09.2026 19:30",
        "  СОЗДАТЬ   СОБЫТИЕ 22.09.2026 19:30  ",
    ],
)
def test_parse_event_start_uses_documented_format(text: str) -> None:
    assert parse_event_start(text) == (
        datetime.datetime(2026, 9, 22, 19, 30)  # noqa: DTZ001
    )


def test_parse_event_start_rejects_invalid_value() -> None:
    with pytest.raises(ValueError, match=r"ДД\.ММ\.ГГГГ"):
        parse_event_start("создать событие завтра")


@pytest.mark.anyio
async def test_message_handlers_ignore_events_from_other_peers() -> None:
    # Given: every registered message handler receives an event from another peer.
    peer_id = 2_000_000_001
    config = Config(
        vk_token=secrets.token_urlsafe(),
        chat_peer_id=peer_id,
        admin_vk_ids=(123,),
    )
    storage = MagicMock(spec=Storage)
    bot = Bot(config.vk_token.get_secret_value())
    api = MagicMock()
    api.users.get = AsyncMock(return_value=[])
    bot.api = api
    setup_handlers(bot, storage, config, CardPublisher(api, config, storage))
    message = MagicMock(spec=Message)
    message.peer_id = peer_id + 1
    message.from_id = 123
    message.text = "+ OutsidePeer"
    message.answer = AsyncMock()

    # When: handlers are called through the functions registered with VKBottle.
    for registered in bot.labeler.message_view.handlers:
        await registered.handler(message)

    # Then: no data, VK API, or response surface is touched.
    assert storage.mock_calls == []
    api.users.get.assert_not_awaited()
    message.answer.assert_not_awaited()


@pytest.mark.anyio
async def test_callback_handlers_ignore_events_from_other_peers() -> None:
    # Given: every callback handler receives an event from another peer.
    peer_id = 2_000_000_001
    config = Config(
        vk_token=secrets.token_urlsafe(),
        chat_peer_id=peer_id,
    )
    storage = MagicMock(spec=Storage)
    bot = Bot(config.vk_token.get_secret_value())
    api = MagicMock()
    api.users.get = AsyncMock(return_value=[])
    bot.api = api
    setup_handlers(bot, storage, config, CardPublisher(api, config, storage))
    event = MagicMock(spec=MessageEvent)
    event.peer_id = peer_id + 1
    event.user_id = 123
    event.show_snackbar = AsyncMock()
    event.send_message = AsyncMock()

    # When: handlers are called through the functions registered with VKBottle.
    callbacks = bot.labeler.raw_event_view.handlers[GroupEventType.MESSAGE_EVENT]
    for registered in callbacks:
        await registered.handler.handler(event)

    # Then: no data, VK API, or response surface is touched.
    assert storage.mock_calls == []
    api.users.get.assert_not_awaited()
    event.show_snackbar.assert_not_awaited()
    event.send_message.assert_not_awaited()
