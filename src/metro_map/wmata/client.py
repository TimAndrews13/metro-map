"""Thin HTTP client for the WMATA API."""

from __future__ import annotations

from types import TracebackType
from typing import Any

import httpx

from metro_map.config import USER_AGENT, WMATA_BASE_URL


class WmataClient:
    """Synchronous WMATA client used by the probe command.

    The API key is sent as the ``api_key`` header on every request and is never
    logged or returned to callers.
    """

    def __init__(self, api_key: str, *, timeout: float = 20.0) -> None:
        self._client = httpx.Client(
            base_url=WMATA_BASE_URL,
            timeout=timeout,
            follow_redirects=True,
            headers={"api_key": api_key, "User-Agent": USER_AGENT},
        )

    def __enter__(self) -> WmataClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get_json(self, path: str) -> tuple[httpx.Response, Any]:
        """GET a JSON endpoint. Returns ``(response, payload)``.

        ``payload`` is ``None`` for error responses so callers can report the
        status without trying to parse an HTML error page as JSON.
        """
        response = self._client.get(path, headers={"Accept": "application/json"})
        if response.status_code >= 400 or not response.content:
            return response, None
        payload: Any = response.json()
        return response, payload

    def get_bytes(self, path: str) -> tuple[httpx.Response, bytes]:
        """GET a binary endpoint such as a GTFS-Realtime protobuf feed."""
        response = self._client.get(
            path,
            headers={"Accept": "application/x-protobuf, application/octet-stream"},
        )
        return response, response.content

    def stream_headers(self, path: str) -> tuple[int, int | None, str]:
        """Open a streaming GET and return status, size, and content type.

        The body is not downloaded, so this is safe against the multi-megabyte
        static GTFS archive.
        """
        with self._client.stream("GET", path) as response:
            content_length = response.headers.get("content-length", "")
            size = int(content_length) if content_length.isdigit() else None
            content_type = response.headers.get("content-type", "")
            return response.status_code, size, content_type
