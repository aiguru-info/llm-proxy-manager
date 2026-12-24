"""Only the configured price worker may fetch remote prices."""

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app import config
from app.monitoring import model_cost_map_worker as worker

MIRROR = "https://pricing.example.invalid/prices.json"


def test_import_selects_bundled_prices_before_importing_vendor(tmp_path):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "False"
    root = str(Path(config.__file__).resolve().parents[1])
    code = """
import os
import sys
sys.path.insert(0, sys.argv[1])
import app
assert "litellm" not in sys.modules
assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
"""
    command = [sys.executable, "-I", "-B", "-c", code, root]
    subprocess.run(command, env=env, cwd=tmp_path, check=True)


@pytest.fixture
def source(monkeypatch):
    observed = []
    save = AsyncMock(return_value=(1, 0, 0))

    async def respond(self, request):
        observed.append(request)
        return httpx.Response(200, json={"fixture": {}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    monkeypatch.setattr(worker, "_save_catalog", save)
    monkeypatch.setattr(worker, "_TASK", None)
    monkeypatch.setattr("app.monitoring.pricing.invalidate_catalog_cache", lambda: None)
    monkeypatch.delenv("MODEL_COST_MAP_URL", raising=False)
    monkeypatch.delenv("MODEL_COST_MAP_ENABLED", raising=False)

    def configure(url, enabled=True):
        if url is not None:
            monkeypatch.setenv("MODEL_COST_MAP_URL", url)
        if not enabled:
            monkeypatch.setenv("MODEL_COST_MAP_ENABLED", "false")
        monkeypatch.setattr(config, "settings", config.Settings(_env_file=None))
        return observed, save

    return configure


@pytest.mark.parametrize("url", [None, MIRROR, "https://[::1]:8443/catalog"])
async def test_selected_source_only(source, url, caplog):
    requests, save = source(url)
    caplog.set_level(logging.INFO, logger="httpx")
    assert await worker._fetch_and_upsert() == (1, 0, 0)
    save.assert_awaited_once_with({"fixture": {}})
    (request,) = requests
    assert str(request.url) == (url or worker.DEFAULT_URL)
    assert request.method == "GET" and not request.content
    assert not {"authorization", "cookie"}.intersection(request.headers)
    if url:
        assert url not in caplog.text
        assert url not in repr(config.settings)
        assert url not in str(config.settings.model_dump())
    logging.getLogger("httpx").info("unrelated message")
    assert "unrelated message" in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "",
        " ",
        "/relative",
        "http://pricing.example.invalid",
        "https://",
        "https://user@pricing.example.invalid",
        "https://pricing.example.invalid:99999",
        "https://pricing.example.invalid:0",
        "https://pricing.example.invalid:bad",
        MIRROR + "#fragment",
        MIRROR + "?extra",
        MIRROR + "\n",
        MIRROR + " space",
        "https://[broken",
        "https://[::1]extra",
        "https://host.invalid:/empty-port",
        "https://host%2finvalid",
        "https://bad\\path",
    ],
)
async def test_invalid_override_has_no_public_fallback(source, url, caplog):
    requests, save = source(url)
    assert await worker._fetch_and_upsert() == (0, 0, 0)
    worker.start()
    assert worker._TASK is None
    assert not requests
    save.assert_not_awaited()
    assert "MODEL_COST_MAP_URL" in caplog.text
    assert "example.invalid" not in caplog.text


@pytest.mark.parametrize("url", [None, MIRROR])
async def test_disabled_worker_never_fetches(source, url):
    requests, save = source(url, enabled=False)
    assert await worker._fetch_and_upsert() == (0, 0, 0)
    worker.start()
    assert worker._TASK is None
    assert not requests
    save.assert_not_awaited()


@pytest.mark.parametrize("code", [302, 307, 403, 503])
async def test_failure_never_switches_sources(source, code, monkeypatch, caplog):
    requests, save = source(MIRROR)
    caplog.set_level(logging.INFO, logger="httpx")

    async def failure(self, request):
        requests.append(request)
        return httpx.Response(code, headers={"Location": "https://elsewhere.example.invalid"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", failure)
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await worker._sync_worker_loop(worker.DEFAULT_INTERVAL_SEC)
    pause.assert_awaited_once_with(86400)
    assert [str(request.url) for request in requests] == [MIRROR]
    assert "example.invalid" not in caplog.text
    save.assert_not_awaited()


async def test_start_schedules_only_one_daily_worker(source, monkeypatch):
    source(MIRROR)
    loop = AsyncMock()
    monkeypatch.setattr(worker, "_sync_worker_loop", loop)
    worker.start()
    first = worker._TASK
    worker.start()
    assert worker._TASK is first
    await first
    loop.assert_awaited_once_with(86400)
