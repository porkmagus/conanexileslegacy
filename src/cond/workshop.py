"""Official Steam Web API access for Workshop collections.

The runtime supports one public Workshop collection without a Steam account or
an API key. Two documented ``ISteamRemoteStorage`` calls are enough, and both
were verified against the live API:

``GetCollectionDetails``
    children of a collection with the author's ``sortorder``.

``GetPublishedFileDetails``
    per-item ``result``, ``title``, ``consumer_app_id`` and ``creator_app_id``.

Design rules
------------
* HTTPS only, host fixed, redirects refused, every response size-capped.
* Bounded timeout, bounded retries with backoff, bounded ``Retry-After``.
* ``sortorder`` is the load order, with API order as a stable tie-break. It is
  never sorted by id, title or popularity.
* An item that cannot be resolved is an explicit status, not a silent skip.
* Nested collections are rejected: a collection is created in app 766, so a
  child with ``creator_app_id == 766`` is one and is not expanded.
* The cache records the last *validated* resolution for previews and
  diagnostics. It never authorises an activation by itself.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import WORKSHOP_APP_ID
from .errors import WorkshopError
from .ini import write_text_atomic

API_BASE = "https://api.steampowered.com"
COLLECTION_PATH = "/ISteamRemoteStorage/GetCollectionDetails/v1/"
DETAILS_PATH = "/ISteamRemoteStorage/GetPublishedFileDetails/v1/"

# A collection larger than this is refused instead of expanded: the limit keeps
# one bad configuration from generating an unbounded download or memory spike.
MAX_COLLECTION_ITEMS = 500
MAX_METADATA_BATCH = 100
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_RETRY_AFTER = 30.0
CACHE_SCHEMA = 1
COLLECTION_APP_ID = 766  # Steam creates Workshop collections inside this app.

USER_AGENT = "conanexileslegacy-conand/1.1 (+https://github.com/porkmagus/conanexileslegacy)"

STATUS_OK = "ok"
STATUS_DUPLICATE = "duplicate"
STATUS_UNAVAILABLE = "unavailable"
STATUS_NESTED = "nested-collection"
STATUS_WRONG_APP = "wrong-app"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an error instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_opener(request: urllib.request.Request, timeout: float):
    opener = urllib.request.build_opener(_NoRedirect())
    return opener.open(request, timeout=timeout)


@dataclass(frozen=True)
class CollectionChild:
    publishedfileid: int
    sortorder: int
    filetype: int

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.publishedfileid,
            "sortorder": self.sortorder,
            "filetype": self.filetype,
        }


@dataclass(frozen=True)
class CollectionDetails:
    collection_id: int
    result: int
    children: tuple[CollectionChild, ...]


@dataclass(frozen=True)
class ModMetadata:
    """One row from ``GetPublishedFileDetails``."""

    publishedfileid: int
    result: int
    title: str = ""
    consumer_app_id: int | None = None
    creator_app_id: int | None = None
    file_size: int = 0
    time_updated: int | None = None
    visibility: int | None = None
    banned: bool = False

    @property
    def available(self) -> bool:
        return self.result == 1

    @property
    def nested_collection(self) -> bool:
        return self.creator_app_id == COLLECTION_APP_ID

    @property
    def wrong_app(self) -> bool:
        return (
            self.available
            and self.consumer_app_id is not None
            and self.consumer_app_id != WORKSHOP_APP_ID
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.publishedfileid,
            "result": self.result,
            "title": self.title,
            "consumer_app_id": self.consumer_app_id,
            "creator_app_id": self.creator_app_id,
            "file_size": self.file_size,
            "time_updated": self.time_updated,
        }


@dataclass(frozen=True)
class ResolvedItem:
    item_id: int
    order: int | None
    sortorder: int
    status: str
    metadata: ModMetadata | None = None
    detail: str = ""

    @property
    def title(self) -> str:
        return self.metadata.title if self.metadata else ""

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.item_id,
            "order": self.order,
            "sortorder": self.sortorder,
            "status": self.status,
            "title": self.title,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ResolvedCollection:
    """A resolved collection: ordered ids plus every decision made about them."""

    collection_id: int
    resolved_at: float
    items: tuple[int, ...]
    entries: tuple[ResolvedItem, ...]
    duplicates: tuple[int, ...] = ()
    skipped: tuple[ResolvedItem, ...] = ()
    warnings: tuple[str, ...] = ()
    cached: bool = False

    @property
    def mod_ids(self) -> str:
        return ",".join(str(item) for item in self.items)

    def titles(self) -> dict[int, str]:
        return {entry.item_id: entry.title for entry in self.entries if entry.title}

    def signature(self) -> tuple[tuple[int, int | None, str], ...]:
        """Metadata fingerprint used to decide whether a re-download is worthwhile.

        Only ``time_updated`` and the item's status are compared; it is a cheap
        hint, never proof. Content hashes remain authoritative.
        """
        return tuple(
            (
                entry.item_id,
                entry.metadata.time_updated if entry.metadata else None,
                entry.status,
            )
            for entry in self.entries
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "collection_id": self.collection_id,
            "resolved_at": self.resolved_at,
            "ids": list(self.items),
            "mod_ids": self.mod_ids,
            "entries": [entry.as_dict() for entry in self.entries],
            "duplicates": list(self.duplicates),
            "skipped": [entry.as_dict() for entry in self.skipped],
            "warnings": list(self.warnings),
            "cached": self.cached,
        }


class WorkshopClient:
    """Small, bounded client for the two public ``ISteamRemoteStorage`` calls."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        retries: int = 2,
        api_base: str = API_BASE,
        opener: Callable[[urllib.request.Request, float], Any] | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        backoff: float = 1.0,
        min_interval: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.timeout = timeout
        self.retries = max(0, retries)
        self.api_base = api_base.rstrip("/")
        self.opener = opener or _default_opener
        self.max_response_bytes = max_response_bytes
        self.backoff = backoff
        self.min_interval = min_interval
        self.clock = clock
        self.sleep = sleep
        self._last_call = 0.0
        self.calls = 0

    # ---- transport ------------------------------------------------------
    def _throttle(self) -> None:
        if self.min_interval <= 0 or self._last_call <= 0:
            self._last_call = self.clock()
            return
        wait = self.min_interval - (self.clock() - self._last_call)
        if wait > 0:
            self.sleep(wait)
        self._last_call = self.clock()

    def _post(self, path: str, fields: Sequence[tuple[str, str]]) -> dict[str, Any]:
        body = urllib.parse.urlencode(list(fields)).encode("utf-8")
        last_error: WorkshopError | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            self.calls += 1
            request = urllib.request.Request(
                self.api_base + path,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                with self.opener(request, self.timeout) as response:
                    payload = response.read(self.max_response_bytes + 1)
                if len(payload) > self.max_response_bytes:
                    raise WorkshopError(
                        f"Steam API response exceeded {self.max_response_bytes} bytes",
                        hint="the request was refused instead of being parsed partially",
                    )
                return _parse_response(payload)
            except urllib.error.HTTPError as error:
                retryable = error.code == 429 or 500 <= error.code < 600
                detail = f"Steam API HTTP {error.code}"
                if retryable and attempt < self.retries:
                    delay = _retry_after(error)
                    last_error = WorkshopError(detail)
                    self.sleep(delay if delay is not None else self.backoff * (2**attempt))
                    continue
                hint = (
                    "Steam may be rate limiting this host; retry later"
                    if retryable
                    else "the Steam Web API rejected the request; check egress and retry"
                )
                raise WorkshopError(detail, hint=hint) from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                reason = getattr(error, "reason", error)
                last_error = WorkshopError(f"cannot reach the Steam Web API: {reason}")
                if attempt < self.retries:
                    self.sleep(self.backoff * (2**attempt))
                    continue
                raise last_error from None
        assert last_error is not None  # pragma: no cover - loop always raises or returns
        raise last_error

    # ---- API calls ------------------------------------------------------
    def collection_details(self, collection_id: int) -> CollectionDetails:
        payload = self._post(
            COLLECTION_PATH,
            [("collectioncount", "1"), ("publishedfileids[0]", str(collection_id))],
        )
        details = payload.get("collectiondetails")
        if not isinstance(details, list) or not details:
            raise WorkshopError(
                f"Steam returned no collection details for {collection_id}",
                hint="check that the id is a public Workshop collection",
            )
        return _parse_collection(collection_id, details[0])

    def published_file_details(self, ids: Iterable[int]) -> dict[int, ModMetadata]:
        wanted = sorted({int(item) for item in ids})
        result: dict[int, ModMetadata] = {}
        for start in range(0, len(wanted), MAX_METADATA_BATCH):
            batch = wanted[start : start + MAX_METADATA_BATCH]
            fields: list[tuple[str, str]] = [("itemcount", str(len(batch)))]
            fields.extend((f"publishedfileids[{index}]", str(item)) for index, item in enumerate(batch))
            payload = self._post(DETAILS_PATH, fields)
            rows = payload.get("publishedfiledetails")
            if not isinstance(rows, list):
                raise WorkshopError("Steam returned no file details")
            for row in rows:
                metadata = _parse_metadata(row)
                if metadata is not None:
                    result[metadata.publishedfileid] = metadata
        return result

    # ---- resolution ------------------------------------------------------
    def resolve_collection(self, collection_id: int) -> ResolvedCollection:
        details = self.collection_details(collection_id)
        if details.result != 1:
            raise WorkshopError(
                f"collection {collection_id} could not be resolved (Steam result {details.result})",
                hint="the collection may be private, deleted, or not a collection id",
            )
        if len(details.children) > MAX_COLLECTION_ITEMS:
            raise WorkshopError(
                f"collection {collection_id} has {len(details.children)} entries; the limit is "
                f"{MAX_COLLECTION_ITEMS}",
                hint="use an explicit MOD_IDS list for stacks this large",
            )

        metadata = self.published_file_details(child.publishedfileid for child in details.children)
        ordered = sorted(
            enumerate(details.children),
            key=lambda pair: (pair[1].sortorder, pair[0]),
        )
        seen: set[int] = set()
        duplicates: list[int] = []
        entries: list[ResolvedItem] = []
        items: list[int] = []
        order = 0
        for _index, child in ordered:
            item_id = child.publishedfileid
            if item_id in seen:
                duplicates.append(item_id)
                entries.append(
                    ResolvedItem(
                        item_id=item_id,
                        order=None,
                        sortorder=child.sortorder,
                        status=STATUS_DUPLICATE,
                        metadata=metadata.get(item_id),
                        detail="later duplicate ignored; the first occurrence wins",
                    )
                )
                continue
            seen.add(item_id)
            meta = metadata.get(item_id)
            status, detail = _classify(meta)
            if status == STATUS_OK:
                order += 1
                items.append(item_id)
                entries.append(
                    ResolvedItem(
                        item_id=item_id,
                        order=order,
                        sortorder=child.sortorder,
                        status=status,
                        metadata=meta,
                    )
                )
            else:
                entries.append(
                    ResolvedItem(
                        item_id=item_id,
                        order=None,
                        sortorder=child.sortorder,
                        status=status,
                        metadata=meta,
                        detail=detail,
                    )
                )

        skipped = tuple(entry for entry in entries if entry.status not in (STATUS_OK, STATUS_DUPLICATE))
        warnings = _warnings(collection_id, duplicates, skipped)
        return ResolvedCollection(
            collection_id=collection_id,
            resolved_at=time.time(),
            items=tuple(items),
            entries=tuple(entries),
            duplicates=tuple(duplicates),
            skipped=skipped,
            warnings=warnings,
        )


def _parse_response(payload: bytes) -> dict[str, Any]:
    try:
        document = json.loads(payload.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError):
        raise WorkshopError(
            "Steam returned a response that is not JSON",
            hint="a proxy or captive portal may be intercepting HTTPS",
        ) from None
    if not isinstance(document, dict) or not isinstance(document.get("response"), dict):
        raise WorkshopError("Steam returned an unexpected response shape")
    return document["response"]


def _parse_collection(collection_id: int, row: object) -> CollectionDetails:
    if not isinstance(row, dict):
        raise WorkshopError(f"Steam returned malformed collection details for {collection_id}")
    try:
        result = int(row.get("result", 0))
    except (TypeError, ValueError):
        result = 0
    children: list[CollectionChild] = []
    for child in row.get("children") or []:
        if not isinstance(child, dict):
            continue
        try:
            item_id = int(child["publishedfileid"])
            sortorder = int(child.get("sortorder") or 0)
            filetype = int(child.get("filetype") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if item_id <= 0:
            continue
        children.append(CollectionChild(item_id, sortorder, filetype))
    return CollectionDetails(collection_id=collection_id, result=result, children=tuple(children))


def _parse_metadata(row: object) -> ModMetadata | None:
    if not isinstance(row, dict):
        return None
    try:
        item_id = int(row["publishedfileid"])
        result = int(row.get("result", 0))
    except (KeyError, TypeError, ValueError):
        return None
    if item_id <= 0:
        return None

    def _integer(name: str) -> int | None:
        value = row.get(name)
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    return ModMetadata(
        publishedfileid=item_id,
        result=result,
        title=str(row.get("title") or ""),
        consumer_app_id=_integer("consumer_app_id"),
        creator_app_id=_integer("creator_app_id"),
        file_size=_integer("file_size") or 0,
        time_updated=_integer("time_updated"),
        visibility=_integer("visibility"),
        banned=bool(row.get("banned")),
    )


def _classify(metadata: ModMetadata | None) -> tuple[str, str]:
    if metadata is None:
        return STATUS_UNAVAILABLE, "Steam returned no metadata for this item"
    if not metadata.available:
        return STATUS_UNAVAILABLE, f"Steam result {metadata.result} (missing or private)"
    if metadata.nested_collection:
        return STATUS_NESTED, "nested collections are not supported"
    if metadata.wrong_app:
        return STATUS_WRONG_APP, f"Workshop item belongs to app {metadata.consumer_app_id}, not {WORKSHOP_APP_ID}"
    return STATUS_OK, ""


def _warnings(
    collection_id: int, duplicates: Sequence[int], skipped: Sequence[ResolvedItem]
) -> tuple[str, ...]:
    messages: list[str] = []
    if duplicates:
        messages.append(
            f"collection {collection_id} lists {len(duplicates)} duplicate entr"
            f"{'y' if len(duplicates) == 1 else 'ies'}; the first occurrence is used"
        )
    for entry in skipped:
        label = f"{entry.title} ({entry.item_id})" if entry.title else str(entry.item_id)
        if entry.status == STATUS_UNAVAILABLE:
            messages.append(f"{label} is unavailable: {entry.detail}")
        elif entry.status == STATUS_NESTED:
            messages.append(f"{label} is a nested collection, which is not supported")
        elif entry.status == STATUS_WRONG_APP:
            messages.append(f"{label} is not a Conan Exiles Workshop item: {entry.detail}")
    return tuple(messages)


def _retry_after(error: urllib.error.HTTPError) -> float | None:
    """Seconds to wait from a 429: JSON body first, then the header."""
    body = None
    try:
        body = error.read(8192)
    except Exception:
        body = None
    if body:
        try:
            value = json.loads(body.decode("utf-8")).get("retry_after")
            if value is not None:
                return max(0.0, min(MAX_RETRY_AFTER, float(value)))
        except (AttributeError, TypeError, ValueError):
            pass
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    if not value:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(MAX_RETRY_AFTER, seconds))


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------
@dataclass
class CollectionCache:
    """Last successfully validated resolution, for preview and diagnostics."""

    path: Path

    def load(self, collection_id: int) -> ResolvedCollection | None:
        if not self.path.is_file():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA:
            return None
        try:
            if int(data.get("collection_id")) != int(collection_id):
                return None
            entries = tuple(
                ResolvedItem(
                    item_id=int(entry["id"]),
                    order=int(entry["order"]) if entry.get("order") is not None else None,
                    sortorder=int(entry.get("sortorder") or 0),
                    status=str(entry.get("status") or STATUS_UNAVAILABLE),
                    metadata=ModMetadata(
                        publishedfileid=int(entry["id"]),
                        result=1,
                        title=str(entry.get("title") or ""),
                        time_updated=int(entry["time_updated"]) if entry.get("time_updated") is not None else None,
                    ),
                    detail=str(entry.get("detail") or ""),
                )
                for entry in data.get("entries", [])
            )
            items = tuple(int(item) for item in data.get("ids", []))
            resolved_at = float(data.get("resolved_at") or 0)
        except (KeyError, TypeError, ValueError):
            return None
        return ResolvedCollection(
            collection_id=int(collection_id),
            resolved_at=resolved_at,
            items=items,
            entries=entries,
            duplicates=tuple(int(item) for item in data.get("duplicates", [])),
            skipped=tuple(entry for entry in entries if entry.status not in (STATUS_OK, STATUS_DUPLICATE)),
            warnings=tuple(str(item) for item in data.get("warnings", [])),
            cached=True,
        )

    def store(self, resolved: ResolvedCollection) -> None:
        entries = []
        for entry in resolved.entries:
            entries.append(
                {
                    "id": entry.item_id,
                    "order": entry.order,
                    "sortorder": entry.sortorder,
                    "status": entry.status,
                    "title": entry.title,
                    "time_updated": entry.metadata.time_updated if entry.metadata else None,
                    "detail": entry.detail,
                }
            )
        payload = {
            "schema": CACHE_SCHEMA,
            "collection_id": resolved.collection_id,
            "resolved_at": resolved.resolved_at,
            "ids": list(resolved.items),
            "entries": entries,
            "duplicates": list(resolved.duplicates),
            "warnings": list(resolved.warnings),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self.path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o640)


@dataclass
class ResolutionPolicy:
    """How strictly a resolved collection is turned into a managed set."""

    allow_empty: bool = False
    skip_unavailable: bool = False
    warnings: list[str] = field(default_factory=list)

    def apply(self, resolved: ResolvedCollection) -> tuple[int, ...]:
        """Return the ids to activate or raise :class:`WorkshopError`."""
        problems = list(resolved.skipped)
        if problems and not self.skip_unavailable:
            described = ", ".join(
                f"{item.item_id} ({item.status})" for item in problems
            )
            raise WorkshopError(
                f"collection {resolved.collection_id} has {len(problems)} unusable entr"
                f"{'y' if len(problems) == 1 else 'ies'}: {described}",
                hint=(
                    "remove them from the collection, or set MOD_SKIP_UNAVAILABLE=true to "
                    "activate the remaining items deliberately"
                ),
            )
        if problems and self.skip_unavailable:
            self.warnings.extend(resolved.warnings)
        if not resolved.items and not self.allow_empty:
            raise WorkshopError(
                f"collection {resolved.collection_id} resolves to no usable mods",
                hint=(
                    "refusing to clear the active mod set; fix the collection, or set "
                    "MOD_ALLOW_EMPTY=true to activate an empty set deliberately"
                ),
            )
        return resolved.items
