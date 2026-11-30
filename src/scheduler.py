"""Scheduler for weekly and administrator-created events."""

import datetime
import logging
from asyncio import Event
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Final, Literal, NoReturn

import anyio
from anyio.abc import TaskStatus
from vkbottle import VKAPIError

from src.cards import CardDeliveryError, CardPublisher, EventChangedError, MessageRef
from src.config import Config
from src.storage import Storage

_RETRY_DELAY_SECONDS: Final = 5 * 60
_LOGGER: Final = logging.getLogger(__name__)
ScheduleEvent = Literal["collect", "remind", "close"]


class _EventExpiredError(Exception):
    """Raised when an event reaches its start before opening completes."""


def _next_target(
    now: datetime.datetime, weekday: int, hour: int, minute: int
) -> datetime.datetime:
    """Return the next configured weekday and time that has not elapsed."""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    days_ahead = weekday - now.weekday()
    if days_ahead < 0 or (days_ahead == 0 and now >= target):
        days_ahead += 7
    return target + datetime.timedelta(days=days_ahead)


def _weekly_event_after(
    announcement_at: datetime.datetime, config: Config
) -> datetime.datetime:
    """Return the weekly event start following an announcement."""
    return _next_target(
        announcement_at,
        config.event_weekday,
        config.event_hour,
        config.event_minute,
    )


def _next_weekly_announcement(
    now: datetime.datetime, config: Config
) -> datetime.datetime:
    return _next_target(
        now,
        config.collect_weekday,
        config.collect_hour,
        config.collect_minute,
    )


def next_weekly_training(
    now: datetime.datetime, config: Config
) -> tuple[datetime.datetime, datetime.datetime]:
    """Return the next planned announcement and the corresponding training start."""
    announcement = _next_weekly_announcement(now, config)
    return announcement, _weekly_event_after(announcement, config)


async def _send_reminder_with_deadline(
    cards: CardPublisher,
    collection_id: int,
    event_starts_at: datetime.datetime | None,
    changed: Event,
) -> None:
    """Retry the reminder for the same collection until its start."""
    if event_starts_at is None:
        return
    while not changed.is_set() and _now_for(event_starts_at) < event_starts_at:
        try:
            await cards.send_reminder(collection_id)
        except CardDeliveryError:
            _LOGGER.exception("Could not send the weekly reminder")
            remaining = (event_starts_at - _now_for(event_starts_at)).total_seconds()
            if await _wait_for_schedule_change(
                changed, min(_RETRY_DELAY_SECONDS, remaining)
            ):
                return
        else:
            return


def _pick_next_event(
    collect_target: datetime.datetime,
    remind_target: datetime.datetime | None,
    close_target: datetime.datetime | None = None,
) -> tuple[datetime.datetime, ScheduleEvent]:
    """Return the nearest scheduled action and its label."""
    candidates: list[tuple[datetime.datetime, ScheduleEvent]] = [
        (collect_target, "collect")
    ]
    if remind_target is not None:
        candidates.append((remind_target, "remind"))
    if close_target is not None:
        candidates.append((close_target, "close"))
    return min(candidates, key=lambda item: item[0])


async def _run_with_retry[T](
    label: str,
    operation: Callable[[], Awaitable[T]],
    *,
    deadline: datetime.datetime | None = None,
) -> T:
    """Run an operation with the scheduler's standard retry loop."""
    while True:
        if deadline is not None and _now_for(deadline) >= deadline:
            raise _EventExpiredError
        try:
            result = await operation()
        except (OSError, TimeoutError, VKAPIError):
            # CardIdentityError is an OSError, so a VK response without a usable
            # message ID is retried until the deadline, not treated as terminal.
            _LOGGER.exception("%s failed; retrying in five minutes", label)
            delay = _RETRY_DELAY_SECONDS
            if deadline is not None:
                remaining = (deadline - _now_for(deadline)).total_seconds()
                if remaining <= 0:
                    raise _EventExpiredError from None
                delay = min(delay, remaining)
            await anyio.sleep(delay)
        else:
            _LOGGER.info("%s completed successfully", label)
            return result


def _now_for(reference: datetime.datetime) -> datetime.datetime:
    """Return current time with the same timezone awareness as *reference*."""
    return datetime.datetime.now(tz=reference.tzinfo)


async def _finish_opening(
    storage: Storage,
    cards: CardPublisher,
    *,
    expected_announcement: int | None = None,
) -> bool:
    """Resume delivery and durable activation of an interrupted event."""
    snapshot = await storage.snapshot()
    random_id = snapshot.announcement_random_id
    if snapshot.state != "opening" or (
        expected_announcement is not None and random_id != expected_announcement
    ):
        return False
    event_starts_at = snapshot.event_starts_at
    if event_starts_at is None:
        message = "Pending event has no event_starts_at"
        raise RuntimeError(message)
    if random_id is None:
        message = "Pending event has no announcement_random_id"
        raise RuntimeError(message)
    _LOGGER.info(
        "Publishing event card: source=%s start=%s random_id=%s",
        snapshot.event_source,
        event_starts_at,
        random_id,
    )

    async def activate(ref: MessageRef) -> None:
        if _now_for(event_starts_at) >= event_starts_at:
            _LOGGER.warning(
                "Rejecting late event activation: start=%s message_id=%s cmid=%s",
                event_starts_at,
                ref.message_id,
                ref.conversation_message_id,
            )
            raise _EventExpiredError
        await storage.activate_event(
            ref.message_id,
            event_starts_at,
            conversation_message_id=ref.conversation_message_id,
        )

    try:
        _ = await _run_with_retry(
            "Event card publication",
            partial(cards.publish_event, event_starts_at, random_id, activate),
            deadline=event_starts_at,
        )
    except _EventExpiredError:
        await _close_event(storage, cards, expected_announcement=random_id)
        return False
    except EventChangedError:
        _LOGGER.info("Event announcement cancelled before delivery")
        return False
    return True


