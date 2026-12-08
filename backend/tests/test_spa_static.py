"""SPA fallback for BFF-hosted frontend."""

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.exceptions import HTTPException

from app.core.config import Settings
from app.core.spa_static import SPAStaticFiles
from app.main import create_app


async def test_spa_fallback_serves_index_for_client_routes(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>INDEX</html>", encoding="utf-8")
    (tmp_path / "app.js").write_text("console.log(1)", encoding="utf-8")
    files = SPAStaticFiles(directory=str(tmp_path), html=True)
    scope = {"type": "http", "method": "GET", "path": "/orders", "headers": []}

    response = await files.get_response("orders", scope)

    assert response.status_code == 200
    assert str(getattr(response, "path", "")).endswith("index.html")


async def test_spa_fallback_keeps_missing_asset_404(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>INDEX</html>", encoding="utf-8")
    files = SPAStaticFiles(directory=str(tmp_path), html=True)
    scope = {"type": "http", "method": "GET", "path": "/assets/missing.js", "headers": []}

    with pytest.raises(HTTPException) as exc:
        await files.get_response("assets/missing.js", scope)
    assert exc.value.status_code == 404


async def test_create_app_serves_deep_link_from_static_dist(monkeypatch, tmp_path) -> None:
    (tmp_path / "index.html").write_text("<html>APP SHELL</html>", encoding="utf-8")
    monkeypatch.setattr(
        "app.main.settings",
        Settings(
            mode="center",
            serve_static=True,
            web_dist=str(tmp_path),
            secret_key="x" * 32,
        ),
    )
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/center")
        assert response.status_code == 200
        assert "APP SHELL" in response.text

        missing = await client.get("/assets/missing.js")
        assert missing.status_code == 404
