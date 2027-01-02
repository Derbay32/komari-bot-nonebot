"""Trusted native image transport for one DSH chat task.

Python keeps the existing safe download boundary and task-owned bytes. Node
fetches those bytes through the internal ``chat.read_image_chunk`` callback;
only a closed descriptor (index, origin, media type, byte count, digest) is
placed in task data. No URL, data URI, base64 payload, or cache path crosses
the bridge.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, cast

from nonebot import logger

from .image_downloader import (
    IMAGE_MEDIA_TYPES,
    ImageDownloadPolicy,
    ImageDownloadSession,
    ImageMediaType,
)
from .image_failure import ImageFailureSummary

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

ImageOrigin = Literal["quoted", "current"]

MAX_TRUSTED_IMAGE_COUNT = 8
MAX_TRUSTED_IMAGE_BYTES = 16 * 1024 * 1024
MAX_TRUSTED_AGGREGATE_BYTES = 32 * 1024 * 1024
MAX_TRUSTED_CHUNK_BYTES = 128 * 1024


class ImageDownloader(Protocol):
    """Trusted raw-byte image download seam used by the native transport.

    The production default is the SSRF-guarded :class:`ImageDownloadSession`;
    an injected adapter must already have applied the same real-format, pixel
    and byte-budget checks before returning ``(media_type, data)``.
    """

    async def download(self, url: str) -> tuple[ImageMediaType, bytes] | None: ...

    async def close(self) -> None: ...


class NativeImageContractError(RuntimeError):
    """A descriptor, chunk, or source size violated the trusted transport."""


class ImageChunkAdmissionError(RuntimeError):
    """The task's current admission denied a chunk or download effect."""

    callback_code = "admission_denied"


class ImageChunkRejectedError(RuntimeError):
    """The requested chunk is outside the live task-owned source."""

    callback_code = "invalid_image_input"


@dataclass(frozen=True, slots=True)
class ChatImageDescriptor:
    """Closed descriptor placed in ``ChatTaskData.images``."""

    index: int
    origin: ImageOrigin
    media_type: ImageMediaType
    byte_count: int
    sha256: str

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "origin": self.origin,
            "media_type": self.media_type,
            "byte_count": self.byte_count,
            "sha256": self.sha256,
        }


def _validated_download_payload(
    payload: object,
) -> tuple[ImageMediaType, bytes] | None:
    """Accept only an adapter's ``(canonical media type, raw bytes)`` pair.

    Binary and media-type checks run here so an unhashable or non-string media
    type fails as a clean validation miss instead of escaping as a ``TypeError``.
    """
    if not isinstance(payload, tuple) or len(payload) != 2:
        return None
    media_type: object = payload[0]
    data: object = payload[1]
    if (
        not isinstance(media_type, str)
        or media_type not in IMAGE_MEDIA_TYPES
        or not isinstance(data, bytes)
        or not data
    ):
        return None
    return cast("ImageMediaType", media_type), data


class _OwnedImage:
    """Decoded source bytes owned by one task; repr never includes payloads."""

    __slots__ = ("byte_count", "data", "index", "media_type", "origin", "sha256")
    index: int
    origin: ImageOrigin
    media_type: ImageMediaType
    data: bytes | None
    byte_count: int
    sha256: str

    def __init__(
        self,
        *,
        index: int,
        origin: ImageOrigin,
        media_type: ImageMediaType,
        data: bytes,
    ) -> None:
        self.index = index
        self.origin = origin
        self.media_type = media_type
        self.data: bytes | None = data
        self.byte_count = len(data)
        self.sha256 = hashlib.sha256(data).hexdigest()

    def __repr__(self) -> str:
        return (
            f"_OwnedImage(index={self.index}, origin={self.origin}, "
            f"media_type={self.media_type!r}, byte_count={self.byte_count})"
        )

    def descriptor(self) -> ChatImageDescriptor:
        return ChatImageDescriptor(
            index=self.index,
            origin=self.origin,
            media_type=self.media_type,
            byte_count=self.byte_count,
            sha256=self.sha256,
        )

    def close(self) -> None:
        self.data = None


