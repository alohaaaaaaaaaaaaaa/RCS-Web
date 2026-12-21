"""Basemap assets: upload once, dedupe, authenticated read."""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta

from PIL import Image
from sqlalchemy import func, select

from app.adapters.persistence.models import (
    Map,
    MapAsset,
    MapAssetRef,
    MapDraft,
    Site,
)
from app.core.asset_store import get_asset_store
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


class FakeStore:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted: list[str] = []

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self.objects[key] = (data, content_type)

    async def get(self, key: str) -> bytes:
        return self.objects[key][0]

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)


def png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 80), "red").save(buf, format="PNG")
    return buf.getvalue()


async def _login(client) -> dict:
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_basemap_upload_is_deduped_and_authenticated(api, db) -> None:  # noqa: F811
    client, _kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    sites = (await client.get("/api/sites", headers=headers)).json()
    r = await client.post(
        "/api/maps",
        json={"site_id": sites[0]["id"], "code": "ASSET-1", "name": "Asset"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    map_id = r.json()["id"]

    fake = FakeStore()
    from app.main import app
    app.dependency_overrides[get_asset_store] = lambda: fake

    data = png_bytes()
    r = await client.post(
        f"/api/maps/{map_id}/basemap",
        files={"file": ("floor.png", data, "image/png")},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    asset = r.json()
    asset_id = asset["asset_id"]
    assert asset["width"] == 120 and asset["height"] == 80

    # 同一张图再次上传：同一 asset，不重复写对象
    r2 = await client.post(
        f"/api/maps/{map_id}/basemap",
        files={"file": ("copy.png", data, "image/png")},
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["asset_id"] == asset_id
    assert len(fake.objects) == 1

    # 内容必须带鉴权才能读（登录后的 client 带 cookie，先清掉 cookie 才测未认证）
    client.cookies.clear()
    assert (await client.get(f"/api/assets/{asset_id}/content")).status_code == 401
    r = await client.get(f"/api/assets/{asset_id}/content", headers=headers)
    assert r.status_code == 200
    assert r.content == data
    assert r.headers["content-type"].startswith("image/png")

    async with Session() as s:
        assert (await s.execute(select(func.count(MapAsset.id)))).scalar_one() == 1
        refs = (await s.execute(select(func.count(MapAssetRef.id)))).scalar_one()
        assert refs == 1


async def test_gc_deletes_only_unreferenced_old_assets(api, db) -> None:  # noqa: F811
    from app.application.assets.gc import gc_orphan_assets

    _client, _kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        site = (await s.execute(select(Site))).scalars().first()
        m = Map(site_id=site.id, code=f"GC-{uuid.uuid4().hex[:6]}", name="GC")
        s.add(m)
        await s.commit()
        draft = MapDraft(map_id=m.id, revision=1, payload={}, editor_meta={})
        s.add(draft)
        await s.commit()
        old = datetime.now(UTC) - timedelta(days=10)
        orphan = MapAsset(
            sha256="a" * 64,
            mime="image/png",
            width=10,
            height=10,
            size_bytes=10,
            storage_key="old/orphan.png",
            created_at=old,
        )
        kept = MapAsset(
            sha256="b" * 64,
            mime="image/png",
            width=10,
            height=10,
            size_bytes=10,
            storage_key="old/kept.png",
            created_at=old,
        )
        s.add_all([orphan, kept])
        await s.commit()
        s.add(MapAssetRef(asset_id=kept.id, map_id=m.id, draft_id=draft.id, kind="basemap"))
        await s.commit()
        orphan_id, kept_id = orphan.id, kept.id

    fake = FakeStore()
    async with Session() as s:
        assets, deleted = await gc_orphan_assets(s, fake, older_than_hours=24)
    assert deleted == 1
    assert [a.id for a in assets] == [orphan_id]
    assert fake.deleted == ["old/orphan.png"]

    async with Session() as s:
        assert await s.get(MapAsset, orphan_id) is None
        assert await s.get(MapAsset, kept_id) is not None
