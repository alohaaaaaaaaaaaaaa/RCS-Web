"""FastAPI 依赖：内核网关（每请求一个实例，请求结束自动关闭）。

为什么（评审 §二）：此前各端点直接 `HttpKernelGateway()` →
无法在 API 级测试里注入假内核、生命周期散落各处。
测试中可用 `app.dependency_overrides[get_gateway] = ...` 注入 FakeKernel。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.kernel_client.http import HttpKernelGateway


async def get_gateway() -> AsyncIterator[KernelGateway]:
    gateway = HttpKernelGateway()
    try:
        yield gateway
    finally:
        await gateway.aclose()


GatewayDep = Annotated[KernelGateway, Depends(get_gateway)]
