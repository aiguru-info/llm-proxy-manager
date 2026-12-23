"""The package check must spot stale source even if a restart repeats the same version."""

import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from tools import check_gateway_container as gateway


def package(*entries):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, content in entries:
            item = tarfile.TarInfo(name)
            if content is None:
                item.type = tarfile.SYMTYPE
                item.linkname = "app/__version__.py"
                archive.addfile(item)
            else:
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))
    return data.getvalue()


VERSION = ("app/__version__.py", b'__version__ = "v2"')
MODULE = ("app/sub/module.py", b"ok")


@pytest.fixture
def source(tmp_path):
    for name, content in (VERSION, MODULE):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
    return tmp_path / "app"


def test_content_matches_independently_of_order(source):
    assert gateway.compare_source(source, package(MODULE, VERSION)) == 2


@pytest.mark.parametrize(
    "entries",
    [
        (("app/__version__.py", b'__version__ = "v1"'), MODULE),
        (VERSION, ("app/sub/module.py", b"no")),
        (VERSION,),
        (VERSION, MODULE, ("app/extra.py", b"fixture-only")),
        (VERSION, MODULE, MODULE),
        (VERSION, ("app/sub/module.py", None)),
        (VERSION, MODULE, ("app/../other.py", b"fixture-only")),
        (VERSION, MODULE, ("/app/other.py", b"fixture-only")),
        (VERSION, MODULE, ("app/sub/module.pyc", b"fixture-only")),
    ],
)
def test_rejects_stale_missing_or_unsafe_members_without_printing_them(source, entries):
    with pytest.raises(RuntimeError, match="source") as caught:
        gateway.compare_source(source, package(*entries))
    assert "fixture-only" not in str(caught.value)
    assert ".py" not in str(caught.value)


def test_empty_reference_or_damaged_copy_cannot_pass(tmp_path, source):
    with pytest.raises(RuntimeError, match="source"):
        gateway.compare_source(tmp_path / "missing", package())
    with pytest.raises(RuntimeError, match="source"):
        gateway.compare_source(source, b"broken archive")


@pytest.mark.parametrize("stale", [False, True])
def test_verify_pinned_image_before_start_and_remove_only_fixture(monkeypatch, source, stale):
    calls = []
    image_id = "sha256:" + "d" * 64
    fixture = "c" * 64

    def fake_docker(*args, **kwargs):
        calls.append(args)
        if args[0] == "image":
            return SimpleNamespace(stdout=image_id + " null\n")
        if args[0] == "create":
            assert args[-1] == image_id
            assert {"--network=none", "--read-only", "--pull=never"} <= set(args)
            return SimpleNamespace(stdout=fixture + "\n")
        if args[0] == "cp":
            assert args == ("cp", f"{fixture}:/app/app", "-")
            assert kwargs["binary"]
            return SimpleNamespace(stdout=package(VERSION) if stale else package(VERSION, MODULE))
        assert args == ("rm", fixture)

    monkeypatch.setattr(gateway, "docker", fake_docker)
    monkeypatch.setattr(gateway, "APP_DIR", source)
    if stale:
        with pytest.raises(RuntimeError, match="source"):
            gateway.check_image("local:tag", 640, 640)
    else:
        gateway.check_image("local:tag", 640, 640, source_only=True)
    assert [call[0] for call in calls] == ["image", "create", "cp", "rm"]


def test_reject_declared_volumes_before_create(monkeypatch):
    def inspect(*args):
        assert args[0] == "image"
        return SimpleNamespace(stdout="sha256:" + "d" * 64 + ' {"/app":{}}\n')

    monkeypatch.setattr(gateway, "docker", inspect)
    with pytest.raises(RuntimeError, match="volumes"):
        gateway.check_image("local:tag", 640, 640, source_only=True)


@pytest.mark.parametrize("reported", ["v1", "v2"])
def test_startup_requires_checkout_version_and_pins_replacement(monkeypatch, source, reported):
    image_id = "sha256:" + "d" * 64
    created, removed, keys = [], [], []
    mounts = [
        {"Type": "volume", "Destination": "/app/" + d, "Name": d, "RW": True}
        for d in ("data", "logs")
    ]
    info = {"Image": image_id, "HostConfig": {"NetworkMode": "none"}, "Mounts": mounts}

    def fake_docker(*args, **kwargs):
        if args[0] == "create":
            assert args[-1] == image_id
            keys.append(kwargs["env"]["SECRET_KEY"])
            assert keys[-1] and keys[-1] not in " ".join(args)
            created.append(str(len(created)))
            return SimpleNamespace(stdout=created[-1])
        if args[0] == "inspect":
            return SimpleNamespace(stdout=json.dumps([info]))
        if args[0] == "rm":
            removed.append(args[-1])
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(gateway, "APP_DIR", source)
    monkeypatch.setattr(gateway, "verify_source", lambda _: image_id)
    monkeypatch.setattr(gateway, "docker", fake_docker)
    monkeypatch.setattr(gateway, "probe", lambda *_: [640, 640, reported, "marker"])
    if reported == "v1":
        with pytest.raises(RuntimeError, match="health version"):
            gateway.check_image("local:tag", 640, 640)
        assert len(created) == 1
    else:
        gateway.check_image("local:tag", 640, 640)
        assert len(created) == 2 and keys[0] == keys[1]
    assert created == removed[::-1]
