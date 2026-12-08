"""压测：万级元素走 BFF 管道（预检/编译/提交/发布到真 kernel + 100 车 100 单）。

用法：
  python scripts/stress_model.py /tmp/stress.json
  python scripts/stress_run.py /tmp/stress.json [--skip-kernel]
"""

import json
import sys
import time
import urllib.error
import urllib.request

BFF = "http://127.0.0.1:8000"
KERNEL = "http://127.0.0.1:18080/v1"


def call(base, method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


def main() -> int:
    skip_kernel = "--skip-kernel" in sys.argv
    model_path = sys.argv[1]
    with open(model_path, encoding="utf-8") as f:
        model = json.load(f)
    print(f"model: {len(model['points'])}P / {len(model['paths'])}E / "
          f"{len(model['vehicles'])}V / {len(model['locations'])}L")

    code, boot = call(BFF, "POST", "/auth/bootstrap", {
        "site_code": "site-001", "admin_username": "admin", "admin_password": "admin123"})
    lc, tok = call(BFF, "POST", "/auth/login", {"username": "admin", "password": "admin123"})
    print(f"[0] login -> {lc} {type(tok).__name__}")
    if lc != 200:
        return 1
    auth = tok["access_token"]  # 注意：call 的 token 参数是原始 JWT 字符串
    sc, sites = call(BFF, "GET", "/sites", None, auth)
    print(f"[0] sites -> {sc} {type(sites).__name__}")
    if sc != 200:
        print("sites body:", sites)
        return 1
    site_id = sites[0]["id"]

    # 1) 建图 + 存草稿（计时）
    t0 = time.time()
    _, m = call(BFF, "POST", "/maps", {"site_id": site_id, "code": f"STR-{int(time.time())}",
                                       "name": "Stress"}, auth)
    t1 = time.time()
    code, draft = call(BFF, "PUT", f"/maps/{m['id']}/draft",
                       {"payload": model, "editor_meta": {}}, auth)
    t2 = time.time()
    print(f"[1] create map {t1-t0:.2f}s; save draft {t2-t1:.2f}s -> {code}")

    # 2) 提交（编译+预检+sha，计时）
    code, ver = call(BFF, "POST", f"/maps/{m['id']}/draft/submit", None, auth)
    t3 = time.time()
    print(f"[2] submit {t3-t2:.2f}s -> {code} rev={ver.get('revision')} "
          f"sha={ver.get('sha256', '')[:12]}")

    if skip_kernel or code != 200:
        return 0 if code == 200 else 1

    # 3) 发布到真 kernel（计时 + 状态轮询）
    code, pub = call(BFF, "POST", f"/versions/{ver['id']}/publish",
                     {"strategy": "static_window"}, auth)
    print(f"[3] publish queued -> {code} {pub}")
    job_id = pub["id"]
    deadline = time.time() + 600
    final = None
    while time.time() < deadline:
        time.sleep(2)
        _, st = call(BFF, "GET", f"/publishes/{job_id}", None, auth)
        if st and st.get("state") in ("ACTIVE", "ROLLED_BACK", "FAILED"):
            final = st
            break
    print(f"[3] publish final -> {final and final.get('state')} "
          f"({time.time()-t3:.2f}s since submit)")
    if not final or final.get("state") != "ACTIVE":
        return 1

    # 4) 100 车上线
    t4 = time.time()
    ok = 0
    for v in model["vehicles"]:
        c, _ = call(KERNEL, "PUT", f"/vehicles/{v['name']}/integrationLevel?newValue=TO_BE_UTILIZED")
        ok += 1 if c == 200 else 0
    print(f"[4] vehicles online {ok}/{len(model['vehicles'])} ({time.time()-t4:.2f}s)")

    # 5) 100 单（BFF 批量；目的地分散到 20 个库位，避免全部挤向同一个点）
    orders = [
        {"intendedVehicle": v["name"],
         "destinations": [{"locationName": f"L-{i % 20:02d}", "operation": "NOP"}]}
        for i, v in enumerate(model["vehicles"])
    ]
    t5 = time.time()
    code, batch = call(BFF, "POST", "/orders/batch",
                       {"batch_key": f"stress-{int(time.time())}", "orders": orders}, auth)
    print(f"[5] batch 100 orders {time.time()-t5:.2f}s -> {code} ok={batch.get('ok_count')}")

    # 6) 完成率轮询
    deadline = time.time() + 600
    finished = 0
    tick = 0
    while time.time() < deadline:
        time.sleep(5)
        tick += 1
        _, kos = call(KERNEL, "GET", "/transportOrders")
        finished = sum(1 for o in kos if o.get("state") == "FINISHED")
        failed = sum(1 for o in kos if o.get("state") in ("FAILED", "UNROUTABLE"))
        if tick % 3 == 0:
            print(f"    finished={finished} failed={failed} total={len(kos)}")
        if finished + failed >= 100:
            break
    print(f"[6] stress result: finished={finished} failed={failed} "
          f"elapsed={time.time()-t5:.1f}s")
    return 0 if finished >= 90 else 1


if __name__ == "__main__":
    raise SystemExit(main())
