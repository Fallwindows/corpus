"""LocalStack/AWS resources for ingest: names, boto3 clients, setup/teardown."""
from __future__ import annotations

import json

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from corpus.common.config import Settings, settings as default_settings

MAX_RECEIVES = 5          # SQS redrive: moves to the DLQ after this many receives
VISIBILITY_TIMEOUT_S = 30


class Names:
    def __init__(self, cfg: Settings):
        p = cfg.resource_prefix
        self.vendor_bucket = f"{p}-vendor-drop"
        self.media_bucket = f"{p}-media"
        self.queue = f"{p}-ingest"
        self.dlq = f"{p}-ingest-dlq"
        self.table = f"{p}-assets"


def client(service: str, cfg: Settings):
    return boto3.client(
        service, endpoint_url=cfg.aws_endpoint, region_name="us-east-1",
        aws_access_key_id="test", aws_secret_access_key="test",
        config=Config(max_pool_connections=64, retries={"max_attempts": 3},
                      s3={"addressing_style": "path"}))


def setup_resources(cfg: Settings | None = None) -> dict[str, str]:
    """Create buckets, queues (+DLQ redrive), the assets table and the S3 -> SQS notification.
    Idempotent. Returns {"queue_url", "dlq_url", ...}."""
    cfg = cfg or default_settings()
    n = Names(cfg)
    s3, sqs, ddb = client("s3", cfg), client("sqs", cfg), client("dynamodb", cfg)
    for b in (n.vendor_bucket, n.media_bucket):
        try:
            s3.create_bucket(Bucket=b)
        except ClientError as e:
            if e.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                raise
    dlq_url = sqs.create_queue(QueueName=n.dlq)["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    q_url = sqs.create_queue(QueueName=n.queue, Attributes={
        "VisibilityTimeout": str(VISIBILITY_TIMEOUT_S),
        "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": MAX_RECEIVES}),
    })["QueueUrl"]
    q_arn = sqs.get_queue_attributes(QueueUrl=q_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    try:
        ddb.create_table(
            TableName=n.table, BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "sha256", "AttributeType": "S"},
                                  {"AttributeName": "project_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "sha256", "KeyType": "HASH"},
                       {"AttributeName": "project_id", "KeyType": "RANGE"}])
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceInUseException":
            raise
    s3.put_bucket_notification_configuration(
        Bucket=n.vendor_bucket,
        NotificationConfiguration={"QueueConfigurations": [
            {"QueueArn": q_arn, "Events": ["s3:ObjectCreated:*"]}]})
    return {"queue_url": q_url, "dlq_url": dlq_url, "queue_arn": q_arn, **vars(n)}


def teardown_resources(cfg: Settings | None = None) -> None:
    """Delete everything setup_resources created (tests)."""
    cfg = cfg or default_settings()
    n = Names(cfg)
    s3, sqs, ddb = client("s3", cfg), client("sqs", cfg), client("dynamodb", cfg)
    for b in (n.vendor_bucket, n.media_bucket):
        try:
            pager = s3.get_paginator("list_objects_v2")
            for page in pager.paginate(Bucket=b):
                objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if objs:
                    s3.delete_objects(Bucket=b, Delete={"Objects": objs})
            s3.delete_bucket(Bucket=b)
        except ClientError:
            pass
    for q in (n.queue, n.dlq):
        try:
            sqs.delete_queue(QueueUrl=sqs.get_queue_url(QueueName=q)["QueueUrl"])
        except ClientError:
            pass
    try:
        ddb.delete_table(TableName=n.table)
    except ClientError:
        pass
