"""The S3 object store: one object per artifact at ``<prefix><id>`` in an S3 or S3-compatible (MinIO) bucket.

aiobotocore (the ``s3`` extra) is imported only by ``initialize``. A row signs with both keys or neither (botocore's
ambient chain); the endpoint and region come from the row alone; keys are never logged. A closed store stays closed. A
put that does not complete hands out no id, and its object is removed in the background; ``aclose`` waits for that.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Coroutine
from typing import Any, ClassVar, Literal
from urllib.parse import quote, unquote

from primer.object_store.ids import is_backend_artifact_id, new_backend_artifact_id
from primer.int.object_store import READ_CHUNK, ArtifactBlob, ObjectInfo, ObjectStore, StoredBytes
from primer.model.except_ import ConfigError
from primer.model.providers.object_store import (
    S3_KEYS_INCOMPLETE_MESSAGE,
    ObjectStoreProvider,
    ObjectStoreProviderType,
    S3ObjectStoreConfig,
)

logger = logging.getLogger(__name__)

#: The first part size of a multipart upload (S3's minimum is 5 MiB). An upload has at most 10,000 parts, so the size
#: doubles after every ``_PARTS_PER_SIZE`` of them.
S3_PART = 8 * 1024 * 1024
_PARTS_PER_SIZE = 1000
#: The error codes S3 answers for a key that is not there (``NoSuchKey`` for a read, ``404`` / ``NotFound`` for a head).
_MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})
_FILENAME_META = "filename"
#: Longest ``filename`` metadata value: AWS caps an object's user metadata at 2 KB of keys and values (the value is
#: percent-encoded ASCII, so a character is a byte).
FILENAME_METADATA_MAX = 2048 - len(_FILENAME_META)
#: An extension longer than this once encoded is not kept when a filename is cut: it would leave next to nothing of the name.
_KEPT_EXTENSION_MAX = 255
#: How long ``aclose`` waits for the removals of puts that did not complete before it closes the client anyway.
_DRAIN_TIMEOUT_S = 30.0
_CONNECT_TIMEOUT_S = 10
_READ_TIMEOUT_S = 60
#: Every open download holds a connection until its reader is done; botocore's own 10 would let ten slow readers stop
#: every other call.
_MAX_CONNECTIONS = 100
_RETRIES = {"max_attempts": 3, "mode": "standard"}
#: The region of a row whose ``region`` is blank: S3's default region (AWS redirects a request for a bucket in another region). Never one from
#: the environment or a profile.
DEFAULT_S3_REGION = "us-east-1"


def s3_addressing_style(config: S3ObjectStoreConfig) -> Literal["auto", "path", "virtual"]:
    """``path`` or ``virtual`` as set; ``auto`` is ``path`` when ``endpoint_url`` is set (MinIO and most S3-compatible servers) and botocore's own
    ``auto`` on AWS."""
    if config.addressing_style != "auto":
        return config.addressing_style
    return "path" if config.endpoint_url else "auto"


def s3_client_kwargs(config: S3ObjectStoreConfig) -> dict[str, Any]:
    """The ``create_client("s3", ...)`` arguments. The row is the only source of region and endpoint: the environment
    and profile never redirect it.

    Only a row with neither key uses the ambient chain. A half pair raises :class:`ConfigError`, naming the blank key
    and no value: botocore would otherwise sign with the server's own credentials.
    """
    missing = config.missing_key()
    if missing is not None:
        raise ConfigError(f"S3 object store on bucket {config.bucket!r}: {S3_KEYS_INCOMPLETE_MESSAGE}; {missing} is blank")
    kwargs: dict[str, Any] = {"region_name": config.region or DEFAULT_S3_REGION}
    if config.endpoint_url:
        kwargs["endpoint_url"] = config.endpoint_url
    if config.access_key is not None and config.secret_key is not None:
        kwargs["aws_access_key_id"] = config.access_key.get_secret_value()
        kwargs["aws_secret_access_key"] = config.secret_key.get_secret_value()
    return kwargs


def filename_metadata(filename: str) -> str:
    """The filename percent-encoded and cut to :data:`FILENAME_METADATA_MAX`, so a long name never fails a put.

    The extension is kept (unless longer than :data:`_KEPT_EXTENSION_MAX`), and a cut never splits an escape.
    """
    encoded = quote(filename, safe="")
    if len(encoded) <= FILENAME_METADATA_MAX:
        return encoded
    stem, extension = os.path.splitext(filename)
    kept_extension = quote(extension, safe="")
    if len(kept_extension) > _KEPT_EXTENSION_MAX:
        stem, kept_extension = filename, ""
    budget = FILENAME_METADATA_MAX - len(kept_extension)
    pieces: list[str] = []
    used = 0
    for character in stem:
        piece = quote(character, safe="")
        if used + len(piece) > budget:
            break
        pieces.append(piece)
        used += len(piece)
    return "".join(pieces) + kept_extension


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code", ""))


def _never_sent(exc: BaseException) -> bool:
    """True only for a failure raised before any request was sent, the one kind that proves nothing was stored: a
    retried attempt can be refused after the first one stored the object.
    """
    from botocore.exceptions import NoCredentialsError, ParamValidationError, PartialCredentialsError

    return isinstance(exc, (NoCredentialsError, PartialCredentialsError, ParamValidationError))


async def _parts(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The same bytes as upload parts: each full except the last; nothing for an empty source."""
    held = bytearray()
    size, sent = S3_PART, 0
    async for chunk in chunks:
        held += chunk
        while len(held) >= size:
            yield bytes(held[:size])
            del held[:size]
            sent += 1
            if sent % _PARTS_PER_SIZE == 0:
                size *= 2
    if held:
        yield bytes(held)


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""


