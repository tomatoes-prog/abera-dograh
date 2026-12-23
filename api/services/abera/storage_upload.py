"""Single-use, size-bounded signed upload forms that keep the subscription quota.

Callers get the same POST form contract as a direct S3 upload (URL, fields, then
the file), but the bytes pass through this server so the quota is enforced.
"""

import asyncio
import base64
import json
import os
import tempfile
import uuid

from fastapi import HTTPException, Request
from starlette.formparsers import MultiPartException, MultiPartParser

from api.services.storage import storage_fs
from api.tasks.arq import get_arq_redis
from api.utils.common import get_backend_endpoints

UPLOAD_TIMEOUT_SECONDS = 300
# Room for the multipart boundaries, part headers and the form fields.
FORM_OVERHEAD_BYTES = 16 * 1024


async def create_upload_form_grant(
    key: str, content_type: str, max_size: int, expiration: int
) -> dict:
    """Return an S3-style presigned POST that targets the quota-controlled route."""
    redis = await get_arq_redis()
    token = uuid.uuid4().hex
    grant = {"key": key, "max_size": max_size, "content_type": content_type}
    # Same role as an S3 policy document; the server copy in Redis is what counts.
    grant["policy"] = base64.b64encode(json.dumps(grant).encode()).decode()
    await redis.set(
        "storage-upload:" + token,
        json.dumps(grant),
        ex=expiration,
        nx=True,
    )
    origin, _ = await get_backend_endpoints()
    return {
        "url": f"{origin}/api/v1/s3/managed-upload/{token}",
        "fields": {
            "key": key,
            "Content-Type": content_type,
            "policy": grant["policy"],
        },
    }


async def _bounded_body(request: Request, limit: int):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit:
            raise HTTPException(413, "Upload exceeds the authorized size")
        yield chunk


async def receive_upload(token: str, request: Request):
    if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise HTTPException(404, "Upload not found")
    redis = await get_arq_redis()
    # Redeem before reading bytes: replays and competing uploads are rejected.
    raw = await redis.getdel("storage-upload:" + token)
    if raw is None:
        raise HTTPException(410, "Upload expired or already used")
    grant = json.loads(raw)
    media_type = request.headers.get("content-type", "").split(";", 1)[0]
    if media_type.strip().lower() != "multipart/form-data":
        raise HTTPException(400, "Unexpected content type")
    try:
        async with asyncio.timeout(UPLOAD_TIMEOUT_SECONDS):
            body = _bounded_body(request, grant["max_size"] + FORM_OVERHEAD_BYTES)
            try:
                form = await MultiPartParser(
                    request.headers, body, max_files=1, max_fields=3
                ).parse()
            except (MultiPartException, KeyError):
                raise HTTPException(400, "Invalid upload form") from None
            try:
                await _store(form, grant)
            finally:
                await form.close()
    except TimeoutError:
        raise HTTPException(
            408, "La carga tardó demasiado; selecciona el archivo de nuevo."
        ) from None


async def _store(form, grant: dict) -> None:
    upload = form.get("file")
    if (
        form.get("key") != grant["key"]
        or form.get("Content-Type") != grant["content_type"]
        or form.get("policy") != grant["policy"]
        or upload is None
        or isinstance(upload, str)
    ):
        raise HTTPException(400, "Invalid upload form")
    with tempfile.NamedTemporaryFile(delete=False) as output:
        path = output.name
    try:
        received = 0
        with open(path, "wb") as output:
            while chunk := await upload.read(64 * 1024):
                received += len(chunk)
                if received > grant["max_size"]:
                    raise HTTPException(413, "Upload exceeds the authorized size")
                output.write(chunk)
        if not received:
            raise HTTPException(400, "Empty upload")
        if not await storage_fs.aupload_file(path, grant["key"]):
            raise HTTPException(503, "Could not store upload")
    finally:
        os.unlink(path)
