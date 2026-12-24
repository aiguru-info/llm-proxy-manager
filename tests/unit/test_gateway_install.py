"""A developer install should have the same gateway and test dependencies as CI."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


def _requirements(filename: str) -> set[Requirement]:
    entries = (ROOT / filename).read_text(encoding="utf-8").splitlines()
    return {
        Requirement(spec)
        for line in entries
        if (spec := line.partition("#")[0].strip()) and spec != "-r requirements.txt"
    }


def test_gateway_install_matches_container_and_ci():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package = config["project"]
    runtime = set(map(Requirement, package["dependencies"]))
    extra = set(map(Requirement, package["optional-dependencies"]["dev"]))
    assert runtime == _requirements("requirements.txt")
    assert extra == _requirements("requirements-dev.txt")
