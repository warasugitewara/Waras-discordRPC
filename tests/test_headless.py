import asyncio
import signal
import sys
from unittest.mock import AsyncMock

import pytest

import app


async def test_headless_stops_engine_when_start_fails():
    engine = AsyncMock()
    engine.start.side_effect = OSError("bind")
    with pytest.raises(OSError):
        await app._serve_headless(engine)
    engine.stop.assert_awaited_once()


async def test_headless_stops_on_sigterm():
    engine = AsyncMock()
    task = asyncio.create_task(app._serve_headless(engine))
    await asyncio.sleep(0.05)
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(task, 3)
    engine.stop.assert_awaited_once()


def test_headless_requires_secrets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.Secrets, "load", lambda *_: app.Secrets(bridge_token="", discord_client_id=""))
    assert app.main(["app.py", "--headless"]) == 2


def test_headless_does_not_import_gui():
    import subprocess

    code = "import app, core.engine, sys; sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
