"""
Listings API: create a listing, edit its title/description (or have them suggested from the
photos by an LLM), upload/serve/replace/delete/reorder its photos.

Photos are processed by `vinted.listing.photos.process` (EXIF stripped, 1200 px max),
stored in GCS under listing/{listing_id}/{photo_id}.jpeg and tracked in Firestore
`listings/{listing_id}.photos` (array order = display order). One file per upload request,
so the browser can upload a batch in parallel without hitting Cloud Run's request size limit.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from datetime import UTC
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import Response
from fastapi import UploadFile
from pydantic import BaseModel
from pydantic import Field

from ..listing.describe import ListingText
from ..listing.describe import describe
from ..listing.photos import MAX_BYTES
from ..listing.photos import MAX_PHOTOS_PER_LISTING
from ..listing.photos import InvalidPhoto
from ..listing.photos import process
from .api import Page
from .deps import PhotoStoreDep
from .deps import StoreDep

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/listings", tags=["listings"])


###############################################################################
#  Schemas — API Request and Response Models
###############################################################################


class ListingStatus(StrEnum):
    INACTIVE = "inactive"  # default for new listings and docs saved before statuses existed
    ACTIVE = "active"
    SOLD = "sold"


class ListingPhoto(BaseModel):
    id: str
    url: str = Field(description="Served by GET /api/listings/{id}/photos/{photo_id}")
    width: int
    height: int
    bytes: int
    created_at: datetime


class Listing(BaseModel):
    id: str
    created_at: datetime
    updated_at: datetime
    status: ListingStatus = ListingStatus.INACTIVE
    title: str | None = None
    description: str | None = None
    item_id: int | None = Field(
        default=None,
        description="ID of the item on vinted.pl once the listing is published",
    )
    notes: str | None = Field(
        default=None,
        description="Seller's notes for the LLM, e.g. 'new, never worn'",
    )
    tags: list[str] = Field(description="Free-form labels, like Jira's")
    photos: list[ListingPhoto]


class ListingUpdate(BaseModel):
    """Fields to change; omitted ones stay as they are, blank ones are cleared."""

    status: ListingStatus | None = Field(default=None, description="null is ignored")
    title: str | None = None
    description: str | None = None
    item_id: int | None = Field(default=None, gt=0)
    notes: str | None = None
    tags: list[str] | None = Field(
        default=None,
        description="Replaces all tags; trimmed, blanks and duplicates dropped",
    )


class ListingsPage(Page[Listing]):
    status_counts: dict[ListingStatus, int] = Field(
        description="Listings per status, before the status filter"
    )


class DescribeRequest(BaseModel):
    notes: str | None = Field(
        default=None,
        description="Facts the photos can't show; defaults to the listing's saved notes",
    )


class PhotoOrderUpdate(BaseModel):
    photo_ids: list[uuid.UUID] = Field(description="Every photo id of the listing, in new order")


###############################################################################
#  Helpers — Firestore Docs to API Models
###############################################################################


def _to_photo(listing_id: str, photo: dict) -> ListingPhoto:
    url = router.url_path_for("get_listing_photo", listing_id=listing_id, photo_id=photo["id"])
    return ListingPhoto(
        id=photo["id"],
        url=str(url),
        width=photo["width"],
        height=photo["height"],
        bytes=photo["bytes"],
        created_at=photo["created_at"],
    )


def _to_listing(doc: dict) -> Listing:
    return Listing(
        id=doc["id"],
        status=doc.get("status") or ListingStatus.INACTIVE,
        title=doc.get("title"),
        description=doc.get("description"),
        item_id=doc.get("item_id"),
        notes=doc.get("notes"),
        tags=doc.get("tags") or [],
        created_at=doc["created_at"],
        updated_at=doc.get("updated_at") or doc["created_at"],
        photos=[_to_photo(doc["id"], p) for p in doc.get("photos") or []],
    )


def _clean_tags(tags: list[str] | None) -> list[str]:
    """Trim and collapse whitespace; drop blanks and case-insensitive duplicates, keep order."""
    seen: set[str] = set()
    cleaned = []
    for tag in tags or []:
        tag = " ".join(tag.split())
        if tag and tag.casefold() not in seen:
            seen.add(tag.casefold())
            cleaned.append(tag)
    return cleaned


def _store_photo(listing_id: str, file: UploadFile, photos: PhotoStoreDep) -> dict:
    """Process an uploaded file and put it in GCS; returns the photo entry for Firestore."""
    # Read one byte past the limit to detect oversized files without buffering all of them.
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large")
    try:
        jpeg, width, height = process(data)
    except InvalidPhoto as e:
        raise HTTPException(status_code=422, detail=f"Invalid photo: {e}") from e

    photo_id = str(uuid.uuid4())
    return {
        "id": photo_id,
        "path": photos.upload_listing_photo(listing_id, photo_id, jpeg),
        "width": width,
        "height": height,
        "bytes": len(jpeg),
        "created_at": datetime.now(UTC),
    }


def _get_or_404(store: StoreDep, listing_id: uuid.UUID) -> dict:
    doc = store.get_listing(str(listing_id))
    if doc is None:
        raise HTTPException(status_code=404, detail="Listing not found")
    return doc


###############################################################################
#  Routes — Listings and Their Photos
###############################################################################


@router.get("")
def list_listings(
    store: StoreDep,
    status: Annotated[list[ListingStatus] | None, Query(description="Keep only these")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=200)] = 40,
) -> ListingsPage:
    """Newest first."""
    listings = [_to_listing(d) for d in store.list_listings()]
    counts = Counter(lst.status for lst in listings)
    if status:
        listings = [lst for lst in listings if lst.status in status]
    start = (page - 1) * size
    return ListingsPage(
        items=listings[start : start + size],
        total=len(listings),
        page=page,
        size=size,
        status_counts={s: counts[s] for s in ListingStatus},
    )


@router.get("/tags")
def list_listing_tags(store: StoreDep) -> list[str]:
    """Every tag used on any listing, for autocomplete; sorted case-insensitively."""
    tags: dict[str, str] = {}
    for doc in store.list_listings():
        for tag in doc.get("tags") or []:
            tags.setdefault(tag.casefold(), tag)
    return sorted(tags.values(), key=str.casefold)


@router.post("", status_code=201)
def create_listing(store: StoreDep) -> Listing:
    return _to_listing(store.create_listing())


@router.get("/{listing_id}")
def get_listing(listing_id: uuid.UUID, store: StoreDep) -> Listing:
    return _to_listing(_get_or_404(store, listing_id))


@router.patch("/{listing_id}")
def update_listing(listing_id: uuid.UUID, update: ListingUpdate, store: StoreDep) -> Listing:
    _get_or_404(store, listing_id)
    fields = update.model_dump(exclude_unset=True)
    for text in ("title", "description", "notes"):
        if text in fields:
            fields[text] = (fields[text] or "").strip() or None
    if "tags" in fields:
        fields["tags"] = _clean_tags(fields["tags"])
    if fields.get("status", "") is None:
        del fields["status"]
    if fields:
        store.update_listing(str(listing_id), fields)
    return _to_listing(_get_or_404(store, listing_id))


_DESCRIBE_ERRORS: dict[int | str, dict] = {
    409: {"description": "Listing has no photos yet"},
    502: {"description": "The LLM call failed"},
}


def _describe(
    listing_id: uuid.UUID, doc: dict, photos: PhotoStoreDep, notes: str | None
) -> ListingText:
    """Run the listing's stored photos (in display order) and the notes through the LLM."""
    data = [
        photos.download_listing_photo(str(listing_id), p["id"]) for p in doc.get("photos") or []
    ]
    data = [d for d in data if d is not None]
    if not data:
        raise HTTPException(status_code=409, detail="Listing has no photos yet")
    try:
        return describe(data, notes)
    except Exception as e:
        logger.exception("Describing listing %s failed", listing_id)
        raise HTTPException(status_code=502, detail="Failed to describe the photos") from e