async def _close_event(
    storage: Storage,
    cards: CardPublisher,
    *,
    expected_announcement: int | None = None,
) -> None:
    """Close registration and update the existing card without chat spam."""
    if await storage.close_registration(expected_announcement=expected_announcement):
        event_starts_at, source = await storage.event_details()
        _LOGGER.info(
            "Registration transition open/opening -> closed: start=%s source=%s",
            event_starts_at,
            source,
        )
        await _refresh_closed_card(cards)


async def _refresh_closed_card(
    cards: CardPublisher, *, notice: str | None = None
) -> None:
    try:
        _ = await cards.edit_current(notice=notice)
    except CardDeliveryError:
        _LOGGER.exception("Could not update the closed event card")


async def _wait_for_schedule_change(changed: Event, delay: float) -> bool:
    """Wait for the deadline or a durable change that requires recalculation."""
    with anyio.move_on_after(max(0, delay)) as scope:
        _ = await changed.wait()
    return not scope.cancel_called


async def open_manual_event(  # noqa: PLR0913
    config: Config,
    storage: Storage,
    event_starts_at: datetime.datetime,
    *,
    cards: CardPublisher,
    now: datetime.datetime | None = None,
    task_status: TaskStatus[None] | None = None,
) -> None:
    """Open a manual event, optionally signaling durable acceptance before delivery."""
    current = now or datetime.datetime.now()  # noqa: DTZ005
    if event_starts_at <= current:
        _LOGGER.warning(
            "Manual event rejected because start elapsed: start=%s now=%s",
            event_starts_at,
            current,
        )
        message = "Время начала события должно быть в будущем."
        raise ValueError(message)
    announcement = _next_weekly_announcement(current, config)
    if event_starts_at >= announcement:
        _LOGGER.warning(
            "Manual event rejected: start=%s next_announcement=%s",
            event_starts_at,
            announcement,
        )
        message = (
            "Событие пересекается со следующим еженедельным анонсом "
            f"{announcement:%d.%m.%Y %H:%M}."
        )
        raise ValueError(message)
    random_id = await storage.prepare_event(event_starts_at, "manual")
    if random_id is None:
        _LOGGER.warning("Manual event rejected because another event is active")
        message = "Уже есть активное событие с открытой записью."
        raise ValueError(message)
    _LOGGER.info(
        "Manual event transition closed -> opening: start=%s",
        event_starts_at,
    )
    if task_status is not None:
        task_status.started()
    opened = await _finish_opening(storage, cards, expected_announcement=random_id)
    if not opened and task_status is None:
        message = "Не удалось открыть событие: запись осталась закрытой."
        raise ValueError(message)


async def run_scheduler(
    config: Config,
    storage: Storage,
    cards: CardPublisher,
) -> NoReturn:
    """Run weekly announcements, reminders, and automatic closures forever."""
    publisher = cards
    _LOGGER.info(
        "Scheduler started: announcement=%d %s, event=%d %s",
        config.collect_weekday,
        config.collect_time,
        config.event_weekday,
        config.event_time,
    )

    if await storage.close_missing_deadline():
        _LOGGER.warning("Recovered active registration without a deadline")
        await _refresh_closed_card(
            publisher,
            notice="Предыдущее событие закрыто: время начала не было сохранено.",
        )

    pending = await storage.snapshot()
    if pending.state == "opening":
        event_starts_at = pending.event_starts_at
        now = datetime.datetime.now()  # noqa: DTZ005
        if event_starts_at is not None and event_starts_at <= now:
            _LOGGER.info("Closing an interrupted event whose start has elapsed")
            await _close_event(
                storage, publisher, expected_announcement=pending.announcement_random_id
            )
        else:
            _LOGGER.info("Resuming interrupted event announcement")
            _ = await _finish_opening(
                storage, publisher, expected_announcement=pending.announcement_random_id
            )

    while True:
        changed = await storage.schedule_change_event()
        now = datetime.datetime.now()  # noqa: DTZ005
        snapshot = await storage.snapshot()
        state = snapshot.state
        event_starts_at = snapshot.event_starts_at
        if (
            state in {"opening", "open"}
            and event_starts_at is not None
            and event_starts_at <= now
        ):
            await _close_event(storage, publisher)
            continue

        collect_target = _next_weekly_announcement(now, config)
        remind_target = (
            _next_target(
                now,
                config.remind_weekday,
                config.remind_hour,
                config.remind_minute,
            )
            if config.remind_enabled and state == "open"
            else None
        )
        close_target = (
            event_starts_at
            if state in {"opening", "open"}
            and event_starts_at is not None
            and event_starts_at > now
            else None
        )
        target, action = _pick_next_event(collect_target, remind_target, close_target)
        _LOGGER.info(
            "Next scheduler action=%s target=%s state=%s start=%s",
            action,
            target.isoformat(),
            state,
            event_starts_at,
        )
        if await _wait_for_schedule_change(changed, (target - now).total_seconds()):
            continue

        if action == "collect":
            event_start = _weekly_event_after(target, config)
            random_id = await storage.prepare_event(event_start, "weekly")
            if random_id is not None:
                _LOGGER.info(
                    "Weekly opening: announcement=%s start=%s",
                    target,
                    event_start,
                )
                _ = await _finish_opening(
                    storage, publisher, expected_announcement=random_id
                )
            else:
                _LOGGER.warning("Weekly announcement skipped: another event is active")
        elif action == "close":
            await _close_event(storage, publisher)
        else:
            await _send_reminder_with_deadline(
                publisher, snapshot.collection_id, event_starts_at, changed
            )
