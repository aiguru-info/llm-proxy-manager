"""The test client must verify the service before a disposable sign-in."""

import ast
from pathlib import Path

import pytest
import requests

import tests.conftest as targets


@pytest.mark.parametrize("source", [None, "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
def test_admin_login_keeps_the_selected_trust_store(monkeypatch, source):
    # Observe the effective setting handed to the adapter. No network requests.
    monkeypatch.setattr(targets, "LIVE_TESTS_ENABLED", True)
    monkeypatch.setattr(targets, "LIVE_TARGET_IS_SHARED", False)
    monkeypatch.setattr(targets, "_EPHEMERAL_REQUESTED", True)
    monkeypatch.setattr(targets, "BASE_URL", "https://test.invalid")
    monkeypatch.setattr(targets, "ADMIN_PASS", "")
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.delenv("NO_PROXY", raising=False)
    if source:
        monkeypatch.setenv(source, "test-issuer.pem")
    seen = []

    def capture(adapter, request, **kwargs):
        seen.append((request.method, kwargs["verify"], bool(kwargs["proxies"])))
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", capture)
    with targets._api_session():
        assert seen == [("POST", "test-issuer.pem" if source else True, False)]


def test_integration_clients_never_suppress_certificate_errors():
    unsafe = (("verify", False), ("ignore_https_errors", True))
    violations = []
    for path in [Path("tests/conftest.py"), *Path("tests/integration").glob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "_create_unverified_context":
                violations.append((path, node.lineno))
            if isinstance(node, ast.keyword) and isinstance(node.value, ast.Constant):
                if (node.arg, node.value.value) in unsafe:
                    violations.append((path, node.lineno))
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                if node.value.value is False and any(
                    isinstance(target, ast.Attribute) and target.attr == "verify"
                    for target in node.targets
                ):
                    violations.append((path, node.lineno))
    assert not violations
