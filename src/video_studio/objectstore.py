"""S3-compatible object storage for finished job artifacts.

Objects live under tenants/<tenant_id>/jobs/<job_id>/<name>; keys are built only
through object_key(), which enforces the storage.DOWNLOADABLE allowlist, so nothing
outside the known artifact set can be uploaded, linked or bulk-deleted.
"""

import re
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Protocol

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from video_studio.storage import DOWNLOADABLE

_DELETE_BATCH = 1000
_NOT_FOUND = frozenset({"404", "NotFound", "NoSuchBucket", "NoSuchKey"})
_TENANT_PREFIX = re.compile(r"^tenants/([^/]+)/")


def object_key(tenant_id: uuid.UUID, job_id: uuid.UUID, name: str) -> str:
    """Build the object key for a job artifact, rejecting anything not downloadable."""
    if name not in DOWNLOADABLE:
        raise ValueError(f"{name!r} is not a downloadable artifact name")
    return f"tenants/{tenant_id}/jobs/{job_id}/{name}"


def upload_key(tenant_id: uuid.UUID, upload_id: uuid.UUID) -> str:
    """Object key of an uploaded source video. Built from UUIDs only; the user's file name never reaches it."""
    return f"tenants/{uuid.UUID(str(tenant_id))}/uploads/{uuid.UUID(str(upload_id))}/source"


def _check_tenant_prefix(prefix: str) -> None:
    match = _TENANT_PREFIX.match(prefix)
    if match is None:
        raise ValueError(f"prefix {prefix!r} is not scoped under tenants/<uuid>/")
    try:
        uuid.UUID(match.group(1))
    except ValueError:
        raise ValueError(f"prefix {prefix!r} does not contain a tenant uuid") from None


class ObjectStore(Protocol):
    """Storage backend contract for finished job artifacts."""

    def put_file(self, key: str, path: Path, content_type: str) -> None: ...

    def presigned_get(self, key: str, ttl_s: int, filename: str) -> str: ...

    def exists(self, key: str) -> bool: ...

    def get_file(self, key: str, path: Path) -> None: ...

    def delete_prefix(self, prefix: str) -> int: ...


class S3ObjectStore(ObjectStore):
    """boto3-backed store; targets AWS when endpoint_url is None, any S3-compatible endpoint otherwise."""

    def __init__(
        self,
        bucket: str,
        endpoint_url: str | None = None,
        region: str = "us-east-1",
        access_key: str | None = None,
        secret_key: str | None = None,
        client: BaseClient | None = None,
    ) -> None:
        self._bucket = bucket
        self._region = region
        self._aws = endpoint_url is None
        if client is not None:
            self._client = client
        else:
            config = Config(signature_version="s3v4")
            if not self._aws:
                # Self-hosted endpoints have no wildcard DNS for virtual-host style buckets.
                config = Config(signature_version="s3v4", s3={"addressing_style": "path"})
            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                region_name=region,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                config=config,
            )

    def put_file(self, key: str, path: Path, content_type: str) -> None:
        extra: dict[str, str] = {"ContentType": content_type}
        if self._aws:
            # SSE-S3 is an AWS-only feature; S3-compatible servers may reject the header.
            extra["ServerSideEncryption"] = "AES256"
        self._client.upload_file(str(path), self._bucket, key, ExtraArgs=extra)

    @contextmanager
    def open_upload(self, tenant_id: uuid.UUID, upload_id: uuid.UUID, *, expected_size: int) -> Iterator[StreamingBody]:
        """Open a single canonical upload response; caller must verify its pinned digest."""
        if type(expected_size) is not int or expected_size <= 0:
            raise ValueError("invalid expected upload size")
        response = self._client.get_object(Bucket=self._bucket, Key=upload_key(tenant_id, upload_id))
        with closing(response["Body"]) as body:
            if response.get("ContentLength") != expected_size:
                raise ValueError("stored upload size changed")
            yield body

    def get_file(self, key: str, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".download")
        self._client.download_file(self._bucket, key, str(tmp))
        tmp.replace(path)

    def presigned_get(self, key: str, ttl_s: int, filename: str) -> str:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key, "ResponseContentDisposition": f'attachment; filename="{safe}"'},
            ExpiresIn=ttl_s,
        )

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code", "") in _NOT_FOUND:
                return False
            raise
        return True

    def delete_prefix(self, prefix: str) -> int:
        """Delete every object under a tenants/<uuid>/ subtree and return how many were removed."""
        _check_tenant_prefix(prefix)
        pages = self._client.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=prefix)
        # Collect first, then batch: deleting while paginating can truncate the listing.
        keys = [obj["Key"] for page in pages for obj in page.get("Contents", ())]
        deleted = 0
        for start in range(0, len(keys), _DELETE_BATCH):
            batch = [{"Key": key} for key in keys[start : start + _DELETE_BATCH]]
            response = self._client.delete_objects(Bucket=self._bucket, Delete={"Objects": batch, "Quiet": True})
            if response.get("Errors"):
                raise RuntimeError(f"delete_objects failed under {prefix!r}: {response['Errors'][0]}")
            deleted += len(batch)
        return deleted

    def ensure_bucket(self) -> None:
        """Create the bucket if missing; safe to call repeatedly or concurrently."""
        try:
            self._client.head_bucket(Bucket=self._bucket)
            return
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code", "") not in _NOT_FOUND:
                raise
        params: dict[str, object] = {"Bucket": self._bucket}
        if self._region and self._region != "us-east-1":
            # us-east-1 is the implicit default and rejects an explicit LocationConstraint.
            params["CreateBucketConfiguration"] = {"LocationConstraint": self._region}
        try:
            self._client.create_bucket(**params)
        except ClientError as exc:
            # Another process won the create race; the bucket exists either way.
            if exc.response.get("Error", {}).get("Code") != "BucketAlreadyOwnedByYou":
                raise


def from_settings(settings) -> "S3ObjectStore":
    if not settings.s3_bucket:
        raise ValueError("VS_S3_BUCKET is required when VS_STORAGE_BACKEND=s3")
    return S3ObjectStore(
        settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        region=settings.s3_region,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
    )
