"""BUG-083. All metrics endpoints enforce the same inclusive history window."""

import os

import pytest

from tests.conftest import BASE_URL


@pytest.mark.skipif(os.getenv("LLMPROXY_TEST_EPHEMERAL") != "1", reason="Isolated metrics only")
@pytest.mark.parametrize("path", ["metrics", "metrics/fixture", "metrics-by-node"])
@pytest.mark.parametrize("hours,expected", [(-1, 422), (0, 422), (1, 200), (720, 200), (721, 422)])
def test_metrics_history_window(admin_session, path, hours, expected):
    response = admin_session.get(
        f"{BASE_URL}/api/monitoring/{path}", params={"hours": hours}, timeout=10
    )
    assert response.status_code == expected
    if expected == 422:
        assert any(error["loc"] == ["query", "hours"] for error in response.json()["detail"])
