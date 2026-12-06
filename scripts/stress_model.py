"""压测模型生成器：网格厂区（万级元素 + 100 车）。

60x80 网格：4800 点 + ~9460 双向路径 + 100 loopback 车 + 20 库位。
输出 JSON 到 stdout 或文件。
"""

import json
import sys

ROWS, COLS = 60, 80
SPACING = 2000
VEHICLES = 100
LOCATIONS = 20


def build() -> dict:
    points = []
    for r in range(ROWS):
        for c in range(COLS):
            points.append(
                {
                    "name": f"P-{r}-{c}",
                    "position": {"x": c * SPACING, "y": r * SPACING},
                    "type": "HALT_POSITION",
                }
            )

    paths = []
    for r in range(ROWS):
        for c in range(COLS):
            if c + 1 < COLS:
                paths.append(
                    {
                        "name": f"H-{r}-{c}-{c+1}",
                        "srcPointName": f"P-{r}-{c}",
                        "destPointName": f"P-{r}-{c+1}",
                        "length": SPACING,
                        "maxVelocity": 1000,
                        "maxReverseVelocity": 1000,
                    }
                )
                paths.append(
                    {
                        "name": f"H-{r}-{c+1}-{c}",
                        "srcPointName": f"P-{r}-{c+1}",
                        "destPointName": f"P-{r}-{c}",
                        "length": SPACING,
                        "maxVelocity": 1000,
                        "maxReverseVelocity": 1000,
                    }
                )
            if r + 1 < ROWS:
                paths.append(
                    {
                        "name": f"V-{r}-{c}-{r+1}",
                        "srcPointName": f"P-{r}-{c}",
                        "destPointName": f"P-{r+1}-{c}",
                        "length": SPACING,
                        "maxVelocity": 1000,
                        "maxReverseVelocity": 1000,
                    }
                )
                paths.append(
                    {
                        "name": f"V-{r+1}-{c}-{r}",
                        "srcPointName": f"P-{r+1}-{c}",
                        "destPointName": f"P-{r}-{c}",
                        "length": SPACING,
                        "maxVelocity": 1000,
                        "maxReverseVelocity": 1000,
                    }
                )

    vehicles = []
    for i in range(VEHICLES):
        r = (i * 7) % ROWS
        c = (i * 13) % COLS
        vehicles.append(
            {
                "name": f"V-{i:03d}",
                "envelopeKey": None,
                "properties": [
                    {"key": "loopback:initialPosition", "value": f"P-{r}-{c}"},
                    {"key": "loopback:loadOperation", "value": "Load cargo"},
                    {"key": "loopback:unloadOperation", "value": "Unload cargo"},
                    # 压测加速：默认每步 5000ms → 500ms（官方 loopback 属性）
                    {"key": "loopback:operatingTime", "value": "500"},
                    {"key": "loopback:acceleration", "value": "5000"},
                    {"key": "loopback:deceleration", "value": "5000"},
                ],
            }
        )

    location_types = [{"name": "Transfer", "allowedOperations": ["NOP"]}]
    locations = []
    for i in range(LOCATIONS):
        r = (i * 3) % ROWS
        c = (i * 5) % COLS
        locations.append(
            {
                "name": f"L-{i:02d}",
                "typeName": "Transfer",
                "position": {"x": c * SPACING, "y": r * SPACING},
                "links": [{"pointName": f"P-{r}-{c}"}],
            }
        )

    return {
        "name": "StressGrid",
        "points": points,
        "paths": paths,
        "locationTypes": location_types,
        "locations": locations,
        "blocks": [],
        "vehicles": vehicles,
        "properties": [],
    }


def main() -> int:
    model = build()
    print(
        f"points={len(model['points'])} paths={len(model['paths'])} "
        f"vehicles={len(model['vehicles'])} locations={len(model['locations'])}",
        file=sys.stderr,
    )
    if len(sys.argv) > 1:
        with open(sys.argv[1], "w", encoding="utf-8") as f:
            json.dump(model, f, ensure_ascii=False)
        print(f"written to {sys.argv[1]}", file=sys.stderr)
    else:
        json.dump(model, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
