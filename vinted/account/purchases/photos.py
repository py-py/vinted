"""
Backfill purchase item photos into GCS.
"""

from __future__ import annotations

import asyncio

from ...storage import PhotoStore
from ...utils import vinted_client

_MAX_CONCURRENT_UPLOADS = 8


async def backfill_photos(
    items: list[tuple[int, list[str]]],
    store: PhotoStore | None = None,
) -> None:
    """Upload photos to GCS for the given (item_id, photo_urls) pairs."""
    tasks_args = [(item_id, url) for item_id, urls in items for url in urls]
    if not tasks_args:
        print("-> photos: nothing to upload")
        return

    photo_store: PhotoStore = store or PhotoStore()
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_UPLOADS)

    async with vinted_client() as client:

        async def _upload(item_id: int, url: str) -> None:
            async with semaphore:
                await photo_store.upload_photo(item_id, url, client)

        print(f"-> photos: {len(tasks_args)} URLs to process")
        await asyncio.gather(*(_upload(iid, u) for iid, u in tasks_args))
