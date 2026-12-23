"""app.lifespan starts the intake bot only with a token."""
import asyncio
import sys

import pytest

app_module = pytest.importorskip("silentshorts.api.app")
import silentshorts.integrations  # noqa: E402


def _forget_telegram_bot(monkeypatch):
    """Unimport the bot: from sys.modules and from its package, which
    `from silentshorts.integrations import telegram_bot` reads first."""
    monkeypatch.delitem(sys.modules, "silentshorts.integrations.telegram_bot", raising=False)
    monkeypatch.delattr(silentshorts.integrations, "telegram_bot", raising=False)


def _run_lifespan(monkeypatch, tmp_path, token):
    out = tmp_path / "output"
    out.mkdir()
    monkeypatch.setattr(app_module, "OUTPUT_DIR", str(out))
    monkeypatch.setattr(app_module, "jobs", {})
    monkeypatch.setattr(app_module, "job_queue", asyncio.Queue())
    if token:
        monkeypatch.setenv("TELEGRAM_INTAKE_TOKEN", "t")
    calls = []

    async def go():
        async with app_module.lifespan(app_module.app):
            await asyncio.sleep(0)
        await asyncio.sleep(0)

    if token:
        from silentshorts.integrations import telegram_bot

        async def rec(is_active=None, env=None):
            calls.append(is_active)
        monkeypatch.setattr(telegram_bot, "run_from_env", rec)
    asyncio.run(go())
    return calls


def test_starts_task_when_token_set(monkeypatch, tmp_path):
    calls = _run_lifespan(monkeypatch, tmp_path, True)
    assert len(calls) == 1 and calls[0]() is True


def test_nothing_imported_without_token(monkeypatch, tmp_path):
    _forget_telegram_bot(monkeypatch)
    _run_lifespan(monkeypatch, tmp_path, False)
    assert "silentshorts.integrations.telegram_bot" not in sys.modules
