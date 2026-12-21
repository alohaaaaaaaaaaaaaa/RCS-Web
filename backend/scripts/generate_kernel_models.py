"""从官方 OpenAPI v1 规范生成 kernel DTO（pydantic）。

用法（backend 目录下）:
    uv run python scripts/generate_kernel_models.py

输入: vendor/openapi-v1/openapi.yaml（官方 openTCS v7.5.0 文档，CC-BY-4.0，保留出处）
输出: app/adapters/kernel_client/generated_v1.py

kernel 升级到 v8 时：替换 vendor 目录 + 输出文件名，重新生成即可。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT.parent / "vendor" / "openapi-v1" / "openapi.yaml"
OUTPUT = ROOT / "app" / "adapters" / "kernel_client" / "generated_v1.py"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if not INPUT.exists():
        print(f"input not found: {INPUT}", file=sys.stderr)
        return 1
    cmd = [
        "datamodel-codegen",
        "--input", str(INPUT),
        "--input-file-type", "openapi",
        "--output", str(args.output),
        "--disable-timestamp",
        "--openapi-scopes", "paths",
        "--formatters", "builtin",
        "--output-model-type", "pydantic_v2.BaseModel",
        "--target-python-version", "3.12",
        "--use-union-operator",
        "--enum-field-as-literal", "all",
    ]
    print("+", " ".join(cmd))
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
