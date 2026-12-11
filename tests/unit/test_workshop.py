"""Steam Web API collection resolution: order, failures, cache, policy."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
from pathlib import Path

import pytest

from cond.errors import WorkshopError
from cond.workshop import (
    STATUS_DUPLICATE,
    STATUS_NESTED,
    STATUS_OK,
    STATUS_UNAVAILABLE,
    STATUS_WRONG_APP,
    CollectionCache,
    ResolutionPolicy,
    WorkshopClient,
)


class FakeResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self.payload = payload
        self.status = status
        self.headers = {}

    def read(self, size: int = -1) -> bytes:
        return self.payload if size < 0 else self.payload[:size]

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


class FakeOpener:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def collection_payload(collection_id: int, children: list[tuple[int, int]], *, result: int = 1) -> bytes:
    return json.dumps(
        {
            "response": {
                "result": 1,
                "resultcount": 1,
                "collectiondetails": [
                    {
                        "publishedfileid": str(collection_id),
                        "result": result,
                        "children": [
                            {"publishedfileid": str(item), "sortorder": order, "filetype": 0}
                            for item, order in children
                        ],
                    }
                ],
            }
        }
    ).encode()


def details_payload(rows: list[dict]) -> bytes:
    return json.dumps({"response": {"result": 1, "resultcount": len(rows), "publishedfiledetails": rows}}).encode()


def row(
    item_id: int,
    *,
    result: int = 1,
    title: str = "",
    consumer_app_id: int = 440900,
    creator_app_id: int = 440900,
    time_updated: int = 1_700_000_000,
) -> dict:
    return {
        "publishedfileid": str(item_id),
        "result": result,
        "title": title or f"mod {item_id}",
        "consumer_app_id": consumer_app_id,
        "creator_app_id": creator_app_id,
        "file_size": "1024",
        "time_updated": time_updated,
    }


def client(responses: list[object], **kwargs) -> tuple[WorkshopClient, FakeOpener]:
    opener = FakeOpener(responses)
    return (
        WorkshopClient(
            opener=opener,
            min_interval=0,
            sleep=lambda _seconds: None,
            backoff=0,
            **kwargs,
        ),
        opener,
    )


def test_collection_order_uses_sortorder_with_gaps_and_dedupes_first_occurrence():
    children = [(111, 3), (222, 1), (333, 2), (222, 9)]
    api, opener = client(
        [
            FakeResponse(collection_payload(42, children)),
            FakeResponse(details_payload([row(111), row(222), row(333)])),
        ]
    )
    resolved = api.resolve_collection(42)
    assert resolved.items == (222, 333, 111)
    assert resolved.duplicates == (222,)
    assert resolved.mod_ids == "222,333,111"
    assert [entry.status for entry in resolved.entries].count(STATUS_DUPLICATE) == 1
    assert any("duplicate" in warning for warning in resolved.warnings)
    # Two POSTs, no API key and no Authorization header.
    assert len(opener.requests) == 2
    assert opener.requests[0].get_header("Authorization") is None


def test_unavailable_nested_and_wrong_app_items_are_explicit():
    children = [(111, 1), (222, 2), (333, 3), (444, 4)]
    api, _ = client(
        [
            FakeResponse(collection_payload(7, children)),
            FakeResponse(
                details_payload(
                    [
                        row(111),
                        row(222, result=9),
                        row(333, creator_app_id=766),
                        row(444, consumer_app_id=12345),
                    ]
                )
            ),
        ]
    )
    resolved = api.resolve_collection(7)
    assert resolved.items == (111,)
    statuses = {entry.item_id: entry.status for entry in resolved.entries}
    assert statuses[222] == STATUS_UNAVAILABLE
    assert statuses[333] == STATUS_NESTED
    assert statuses[444] == STATUS_WRONG_APP
    assert len(resolved.warnings) == 3


def test_template_title_is_kept_verbatim():
    api, _ = client(
        [
            FakeResponse(collection_payload(7, [(111, 1)])),
            FakeResponse(details_payload([row(111, title="[Legacy] Pippi — Server Management")])),
        ]
    )
    resolved = api.resolve_collection(7)
    assert resolved.titles()[111] == "[Legacy] Pippi — Server Management"


def test_collection_that_is_not_a_collection_fails_closed():
    api, _ = client([FakeResponse(collection_payload(7, [], result=9))])
    with pytest.raises(WorkshopError, match="could not be resolved"):
        api.resolve_collection(7)


def test_empty_collection_resolves_to_zero_items():
    api, _ = client(
        [
            FakeResponse(collection_payload(7, [])),
            FakeResponse(details_payload([])),
        ]
    )
    resolved = api.resolve_collection(7)
    assert resolved.items == ()
    assert resolved.warnings == ()


def test_more_than_the_item_limit_is_refused():
    children = [(1000 + index, index + 1) for index in range(501)]
    api, _ = client([FakeResponse(collection_payload(7, children))])
    with pytest.raises(WorkshopError, match="limit is 500"):
        api.resolve_collection(7)


def test_500_is_retried_then_succeeds():
    http_error = urllib.error.HTTPError("https://api.steampowered.com", 500, "boom", email.message.Message(), None)
    api, opener = client(
        [
            http_error,
            FakeResponse(collection_payload(7, [(111, 1)])),
            FakeResponse(details_payload([row(111)])),
        ],
        retries=1,
    )
    resolved = api.resolve_collection(7)
    assert resolved.items == (111,)
    assert len(opener.requests) == 3


def test_429_honours_retry_after():
    sleeps: list[float] = []
    message = email.message.Message()
    message["Retry-After"] = "2"
    http_error = urllib.error.HTTPError(
        "https://api.steampowered.com", 429, "slow down", message, io.BytesIO(b'{"retry_after": 1.5}')
    )
    opener = FakeOpener(
        [
            http_error,
            FakeResponse(collection_payload(7, [(111, 1)])),
            FakeResponse(details_payload([row(111)])),
        ]
    )
    api = WorkshopClient(opener=opener, min_interval=0, retries=1, backoff=0, sleep=sleeps.append)
    api.resolve_collection(7)
    assert sleeps == [1.5]


def test_4xx_is_permanent_and_not_retried():
    http_error = urllib.error.HTTPError("https://api.steampowered.com", 403, "no", email.message.Message(), None)
    api, opener = client([http_error], retries=3)
    with pytest.raises(WorkshopError, match="HTTP 403"):
        api.collection_details(7)
    assert len(opener.requests) == 1


def test_malformed_json_is_an_error_not_an_empty_success():
    api, _ = client([FakeResponse(b"<html>not json</html>")])
    with pytest.raises(WorkshopError, match="not JSON"):
        api.collection_details(7)


def test_oversized_response_is_refused():
    api, _ = client([FakeResponse(b"x" * 2048)], max_response_bytes=1024)
    with pytest.raises(WorkshopError, match="exceeded"):
        api.collection_details(7)


def test_network_failure_is_reported_without_leaking_details():
    api, _ = client([urllib.error.URLError("name resolution failed")], retries=0)
    with pytest.raises(WorkshopError, match="cannot reach the Steam Web API"):
        api.collection_details(7)


def test_cache_round_trip_and_identity_check(tmp_path: Path):
    cache = CollectionCache(tmp_path / "collection-cache.json")
    api, _ = client(
        [
            FakeResponse(collection_payload(7, [(111, 1), (222, 2)])),
            FakeResponse(details_payload([row(111, title="One"), row(222, title="Two", time_updated=9)])),
        ]
    )
    resolved = api.resolve_collection(7)
    cache.store(resolved)
    loaded = cache.load(7)
    assert loaded is not None
    assert loaded.items == (111, 222)
    assert loaded.titles()[111] == "One"
    assert loaded.cached is True
    assert loaded.signature()[1][1] == 9
    assert cache.load(8) is None


def test_corrupt_cache_is_ignored(tmp_path: Path):
    path = tmp_path / "collection-cache.json"
    path.write_text("{not json", encoding="utf-8")
    assert CollectionCache(path).load(7) is None


def test_policy_requires_opt_in_for_empty_and_unusable_items():
    api, _ = client(
        [
            FakeResponse(collection_payload(7, [(111, 1), (222, 2)])),
            FakeResponse(details_payload([row(111), row(222, result=9)])),
        ]
    )
    resolved = api.resolve_collection(7)
    with pytest.raises(WorkshopError, match="unusable"):
        ResolutionPolicy().apply(resolved)
    policy = ResolutionPolicy(skip_unavailable=True)
    assert policy.apply(resolved) == (111,)
    assert policy.warnings
    unavailable_only = resolved.__class__(
        collection_id=7,
        resolved_at=0.0,
        items=(),
        entries=(),
        duplicates=(),
        skipped=(),
    )
    with pytest.raises(WorkshopError, match="no usable mods"):
        ResolutionPolicy(allow_empty=False).apply(unavailable_only)
    assert ResolutionPolicy(allow_empty=True).apply(unavailable_only) == ()


def test_nested_collection_is_not_expanded():
    api, _ = client(
        [
            FakeResponse(collection_payload(7, [(111, 1)])),
            FakeResponse(details_payload([row(111, creator_app_id=766)])),
        ]
    )
    resolved = api.resolve_collection(7)
    assert resolved.items == ()
    assert resolved.entries[0].status == STATUS_NESTED
    with pytest.raises(WorkshopError, match="nested"):
        ResolutionPolicy().apply(resolved)


def test_ok_status_is_the_only_status_that_activates():
    assert STATUS_OK == "ok"
