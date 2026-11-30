"""Private HTTP dashboard for a single volleyball organizer."""

from __future__ import annotations

import datetime
import logging
from functools import partial
from html import escape
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Final

import anyio
from aiohttp import web

from src.scheduler import next_weekly_training, open_manual_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from anyio.abc import TaskGroup

    from src.cards import CardPublisher
    from src.config import Config
    from src.storage import Entry, RegistrationSnapshot, Storage

_LOGGER: Final = logging.getLogger(__name__)
_HOST: Final = "127.0.0.1"
_FORM_DATE: Final = "%Y-%m-%dT%H:%M"
_DISPLAY_DATE: Final = "%d.%m.%Y в %H:%M"
_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}


def _participant_rows(participants: tuple[Entry, ...]) -> str:
    if not participants:
        return '<p class="muted">Пока никто не записался.</p>'
    rows: list[str] = []
    for entry in sorted(participants, key=lambda entry: entry.withdrawn):
        details: list[str] = []
        if entry.kind == "friend":
            details.append("друг")
        if entry.withdrawn:
            details.append("отписался")
        label = f"<small>{', '.join(details)}</small>" if details else ""
        rows.append(f"<li>{escape(entry.name)}{label}</li>")
    return f'<ol id="participants">{"".join(rows)}</ol>'


def _dashboard_context(
    snapshot: RegistrationSnapshot, config: Config
) -> dict[str, str]:
    now = datetime.datetime.now().astimezone()
    announcement, training = next_weekly_training(now.replace(tzinfo=None), config)
    starts_at = snapshot.event_starts_at
    state_label = {
        "opening": "Публикуется",
        "open": "Запись открыта",
        "closed": "Запись закрыта",
    }[snapshot.state]
    if starts_at is None:
        state_label = "Нет запланированной тренировки"
    count = sum(not entry.withdrawn for entry in snapshot.participants)
    roster = (
        '<p class="muted">Список появится после публикации карточки VK.</p>'
        if snapshot.state == "opening"
        else f"<h3>Участники · {count}</h3>{_participant_rows(snapshot.participants)}"
    )
    return {
        "state": snapshot.state,
        "state_label": state_label,
        "start": f"{starts_at:{_DISPLAY_DATE}}" if starts_at else "",
        "roster": roster,
        "announcement": f"{announcement:{_DISPLAY_DATE}}",
        "weekly_start": f"{training:{_DISPLAY_DATE}}",
        "timezone": escape(f"{now:%Z} (UTC{now:%z})"),
        "disabled": "disabled" if snapshot.state != "closed" else "",
    }


def create_admin_app(
    config: Config,
    storage: Storage,
    cards: CardPublisher,
    tasks: TaskGroup,
    port: int,
) -> web.Application:
    """Build the loopback dashboard with the bot's shared dependencies."""
    authority = f"{_HOST}:{port}"
    origin = f"http://{authority}"
    template = Template(Path(__file__).with_name("admin.html").read_text("utf-8"))

    @web.middleware
    async def private_origin(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if request.headers.get("Host") != authority or (
            request.method == "POST" and request.headers.get("Origin") != origin
        ):
            raise web.HTTPForbidden
        return await handler(request)

    async def dashboard(
        *, error: str = "", status: int = 200, value: str = ""
    ) -> web.Response:
        snapshot = await storage.snapshot()
        return web.Response(
            text=template.substitute(
                _dashboard_context(snapshot, config),
                error=f'<p class="error" role="alert">{escape(error)}</p>'
                if error
                else "",
                start_value=escape(value, quote=True),
            ),
            status=status,
            content_type="text/html",
            headers=_HEADERS,
        )

    async def show(_request: web.Request) -> web.Response:
        return await dashboard()

    async def create(request: web.Request) -> web.Response:
        form = await request.post()
        submitted = form.get("starts_at")
        value = submitted if isinstance(submitted, str) else ""
        try:
            starts_at = datetime.datetime.strptime(value, _FORM_DATE)  # noqa: DTZ007
        except ValueError:
            return await dashboard(error="Укажите дату и время начала.", status=400)
        try:
            await tasks.start(
                partial(open_manual_event, config, storage, starts_at, cards=cards)
            )
        except ValueError as exc:
            return await dashboard(error=str(exc), status=400, value=value)
        except OSError:
            _LOGGER.exception("Could not save the organizer's manual event")
            return await dashboard(
                error="Не удалось сохранить тренировку. Попробуйте ещё раз.",
                status=500,
                value=value,
            )
        raise web.HTTPSeeOther(location="/")

    app = web.Application(middlewares=[private_origin], client_max_size=4096)
    _ = app.router.add_get("/", show)
    _ = app.router.add_post("/", create)
    return app


async def run_admin_web(
    config: Config, storage: Storage, cards: CardPublisher, tasks: TaskGroup, port: int
) -> None:
    """Serve the dashboard on loopback for the lifetime of the bot."""
    runner = web.AppRunner(create_admin_app(config, storage, cards, tasks, port))
    try:
        await runner.setup()
        site = web.TCPSite(runner, _HOST, port)
        await site.start()
        _LOGGER.info("Organizer dashboard listening on http://%s:%d", _HOST, port)
        await anyio.sleep_forever()
    finally:
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
