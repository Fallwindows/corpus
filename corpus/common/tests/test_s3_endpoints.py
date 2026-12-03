"""Presigned URLs carry the browser-reachable endpoint; real S3 calls use the internal one (local mode)."""
from __future__ import annotations

from corpus.common import s3
from corpus.common.config import Settings


def test_presign_uses_public_endpoint_and_calls_use_the_internal_one(monkeypatch):
    monkeypatch.setenv("CORPUS_AWS_ENDPOINT", "http://localstack:4566")
    monkeypatch.setenv("CORPUS_AWS_PUBLIC_ENDPOINT", "http://127.0.0.1:16832")
    cfg = Settings()
    assert s3.presign_get(cfg, "b", "k.webp", 60).startswith("http://127.0.0.1:16832/b/k.webp?")
    url, headers = s3.presign_put(cfg, "b", "k.webp", "image/webp", 60)
    assert url.startswith("http://127.0.0.1:16832/b/k.webp?") and headers["Content-Type"] == "image/webp"
    assert s3.s3_client(cfg).meta.endpoint_url == "http://localstack:4566"


def test_without_a_public_endpoint_presigning_uses_the_one_endpoint(monkeypatch):
    monkeypatch.setenv("CORPUS_AWS_ENDPOINT", "http://localstack:4566")
    monkeypatch.delenv("CORPUS_AWS_PUBLIC_ENDPOINT", raising=False)
    cfg = Settings()
    assert s3.presign_get(cfg, "b", "k", 60).startswith("http://localstack:4566/b/k?")
