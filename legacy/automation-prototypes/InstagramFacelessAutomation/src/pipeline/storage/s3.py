from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Optional

import boto3
from botocore.client import Config


def _client() -> boto3.client:
    region = os.getenv("AWS_REGION", "us-east-1")
    return boto3.client("s3", region_name=region, config=Config(signature_version="s3v4"))


def upload_media(
    file_path: Path,
    bucket: str,
    key: str,
    content_type: Optional[str] = None,
    make_public: bool = True,
) -> str:
    client = _client()
    content_type = content_type or mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    extra_args = {"ContentType": content_type}
    if make_public:
        extra_args["ACL"] = "public-read"
    client.upload_file(
        Filename=str(file_path),
        Bucket=bucket,
        Key=key,
        ExtraArgs=extra_args,
    )
    if make_public:
        return f"https://{bucket}.s3.amazonaws.com/{key}"
    return f"s3://{bucket}/{key}"


def presign_media(bucket: str, key: str, expires: int = 900) -> str:
    client = _client()
    return client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=expires,
    )
