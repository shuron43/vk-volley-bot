"""Canonical event card publishing and replacement."""

import asyncio
import datetime
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final, final

from aiohttp import ClientConnectionError
from anyio import CancelScope
from vkbottle import VKAPIError
from vkbottle.api import API
from vkbottle_types.objects import (
    MessagesDeleteFullResponseItem,
    MessagesSendUserIdsResponseItem,
)

from src.config import Config
from src.formatting import format_registration_card
from src.keyboard import build_inline_keyboard
from src.storage import Entry, RegistrationSnapshot, RegistrationState, Storage

_LOGGER: Final = logging.getLogger(__name__)
_MAX_RANDOM_ID: Final = 2_147_483_646
_VK_ERRORS: Final = (OSError, TimeoutError, VKAPIError, ClientConnectionError)


class CardDeliveryError(OSError):
    """VK could not deliver a replacement event card."""


class CardIdentityError(CardDeliveryError):
    """VK accepted a card but did not return an editable message identifier."""


class EventChangedError(ValueError):
    """An announcement was cancelled or superseded before its delivery."""


def check_delete_response(response: Sequence[MessagesDeleteFullResponseItem]) -> None:
    """Raise when VK returns an individual deletion failure without an API error."""
    if any(item.response is False or item.error is not None for item in response):
        message = "VK rejected message deletion"
        raise OSError(message)


@dataclass(frozen=True, slots=True)
class MessageRef:
    """Identifiers that can address a message in a VK conversation."""

    message_id: int | None = None
    conversation_message_id: int | None = None

    @property
    def usable(self) -> bool:
        """Return whether VK can edit or delete the referenced message."""
        return bool(self.message_id or self.conversation_message_id)


type ActivateCard = Callable[[MessageRef], Awaitable[None]]


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _message_ref_from_response(
    response: list[MessagesSendUserIdsResponseItem] | int,
) -> MessageRef:
    """Normalize both VK ``messages.send`` response shapes."""
    if isinstance(response, int):
        return MessageRef(message_id=_positive_int(response))
    if not response:
        return MessageRef()
    item = response[0]
    return MessageRef(
        message_id=_positive_int(item.message_id),
        conversation_message_id=_positive_int(item.conversation_message_id),
    )


def _snapshot_ref(snapshot: RegistrationSnapshot) -> MessageRef:
    return MessageRef(
        message_id=_positive_int(snapshot.status_message_id),
        conversation_message_id=_positive_int(snapshot.status_conversation_message_id),
    )