@router.post("/{listing_id}/describe", responses=_DESCRIBE_ERRORS)
def describe_listing(
    listing_id: uuid.UUID,
    store: StoreDep,
    photos: PhotoStoreDep,
    body: DescribeRequest | None = None,
) -> ListingText:
    """Suggest a title and description from the listing's photos; nothing is saved."""
    doc = _get_or_404(store, listing_id)
    notes = body.notes if body and "notes" in body.model_fields_set else doc.get("notes")
    return _describe(listing_id, doc, photos, notes)


@router.post("/{listing_id}/analyze", responses=_DESCRIBE_ERRORS)
def analyze_listing(listing_id: uuid.UUID, store: StoreDep, photos: PhotoStoreDep) -> Listing:
    """Describe the photos and save the result as the title and description (overwrites)."""
    doc = _get_or_404(store, listing_id)
    text = _describe(listing_id, doc, photos, doc.get("notes"))
    store.update_listing(str(listing_id), text.model_dump())
    return _to_listing(_get_or_404(store, listing_id))


@router.delete("/{listing_id}", status_code=204)
def delete_listing(listing_id: uuid.UUID, store: StoreDep, photos: PhotoStoreDep) -> None:
    _get_or_404(store, listing_id)
    photos.delete_listing_photos(str(listing_id))
    store.delete_listing(str(listing_id))


