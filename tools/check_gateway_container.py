"""Check gateway source, non-root startup and volume reuse in a local image."""

import argparse
import io
import json
import os
import re
import secrets
import subprocess
import tarfile
import time
from contextlib import ExitStack
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"

PROBE = """
import json, os, sqlite3, sys
from pathlib import Path
from urllib.request import urlopen
health = json.load(urlopen("http://127.0.0.1:3000/health", timeout=2))
assert health["status"] in {"healthy", "degraded"} and health["totalProviders"] == 0
with sqlite3.connect("file:/app/data/llmproxy.db?mode=rw", uri=True) as db:
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 0
    if sys.argv[1] == "initial":
        db.execute("CREATE TABLE IF NOT EXISTS fixture_marker (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO fixture_marker VALUES (lower(hex(randomblob(16))))")
    marker_id = db.execute("SELECT id FROM fixture_marker").fetchone()[0]
marker = Path("/app/logs/portable-volume-check")
if sys.argv[1] == "initial":
    marker.write_text(marker_id)
else:
    assert marker.read_text() == marker_id
print(json.dumps([os.getuid(), os.getgid(), health["version"], marker_id]))
"""


def docker(*args, check=True, binary=False, env=None):
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=not binary, timeout=60, env=env
    )
    if check and result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed with exit code {result.returncode}")
    return result


def compare_source(app_dir, data):
    """Compare the Python package without extracting or executing anything in the image."""
    expected = {
        "app/" + path.relative_to(app_dir).as_posix(): path for path in app_dir.rglob("*.py")
    }
    if app_dir.is_symlink() or "app/__version__.py" not in expected:
        raise RuntimeError("Application source checkout unavailable")
    count = len(expected)
    changed = unexpected = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                if member.isdir():
                    continue
                # Use only paths from our checkout. Pop also rejects duplicate members.
                path = expected.pop(member.name, None)
                if path is None or not member.isfile() or path.is_symlink() or not path.is_file():
                    unexpected += 1
                elif archive.extractfile(member).read() != path.read_bytes():
                    changed += 1
    except (tarfile.TarError, OSError):
        raise RuntimeError("Application source comparison failed") from None
    if changed or unexpected or expected:
        raise RuntimeError(
            f"Application source mismatch: {changed} changed, {len(expected)} missing, "
            f"{unexpected} unexpected or unsafe"
        )
    return count


def verify_source(image):
    info = docker(
        "image", "inspect", "-f", '{{.Id}} {{json (index .Config "Volumes")}}', "--", image
    )
    image_id, volumes = info.stdout.strip().split(" ", 1)
    if json.loads(volumes):
        raise RuntimeError("Expected a gateway image without declared volumes")
    # Resolve the tag once. Inspect a stopped, mount-free container before any startup.
    container = docker(
        "create", "--pull=never", "--network=none", "--read-only", "--restart=no", image_id
    ).stdout.strip()
    try:
        data = docker("cp", f"{container}:/app/app", "-", binary=True).stdout
        count = compare_source(APP_DIR, data)
    finally:
        docker("rm", container)
    print(f"Image {image_id} matches all {count} application source files.")
    return image_id


def probe(container, phase):
    deadline = time.monotonic() + 90
    while True:
        result = docker("exec", container, "python", "-c", PROBE, phase, check=False)
        if result.returncode == 0:
            return json.loads(result.stdout)
        running = docker("inspect", "-f", "{{.State.Running}}", container).stdout.strip()
        if running != "true" or time.monotonic() >= deadline:
            raise RuntimeError(f"{phase} startup or volume verification failed")
        time.sleep(0.5)


def check_image(image, uid, gid, *, source_only=False):
    if not __debug__:
        raise RuntimeError("Run the gateway checks with Python assertions enabled")
    image_id = verify_source(image)
    if source_only:
        return
    secret = secrets.token_hex(32)
    volume_names = set()

    with ExitStack() as cleanup:

        def create(*mounts):
            container = docker(
                "create",
                "--pull=never",
                "--network",
                "none",
                "--restart=no",
                "--cpus",
                "2",
                "--memory",
                "2g",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "-e",
                "SECRET_KEY",
                *mounts,
                image_id,
                env={**os.environ, "SECRET_KEY": secret},
            ).stdout.strip()
            cleanup.callback(docker, "rm", "-f", "-v", container)
            info = json.loads(docker("inspect", container).stdout)[0]
            assert info["Image"] == image_id
            assert info["HostConfig"]["NetworkMode"] == "none"
            assert {m["Destination"] for m in info["Mounts"]} == {"/app/data", "/app/logs"}
            assert len(info["Mounts"]) == 2 and all(
                m["Type"] == "volume" and m["RW"] for m in info["Mounts"]
            )
            return container, {m["Name"] for m in info["Mounts"]}

        first, volume_names = create("-v", "/app/data", "-v", "/app/logs")
        docker("start", first)
        initial = probe(first, "initial")
        assert initial[:2] == [uid, gid], "image runtime ownership differs from expected UID/GID"
        version_file = (APP_DIR / "__version__.py").read_text(encoding="utf-8")
        versions = re.findall(r'^__version__ = "([^"]+)"$', version_file, re.MULTILINE)
        if versions != [initial[2]]:
            raise RuntimeError("Gateway health version differs from the source checkout")
        docker("stop", "-t", "15", first)

        # Keep the original stopped until the replacement releases its anonymous volumes.
        replacement, reused = create("--volumes-from", first)
        assert reused == volume_names
        docker("start", replacement)
        assert probe(replacement, "replacement") == initial

    remaining = set(docker("volume", "ls", "-q").stdout.splitlines())
    assert not remaining.intersection(volume_names), "fixture volume cleanup incomplete"
    print(
        f"Image {image_id} passed startup and replacement at {uid}:{gid}. "
        "Volume persistence and cleanup passed."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source-only", action="store_true", help="Skip startup and volume tests")
    parser.add_argument("--uid", type=int, default=640)
    parser.add_argument("--gid", type=int, default=640)
    args = parser.parse_args()
    try:
        check_image(args.image, args.uid, args.gid, source_only=args.source_only)
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
