"""Scoped RAMS R2 transport; no direct provider credentials or retries."""
from __future__ import annotations

import io
import json
import re
from typing import Any

import httpx
from botocore.exceptions import ClientError

from repo_mgmt.config import Settings

_URL = "https://sage.jonathan-harris.online/v1/egress/rams/r2"
_MAX = 16_777_216
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_ETAG = re.compile(r'"[a-f0-9]{32}(?:-[0-9]+)?"')


def sage_r2_configured(cfg: Settings) -> bool:
    token = cfg.rams_r2_egress_caller_token
    return bool(cfg.r2_bucket_audits == "audits" and cfg.rms_report_prefix == "qa-suite/reports"
                and _TOKEN.fullmatch(token)
                and all(token != (str(getattr(cfg, name, "") or "").strip())
                        for name in type(cfg).model_fields
                        if name != "rams_r2_egress_caller_token"
                        and any(s in name for s in ("token", "secret", "api_key", "access_key"))))


def _error(op: str, code: str = "SageR2Unavailable", status: int = 503) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class SageR2Client:
    """Minimal internal S3-shaped adapter, not a generic S3 proxy."""

    def __init__(self, cfg: Settings) -> None:
        if not sage_r2_configured(cfg):
            raise _error("configuration")
        self._token = cfg.rams_r2_egress_caller_token

    def _call(self, op: str, bucket: str, *, key: str | None = None, limit: int | None = None,
              body: bytes | None = None, content_type: str | None = None,
              etag: str | None = None) -> tuple[bytes, str | None]:
        if bucket != "audits":
            raise _error(op)
        params: dict[str, str] = {"op": op}
        if key is not None:
            params["key"] = key
        if limit is not None:
            params["limit"] = str(limit)
        h = {"Authorization": f"Bearer {self._token}", "Accept-Encoding": "identity"}
        if body is not None:
            if content_type != "application/json" or len(body) > _MAX:
                raise _error(op)
            h["Content-Type"] = content_type
        if etag is not None:
            if not _ETAG.fullmatch(etag):
                raise _error(op)
            h["If-Match"] = etag
        try:
            with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
                with client.stream("POST", _URL, headers=h, params=params, content=body) as rsp:
                    marker = rsp.headers.get("x-sage-r2-result")
                    if rsp.status_code == 404 and marker == "missing" and op in {"head", "get"}:
                        raise _error(op, "NoSuchKey", 404)
                    if rsp.status_code == 412 and marker == "precondition" and op in {"create", "cas"}:
                        raise _error(op, "PreconditionFailed", 412)
                    if rsp.status_code != 200 or marker != "ok" or rsp.headers.get("content-encoding", "identity") != "identity":
                        raise _error(op)
                    ceiling = limit if op == "get" and limit is not None else 1_048_576 if op == "list" else 0
                    raw = bytearray()
                    for part in rsp.iter_bytes(chunk_size=min(65_536, ceiling + 1)):
                        if len(raw) + len(part) > ceiling:
                            raise _error(op)
                        raw.extend(part)
                    tag = rsp.headers.get("etag")
                    if op == "get" and (not tag or not _ETAG.fullmatch(tag)
                                          or rsp.headers.get("content-type") != "application/octet-stream"
                                          or rsp.headers.get("content-length") != str(len(raw))):
                        raise _error(op)
                    return bytes(raw), tag
        except (httpx.HTTPError, ValueError, OSError) as exc:
            raise _error(op) from exc

    def head_bucket(self, *, Bucket: str) -> None:
        self._call("verify", Bucket)

    def head_object(self, *, Bucket: str, Key: str) -> None:
        self._call("head", Bucket, key=Key)

    def get_object(self, *, Bucket: str, Key: str, MaxBytes: int = _MAX) -> dict[str, Any]:
        raw, tag = self._call("get", Bucket, key=Key, limit=min(MaxBytes, _MAX))
        return {"Body": io.BytesIO(raw), "ContentLength": len(raw), "ETag": tag}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str,
                   IfNoneMatch: str | None = None, IfMatch: str | None = None) -> None:
        if IfNoneMatch not in {None, "*"} or (IfNoneMatch and IfMatch):
            raise _error("put")
        op = "create" if IfNoneMatch else "cas" if IfMatch else "put"
        self._call(op, Bucket, key=Key, body=Body, content_type=ContentType, etag=IfMatch)

    def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
        raw, _ = self._call("list", Bucket, key=Prefix, limit=MaxKeys)
        try:
            keys = json.loads(raw)
            if not isinstance(keys, list) or len(keys) > MaxKeys or any(
                not isinstance(k, str) or not k.startswith(Prefix) for k in keys
            ) or len(set(keys)) != len(keys):
                raise ValueError("invalid list")
        except ValueError as exc:
            raise _error("list") from exc
        return {"Contents": [{"Key": key} for key in keys]}

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self._call("delete", Bucket, key=Key)
