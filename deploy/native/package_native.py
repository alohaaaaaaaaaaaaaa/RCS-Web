"""Build both native packages from explicit project paths, never an entire working tree."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = (
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "README.en.md",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "backend/.python-version",
    "backend/alembic.ini",
    "backend/alembic/script.py.mako",
    "web/index.html",
    "web/vite.config.ts",
    "web/tsconfig.json",
    "web/package.json",
    "web/pnpm-lock.yaml",
    "web/public/favicon.svg",
    "deploy/native/rcs-web.env.example",
    "deploy/native/rcs-web.service",
    "deploy/native/nginx-site.conf",
    "deploy/native/start.ps1",
    "deploy/native/start.sh",
    "deploy/native/kernel-run.sh",
    "deploy/native/package.sh",
    "deploy/native/package.ps1",
    "deploy/native/package_native.py",
    "deploy/kernel/config/logging.config",
    "deploy/kernel/config/opentcs-kernel.properties",
    "deploy/kernel/seed/Demo-01.xml",
    "deploy/kernel/seed/Empty.xml",
    "deploy/kernel/seed/site-model.sed",
)
SOURCE_TREES = {
    "backend/app": {".py"},
    "backend/scripts": {".py"},
    "backend/alembic": {".py"},
    "web/src": {".vue", ".ts", ".css", ".svg"},
    "web/dist": {".html", ".css", ".js", ".woff2", ".woff", ".svg", ".png", ".ico"},
    "vendor/openapi-v1": {".yaml", ".md"},
}


def copy_file(src: Path, dest: Path, base: Path) -> None:
    if not src.is_file() or src.resolve() != src or not src.is_relative_to(base):
        raise ValueError(f"Expected a regular file inside {base}: {src}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def assemble(stage: Path, kernel: Path | None) -> None:
    if not (ROOT / "web/dist/index.html").is_file():
        raise ValueError("Build the frontend with pnpm build first")
    for relative in FILES:
        copy_file(ROOT / relative, stage / relative, ROOT)
    for folder, extensions in SOURCE_TREES.items():
        for src in (ROOT / folder).rglob("*"):
            if src.suffix in extensions and src.is_file():
                copy_file(src, stage / src.relative_to(ROOT), ROOT)
    if kernel is None:
        return
    kernel = kernel.resolve()
    if not (kernel / "lib").is_dir():
        raise ValueError("KernelDist must contain lib/")
    for src in (kernel / "lib").rglob("*.jar"):
        copy_file(src, stage / "kernel" / src.relative_to(kernel), kernel)
    # Do not ship a running kernel's data, certificate stores or credentials.
    for src in [
        kernel / "config/opentcs-kernel-defaults-baseline.properties",
        *kernel.glob("LICENSE*"),
        *kernel.glob("NOTICE*"),
    ]:
        if src.is_file():
            copy_file(src, stage / "kernel" / src.relative_to(kernel), kernel)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Override the version from web/package.json")
    parser.add_argument("--platform", choices=["win-x64", "linux-x64"], required=True)
    parser.add_argument("--kernel-dist", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    version = args.version
    if version is None:
        metadata = json.loads((ROOT / "web/package.json").read_text(encoding="utf-8"))
        version = metadata.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version):
        parser.error("Invalid version")
    name = "rcs-web-" + version
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / name
        assemble(stage, args.kernel_dist)
        fmt = "zip" if args.platform == "win-x64" else "gztar"
        base = args.output / f"{name}-{args.platform}"
        print(shutil.make_archive(str(base), fmt, root_dir=tmp, base_dir=name))


if __name__ == "__main__":
    main()
