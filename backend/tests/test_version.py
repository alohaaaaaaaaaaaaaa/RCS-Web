"""Keep the API, frontend and locked backend package on the same release."""

import json
import tomllib
from pathlib import Path

from app.main import app


def test_release_versions_match() -> None:
    root = Path(__file__).resolve().parents[2]
    frontend = json.loads((root / "web/package.json").read_text(encoding="utf-8"))
    with (root / "backend/uv.lock").open("rb") as lock:
        packages = tomllib.load(lock)["package"]
    locked = next(package for package in packages if package["name"] == "rcs-web")
    assert app.version == frontend["version"] == locked["version"]