class S3ObjectStore(ObjectStore):
    """Artifacts as objects under ``prefix`` in ``bucket``. Its ids are not database ids, so the routing store records them."""

    needs_location_record: ClassVar[bool] = True

    def __init__(self, config: S3ObjectStoreConfig) -> None:
        # No IO. A half pair is refused here, so a row stored before the write check refused it fails at build, not with ambient credentials.
        s3_client_kwargs(config)
        self._config = config
        self._lock = asyncio.Lock()
        self._stack: contextlib.AsyncExitStack | None = None
        self._client: Any = None
        self._closed = False
        # Removals of the objects of puts that did not complete; the event loop keeps only weak references to tasks.
        self._pending: set[asyncio.Task[None]] = set()
        self._warned_no_list = False

    @property
    def config(self) -> S3ObjectStoreConfig:
        return self._config

    @property
    def bucket(self) -> str:
        return self._config.bucket

    @property
    def prefix(self) -> str:
        return self._config.prefix

    @property
    def closed(self) -> bool:
        return self._closed

    def serves(self, row: ObjectStoreProvider) -> bool:
        """True for an S3 row with this store's bucket, prefix, endpoint and region (``LOCATION_FIELDS``). New keys or
        another addressing style reach the same objects.
        """
        if row.provider is not ObjectStoreProviderType.S3:
            return False
        return row.config.location() == self._config.location()

    def key_for(self, artifact_id: str) -> str:
        """``prefix + artifact_id``. Raises ``ValueError`` for an id that is not a backend artifact id, before any key is built."""
        if not is_backend_artifact_id(artifact_id):
            raise ValueError(f"{artifact_id!r} is not a backend artifact id")
        return self._config.prefix + artifact_id

    def _key_or_none(self, artifact_id: str, verb: str) -> str | None:
        try:
            return self.key_for(artifact_id)
        except ValueError:
            logger.warning("S3 object store on bucket %r: refused to %s %r, which is not a backend artifact id", self.bucket, verb, artifact_id)
            return None

    def _closed_error(self) -> RuntimeError:
        return RuntimeError(f"the S3 object store on bucket {self.bucket!r} is closed")

    async def initialize(self) -> None:
        """Open the client: imports aiobotocore, and is idempotent (concurrent calls open one client). Raises on a closed store."""
        async with self._lock:
            if self._closed:
                raise self._closed_error()
            if self._client is not None:
                return
            from aiobotocore.config import AioConfig
            from aiobotocore.session import get_session

            client_config = AioConfig(
                s3={"addressing_style": s3_addressing_style(self._config)},
                connect_timeout=_CONNECT_TIMEOUT_S,
                read_timeout=_READ_TIMEOUT_S,
                max_pool_connections=_MAX_CONNECTIONS,
                retries=dict(_RETRIES),
                # The row is the only source of the endpoint: AWS_ENDPOINT_URL_S3 / AWS_ENDPOINT_URL and a profile's endpoint_url are ignored.
                ignore_configured_endpoint_urls=True,
            )
            stack = contextlib.AsyncExitStack()
            try:
                self._client = await stack.enter_async_context(
                    get_session().create_client("s3", config=client_config, **s3_client_kwargs(self._config)),
                )
            except BaseException:
                await stack.aclose()
                raise
            self._stack = stack

    async def _ready(self) -> Any:
        if self._client is None:
            await self.initialize()
        client = self._client
        if client is None or self._closed:
            raise self._closed_error()
        return client

    async def put(self, *, data: bytes, mime_type: str, filename: str | None = None) -> str:
        client = await self._ready()
        artifact_id = new_backend_artifact_id()
        await self._put_object(client, self._facts(self.key_for(artifact_id), mime_type, filename), data)
        return artifact_id

    def _facts(self, key: str, mime_type: str, filename: str | None) -> dict[str, Any]:
        """What a request that creates an object says about it."""
        facts: dict[str, Any] = {"Bucket": self.bucket, "Key": key, "ContentType": mime_type}
        if filename is not None:
            facts["Metadata"] = {_FILENAME_META: filename_metadata(filename)}
        return facts

    async def _put_object(self, client: Any, facts: dict[str, Any], body: bytes) -> None:
        write = asyncio.ensure_future(client.put_object(**facts, Body=body))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # The caller went away, but the request may still complete and no one will get this id: remove what it wrote
            # once it settles.
            self._remove_when_settled(client, write, facts["Key"])
            raise
        except Exception as exc:
            if not _never_sent(exc):
                self._remove_when_settled(client, write, facts["Key"])
            raise

    async def put_stream(
        self, chunks: AsyncIterator[bytes], *, mime_type: str, filename: str | None = None,
    ) -> StoredBytes:
        client = await self._ready()
        artifact_id = new_backend_artifact_id()
        facts = self._facts(self.key_for(artifact_id), mime_type, filename)
        digest = hashlib.sha256()
        size = 0

        async def counted() -> AsyncIterator[bytes]:
            nonlocal size
            async for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                yield chunk

        parts = _parts(counted())
        first = await anext(parts, b"")
        second = await anext(parts, None)
        if second is None:
            await self._put_object(client, facts, first)
        else:
            await self._put_multipart(client, facts, first, second, parts)
        return StoredBytes(id=artifact_id, size=size, sha256=digest.hexdigest())

    async def _put_multipart(
        self, client: Any, facts: dict[str, Any], first: bytes, second: bytes, rest: AsyncIterator[bytes],
    ) -> None:
        target = {"Bucket": facts["Bucket"], "Key": facts["Key"]}
        created = asyncio.ensure_future(client.create_multipart_upload(**facts))
        completed: asyncio.Future[Any] | None = None
        sent: list[dict[str, Any]] = []

        async def send(body: bytes) -> None:
            number = len(sent) + 1
            answer = await client.upload_part(**target, UploadId=upload_id, PartNumber=number, Body=body)
            sent.append({"ETag": answer["ETag"], "PartNumber": number})

        try:
            upload_id = (await asyncio.shield(created))["UploadId"]
            await send(first)
            await send(second)
            async for body in rest:
                await send(body)
            completed = asyncio.ensure_future(
                client.complete_multipart_upload(**target, UploadId=upload_id, MultipartUpload={"Parts": sent}),
            )
            await asyncio.shield(completed)
        except BaseException:
            self._in_background(self._undo_multipart(client, target, created, completed))
            raise

    async def _undo_multipart(
        self, client: Any, target: dict[str, Any], created: asyncio.Future[Any], completed: asyncio.Future[Any] | None,
    ) -> None:
        """Abort an upload that did not complete for its caller, once its open requests settle, and remove the object if
        the completion was sent: it may have been made.
        """
        await asyncio.wait([created])
        if created.cancelled() or created.exception() is not None:
            return
        if completed is not None:
            await self._remove_after(client, completed, target["Key"])
            if not completed.cancelled() and completed.exception() is None:
                return
        try:
            await client.abort_multipart_upload(**target, UploadId=created.result()["UploadId"])
        except Exception as exc:  # noqa: BLE001 - best effort: the put already failed for its caller
            logger.warning(
                "S3 object store on bucket %r: aborting the upload of %r failed: %s", self.bucket, target["Key"], exc,
            )

    def _in_background(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def _remove_when_settled(self, client: Any, write: asyncio.Future[Any], key: str) -> None:
        self._in_background(self._remove_after(client, write, key))

    async def _remove_after(self, client: Any, write: asyncio.Future[Any], key: str) -> None:
        await asyncio.wait([write])
        if not write.cancelled():
            write.exception()   # retrieve it: no one is waiting for this write any more
        try:
            await client.delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 - best effort: the put already failed for its caller
            logger.warning(
                "S3 object store on bucket %r: removing the object %r of a put that did not complete failed: %s", self.bucket, key, exc,
            )

    async def drain(self, timeout: float = _DRAIN_TIMEOUT_S) -> None:
        """Wait (at most ``timeout`` seconds) for the removals of puts that did not complete."""
        pending = set(self._pending)
        if not pending:
            return
        _, not_done = await asyncio.wait(pending, timeout=timeout)
        if not_done:
            logger.warning(
                "S3 object store on bucket %r: %d removal(s) of incomplete puts did not finish within %gs", self.bucket, len(not_done), timeout,
            )

    async def get(self, artifact_id: str) -> ArtifactBlob | None:
        key = self._key_or_none(artifact_id, "read")
        if key is None:
            return None
        client = await self._ready()
        from botocore.exceptions import ClientError

        try:
            response = await client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            # Only a missing key reads as a missing artifact. A missing bucket or a refused read is an outage, not an absent file: it is raised.
            if _error_code(exc) in _MISSING_CODES:
                return None
            if _error_code(exc) == "AccessDenied" and await self._cannot_list(client, key):
                return None
            raise
        async with response["Body"] as stream:
            data = await stream.read()
        filename = (response.get("Metadata") or {}).get(_FILENAME_META)
        return ArtifactBlob(
            data=data,
            mime_type=response.get("ContentType") or "application/octet-stream",
            filename=unquote(filename) if filename is not None else None,
        )

    @contextlib.asynccontextmanager
    async def open(
        self, artifact_id: str, *, start: int = 0, end: int | None = None,
    ) -> AsyncIterator[AsyncIterator[bytes] | None]:
        key = self._key_or_none(artifact_id, "read")
        if key is None:
            yield None
            return
        if end is not None and end <= start:            # a range S3 has no way to ask for
            yield None if await self.stat(artifact_id) is None else _empty()
            return
        client = await self._ready()
        wanted = {} if start == 0 and end is None else {"Range": f"bytes={start}-{'' if end is None else end - 1}"}
        from botocore.exceptions import ClientError

        try:
            response = await client.get_object(Bucket=self.bucket, Key=key, **wanted)
        except ClientError as exc:
            if _error_code(exc) == "InvalidRange":      # it starts at or past the end
                response = None
            elif await self._read_error_is_missing(client, exc, key):
                yield None
                return
            else:
                raise
        if response is None:
            yield _empty()
            return
        body = response["Body"]
        try:
            yield body.iter_chunks(READ_CHUNK)
        finally:
            body.close()

    async def _read_error_is_missing(self, client: Any, exc: BaseException, key: str) -> bool:
        """Whether a failed read means the key is not there: the missing codes, or a 403 that only a least-privilege
        policy answers with a missing key (see :meth:`_cannot_list`). Anything else is an outage and is raised.
        """
        code = _error_code(exc)
        if code in _MISSING_CODES:
            return True
        if code in ("AccessDenied", "403") and await self._cannot_list(client, key):
            return True
        return False

    async def stat(self, artifact_id: str) -> ObjectInfo | None:
        key = self._key_or_none(artifact_id, "read")
        if key is None:
            return None
        client = await self._ready()
        from botocore.exceptions import ClientError

        try:
            response = await client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if await self._read_error_is_missing(client, exc, key):
                return None
            raise
        filename = (response.get("Metadata") or {}).get(_FILENAME_META)
        return ObjectInfo(
            id=artifact_id,
            size=response["ContentLength"],
            mime_type=response.get("ContentType") or "application/octet-stream",
            filename=unquote(filename) if filename is not None else None,
        )

    async def exists(self, artifact_id: str) -> bool:
        """Whether the object is there, by ``HEAD``. Missing reads as False, like :meth:`get` (a least-privilege
        policy's 403 included); an outage or a refused read is raised.
        """
        return await self.stat(artifact_id) is not None

    async def _cannot_list(self, client: Any, key: str) -> bool:
        """True when these credentials lack ``s3:ListBucket``, so S3 answers a MISSING key with 403 instead of 404;
        otherwise a 403 is a real refusal.
        """
        from botocore.exceptions import ClientError

        try:
            await client.list_objects_v2(Bucket=self.bucket, Prefix=key, MaxKeys=1)
        except ClientError as exc:
            if _error_code(exc) != "AccessDenied":
                return False
            if not self._warned_no_list:
                self._warned_no_list = True
                logger.warning(
                    "S3 object store on bucket %r: the credentials lack s3:ListBucket, so a missing object answers 403; such a read is "
                    "taken as missing. Grant s3:ListBucket on the bucket to tell a refused read from a missing one",
                    self.bucket,
                )
            return True
        return False

    async def delete(self, artifact_id: str) -> None:
        key = self._key_or_none(artifact_id, "delete")
        if key is None:
            return
        client = await self._ready()
        await client.delete_object(Bucket=self.bucket, Key=key)

    async def aclose(self) -> None:
        """Close the client, after the removals of incomplete puts (bounded by the drain timeout). Idempotent."""
        async with self._lock:
            if self._closed:
                return
            self._closed = True
        stack, self._stack = self._stack, None
        try:
            await self.drain()
        finally:
            self._client = None
            if stack is not None:
                await stack.aclose()


__all__ = ["DEFAULT_S3_REGION", "FILENAME_METADATA_MAX", "S3ObjectStore", "filename_metadata", "s3_addressing_style", "s3_client_kwargs"]
