"""Import and entry-point smoke tests."""

from __future__ import annotations

import importlib
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr
from src import main as main_module


@pytest.mark.parametrize(
    "module_name",
    ["src.bot", "src.config", "src.main", "src.scheduler", "src.storage"],
)
def test_module_imports_without_error(module_name: str) -> None:
    """Given an application module, importing it succeeds."""
    # Given: an importable application module name.
    # When / Then: its import completes without raising.
    importlib.import_module(module_name)


@pytest.mark.anyio
@pytest.mark.parametrize("web_port", [None, 8765])
async def test_main_starts_bot_and_scheduler(
    monkeypatch: pytest.MonkeyPatch, web_port: int | None
) -> None:
    """Given mocked dependencies, main starts both long-running tasks."""
    # Given: constructors and services that do not touch VK or the filesystem.
    config = MagicMock(data_path="participants.json", admin_web_port=web_port)
    config.path = Path(config.data_path)
    config.vk_token = SecretStr(secrets.token_urlsafe())
    storage = MagicMock()
    api = MagicMock()
    bot = MagicMock(api=api)
    bot.run_polling = AsyncMock()
    config_factory = MagicMock(return_value=config)
    storage_factory = MagicMock(return_value=storage)
    bot_factory = MagicMock(return_value=bot)
    cards = MagicMock()
    card_publisher_factory = MagicMock(return_value=cards)
    setup_handlers = MagicMock()
    run_scheduler = AsyncMock()
    run_admin_web = AsyncMock()
    monkeypatch.setattr(main_module, "Config", config_factory)
    monkeypatch.setattr(main_module, "Storage", storage_factory)
    monkeypatch.setattr(main_module, "Bot", bot_factory)
    monkeypatch.setattr(main_module, "CardPublisher", card_publisher_factory)
    monkeypatch.setattr(main_module, "setup_handlers", setup_handlers)
    monkeypatch.setattr(main_module, "run_scheduler", run_scheduler)
    monkeypatch.setattr(main_module, "run_admin_web", run_admin_web)

    # When: the entry point runs its task group.
    await main_module.main()

    # Then: dependencies are wired into the scheduler, handlers, and polling loop.
    config_factory.assert_called_once_with()
    storage_factory.assert_called_once_with(Path(config.data_path))
    bot_factory.assert_called_once_with(config.vk_token.get_secret_value())
    card_publisher_factory.assert_called_once_with(api, config, storage)
    setup_handlers.assert_called_once_with(bot, storage, config, cards)
    run_scheduler.assert_awaited_once_with(config, storage, cards)
    bot.run_polling.assert_awaited_once_with()
    if web_port is None:
        run_admin_web.assert_not_awaited()
    else:
        run_admin_web.assert_awaited_once()
        assert run_admin_web.await_args.args[:3] == (config, storage, cards)
        assert run_admin_web.await_args.args[-1] == web_port
