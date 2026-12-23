"""Default to no target and reserve all sign-in for disposable runs."""

import os
from pathlib import Path

import pytest


def _conftest_src() -> str:
    return Path("tests/conftest.py").read_text()


class TestOptInGate:
    def test_helper_exists_and_the_gate_is_structural(self):
        """v5.22.38 — was ``test_helper_exists_and_is_the_single_gate``, and it
        pinned the literal
        ``LIVE_TESTS_ENABLED = _os.environ.get("LLMPROXY_TEST_LIVE") == "1"``.

        The premise turned out to be wrong: ``require_live_deployment()`` was
        never the single gate, because it is only reached through
        ``_api_session()``. Any test building its own ``requests.Session`` or
        Playwright ``page`` from BASE_URL walked past it — measured 2026-09-28
        as 71 errors and 3 failures against the live deployment from a bare
        ``pytest tests/integration``. This test asserting "single gate" is part
        of why that went unnoticed.

        The gate is now structural: ``pytest_collection_modifyitems`` marks
        everything under tests/integration/ and skips it unless opted in, so a
        test cannot escape by not using a fixture. The helper stays for the
        fixtures, and ``LLMPROXY_TEST_EPHEMERAL=1`` also satisfies the gate
        because a private throwaway instance is a deployment.
        """
        src = _conftest_src()
        assert "def require_live_deployment()" in src
        assert "LIVE_TESTS_ENABLED = _EPHEMERAL_REQUESTED or " in src, (
            "an ephemeral instance must satisfy the gate, or the hermetic "
            "integration run cannot happen"
        )
        # The structural half: collection-time skip by location.
        assert "def pytest_collection_modifyitems" in src
        assert "tests{os.sep}integration{os.sep}" in src.replace('f"', '"'), (
            "the gate must skip tests/integration by LOCATION — a gate that "
            "depends on each test remembering a fixture is not a gate"
        )
        assert "_UNROUTABLE" in src, (
            "BASE_URL must fall back to an unroutable sentinel, not production"
        )

    def test_session_factory_checks_the_gate_before_connecting(self):
        """The check has to come before requests.Session(), or the opt-in is
        decorative."""
        src = _conftest_src()
        body = src.split("def _api_session()", 1)[1]
        gate = body.index("require_live_deployment()")
        connect = body.index("requests.Session()")
        assert gate < connect, "gate runs after the connection is built"

    def test_gate_skips_when_not_opted_in(self, monkeypatch):
        monkeypatch.delenv("LLMPROXY_TEST_LIVE", raising=False)
        import importlib

        import tests.conftest as ct

        importlib.reload(ct)
        with pytest.raises(pytest.skip.Exception):
            ct.require_live_deployment()

    def test_gate_requires_both_settings_and_never_allows_shared_sign_in(self, monkeypatch):
        import importlib

        import tests.conftest as ct

        try:
            with monkeypatch.context() as scoped:
                scoped.setenv("LLMPROXY_TEST_LIVE", "1")
                scoped.setenv("LLMPROXY_TEST_ADMIN_PASS", "unused")
                scoped.delenv("LLMPROXY_TEST_BASE_URL", raising=False)
                importlib.reload(ct)
                with pytest.raises(pytest.skip.Exception):
                    ct.require_live_deployment()
                scoped.setenv("LLMPROXY_TEST_BASE_URL", "https://proxy.invalid/llm-proxy2/")
                importlib.reload(ct)
                ct.require_live_deployment()
                assert ct.LIVE_TARGET_IS_SHARED
                assert ct.ADMIN_PASS is None
                with pytest.raises(pytest.skip.Exception):
                    ct._api_session()
        finally:
            importlib.reload(ct)

    def test_skip_message_names_the_target(self):
        """Describe the explicit shared target option."""
        import tests.conftest as ct

        assert "LLMPROXY_TEST_BASE_URL" in ct._LIVE_SKIP_REASON
        assert ct.BASE_URL not in ct._LIVE_SKIP_REASON


class TestSessionFinishPurge:
    def test_finished_tests_never_purge_shared_state(self):
        import tests.conftest as ct

        assert not hasattr(ct, "pytest_sessionfinish")
        assert "LLMPROXY_TEST_PURGE_LIVE" not in _conftest_src()


class TestDefaultIsSafe:
    def test_env_is_not_set_in_this_run(self):
        """Sanity: this suite itself is running in the safe default mode."""
        assert os.environ.get("LLMPROXY_TEST_LIVE") != "1", (
            "this unit run must use the default target settings"
        )