class NativeImageInput:
    """One task's safely downloaded native images and trusted chunk reader."""

    __slots__ = (
        "_admission_guard",
        "_closed",
        "_download_failures",
        "_downloader",
        "_effective_total",
        "_images",
        "_request_trace_id",
        "_sources",
    )

    def __init__(
        self,
        *,
        quoted_sources: list[str],
        current_sources: list[str],
        policy: ImageDownloadPolicy,
        admission_guard: Callable[[], bool],
        request_trace_id: str,
        downloader: ImageDownloader | None = None,
    ) -> None:
        self._admission_guard = admission_guard
        self._request_trace_id = request_trace_id
        self._downloader: ImageDownloader = (
            downloader if downloader is not None else ImageDownloadSession(policy)
        )
        self._images: dict[int, _OwnedImage] = {}
        self._download_failures = 0
        self._effective_total = 0
        self._closed = False

        selected: list[tuple[int, ImageOrigin, str]] = []
        effective_limit = min(policy.max_images, MAX_TRUSTED_IMAGE_COUNT)
        origins: tuple[tuple[ImageOrigin, list[str]], ...] = (
            ("quoted", quoted_sources),
            ("current", current_sources),
        )
        for origin, sources in origins:
            for source in sources:
                if len(selected) >= effective_limit:
                    break
                selected.append((len(selected), origin, source))
            if len(selected) >= effective_limit:
                break
        self._sources = selected
        self._effective_total = len(selected)

    def __repr__(self) -> str:
        return (
            "NativeImageInput("
            f"total={self._effective_total}, prepared={len(self._images)}, "
            f"download_failures={self._download_failures}, "
            f"closed={self._closed})"
        )

    @property
    def total_images(self) -> int:
        return self._effective_total

    @property
    def prepared_count(self) -> int:
        return len(self._images)

    @property
    def download_failures(self) -> int:
        return self._download_failures

    @property
    def all_downloads_failed(self) -> bool:
        return self._effective_total > 0 and not self._images

    def descriptors(self) -> tuple[ChatImageDescriptor, ...]:
        return tuple(
            self._images[index].descriptor() for index in sorted(self._images)
        )

    async def prepare(self) -> tuple[ChatImageDescriptor, ...]:
        """Download and verify this task's sources once, preserving indexes."""
        if not self._sources or self._closed:
            return ()
        tasks = [
            asyncio.create_task(self._download_one(index, origin, source))
            for index, origin, source in self._sources
        ]
        admission_revoked = False
        try:
            results = await asyncio.gather(*tasks)
        except ImageChunkAdmissionError:
            admission_revoked = True
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        else:
            for image in results:
                if image is not None:
                    self._images[image.index] = image
            self._download_failures = self._effective_total - len(self._images)
        if admission_revoked:
            await self.aclose()
            raise ImageChunkAdmissionError
        if not self._admission_guard():
            await self.aclose()
            raise ImageChunkAdmissionError
        aggregate = sum(image.byte_count for image in self._images.values())
        if aggregate > MAX_TRUSTED_AGGREGATE_BYTES:
            await self.aclose()
            raise NativeImageContractError
        logger.info(
            "[KomariChat] native image preparation: trace_id={} total={} prepared={} failed={}",
            self._request_trace_id,
            self._effective_total,
            len(self._images),
            self._download_failures,
        )
        return self.descriptors()

    async def _download_one(
        self,
        index: int,
        origin: ImageOrigin,
        source: str,
    ) -> _OwnedImage | None:
        if not self._admission_guard():
            raise ImageChunkAdmissionError
        try:
            payload = await self._downloader.download(source)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[KomariChat] native image download error: index={} origin={} error_type={}",
                index,
                origin,
                type(exc).__name__,
            )
            return None
        if not self._admission_guard():
            raise ImageChunkAdmissionError
        if payload is None:
            logger.warning(
                "[KomariChat] native image download failed: index={} origin={}",
                index,
                origin,
            )
            return None
        # This module is the single authoritative Python validation point for a
        # descriptor, so an injected adapter can never smuggle in a pair that
        # would later fail as an invalid image on the Node side.
        validated = _validated_download_payload(payload)
        if validated is None:
            logger.warning(
                "[KomariChat] native image payload validation failed: index={} origin={}",
                index,
                origin,
            )
            return None
        media_type, data = validated
        if len(data) > MAX_TRUSTED_IMAGE_BYTES:
            logger.warning(
                "[KomariChat] native image exceeds source ceiling: index={} bytes={}",
                index,
                len(data),
            )
            return None
        return _OwnedImage(
            index=index,
            origin=origin,
            media_type=media_type,
            data=data,
        )

    async def read_chunk(self, data: Mapping[str, object]) -> dict[str, object]:
        """Return one bounded canonical-base64 source chunk."""
        if self._closed:
            raise ImageChunkRejectedError
        if set(data) != {"image_index", "offset"}:
            raise ImageChunkRejectedError
        image_index = data["image_index"]
        offset = data["offset"]
        if (
            isinstance(image_index, bool)
            or not isinstance(image_index, int)
            or isinstance(offset, bool)
            or not isinstance(offset, int)
        ):
            raise ImageChunkRejectedError
        if not self._admission_guard():
            raise ImageChunkAdmissionError
        image = self._images.get(image_index)
        if image is None or image.data is None:
            raise ImageChunkRejectedError
        if offset < 0 or offset >= image.byte_count:
            raise ImageChunkRejectedError
        end = min(offset + MAX_TRUSTED_CHUNK_BYTES, image.byte_count)
        payload = image.data[offset:end]
        return {
            "image_index": image_index,
            "offset": offset,
            "data": base64.b64encode(payload).decode("ascii"),
            "eof": end == image.byte_count,
        }

    def failure_summary(
        self,
        *,
        processing_failed: bool = False,
        model_failed: bool = False,
    ) -> ImageFailureSummary:
        """Build the safe native summary without inspecting exception text."""
        if processing_failed or model_failed:
            failed = self._effective_total
        else:
            failed = self._download_failures
        error_types: set[str] = set()
        stages: set[str] = set()
        if self._download_failures:
            error_types.add("image_unavailable")
            stages.add("download")
        if processing_failed or model_failed:
            error_types.add("vision_failed")
            stages.add("vision")
        return ImageFailureSummary(
            mode="native",
            all_images_unavailable=self.all_downloads_failed and not (
                processing_failed or model_failed
            ),
            total_images=self._effective_total,
            attempted_images=self._effective_total,
            failed_images=failed,
            error_types=tuple(sorted(error_types)),
            stages=tuple(sorted(stages)),
        )

    async def aclose(self) -> None:
        """Close deterministically and wait for the download client to stop."""
        if not self._closed:
            self._closed = True
            for image in self._images.values():
                image.close()
            self._images.clear()
            self._sources = []
        await self._downloader.close()


__all__ = [
    "MAX_TRUSTED_AGGREGATE_BYTES",
    "MAX_TRUSTED_CHUNK_BYTES",
    "MAX_TRUSTED_IMAGE_BYTES",
    "MAX_TRUSTED_IMAGE_COUNT",
    "ChatImageDescriptor",
    "ImageChunkAdmissionError",
    "ImageChunkRejectedError",
    "ImageDownloader",
    "NativeImageContractError",
    "NativeImageInput",
]
