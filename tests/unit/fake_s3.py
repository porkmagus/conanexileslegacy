"""A strict, in-memory S3 double for unit tests.

It implements exactly the calls :class:`cond.remote.S3Store` makes, including
conditional writes, multipart assembly, pagination and injectable failures. It
is intentionally unforgiving: an unimplemented call raises instead of returning
an empty result.
"""

from __future__ import annotations

import hashlib
import io
from typing import Any


class FakeS3Error(Exception):
    def __init__(self, code: str, status: int = 400, message: str = "") -> None:
        super().__init__(f"{code}: {message or code}")
        self.response = {
            "Error": {"Code": code, "Message": message or code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _Body(io.BytesIO):
    def iter_chunks(self, size: int = 1024):
        while True:
            chunk = self.read(size)
            if not chunk:
                return
            yield chunk

    def close(self) -> None:  # keep the buffer usable for assertions
        pass


class FakeS3Client:
    def __init__(self, *, page_size: int = 1000, no_conditional: bool = False) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.page_size = page_size
        self.no_conditional = no_conditional
        # [("put_object", "SlowDown"), ...] - consumed in order
        self.failures: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.aborted: list[str] = []

    # ---- helpers --------------------------------------------------------
    def _fail(self, operation: str) -> None:
        if self.failures and self.failures[0][0] == operation:
            _, code = self.failures.pop(0)
            status = 503 if code in {"SlowDown", "ServiceUnavailable"} else 400
            raise FakeS3Error(code, status)

    def keys(self) -> list[str]:
        return sorted(self.objects)

    def __iter__(self):
        return iter(self.objects)

    def __contains__(self, key: str) -> bool:
        return key in self.objects

    def data(self, key: str) -> bytes:
        return self.objects[key]["data"]

    def metadata(self, key: str) -> dict[str, str]:
        return dict(self.objects[key]["metadata"])

    # ---- S3 surface -----------------------------------------------------
    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append("head_object")
        self._fail("head_object")
        entry = self.objects.get(Key)
        if entry is None:
            raise FakeS3Error("404", 404, "Not Found")
        return {
            "ContentLength": len(entry["data"]),
            "Metadata": dict(entry["metadata"]),
            "ETag": '"' + hashlib.md5(entry["data"]).hexdigest() + '"',
            "LastModified": entry.get("last_modified"),
        }

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: Any,
        Metadata: dict[str, str] | None = None,
        ContentType: str | None = None,
        IfNoneMatch: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append("put_object")
        self._fail("put_object")
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        if IfNoneMatch and self.no_conditional:
            raise FakeS3Error("NotImplemented", 501, "conditional writes are not supported")
        if IfNoneMatch and Key in self.objects:
            raise FakeS3Error("PreconditionFailed", 412, "precondition failed")
        self.objects[Key] = {"data": data, "metadata": dict(Metadata or {}), "content_type": ContentType}
        return {"ETag": '"' + hashlib.md5(data).hexdigest() + '"'}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append("get_object")
        self._fail("get_object")
        entry = self.objects.get(Key)
        if entry is None:
            raise FakeS3Error("NoSuchKey", 404, "NoSuchKey")
        return {"Body": _Body(entry["data"]), "ContentLength": len(entry["data"])}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append("delete_object")
        self._fail("delete_object")
        self.objects.pop(Key, None)
        return {}

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str,
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append("list_objects_v2")
        self._fail("list_objects_v2")
        keys = [key for key in sorted(self.objects) if key.startswith(Prefix)]
        start = int(ContinuationToken or 0)
        page = keys[start : start + self.page_size]
        truncated = start + self.page_size < len(keys)
        response: dict[str, Any] = {
            "Contents": [{"Key": key, "Size": len(self.objects[key]["data"])} for key in page],
            "IsTruncated": truncated,
        }
        if truncated:
            response["NextContinuationToken"] = str(start + self.page_size)
        return response

    # ---- multipart ------------------------------------------------------
    def create_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        Metadata: dict[str, str] | None = None,
        ContentType: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append("create_multipart_upload")
        self._fail("create_multipart_upload")
        upload_id = f"upload-{len(self.uploads) + 1}"
        self.uploads[upload_id] = {
            "key": Key,
            "metadata": dict(Metadata or {}),
            "content_type": ContentType,
            "parts": {},
        }
        return {"UploadId": upload_id}

    def upload_part(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
        PartNumber: int,
        Body: Any,
    ) -> dict[str, Any]:
        self.calls.append("upload_part")
        self._fail("upload_part")
        upload = self.uploads.get(UploadId)
        if upload is None or upload["key"] != Key:
            raise FakeS3Error("NoSuchUpload", 404)
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        upload["parts"][PartNumber] = data
        return {"ETag": '"' + hashlib.md5(data).hexdigest() + '"'}

    def complete_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
        MultipartUpload: dict[str, Any],
        IfNoneMatch: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append("complete_multipart_upload")
        self._fail("complete_multipart_upload")
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise FakeS3Error("NoSuchUpload", 404)
        if IfNoneMatch and self.no_conditional:
            raise FakeS3Error("NotImplemented", 501, "conditional writes are not supported")
        if IfNoneMatch and Key in self.objects:
            raise FakeS3Error("PreconditionFailed", 412, "precondition failed")
        parts = sorted(upload["parts"])
        data = b"".join(upload["parts"][number] for number in parts)
        if [part["PartNumber"] for part in MultipartUpload["Parts"]] != parts:
            raise FakeS3Error("InvalidPartOrder", 400)
        self.objects[Key] = {
            "data": data,
            "metadata": upload["metadata"],
            "content_type": upload["content_type"],
        }
        self.uploads.pop(UploadId, None)
        return {"ETag": '"' + hashlib.md5(data).hexdigest() + f"-{len(parts)}'"}

    def abort_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
    ) -> dict[str, Any]:
        self.calls.append("abort_multipart_upload")
        self.aborted.append(Key)
        self.uploads.pop(UploadId, None)
        return {}
