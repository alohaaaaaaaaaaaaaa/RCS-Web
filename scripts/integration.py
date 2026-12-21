"""本机隔离环境集成验证。脚本会创建地图并发布一次当前模型，有在途订单时退出。

仅用标准库。运行 python scripts/integration.py，默认访问 http://127.0.0.1:8000/api。
通过 RCS_INTEGRATION_URL 可指定本机 Docker 的 HTTP 入口，例如 http://127.0.0.1:8090/api。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BFF = os.getenv("RCS_INTEGRATION_URL", "http://127.0.0.1:8000/api").rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# 不使用系统代理或跟随重定向，确保认证和写操作都留在指定的本机入口。
http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def main() -> None:
    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?/api", BFF):
        raise ValueError("RCS_INTEGRATION_URL 必须指向本机回环地址的 /api")

    headers = {"Content-Type": "application/json"}

    def call(method: str, path: str, body=None, *, expected=(200,)) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BFF + path, data=data, method=method, headers=headers)
        try:
            with http.open(req, timeout=30) as response:
                code, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            code, raw = error.code, error.read()
        print(f"{method} {path} -> {code}")
        if code not in expected:
            detail = raw[:500].decode(errors="replace") if not path.startswith("/auth/") else ""
            raise RuntimeError(f"{method} {path} 预期 {expected}，收到 {code} {detail}")
        return json.loads(raw) if raw and code == 200 else None

    def require_idle() -> None:
        orders = call("GET", "/kernel/v1/transportOrders")
        terminal = {"FINISHED", "FAILED", "WITHDRAWN", "UNROUTABLE"}
        busy = [o["name"] for o in orders if o.get("state") not in terminal]
        if busy:
            raise RuntimeError(f"存在在途或状态未知的订单，停止验证，未撤单：{busy}")

    def fleet() -> dict[str, tuple[bool, str]]:
        states = {}
        for v in call("GET", "/kernel/v1/vehicles"):
            name, paused, level = v["name"], v["paused"], v["integrationLevel"]
            if not name or name in states or not isinstance(paused, bool) or not level:
                raise RuntimeError(f"车辆状态缺失或名称重复：{name!r}")
            states[name] = (paused, level)
        return states

    # 已初始化的现场拒绝再次引导，继续使用原演示账号登录。
    call("POST", "/auth/bootstrap", {
        "site_code": "site-001", "admin_username": "admin", "admin_password": "admin123",
    }, expected=(200, 403))
    token = call("POST", "/auth/login", {"username": "admin", "password": "admin123"})
    headers["Authorization"] = f"Bearer {token['access_token']}"

    require_idle()
    sites = call("GET", "/sites")
    if not sites:
        raise RuntimeError("没有可用现场")
    model = call("GET", "/kernel/v1/plantModel")
    created = call("POST", "/maps", {
        "site_id": sites[0]["id"], "code": f"INT-{time.time_ns()}", "name": "Integration Map",
    })
    path = f"/maps/{created['id']}/draft"
    draft = call("GET", path)
    old = {"draft_id": draft["id"], "expected_lock_version": draft["lock_version"]}
    saved = call("PUT", path, {**old, "payload": model, "editor_meta": {}})
    if saved["id"] != draft["id"] or saved["lock_version"] <= draft["lock_version"]:
        raise RuntimeError("保存未推进同一草稿的锁版本")

    call("POST", path + "/submit", old, expected=(409,))
    version = call("POST", path + "/submit", {
        "draft_id": saved["id"], "expected_lock_version": saved["lock_version"],
    })

    previous = fleet()
    require_idle()  # 建图期间可能又有订单进入内核
    job = call("POST", f"/versions/{version['id']}/publish", {"strategy": "static_window"})
    if job.get("approval_id"):
        raise RuntimeError(f"本次发布需要人工审批：{job['approval_id']}")

    for _ in range(60):
        time.sleep(2)
        result = call("GET", f"/publishes/{job['id']}")
        if result["state"] in ("ACTIVE", "ROLLED_BACK", "FAILED"):
            break
    else:
        raise RuntimeError(f"等待发布超时，请核对任务 {job['id']}，未重复发布")
    if result["state"] != "ACTIVE" or (result.get("verify_result") or {}).get("ok") is not True:
        raise RuntimeError(f"发布或回读校验未通过：{result}")
    print("ACTIVE, verify_result.ok=true")

    current = fleet()
    if current != previous:
        raise RuntimeError(f"车辆暂停状态或集成等级变化：{previous} -> {current}")
    live = call("GET", "/kernel/v1/plantModel")
    for key in ("points", "paths"):
        if sorted(o["name"] for o in model[key]) != sorted(o["name"] for o in live[key]):
            raise RuntimeError(f"发布前后 {key} 不一致")
    print(f"{len(live['points'])} points / {len(live['paths'])} paths / {len(current)} vehicles")
    print("INTEGRATION PASS")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"INTEGRATION FAIL: {exc}")
