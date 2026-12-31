"""async_unload_entry must close the client off the event loop (#174)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components import tapo_rv30
from custom_components.tapo_rv30 import DOMAIN


def test_unload_closes_client_in_executor(monkeypatch):
    client = MagicMock()
    coordinator = SimpleNamespace(client=client)
    jobs = []

    async def run_job(func, *args):
        jobs.append(func)
        return func(*args)

    hass = MagicMock()
    hass.data = {DOMAIN: {"eid": coordinator, "other": object()}}
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.async_add_executor_job = run_job
    entry = SimpleNamespace(entry_id="eid")

    monkeypatch.setattr(tapo_rv30, "_refresh_voice", lambda *a, **k: None)
    assert asyncio.run(tapo_rv30.async_unload_entry(hass, entry)) is True
    assert jobs == [client.close]
    client.close.assert_called_once_with()
    assert "eid" not in hass.data[DOMAIN]
