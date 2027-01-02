import os
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import aioboto3
import aiofiles
from botocore.config import Config
from botocore.exceptions import ClientError
from loguru import logger

from api.services.filesystem.quota import StorageQuotaExceeded, storage_write_lock

from .base import AsyncReadable, BaseFileSystem, PresignedPost
from .errors import storage_error_details


class S3FileSystem(BaseFileSystem):
    """S3 implementation of the filesystem interface."""

    def __init__(
        self,
        bucket_name: str,
        region_name: str = "us-east-1",
        endpoint_url: Optional[str] = None,
        signature_version: Optional[str] = None,
        addressing_style: Optional[str] = None,
        key_prefix: str = "",
        storage_limit_bytes: int | None = None,
        public_endpoint_url: Optional[str] = None,
    ):
        """Initialize S3 filesystem.

        Args:
            bucket_name: Name of the S3 bucket
            region_name: AWS region name
            endpoint_url: Optional custom S3 endpoint (e.g. for MinIO/rustfs).
                ``None`` uses AWS's default endpoint resolution.
            signature_version: Optional botocore signature version (e.g.
                ``"s3v4"``). ``None`` keeps botocore's default signing behavior.
            addressing_style: Optional S3 addressing style (``"path"`` /
                ``"virtual"`` / ``"auto"``). ``None`` keeps botocore's default.
            public_endpoint_url: Browser-accessible endpoint used only when
                signing GET/PUT URLs. Reads and writes use ``endpoint_url``.
        """
        if storage_limit_bytes is not None and (
            storage_limit_bytes < 1 or not key_prefix
        ):
            raise ValueError(
                "Managed storage requires a positive limit and tenant prefix"
            )
        self.storage_limit_bytes = storage_limit_bytes
        self.bucket_name = bucket_name
        self.key_prefix = key_prefix.strip("/")
        self._upload_args = {}
        if self.key_prefix.startswith("subscriptions/"):
            self._upload_args["Tagging"] = urlencode(
                {
                    "abera:product-id": "abera-dograh",
                    "abera:subscription-id": self.key_prefix.split("/")[1],
                }
            )
        self.region_name = region_name
        self.endpoint_url = endpoint_url
        self.public_endpoint_url = public_endpoint_url or endpoint_url
        self.session = aioboto3.Session()

        # Build a botocore Config only when an override is requested so that the
        # default behavior is byte-for-byte unchanged when no env vars are set.
        config_kwargs: Dict[str, Any] = {}
        if signature_version:
            config_kwargs["signature_version"] = signature_version
        if addressing_style:
            config_kwargs["s3"] = {"addressing_style": addressing_style}
        self._config = Config(**config_kwargs) if config_kwargs else None

    def _key(self, file_path: str) -> str:
        if not self.key_prefix:
            return file_path
        return f"{self.key_prefix}/{file_path.lstrip('/')}"

    async def adelete_file(self, file_path: str) -> bool:
        key = self._key(file_path)
        async with self.session.client("s3", **self._client_kwargs()) as client:
            # Include delete markers and noncurrent versions. Prefix matching
            # alone must never authorize erasing a similarly named object.
            async for page in client.get_paginator("list_object_versions").paginate(
                Bucket=self.bucket_name, Prefix=key
            ):
                for item in page.get("Versions", []) + page.get("DeleteMarkers", []):
                    if item["Key"] == key:
                        await client.delete_object(
                            Bucket=self.bucket_name,
                            Key=key,
                            VersionId=item["VersionId"],
                        )
            async for page in client.get_paginator("list_object_versions").paginate(
                Bucket=self.bucket_name, Prefix=key
            ):
                if any(
                    item["Key"] == key
                    for item in page.get("Versions", []) + page.get("DeleteMarkers", [])
                ):
                    return False
            try:
                await client.head_object(Bucket=self.bucket_name, Key=key)
            except ClientError as error:
                if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
                    return True
                raise
            return False

    async def alist_object_versions(self, prefix: str, cursor=None):
        physical_prefix = self._key(prefix)
        arguments = {
            "Bucket": self.bucket_name,
            "Prefix": physical_prefix,
            "MaxKeys": 500,
        }
        if cursor:
            if (
                not isinstance(cursor, dict)
                or set(cursor) - {"KeyMarker", "VersionIdMarker"}
                or not str(cursor.get("KeyMarker", "")).startswith(physical_prefix)
            ):
                raise ValueError("El inventario está fuera del prefijo autorizado.")
            arguments.update(cursor)
        async with self.session.client("s3", **self._client_kwargs()) as client:
            page = await client.list_object_versions(**arguments)
        if type(page.get("IsTruncated")) is not bool:
            raise ValueError("El inventario no confirmó su paginación.")
        rows = []
        for item in page.get("Versions", []) + page.get("DeleteMarkers", []):
            if not item["Key"].startswith(physical_prefix):
                raise ValueError("El inventario cambió de organización.")
            relative = (
                item["Key"][len(self.key_prefix) + 1 :]
                if self.key_prefix
                else item["Key"]
            )
            rows.append({"key": relative, "modified_at": item["LastModified"]})
        next_cursor = None
        if page["IsTruncated"]:
            next_cursor = {"KeyMarker": page["NextKeyMarker"]}
            if page.get("NextVersionIdMarker"):
                next_cursor["VersionIdMarker"] = page["NextVersionIdMarker"]
            if next_cursor == cursor:
                raise ValueError("El inventario no avanzó.")
        return rows, next_cursor

    def _client_kwargs(self, *, public: bool = False) -> dict[str, Any]:
        """Common kwargs for every ``session.client("s3", ...)`` call.

        Only includes ``endpoint_url`` / ``config`` when configured, so default
        deployments behave exactly as before.
        """
        kwargs: Dict[str, Any] = {"region_name": self.region_name}
        endpoint = (self.public_endpoint_url if public else None) or self.endpoint_url
        if endpoint:
            kwargs["endpoint_url"] = endpoint
        if self._config is not None:
            kwargs["config"] = self._config
        return kwargs

    @asynccontextmanager
    async def _write_budget(self, client, path: str, size: int):
        if self.storage_limit_bytes is None:
            yield
            return
        async with storage_write_lock(self.bucket_name, self.key_prefix):
            used = 0
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(
                Bucket=self.bucket_name, Prefix=self.key_prefix + "/"
            ):
                used += sum(item["Size"] for item in page.get("Contents", []))
            previous = 0
            try:
                existing = await client.head_object(
                    Bucket=self.bucket_name, Key=self._key(path)
                )
                previous = existing["ContentLength"]
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {
                    "404",
                    "NoSuchKey",
                    "NotFound",
                }:
                    raise
            if used - previous + size > self.storage_limit_bytes:
                raise StorageQuotaExceeded("El almacenamiento contratado está agotado")
            yield

    async def acreate_file(self, file_path: str, content: AsyncReadable) -> bool:
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                data = await content.read()
                async with self._write_budget(s3_client, file_path, len(data)):
                    await s3_client.put_object(
                        Bucket=self.bucket_name,
                        Key=self._key(file_path),
                        Body=data,
                        **self._upload_args,
                    )
            return True
        except ClientError:
            return False

    async def aupload_file(self, local_path: str, destination_path: str) -> bool:
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                async with self._write_budget(
                    s3_client, destination_path, os.path.getsize(local_path)
                ):
                    await s3_client.upload_file(
                        local_path,
                        self.bucket_name,
                        self._key(destination_path),
                        ExtraArgs=self._upload_args,
                    )
            return True
        except ClientError:
            return False

    async def aget_signed_url(
        self,
        file_path: str,
        expiration: int = 3600,
        force_inline: bool = False,
        use_internal_endpoint: bool = False,
    ) -> Optional[str]:
        """Generate a presigned GET url for the given object.

        For transcript text files we force the response headers so that the
        browser renders the content **inline** instead of triggering a file
        download.  We do this by asking S3 to override the content type &
        disposition on the response.
        """
        try:
            # SigV4 includes the host, so sign against the destination directly.
            kwargs = self._client_kwargs(public=not use_internal_endpoint)
            async with self.session.client("s3", **kwargs) as s3_client:
                params = {"Bucket": self.bucket_name, "Key": self._key(file_path)}

                # Make artifacts viewable inline in the browser when requested
                if force_inline:
                    if file_path.endswith(".txt"):
                        params.update(
                            {
                                "ResponseContentType": "text/plain",
                                "ResponseContentDisposition": "inline",
                            }
                        )
                    elif file_path.endswith(".wav"):
                        params.update(
                            {
                                "ResponseContentType": "audio/wav",
                                "ResponseContentDisposition": "inline",
                            }
                        )
                    elif file_path.endswith(".mp3"):
                        params.update(
                            {
                                "ResponseContentType": "audio/mpeg",
                                "ResponseContentDisposition": "inline",
                            }
                        )

                url = await s3_client.generate_presigned_url(
                    "get_object",
                    Params=params,
                    ExpiresIn=expiration,
                )
            return url
        except ClientError as exc:
            logger.error("S3 URL signing failed ({})", storage_error_details(exc))
            return None

    async def aget_file_metadata(self, file_path: str) -> Optional[Dict[str, Any]]:
        """Get S3 object metadata."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                response = await s3_client.head_object(
                    Bucket=self.bucket_name, Key=self._key(file_path)
                )
                return {
                    "size": response.get("ContentLength"),
                    "created_at": response.get("LastModified"),
                    "modified_at": response.get("LastModified"),
                    "etag": response.get("ETag", "").strip('"'),
                    "content_type": response.get("ContentType"),
                    "storage_class": response.get("StorageClass"),
                }
        except ClientError:
            return None

    async def aget_presigned_post(
        self, *, file_path: str, content_type: str, max_size: int, expiration: int
    ) -> PresignedPost:
        if self.storage_limit_bytes is not None:
            # Managed uploads go through the server so the quota is enforced.
            from api.services.abera.storage_upload import create_upload_form_grant

            return await create_upload_form_grant(
                file_path, content_type, max_size, expiration
            )
        async with self.session.client(
            "s3", **self._client_kwargs(public=True)
        ) as s3_client:
            return await s3_client.generate_presigned_post(
                Bucket=self.bucket_name,
                Key=self._key(file_path),
                Fields={"Content-Type": content_type},
                Conditions=[
                    {"Content-Type": content_type},
                    ["content-length-range", 1, max_size],
                ],
                ExpiresIn=expiration,
            )

    async def adownload_file(
        self, source_path: str, local_path: str, *, max_size: int | None = None
    ) -> bool:
        """Download a file from S3 to local path."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                if max_size is None:
                    await s3_client.download_file(
                        self.bucket_name, self._key(source_path), local_path
                    )
                else:
                    response = await s3_client.get_object(
                        Bucket=self.bucket_name, Key=self._key(source_path)
                    )
                    # StreamingBody.__aenter__ returns the underlying HTTP
                    # response, whose read() does not accept a chunk size.
                    # Keep the SDK wrapper for bounded reads and length checks.
                    body = response["Body"]
                    async with body:
                        if response.get("ContentLength", 0) > max_size:
                            raise ValueError("El documento supera el límite de 5 MB.")
                        received = 0
                        async with aiofiles.open(local_path, "wb") as output:
                            while chunk := await body.read(64 * 1024):
                                received += len(chunk)
                                if received > max_size:
                                    raise ValueError(
                                        "El documento supera el tamaño permitido."
                                    )
                                await output.write(chunk)
            return True
        except ClientError as exc:
            logger.error("S3 download failed ({})", storage_error_details(exc))
            return False

    async def acopy_file(self, source_path: str, destination_path: str) -> bool:
        """Copy a file within S3 (server-side copy)."""
        try:
            async with self.session.client("s3", **self._client_kwargs()) as s3_client:
                source = await s3_client.head_object(
                    Bucket=self.bucket_name, Key=self._key(source_path)
                )
                async with self._write_budget(
                    s3_client, destination_path, source["ContentLength"]
                ):
                    await s3_client.copy_object(
                        Bucket=self.bucket_name,
                        Key=self._key(destination_path),
                        CopySource={
                            "Bucket": self.bucket_name,
                            "Key": self._key(source_path),
                        },
                    )
            return True
        except ClientError:
            return False
