"""Verify `scripts/build_release.py` exclusion rules stay aligned with `.gitignore` and block local privacy files."""
from __future__ import annotations

from pathlib import Path
import runpy
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_RELEASE = runpy.run_path(str(REPO_ROOT / "scripts" / "build_release.py"))
IS_EXCLUDED = BUILD_RELEASE["_is_excluded_rel_parts"]

PACKAGED_BASES = ("src/cosmos_mcp", "docs", "sandbox", "host_skills", "assets")

PRIVACY_AND_LOCAL_PROBES = (
    "api-auth.json",
    "dot_account_pool.json",
    "ASTRA-GUIDE.local.md",
    "RELAY-LOCAL.md",
    "secrets/example.key",
    "secrets/example.txt",
    "release.log",
    "test.sqlite",
    "test.sqlite3",
    "test.sqlite-wal",
    "test.sqlite-shm",
    "test.sqlite-journal",
    "test.sqlite3-wal",
    "test.sqlite3-shm",
    "test.sqlite3-journal",
    "cookies.sqlite",
    "cookies.sqlite-wal",
    "cookies.sqlite-shm",
    "local.db",
    "local.db-wal",
    "private.key",
    "private.pem",
    "custom.local.md",
    ".Audit_Screenshots/example.png",
    ".env",
    ".env.user",
    ".env.sample",
    ".env.template",
    ".DS_Store",
)

ALLOWED_PROBES = (
    ".env.example",
    "public.txt",
    "README.md",
)


@pytest.mark.parametrize("base", PACKAGED_BASES)
@pytest.mark.parametrize("probe", PRIVACY_AND_LOCAL_PROBES)
def test_privacy_and_local_probes_excluded(base: str, probe: str) -> None:
    rel_parts = Path(f"{base}/{probe}").parts
    assert IS_EXCLUDED(rel_parts), f"Expected ZIP exclusion for {base}/{probe}"


@pytest.mark.parametrize("base", PACKAGED_BASES)
@pytest.mark.parametrize("probe", ALLOWED_PROBES)
def test_legitimate_files_not_excluded(base: str, probe: str) -> None:
    rel_parts = Path(f"{base}/{probe}").parts
    assert not IS_EXCLUDED(rel_parts), f"Legitimate path wrongly excluded: {base}/{probe}"


def test_gitignore_and_zip_exclusion_parity_matrix() -> None:
    matrix_probes = (
        "api-auth.json",
        "dot_account_pool.json",
        "ASTRA-GUIDE.local.md",
        "RELAY-LOCAL.md",
        "secrets/example.key",
        "release.log",
        "test.sqlite",
        "test.sqlite3",
        "test.sqlite-wal",
        "test.sqlite-shm",
        "test.sqlite-journal",
        "test.sqlite3-wal",
        "test.sqlite3-shm",
        "test.sqlite3-journal",
        "private.key",
        "private.pem",
        "secrets/example.txt",
        ".Audit_Screenshots/example.png",
        ".env",
        ".env.user",
        ".env.sample",
        ".env.template",
        ".DS_Store",
        ".env.example",
        "public.txt",
    )
    paths = [f"{base}/{probe}" for base in PACKAGED_BASES for probe in matrix_probes]
    res = subprocess.run(
        ["git", "--no-optional-locks", "check-ignore", "--no-index", "--stdin"],
        cwd=REPO_ROOT,
        input="\n".join(paths) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    ignored = set(res.stdout.splitlines())
    mismatches = [p for p in paths if (p in ignored) != IS_EXCLUDED(Path(p).parts)]
    assert mismatches == [], f"Gitignore vs ZIP exclusion mismatches: {mismatches}"


def test_release_manifest_preserves_required_files() -> None:
    manifest = dict(BUILD_RELEASE["collect_release_manifest"](REPO_ROOT))
    assert ".env.example" in manifest
    assert "SECURITY.md" in manifest
    assert "SECURITY_EN.md" in manifest
    assert "scripts/build_release.py" in manifest
    assert "src/cosmos_mcp/core/tutorials_catalog.py" in manifest
