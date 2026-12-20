"""Unfinished ffprobe children must be reaped even when the caller is cancelled."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.run import _probe_audio_duration


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_unfinished_probe_killed_and_reaped(monkeypatch, cancel):
    started = asyncio.Event()

    async def communicate():
        started.set()
        if cancel:
            await asyncio.Event().wait()
        raise TimeoutError

    proc = Mock(returncode=None, communicate=communicate, wait=AsyncMock(return_value=-1))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    probe = asyncio.create_task(_probe_audio_duration("sample.mp3"))
    await asyncio.wait_for(started.wait(), 5)
    if cancel:
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
    else:
        assert await probe is None
    proc.kill.assert_called_once_with()
    proc.wait.assert_awaited_once_with()
