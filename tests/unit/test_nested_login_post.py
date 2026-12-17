import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("prefix", ["", "/llm-proxy"])
def test_nested_login_post_preserves_mount_method_and_body(prefix):
    outer = FastAPI()
    outer.mount(prefix or "/", app)
    with TestClient(outer, base_url="https://gateway.test") as client:
        body = {"username": "test-nested-login"}
        response = client.post(f"{prefix}/admin/api/auth/login", json=body)
        assert [hop.status_code for hop in response.history] == [307]
        assert response.request.url.path == f"{prefix}/api/auth/login"
        assert response.request.method == "POST"
        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["body", "password"]]
