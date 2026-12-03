"""S3 client and presigned URLs for the API process (LocalStack locally, S3 in AWS).

Credentials come from the usual AWS_* environment (LocalStack accepts "test"/"test").
"""
from __future__ import annotations

import os
from typing import Any

from corpus.common.config import Settings, settings as default_settings

_CLIENTS: dict[str, Any] = {}


def s3_client(cfg: Settings | None = None, *, public: bool = False):
    """`public=True`: the client that PRESIGNS (cfg.aws_public_endpoint when set, the address a browser uses);
    otherwise the one that makes real S3 calls from this process (cfg.aws_endpoint)."""
    cfg = cfg or default_settings()
    endpoint = (cfg.aws_public_endpoint or cfg.aws_endpoint) if public else cfg.aws_endpoint
    c = _CLIENTS.get(endpoint)
    if c is None:
        import boto3
        from botocore.config import Config
        c = boto3.client(
            "s3", endpoint_url=endpoint,
            region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))
        _CLIENTS[endpoint] = c
    return c


def media_bucket(cfg: Settings) -> str:
    return f"{cfg.resource_prefix}-media"


def drop_bucket(cfg: Settings) -> str:
    """The ingest drop bucket (corpus.ingest.aws.Names.vendor_bucket)."""
    return f"{cfg.resource_prefix}-vendor-drop"


def presign_get(cfg: Settings, bucket: str, key: str, expires_s: int, download_name: str | None = None) -> str:
    """`download_name` makes the browser save the object under that name (Content-Disposition)."""
    params: dict[str, Any] = {"Bucket": bucket, "Key": key}
    if download_name:
        params["ResponseContentDisposition"] = f'attachment; filename="{download_name}"'
    return s3_client(cfg, public=True).generate_presigned_url("get_object", Params=params, ExpiresIn=expires_s)


def presign_put(cfg: Settings, bucket: str, key: str, content_type: str, expires_s: int,
                metadata: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    """Presigned PUT; returns (url, headers the client must send). Content-Type and the
    x-amz-meta-* headers are part of the signature."""
    params: dict[str, Any] = {"Bucket": bucket, "Key": key, "ContentType": content_type}
    headers = {"Content-Type": content_type}
    if metadata:
        params["Metadata"] = metadata
        headers.update({f"x-amz-meta-{k}": v for k, v in metadata.items()})
    url = s3_client(cfg, public=True).generate_presigned_url("put_object", Params=params, ExpiresIn=expires_s)
    return url, headers
