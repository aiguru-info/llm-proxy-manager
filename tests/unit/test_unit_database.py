"""The unit suite must never use a caller's existing database."""

import os
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from tests._unit_database import configure_database


def test_settings_and_engine_share_the_scratch_file():
    from app.config import settings
    from app.models.database import engine

    target = Path(engine.url.database)
    assert engine.url.drivername == "sqlite+aiosqlite"
    assert target.is_absolute()
    assert target.name == "unit.sqlite"
    assert target.parent.name.startswith("llmproxy-unit-")
    # Display formatting can escape the colon after a Windows drive letter.
    if settings.database_url != os.environ.get("DATABASE_URL"):
        pytest.fail("Unit settings did not use the scratch location.")
    if make_url(settings.database_url) != engine.url:
        pytest.fail("The unit engine did not use the configured scratch database.")


def test_scratch_url_takes_precedence_over_inherited_settings(tmp_path):
    values = {"DATABASE_URL": "original", "Database_Url": "other", "unrelated": "kept"}
    configure_database(tmp_path, values, {})
    assert values == {
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path.as_posix()}/unit.sqlite",
        "unrelated": "kept",
    }


@pytest.mark.parametrize("module", ["app.config", "app.models.database"])
def test_reject_preloaded_database(tmp_path, module):
    with pytest.raises(pytest.UsageError, match="fresh process"):
        configure_database(tmp_path, {}, {module: object()})


def test_reject_url_that_would_truncate_the_path(tmp_path):
    with pytest.raises(pytest.UsageError, match="temporary directory"):
        configure_database(tmp_path / "example?query", {}, {})
