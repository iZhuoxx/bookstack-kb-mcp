"""Minimal async client for the BookStack REST API."""
from __future__ import annotations

import asyncio
import re
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx

from .config import BookStackCredential


class BookStackError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"BookStack API {status}: {message}")
        self.status = status
        self.message = message


class BookStack:
    def __init__(self, base_url: str, public_url: str, cred: BookStackCredential,
                 client: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.public_url = public_url.rstrip("/")
        self.cred = cred
        self._client = client or httpx.AsyncClient(timeout=30)

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        headers = kw.pop("headers", {})
        headers["Authorization"] = self.cred.auth_header
        url = f"{self.base_url}/api/{path.lstrip('/')}"
        r = await self._client.request(method, url, headers=headers, **kw)
        if r.status_code == 429:
            # BookStack limits API calls per user (API_REQUESTS_PER_MIN, default 180);
            # wait once if the wait is short, then give up with a clear error
            wait = float(r.headers.get("retry-after") or 5)
            if wait <= 10:
                await asyncio.sleep(wait)
                r = await self._client.request(method, url, headers=headers, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message", r.text)
            except Exception:
                msg = r.text[:200]
            raise BookStackError(r.status_code, msg)
        return r

    async def get(self, path: str, params: dict | None = None) -> Any:
        return (await self._request("GET", path, params=params)).json()

    async def put(self, path: str, body: dict) -> Any:
        return (await self._request("PUT", path, json=body)).json()

    async def post(self, path: str, body: dict) -> Any:
        return (await self._request("POST", path, json=body)).json()

    async def upload_image(self, page_id: int, data: bytes, filename: str, mime: str, name: str) -> dict:
        """Add an image to the page's gallery (needs edit rights on the page)."""
        return (await self._request("POST", "image-gallery",
                                    data={"type": "gallery", "uploaded_to": str(page_id), "name": name},
                                    files={"image": (filename, data, mime)})).json()

    async def get_bytes(self, path: str) -> bytes:
        return (await self._request("GET", path)).content

    async def paginate(self, path: str, params: dict | None = None, page_size: int = 500
                       ) -> AsyncIterator[dict]:
        offset = 0
        while True:
            p = dict(params or {}, count=page_size, offset=offset)
            data = await self.get(path, p)
            rows = data.get("data", [])
            for row in rows:
                yield row
            offset += len(rows)
            if not rows or offset >= data.get("total", 0):
                return

    # ---- typed helpers -------------------------------------------------
    async def page(self, page_id: int) -> dict:
        return await self.get(f"pages/{page_id}")

    async def book(self, book_id: int) -> dict:
        return await self.get(f"books/{book_id}")

    async def chapter(self, chapter_id: int) -> dict:
        return await self.get(f"chapters/{chapter_id}")

    async def visible_page_ids(self) -> set[int]:
        """Pages this token's user may view. BookStack applies role and
        entity permissions to list endpoints, so this is the source of truth."""
        return {p["id"] async for p in self.paginate("pages", {"sort": "+id"})}

    async def page_images(self, page_id: int) -> list[dict]:
        return [img async for img in self.paginate("image-gallery",
                                                    {"filter[uploaded_to]": page_id}, 100)]

    async def resolve_page_url(self, url: str) -> int:
        """Accept /link/{id} or /books/{book}/page/{slug} links."""
        path = urlparse(url).path
        m = re.search(r"/link/(\d+)", path)
        if m:
            return int(m.group(1))
        m = re.search(r"/books/([^/]+)/page/([^/#?]+)", path)
        if not m:
            raise ValueError("not a BookStack page link")
        book_slug, slug = m.group(1), m.group(2)
        data = await self.get("pages", {"filter[slug]": slug, "count": 100})
        for p in data.get("data", []):
            if p.get("book_slug") == book_slug:
                return int(p["id"])
        raise BookStackError(404, "page not found or not visible")

    # ---- URLs ----------------------------------------------------------
    def page_url(self, page: dict) -> str:
        return f"{self.public_url}/books/{page['book_slug']}/page/{page['slug']}"

    def page_link(self, page_id: int) -> str:
        return f"{self.public_url}/link/{page_id}"

