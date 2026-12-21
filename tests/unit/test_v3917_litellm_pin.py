"""Keep LiteLLM upgrades deliberate and verify the installed library contract."""

from __future__ import annotations

from pathlib import Path


def test_litellm_release_matches_qualified_version():
    from importlib.metadata import version

    expected = "1.108.33"
    lines = Path("requirements.txt").read_text().splitlines()
    assert [line for line in lines if line.startswith("litellm")] == [f"litellm=={expected}"]
    assert version("litellm") == expected


def test_pin_rationale_documented():
    """The requirements.txt comment must explain WHY the ceiling moved
    — so the next person doesn't have to re-derive the eval."""
    req = Path("requirements.txt").read_text()
    # v4.4.30 rationale: the 3 GHSA IDs being addressed
    assert "GHSA-46cm-pfwv-cgf8" in req  # SSTI in /completions
    assert "GHSA-gppg-gqw8-wh9g" in req  # RCE via unsafe eval
    assert "GHSA-jjhc-v7c2-5hh6" in req  # OIDC cache key collision


def _litellm_attrs_in_clean_interpreter() -> set[str]:
    """Import litellm in a SUBPROCESS so the check sees the real
    installed library, not the lightweight stub other unit tests
    inject into ``sys.modules['litellm']`` for speed. Returns the set
    of attribute names we care about that are present."""
    import subprocess
    import sys

    probe = (
        "import litellm, json; "
        "names=['acompletion','completion','AuthenticationError',"
        "'RateLimitError','APIConnectionError','Timeout',"
        "'InternalServerError']; "
        "print(json.dumps([n for n in names if hasattr(litellm, n)]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, f"litellm probe failed: {out.stderr[:500]}"
    import json as _json

    return set(_json.loads(out.stdout.strip()))


def test_litellm_core_call_symbols_present():
    """Smoke: the real installed litellm exposes acompletion/completion
    — our core call sites (app/routing/retry.py et al.). Run in a clean
    subprocess so suite-level litellm stubbing can't mask a real removal."""
    present = _litellm_attrs_in_clean_interpreter()
    assert "acompletion" in present
    assert "completion" in present


def test_litellm_exception_classes_present():
    """circuit_breaker.py + fallback.py match on litellm exception class
    names. Confirm the classes still exist so the error taxonomy keeps
    working. Clean-subprocess check (see helper)."""
    present = _litellm_attrs_in_clean_interpreter()
    for exc_name in (
        "AuthenticationError",
        "RateLimitError",
        "APIConnectionError",
        "Timeout",
        "InternalServerError",
    ):
        assert exc_name in present, f"litellm.{exc_name} missing"
