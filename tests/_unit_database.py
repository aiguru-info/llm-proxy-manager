"""Configure a scratch database before unit-test collection."""

from collections.abc import Mapping, MutableMapping
from pathlib import Path

import pytest


def configure_database(
    directory: Path,
    environ: MutableMapping[str, str],
    modules: Mapping[str, object],
) -> None:
    """An imported settings object or engine can retain an earlier database URL."""
    if "app.config" in modules or "app.models.database" in modules:
        raise pytest.UsageError("Start unit tests in a fresh process before importing the gateway.")
    database = (directory / "unit.sqlite").absolute().as_posix()
    if "?" in database:
        raise pytest.UsageError("Choose a temporary directory without a question mark.")
    # Settings resolve environment names without regard to case.
    for name in tuple(environ):
        if name.casefold() == "database_url":
            del environ[name]
    environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{database}"
