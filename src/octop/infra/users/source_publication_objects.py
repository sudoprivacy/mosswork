"""Shared immutable source objects with a verified per-process filesystem cache."""

from __future__ import annotations

import base64
import hashlib
import os
from contextlib import closing
from functools import cached_property
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from octop.infra.db.repos.source_objects import SourceObjectRepo
from octop.infra.utils.immutable_files import read_object, store_object


class SourceObjects:
    def __init__(self, root: Path, repo: SourceObjectRepo) -> None:
        self.root = root
        self.repo = repo
        self.bucket = os.environ.get("MOSSWORK_SOURCE_S3_BUCKET")

    @cached_property
    def client(self) -> Any:
        import boto3

        return boto3.client("s3", endpoint_url=os.environ.get("MOSSWORK_SOURCE_S3_ENDPOINT"))

    def upload(self, digest: str, limit: int) -> None:
        data = read_object(self.root, digest, limit=limit)
        if not self.bucket:
            self.repo.put(digest, data)
            return
        params = {"Bucket": self.bucket, "Key": "source/sha256/" + digest}
        try:
            self.client.put_object(
                **params,
                Body=data,
                IfNoneMatch="*",
                ChecksumSHA256=base64.b64encode(bytes.fromhex(digest)).decode("ascii"),
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise OSError("source_object_upload_failed") from exc
            self.download(digest, limit)
        except BotoCoreError as exc:
            raise OSError("source_object_upload_failed") from exc

    def download(self, digest: str, limit: int) -> bytes:
        if not self.bucket:
            data = self.repo.get(digest, limit)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("immutable_object_corrupt")
            return data
        try:
            result = self.client.get_object(Bucket=self.bucket, Key="source/sha256/" + digest)
            with closing(result["Body"]) as stream:
                if result["ContentLength"] > limit:
                    raise ValueError("immutable_object_corrupt")
                data = bytes(stream.read(limit + 1))
        except (ClientError, BotoCoreError) as exc:
            raise OSError("source_object_unavailable") from exc
        if len(data) > limit or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("immutable_object_corrupt")
        return data

    def read(self, digest: str, limit: int) -> bytes:
        try:
            return read_object(self.root, digest, limit=limit)
        except FileNotFoundError:
            data = self.download(digest, limit)
            store_object(self.root, data)
            return data
