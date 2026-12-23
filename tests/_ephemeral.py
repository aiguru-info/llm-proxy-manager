"""Boot a private, throwaway llm-proxy instance for the integration suite.

v5.22.38 — the integration suite had no target but a shared deployment. Every
fixture in ``tests/conftest.py`` pointed at
``https://www.voipguru.org/llm-proxy2`` (production) by default, so the suite
could only run somewhere that URL resolves, could not run on a clean CI runner
at all, and wrote to a deployment other people use.

None of that was necessary. The app boots standalone against a throwaway SQLite
file in a couple of seconds and serves the built frontend from ``frontend/dist`` — so an
integration run can own its own deployment for the length of the session and
delete it afterwards.

Usage: set ``LLMPROXY_TEST_EPHEMERAL=1``. ``tests/conftest.py`` then boots one
at collection time and points ``BASE_URL`` at it. Nothing else changes: the
fixtures, the Playwright tests and the ``requests``-based tests all just see a
different base URL.

Deliberately booted at import time rather than from a fixture, because
``BASE_URL`` is a module-level constant that nine test modules import directly
(``from tests.conftest import BASE_URL``). A fixture would resolve too late.
That is why this is opt-in per-run rather than automatic — a plain
``pytest tests/unit`` must not pay for a boot it never uses.
"""

from __future__ import annotations

import atexit
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path

# Generous: a cold start imports litellm, builds the provider scanner and runs
# create_all. On a loaded CI runner 60s is not excessive.
_BOOT_TIMEOUT_SEC = 60.0
_POLL_INTERVAL_SEC = 0.25


_CHILD = str(Path(__file__).resolve().with_name("_ephemeral_child.py"))


def _child_environment(directory: str) -> dict[str, str]:
    """Share the disposable database and runtime setting with bootstrap only."""
    # Avoid deployment variables, proxy credentials and user configuration.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    env["PATH"] = os.defpath
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMPDIR", "TMP", "TEMP"):
        env[key] = directory
    env["SECRET_KEY"] = secrets.token_urlsafe(48)
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{Path(directory).as_posix()}/ephemeral.db"
    env["CLUSTER_ENABLED"] = "false"
    env["LLMPROXY_EPHEMERAL"] = "1"
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    env["KEEPALIVE_ENABLED"] = "false"
    # HTTP is used only for the isolated loopback fixture.
    env["SESSION_COOKIE_SECURE"] = "false"
    env["SESSION_COOKIE_PATH"] = "/"
    return env


def _ready(port: int) -> bool:
    """Check the bound loopback port directly, without proxies or redirects."""
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/health")
        return connection.getresponse().status == 200
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


class EphemeralDeployment:
    """A uvicorn process serving app.main against a temporary SQLite file."""

    def __init__(self) -> None:
        self.tmpdir: str | None = None
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.log_path: str | None = None

    @property
    def base_url(self) -> str:
        assert self.port is not None, "not started"
        return f"http://127.0.0.1:{self.port}"

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def start(self, password: str) -> EphemeralDeployment:
        self.tmpdir = tempfile.mkdtemp(prefix="llmproxy-ephemeral-")
        self.port = self._free_port()
        self.log_path = os.path.join(self.tmpdir, "uvicorn.log")

        env = _child_environment(self.tmpdir)
        # Settings reads .env relative to the working directory. Both children
        # start in the new temporary directory with the same private settings.
        with open(self.log_path, "w") as log:
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    _CHILD,
                    "serve",
                    "--host",
                    "127.0.0.1",
                    str(self.port),
                ],
                cwd=self.tmpdir,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
        atexit.register(self.stop)

        deadline = time.monotonic() + _BOOT_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"ephemeral instance exited with {self.proc.returncode} "
                    f"before serving /health:\n{self._tail_log()}"
                )
            if _ready(self.port):
                subprocess.run(
                    [sys.executable, "-I", "-B", _CHILD, "bootstrap"],
                    input=password,
                    text=True,
                    check=True,
                    cwd=self.tmpdir,
                    env=env,
                    timeout=30,
                )
                return self
            time.sleep(_POLL_INTERVAL_SEC)

        self.stop()
        raise RuntimeError(
            f"ephemeral instance did not serve /health within "
            f"{_BOOT_TIMEOUT_SEC:.0f}s:\n{self._tail_log()}"
        )

    def _tail_log(self, lines: int = 40) -> str:
        if not self.log_path or not os.path.exists(self.log_path):
            return "(no log)"
        with open(self.log_path) as f:
            return "".join(f.readlines()[-lines:])

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None
        if self.tmpdir and os.path.isdir(self.tmpdir):
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None


_INSTANCE: EphemeralDeployment | None = None


def start_ephemeral(password: str) -> str:
    """Boot the shared ephemeral instance (idempotent) and return its base URL."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = EphemeralDeployment().start(password)
    return _INSTANCE.base_url


def stop_ephemeral() -> None:
    global _INSTANCE
    if _INSTANCE is not None:
        _INSTANCE.stop()
        _INSTANCE = None


def ephemeral_log_tail(lines: int = 40) -> str:
    return _INSTANCE._tail_log(lines) if _INSTANCE else "(not started)"