@router.post(
    "/{listing_id}/photos",
    status_code=201,
    responses={
        409: {"description": f"Listing already has {MAX_PHOTOS_PER_LISTING} photos"},
        413: {"description": "File too large"},
        422: {"description": "Not a supported image"},
    },
)
def upload_listing_photo(
    listing_id: uuid.UUID,
    file: UploadFile,
    store: StoreDep,
    photos: PhotoStoreDep,
) -> ListingPhoto:
    """Upload one photo (JPEG, PNG, WebP or HEIC); it's stored as a JPEG, 1200 px max."""
    full = HTTPException(
        status_code=409, detail=f"A listing can have at most {MAX_PHOTOS_PER_LISTING} photos"
    )
    # Cheap early check; the transaction in add_listing_photo is what holds under parallel uploads.
    if len(_get_or_404(store, listing_id).get("photos") or []) >= MAX_PHOTOS_PER_LISTING:
        raise full
    photo = _store_photo(str(listing_id), file, photos)
    if not store.add_listing_photo(str(listing_id), photo, MAX_PHOTOS_PER_LISTING):
        photos.delete_listing_photo(str(listing_id), photo["id"])
        raise full
    return _to_photo(str(listing_id), photo)


@router.put(
    "/{listing_id}/photos/{photo_id}",
    responses={
        404: {"description": "Listing or photo not found"},
        413: {"description": "File too large"},
        422: {"description": "Not a supported image"},
    },
)
def replace_listing_photo(
    listing_id: uuid.UUID,
    photo_id: uuid.UUID,
    file: UploadFile,
    store: StoreDep,
    photos: PhotoStoreDep,
) -> ListingPhoto:
    """Replace a photo with its edited version (rotated / cropped), keeping its position.

    The new photo gets a fresh id, so the immutable cache of the old URL never goes stale.
    """
    doc = _get_or_404(store, listing_id)
    if not any(p["id"] == str(photo_id) for p in doc.get("photos") or []):
        raise HTTPException(status_code=404, detail="Photo not found")
    photo = _store_photo(str(listing_id), file, photos)
    if store.replace_listing_photo(str(listing_id), str(photo_id), photo) is None:
        # Deleted meanwhile: drop the orphaned upload.
        photos.delete_listing_photo(str(listing_id), photo["id"])
        raise HTTPException(status_code=404, detail="Photo not found")
    photos.delete_listing_photo(str(listing_id), str(photo_id))
    return _to_photo(str(listing_id), photo)


@router.get(
    "/{listing_id}/photos/{photo_id}",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}, 404: {"description": "Not in GCS"}},
)
def get_listing_photo(
    listing_id: uuid.UUID,
    photo_id: uuid.UUID,
    photos: PhotoStoreDep,
) -> Response:
    data = photos.download_listing_photo(str(listing_id), str(photo_id))
    if data is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    # Photo ids are never reused, so the bytes never change.
    return Response(
        data,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.delete("/{listing_id}/photos/{photo_id}", status_code=204)
def delete_listing_photo(
    listing_id: uuid.UUID,
    photo_id: uuid.UUID,
    store: StoreDep,
    photos: PhotoStoreDep,
) -> None:
    _get_or_404(store, listing_id)
    if store.remove_listing_photo(str(listing_id), str(photo_id)) is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    photos.delete_listing_photo(str(listing_id), str(photo_id))


@router.patch("/{listing_id}/photos")
def reorder_listing_photos(
    listing_id: uuid.UUID,
    update: PhotoOrderUpdate,
    store: StoreDep,
) -> list[ListingPhoto]:
    _get_or_404(store, listing_id)
    try:
        reordered = store.reorder_listing_photos(
            str(listing_id), [str(i) for i in update.photo_ids]
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    return [_to_photo(str(listing_id), p) for p in reordered]
