"""StaticFiles with SPA fallback.

The frontend uses real URLs (``/orders``, ``/center``, ``/editor/<id>``).
When the BFF itself serves ``web/dist`` (native deployment / center mode),
a direct hit or refresh must return ``index.html`` instead of a JSON 404.
Missing asset paths (with a file suffix, e.g. ``.js``/``.css``) keep the
normal 404 so a broken build is still visible.
"""

from __future__ import annotations

from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope


class SPAStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            # StaticFiles raises on a missing file rather than returning a
            # 404 response. Client-side routes have no file suffix, so serve
            # the shell; missing assets keep the 404.
            if exc.status_code == 404 and not Path(path).suffix:
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404 and not Path(path).suffix:
            return await super().get_response("index.html", scope)
        return response