@final
class CardPublisher:
    """Keep one durable event card and serialize every visible update."""

    def __init__(self, api: API, config: Config, storage: Storage) -> None:
        """Bind the VK API, target chat, and durable event storage."""
        self._api = api
        self._config = config
        self._storage = storage
        self._keyboard = build_inline_keyboard()
        self._lock = asyncio.Lock()

    async def _send(
        self,
        entries: Sequence[Entry],
        state: RegistrationState,
        event_starts_at: datetime.datetime | None,
        *,
        notice: str | None = None,
        random_id: int | None = None,
    ) -> MessageRef:
        try:
            response = await self._api.messages.send(
                peer_ids=[self._config.chat_peer_id],
                message=format_registration_card(
                    entries,
                    state,
                    event_starts_at,
                    notice=notice,
                ),
                keyboard=self._keyboard,
                random_id=(
                    random_id
                    if random_id is not None
                    else secrets.randbelow(_MAX_RANDOM_ID) + 1
                ),
            )
        except _VK_ERRORS as exc:
            message = "Could not send the event card to VK"
            raise CardDeliveryError(message) from exc
        ref = _message_ref_from_response(response)
        if not ref.usable:
            message = "VK did not return an editable ID for the event card"
            raise CardIdentityError(message)
        _LOGGER.info(
            "Event card sent: message_id=%s conversation_message_id=%s",
            ref.message_id,
            ref.conversation_message_id,
        )
        return ref

    async def _delete(self, ref: MessageRef) -> bool:
        if not ref.usable:
            return True
        try:
            if ref.conversation_message_id is not None:
                result = await self._api.messages.delete(
                    peer_id=self._config.chat_peer_id,
                    cmids=[ref.conversation_message_id],
                    delete_for_all=True,
                )
            elif ref.message_id is not None:
                result = await self._api.messages.delete(
                    message_ids=[ref.message_id],
                    delete_for_all=True,
                )
            else:
                return True
            check_delete_response(result)
        except _VK_ERRORS:
            _LOGGER.warning(
                "Could not delete superseded event card: message_id=%s cmid=%s",
                ref.message_id,
                ref.conversation_message_id,
            )
            return False
        return True

    async def delete_event(self) -> bool:
        """Cancel under the publication lock so an in-flight card cannot return."""
        async with self._lock:
            snapshot = await self._storage.snapshot()
            existed = await self._storage.delete_event(retain_card=True)
            if not await self._delete(_snapshot_ref(snapshot)):
                message = "Событие отменено, но VK не разрешил удалить его карточку."
                raise OSError(message)
            if snapshot.status_message_id or snapshot.status_conversation_message_id:
                await self._storage.set_status_message_id(None)
            return existed

    async def _replace_unlocked(
        self, snapshot: RegistrationSnapshot, *, notice: str | None = None
    ) -> MessageRef:
        old_ref = _snapshot_ref(snapshot)
        new_ref = await self._send(
            snapshot.participants,
            snapshot.state,
            snapshot.event_starts_at,
            notice=notice,
        )
        try:
            await self._storage.set_status_message_id(
                new_ref.message_id,
                conversation_message_id=new_ref.conversation_message_id,
            )
        except BaseException:
            await self._discard_uncommitted(new_ref)
            raise
        if new_ref != old_ref:
            _ = await self._delete(old_ref)
        return new_ref

    async def _discard_uncommitted(self, ref: MessageRef) -> None:
        # Cancellation can arrive after persistence has committed the new card.
        with CancelScope(shield=True):
            snapshot = await self._storage.snapshot()
            if _snapshot_ref(snapshot) == ref:
                return
        _ = await self._delete(ref)

    async def replace_current(self, *, notice: str | None = None) -> MessageRef:
        """Publish the current state last in chat and remove the prior card."""
        async with self._lock:
            snapshot = await self._storage.snapshot()
            return await self._replace_unlocked(snapshot, notice=notice)

    async def send_reminder(self, collection_id: int) -> None:
        """Replace the card only if the intended collection is still open."""
        async with self._lock:
            snapshot = await self._storage.snapshot()
            if (
                snapshot.collection_id != collection_id
                or await self._storage.active_collection() != collection_id
            ):
                return
            _ = await self._replace_unlocked(
                snapshot,
                notice="Напоминание: проверьте список участников перед тренировкой.",
            )

    async def edit_current(self, *, notice: str | None = None) -> MessageRef:
        """Edit the canonical card, replacing it only when editing is impossible."""
        async with self._lock:
            snapshot = await self._storage.snapshot()
            ref = _snapshot_ref(snapshot)
            if not ref.usable:
                return await self._replace_unlocked(snapshot, notice=notice)
            try:
                _ = await self._api.messages.edit(
                    peer_id=self._config.chat_peer_id,
                    message_id=(
                        ref.message_id if ref.conversation_message_id is None else None
                    ),
                    conversation_message_id=ref.conversation_message_id,
                    message=format_registration_card(
                        snapshot.participants,
                        snapshot.state,
                        snapshot.event_starts_at,
                        notice=notice,
                    ),
                    keyboard=self._keyboard,
                )
            except _VK_ERRORS:
                _LOGGER.exception("Could not edit event card; publishing replacement")
                snapshot = await self._storage.snapshot()
                return await self._replace_unlocked(snapshot, notice=notice)
            return ref

    async def publish_event(
        self,
        event_starts_at: datetime.datetime,
        random_id: int,
        activate: ActivateCard,
    ) -> MessageRef:
        """Publish and atomically activate a new empty event card."""
        async with self._lock:
            old_snapshot = await self._storage.snapshot()
            if (
                old_snapshot.state != "opening"
                or old_snapshot.event_starts_at != event_starts_at
                or await self._storage.announcement_random_id() != random_id
            ):
                raise EventChangedError
            old_ref = _snapshot_ref(old_snapshot)
            new_ref = await self._send(
                (),
                "open",
                event_starts_at,
                random_id=random_id,
            )
            try:
                await activate(new_ref)
            except BaseException:
                await self._discard_uncommitted(new_ref)
                raise
            if new_ref != old_ref:
                _ = await self._delete(old_ref)
            return new_ref

    async def diagnostic_notice(self) -> str:
        """Return admin-readable state without exposing secrets."""
        snapshot = await self._storage.snapshot()
        start = (
            snapshot.event_starts_at.strftime("%d.%m.%Y %H:%M")
            if snapshot.event_starts_at is not None
            else "не задано"
        )
        return (
            f"Состояние: {snapshot.state}; начало: {start}; "
            f"источник: {snapshot.event_source or 'не задан'}; "
            f"message_id: {snapshot.status_message_id}; "
            f"cmid: {snapshot.status_conversation_message_id}"
        )
