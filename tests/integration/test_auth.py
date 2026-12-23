"""Auth API tests — login, logout, session, unauthorized access."""

import os
import re

import requests

from tests.conftest import ADMIN_PASS, ADMIN_USER, BASE_URL


class TestLogin:
    def test_valid_login_returns_user(self):
        s = requests.Session()
        r = s.post(
            f"{BASE_URL}/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASS}
        )
        assert r.status_code == 200
        d = r.json()
        assert d["username"] == ADMIN_USER
        assert d["role"] == "admin"

    def test_wrong_password_rejected(self):
        s = requests.Session()
        r = s.post(f"{BASE_URL}/api/auth/login", json={"username": ADMIN_USER, "password": "wrong"})
        assert r.status_code == 401

    def test_unknown_user_rejected(self):
        s = requests.Session()
        r = s.post(f"{BASE_URL}/api/auth/login", json={"username": "nobody", "password": "x"})
        assert r.status_code == 401

    def test_me_returns_current_user(self, admin_session):
        r = admin_session.get(f"{BASE_URL}/api/auth/me")
        assert r.status_code == 200
        assert r.json()["username"] == ADMIN_USER


def _anonymous_read(path):
    # A shared test must never use ambient credentials, follow redirects or
    # share cookies between checks. Keep normal certificate verification.
    with requests.Session() as client:
        client.trust_env = False
        client.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True
        return client.get(
            BASE_URL + path,
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=8,
            allow_redirects=False,
        )


class TestUnauthorized:
    def test_providers_requires_auth(self):
        assert _anonymous_read("/api/providers").status_code == 401

    def test_settings_requires_auth(self):
        assert _anonymous_read("/api/settings").status_code == 401

    def test_apikeys_requires_auth(self):
        assert _anonymous_read("/api/keys").status_code == 401

    def test_health_is_public(self):
        response = _anonymous_read("/health")
        assert response.status_code == 200
        body = response.json()
        expected = {"status", "version", "healthyProviders", "totalProviders"}
        if not isinstance(body, dict) or set(body) != expected:
            raise AssertionError("Public heartbeat must have exactly four fields")
        healthy, total = body["healthyProviders"], body["totalProviders"]
        if type(healthy) is not int or type(total) is not int or not 0 <= healthy <= total:
            raise AssertionError("Invalid public provider counts")
        if body["status"] != ("healthy" if healthy else "degraded"):
            raise AssertionError("Unexpected public health status")
        version = body["version"]
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise AssertionError("Unexpected public version format")


class TestLogout:
    def test_logout_invalidates_session(self):
        s = requests.Session()
        s.headers["X-Requested-With"] = "XMLHttpRequest"
        s.post(f"{BASE_URL}/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASS})
        # Confirm session works
        r = s.get(f"{BASE_URL}/api/auth/me")
        assert r.status_code == 200
        # Logout
        s.post(f"{BASE_URL}/api/auth/logout")
        # Should now be rejected
        r = s.get(f"{BASE_URL}/api/auth/me")
        assert r.status_code == 401
