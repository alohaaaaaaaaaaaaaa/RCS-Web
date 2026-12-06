"""Create the private assets bucket and a least-privilege application user."""

from __future__ import annotations

import contextlib
import os
import time

import urllib3
from minio import Minio, MinioAdmin
from minio.credentials import StaticProvider

ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
ROOT_USER = os.getenv("MINIO_ROOT_USER", "rcs-minio")
ROOT_PASSWORD = os.getenv("MINIO_ROOT_PASSWORD", "rcs-minio-secret")
APP_USER = os.getenv("MINIO_APP_USER", "rcs-app")
APP_PASSWORD = os.getenv("MINIO_APP_PASSWORD", "rcs-app-secret")
BUCKET = os.getenv("MINIO_BUCKET", "rcs-assets")
SECURE = os.getenv("MINIO_SECURE", "false").lower() == "true"
CA_CERT = os.getenv("MINIO_CA_CERT", "")
POLICY = "rcs-assets-rw"


def http_client():
    if not CA_CERT:
        return None
    return urllib3.PoolManager(cert_reqs="CERT_REQUIRED", ca_certs=CA_CERT)


def make_client() -> Minio:
    return Minio(
        ENDPOINT,
        access_key=ROOT_USER,
        secret_key=ROOT_PASSWORD,
        secure=SECURE,
        http_client=http_client(),
    )


def main() -> None:
    client = make_client()
    for attempt in range(60):
        try:
            if not client.bucket_exists(BUCKET):
                client.make_bucket(BUCKET)
            break
        except Exception as e:  # noqa: BLE001
            if attempt == 59:
                raise
            print(f"waiting for minio: {e}", flush=True)
            time.sleep(2)

    admin = MinioAdmin(
        endpoint=ENDPOINT,
        credentials=StaticProvider(ROOT_USER, ROOT_PASSWORD),
        secure=SECURE,
        http_client=http_client(),
    )
    try:
        admin.user_info(APP_USER)
    except Exception:  # noqa: BLE001
        admin.user_add(APP_USER, APP_PASSWORD)

    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": [
                    "s3:GetBucketLocation",
                    "s3:ListBucket",
                    "s3:ListBucketMultipartUploads",
                ],
                "Resource": [f"arn:aws:s3:::{BUCKET}"],
            },
            {
                "Effect": "Allow",
                "Action": [
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                    "s3:AbortMultipartUpload",
                    "s3:ListMultipartUploadParts",
                ],
                "Resource": [f"arn:aws:s3:::{BUCKET}/*"],
            },
        ],
    }
    with contextlib.suppress(Exception):
        admin.policy_info(POLICY)
        admin.policy_remove(POLICY)
    admin.policy_add(POLICY, policy=policy)
    admin.policy_set(POLICY, user=APP_USER)
    print(f"minio init ok: bucket={BUCKET} app_user={APP_USER}", flush=True)


if __name__ == "__main__":
    main()
