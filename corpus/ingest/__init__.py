"""Ingest: vendor drop (S3) -> SQS -> verified, probed, thumbnailed assets + label tasks."""
from corpus.ingest.aws import setup_resources, teardown_resources
from corpus.ingest.worker import IngestWorker, Outcome

__all__ = ["IngestWorker", "Outcome", "setup_resources", "teardown_resources"]
