"""Exercise a locally built gateway image through nginx against a private PostgreSQL 16."""

import argparse
import json
import secrets
import signal
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parent
READY_CHECK = (
    "from urllib.request import urlopen; "
    "assert urlopen('http://127.0.0.1:3000/health',timeout=2).status == 200"
)


def docker(*args, stdin=None, required=True):
    result = subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, timeout=60
    )
    if required and result.returncode:
        # Arguments to create include synthetic credentials. Keep them out of failures.
        raise RuntimeError(f"Docker {args[0]} failed ({result.returncode}): {result.stderr[-400:]}")
    return result


def state(container):
    return json.loads(docker("inspect", "-f", "{{json .State}}", container).stdout)


def ip(container):
    return docker(
        "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container
    ).stdout.strip()


def wait_ready(container, command, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = state(container)
        if not current["Running"]:
            raise RuntimeError(f"fixture stopped before readiness (exit {current['ExitCode']})")
        if docker("exec", container, *command, required=False).returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("fixture did not become ready within the timeout")


def run(image, postgres, nginx, soak_seconds, shared_settings):
    network = "gateway-qa-" + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory() as temp, ExitStack() as cleanup:
        temp = Path(temp)
        cert = temp / "cert.pem"
        key = temp / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=gateway-check",
                "-addext",
                "subjectAltName=DNS:gateway-check",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        cert.chmod(0o644)
        docker("network", "create", "--internal", network)
        cleanup.callback(docker, "network", "rm", network)

        def create(alias, service_image, options=(), command=()):
            container = docker(
                "create",
                "--pull",
                "never",
                "--restart=no",
                "--network",
                network,
                "--network-alias",
                alias,
                "--label",
                "llmproxy.replica-check=" + network,
                *options,
                service_image,
                *command,
            ).stdout.strip()
            cleanup.callback(docker, "rm", "-f", "-v", container, required=False)
            return container

        password = secrets.token_hex(24)
        secret = secrets.token_hex(32)
        pg = create(
            "pg",
            postgres,
            [
                "--tmpfs",
                "/var/lib/postgresql/data:rw,size=1g",
                "-e",
                "POSTGRES_PASSWORD=" + password,
            ],
        )
        docker("start", pg)
        wait_ready(pg, ["pg_isready", "-h", "127.0.0.1", "-q"], 40)

        def create_gateway(alias):
            return create(
                alias,
                image,
                [
                    *(
                        [
                            "-e",
                            "LLM_PROXY_SHARED_POSTGRES_SETTINGS=true",
                            "-e",
                            "CLUSTER_ENABLED=false",
                        ]
                        if shared_settings
                        else []
                    ),
                    "--cpus",
                    "2",
                    "--memory",
                    "2g",
                    "-e",
                    "CLUSTER_NODE_ID=" + alias,
                    "-e",
                    "DATABASE_URL=postgresql+asyncpg://postgres:" + password + "@pg/postgres",
                    "-e",
                    "SECRET_KEY=" + secret,
                ],
            )

        def start_gateway(container):
            docker("start", container)
            wait_ready(container, ["python", "-c", READY_CHECK], 90)

        first = create_gateway("replica-a")
        second = create_gateway("replica-b")
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(start_gateway, [first, second]))
        print("Concurrent first boot passed", flush=True)

        lb = create(
            "gateway-check",
            nginx,
            [
                "-v",
                f"{HERE / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
                "-v",
                f"{cert}:/qa/cert.pem:ro",
                "-v",
                f"{key}:/qa/key.pem:ro",
            ],
        )
        docker("start", lb)
        client = create(
            "client",
            image,
            ["--entrypoint", "sleep", "-v", f"{cert}:/qa/cert.pem:ro"],
            [str(soak_seconds + 600)],
        )
        docker("start", client)

        def probe(phase):
            options = ["--check-settings"] if shared_settings else []
            result = docker(
                "exec",
                "-i",
                client,
                "python",
                "-",
                phase,
                *options,
                stdin=(HERE / "probe.py").read_text(),
            )
            print(result.stdout.strip(), flush=True)

        probe("create")
        old_ip = ip(first)
        docker("stop", "-t", "8", first)
        probe("failover")
        # Occupy the vacated address so a cached nginx upstream cannot pass the test by accident.
        docker("rm", "-v", first)
        spare = create("spare", image, ["--entrypoint", "sleep"], [str(soak_seconds + 600)])
        docker("start", spare)
        replacement = create_gateway("replica-a")
        start_gateway(replacement)
        assert ip(replacement) != old_ip, "fixture requires a new backend IP"
        probe("rejoined")
        print("DNS discovery and session continuity passed after container replacement", flush=True)
        if shared_settings:
            # Direct fixture cleanup simulates deletion of an operator override.
            docker(
                "exec",
                pg,
                "psql",
                "-U",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "DELETE FROM system_settings WHERE key='cot_max_iterations'",
            )
            probe("defaults")
        if soak_seconds:
            deadline = time.monotonic() + soak_seconds
            while time.monotonic() < deadline:
                time.sleep(min(60, max(0, deadline - time.monotonic())))
                probe("soak")
                connections = docker(
                    "exec",
                    pg,
                    "psql",
                    "-U",
                    "postgres",
                    "-Atc",
                    "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()"
                    " AND pid <> pg_backend_pid()",
                ).stdout.strip()
                print(f"PostgreSQL client connections: {int(connections)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Locally built gateway image under test")
    parser.add_argument("--postgres", default="postgres:16")
    parser.add_argument("--nginx", default="nginx:1.27-alpine")
    parser.add_argument(
        "--soak-seconds",
        type=int,
        default=0,
        help="Sample both replicas every minute after replacement",
    )
    parser.add_argument(
        "--shared-settings",
        action="store_true",
        help="Exercise the opt-in shared settings authority",
    )
    args = parser.parse_args()
    if args.soak_seconds < 0:
        parser.error("--soak-seconds must be nonnegative")

    def stop_on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop_on_signal)
    run(args.image, args.postgres, args.nginx, args.soak_seconds, args.shared_settings)
