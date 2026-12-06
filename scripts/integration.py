"""M1 集成验证：BFF 全链路（引导→登录→建图→草稿→提交→发布→内核核验）。

仅标准库。运行（Windows 侧）: python scripts/integration.py
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BFF = "http://127.0.0.1:8000/api"
KERNEL = "http://127.0.0.1:18080/v1"


def call(base: str, method: str, path: str, body=None, headers=None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()) if e.read else None


def main() -> int:
    # 首次安装：bootstrap 创建管理员；已初始化则返回 403（视为正常）
    code, boot = call(BFF, "POST", "/auth/bootstrap", {
        "site_code": "site-001",
        "admin_username": "admin",
        "admin_password": "admin123",
    })
    print(f"[1] bootstrap -> {code} (403=系统已初始化)")
    if code not in (200, 403):
        return 1

    code, tok = call(BFF, "POST", "/auth/login", {"username": "admin", "password": "admin123"})
    print(f"[2] login -> {code}")
    if code != 200:
        return 1
    auth = {"Authorization": f"Bearer {tok['access_token']}"}

    code, sites = call(BFF, "GET", "/sites", None, auth)
    if code != 200 or not sites:
        print(f"[2.1] sites -> {code} {sites}")
        return 1
    site_id = sites[0]["id"]

    code, model = call(KERNEL, "GET", "/plantModel")
    print(f"[3] kernel model -> {code} {model['points'].__len__()} points / "
          f"{len(model['paths'])} paths")

    # 3.5) 清理在途订单：遗留的 DISPATCHABLE/BEING_PROCESSED 会阻塞发布静默窗口
    code, orders = call(KERNEL, "GET", "/transportOrders")
    stale = [o["name"] for o in orders if o.get("state") in ("DISPATCHABLE", "BEING_PROCESSED")]
    for name in stale:
        call(KERNEL, "POST", f"/transportOrders/{name}/withdrawal")
    if stale:
        print(f"[3.5] withdrew {len(stale)} stale order(s)")

    code, m = call(BFF, "POST", "/maps", {
        "site_id": site_id, "code": f"INT-{int(time.time())}", "name": "Integration Map",
    }, auth)
    print(f"[4] create map -> {code} {m}")
    map_id = m["id"]

    code, draft = call(BFF, "PUT", f"/maps/{map_id}/draft",
                       {"payload": model, "editor_meta": {}}, auth)
    print(f"[5] save draft -> {code} rev={draft.get('revision')}")

    code, ver = call(BFF, "POST", f"/maps/{map_id}/draft/submit", None, auth)
    print(f"[6] submit -> {code} {ver}")
    version_id = ver["id"]

    code, pub = call(BFF, "POST", f"/versions/{version_id}/publish",
                     {"strategy": "static_window"}, auth)
    print(f"[7] publish -> {code} {pub}")
    job_id = pub["id"]

    final = None
    for _ in range(60):
        time.sleep(2)
        code, st = call(BFF, "GET", f"/publishes/{job_id}", None, auth)
        if st.get("state") in ("ACTIVE", "ROLLED_BACK", "FAILED"):
            final = st
            break
        print(f"    ... {st.get('state')}")
    if final is None:
        print("TIMEOUT waiting publish")
        return 1
    print(f"[8] publish final -> {final['state']} error={final.get('error')}")
    if final["state"] != "ACTIVE":
        return 1

    code, now = call(KERNEL, "GET", "/plantModel")
    same = len(now["points"]) == len(model["points"]) and len(now["paths"]) == len(model["paths"])
    print(f"[9] kernel model after publish -> {len(now['points'])} points / "
          f"{len(now['paths'])} paths, consistent={same}")
    print("INTEGRATION PASS" if same else "INTEGRATION FAIL")
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
