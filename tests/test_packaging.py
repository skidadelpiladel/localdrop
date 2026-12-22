"""Packaging guarantees: package resources, metadata and entry points."""

from __future__ import annotations

import re
import subprocess
import sys
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path

import pytest

from localdrop import __version__
from localdrop.main import STATIC_DIR

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_ASSETS = ("index.html", "css/app.css", "js/app.js", "favicon.svg")


@pytest.mark.parametrize("relative", STATIC_ASSETS)
def test_static_assets_are_packaged_resources(relative: str) -> None:
    resource = files("localdrop").joinpath("static", *relative.split("/"))
    assert resource.is_file()
    assert resource.read_text(encoding="utf-8").strip()


def test_static_dir_resolves_inside_the_package() -> None:
    expected = Path(str(files("localdrop").joinpath("static"))).resolve()
    assert STATIC_DIR.resolve() == expected
    assert (STATIC_DIR / "index.html").is_file()


def test_distribution_metadata_matches_package_version() -> None:
    assert version("localdrop") == __version__


def test_module_entry_point_runs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "localdrop", "--version"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"LocalDrop {__version__}"


def test_pyproject_entry_point_uses_localdrop() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'localdrop = "localdrop.__main__:main"' in text
    assert "app.__main__" not in text


def test_no_legacy_app_package_imports() -> None:
    pattern = re.compile(r"^\s*(?:from|import)\s+app(?:\.|\s|$)", re.MULTILINE)
    offenders: list[str] = []
    for folder in ("localdrop", "tests", "scripts"):
        for path in sorted((REPO_ROOT / folder).rglob("*.py")):
            if pattern.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == []
