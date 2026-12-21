"""MinIO/S3-compatible object store for basemap assets."""

from __future__ import annotations

import asyncio
import io
from functools import lru_cache

import urllib3
from minio import Minio

from app.core.config import get_settings


class AssetStoreError(RuntimeError):
    pass


class AssetStore:
    def __init__(self) -> None:
        s = get_settings()
        self._bucket = s.minio_bucket
        http_client = None
        if s.minio_ca_cert:
            http_client = urllib3.PoolManager(
                cert_reqs="CERT_REQUIRED",
                ca_certs=s.minio_ca_cert,
            )
        self._client = Minio(
            s.minio_endpoint,
            access_key=s.minio_access_key,
            secret_key=s.minio_secret_key,
            secure=s.minio_secure,
            region=s.minio_region or None,
            http_client=http_client,
        )
        self._bucket_ready = False
        self._lock = asyncio.Lock()

    async def _ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        async with self._lock:
            if self._bucket_ready:
                return
            try:
                exists = await asyncio.to_thread(self._client.bucket_exists, self._bucket)
                if not exists:
                    await asyncio.to_thread(self._client.make_bucket, self._bucket)
            except Exception as e:
                raise AssetStoreError(f"对象存储不可用: {str(e)[:200]}") from e
            self._bucket_ready = True

    async def ping(self) -> None:
        # Readiness must actually reach the store, without creating a missing bucket.
        if not await asyncio.to_thread(self._client.bucket_exists, self._bucket):
            raise AssetStoreError("底图存储桶不存在")

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await self._ensure_bucket()
        try:
            await asyncio.to_thread(
                self._client.put_object,
                self._bucket,
                key,
                io.BytesIO(data),
                len(data),
                content_type,
            )
        except Exception as e:
            raise AssetStoreError(f"底图上传失败: {str(e)[:200]}") from e

    async def delete(self, key: str) -> None:
        await self._ensure_bucket()
        try:
            await asyncio.to_thread(self._client.remove_object, self._bucket, key)
        except Exception as e:
            raise AssetStoreError(f"底图删除失败: {str(e)[:200]}") from e

    async def get(self, key: str) -> bytes:
        await self._ensure_bucket()
        try:
            response = await asyncio.to_thread(self._client.get_object, self._bucket, key)
            try:
                return await asyncio.to_thread(response.read)
            finally:
                response.close()
                response.release_conn()
        except Exception as e:
            raise AssetStoreError(f"底图读取失败: {str(e)[:200]}") from e


@lru_cache
def get_asset_store() -> AssetStore:
    return AssetStore()
