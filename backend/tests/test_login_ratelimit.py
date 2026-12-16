"""登录失败限速：同一来源+用户名 60 秒内最多 5 次失败。"""

from __future__ import annotations

from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def test_login_rate_limit(api, db) -> None:  # noqa: F811
    client, _ = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    for _ in range(5):
        r = await client.post(
            "/api/auth/login", json={"username": "ghost", "password": "wrong"}
        )
        assert r.status_code == 401, r.text
    r = await client.post(
        "/api/auth/login", json={"username": "ghost", "password": "wrong"}
    )
    assert r.status_code == 429, r.text
    # 限速按用户名隔离：别的用户名不受影响（即使密码也错，也只是 401）
    r = await client.post(
        "/api/auth/login", json={"username": "other", "password": "wrong"}
    )
    assert r.status_code == 401, r.text
