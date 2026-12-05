"""Run inside a disposable client container on the replica fixture network."""

import http.cookiejar
import json
import secrets
import ssl
import sys
import time
import urllib.request
from pathlib import Path

BASE = "https://gateway-check:8443/llm-proxy2/"
COOKIE_FILE = "/tmp/replica-check.cookies"


def main(phase, check_settings):
    jar = http.cookiejar.MozillaCookieJar(COOKIE_FILE)
    if Path(COOKIE_FILE).exists():
        jar.load(ignore_discard=True)
    context = ssl.create_default_context(cafile="/qa/cert.pem")
    client = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPCookieProcessor(jar),
    )

    def request(route, body=None, method=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            BASE + route,
            method=method,
            data=data,
            headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        with client.open(req, timeout=8) as response:
            upstream = response.headers["X-Fixture-Upstream"].split(", ")[-1]
            return json.load(response), upstream

    if phase == "create":
        # The empty fixture database bootstraps the documented admin login.
        admin, _ = request("api/auth/login", {"username": "admin", "password": "admin"})
        assert admin["role"] == "admin"
        jar.save(ignore_discard=True)
        member, _ = request(
            "api/users",
            {"username": "fixture-member", "password": secrets.token_hex(20), "role": "user"},
        )
        assert member["username"] == "fixture-member"

        if check_settings:
            result, _ = request("api/settings", {"cot_max_iterations": 3}, method="PUT")
            assert "cot_max_iterations" in result["saved"]

    expected = 1 if phase == "failover" else 2
    routes = ["api/auth/me", "api/users"]
    if check_settings:
        routes.append("api/settings")
    for route in routes:
        backends = set()
        deadline = time.monotonic() + (45 if phase == "rejoined" else 5)
        while True:
            for _ in range(8):
                body, upstream = request(route)
                if route == "api/auth/me":
                    assert body["username"] == "admin"
                elif route == "api/settings":
                    expected_setting = 1 if phase in ("defaults", "soak") else 3
                    assert body["cot_max_iterations"] == expected_setting, (phase, upstream)
                else:
                    assert any(user["username"] == "fixture-member" for user in body)
                backends.add(upstream)
            if len(backends) >= expected or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        assert len(backends) == expected, (phase, route, len(backends), expected)
    print(f"{phase}: authenticated requests and shared row verified on {expected} backend(s)")


if __name__ == "__main__":
    main(sys.argv[1], "--check-settings" in sys.argv[2:])
