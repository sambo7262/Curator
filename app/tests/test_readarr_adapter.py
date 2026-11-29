"""Phase-2 adapter coverage: ReadarrAdapter graceful degradation + the breaker (ARR-02).

The load-bearing requirement: a Readarr fault must NEVER crash or gate the music path.
- test_empty                 : an empty wanted envelope -> get_wanted() == [] (no exception).
- test_garbage_skips_and_logs: garbage/malformed records are SKIPPED+logged; only the valid
                               ones become GapItems; no exception is raised.
- test_5xx_returns_empty     : a 500 from Readarr -> get_wanted() == [] (fault swallowed in _paged).
- test_breaker_opens         : a ReadarrAdapter that always raises, wrapped in a CircuitBreaker,
                               returns [] every call past the threshold and NEVER raises.

Offline-only (conftest httpx.MockTransport); real run is Python 3.12 at CI/NAS.
"""
import logging

import httpx

from adapters.breaker import CircuitBreaker
from adapters.readarr import ReadarrAdapter
from core.manifest import Manifest
from core.quality import Profile


def _adapter(client) -> ReadarrAdapter:
    return ReadarrAdapter("http://test-arr", "k", client)


def test_empty(httpx_client):
    """ARR-02: an empty wanted envelope yields [] without raising."""
    client = httpx_client({"wanted/missing": "readarr_empty", "wanted/cutoff": "readarr_empty"})
    assert _adapter(client).get_wanted() == []


def test_garbage_skips_and_logs(httpx_client, caplog):
    """ARR-02: bad records (missing id, non-dict) are skipped+logged; valid ones survive; no raise."""
    # readarr_garbage has 4 records per route: 1 valid (id=401), 1 missing-id (skip),
    # 1 non-dict string (skip), 1 valid-with-null-fields (id=404). Served on BOTH routes.
    client = httpx_client({"wanted/missing": "readarr_garbage", "wanted/cutoff": "readarr_garbage"})
    with caplog.at_level(logging.WARNING):
        gaps = _adapter(client).get_wanted()

    # 2 valid records per route x 2 routes (missing + cutoff) = 4 GapItems.
    assert len(gaps) == 4
    assert {g.arr_id for g in gaps} == {"401", "404"}
    assert all(g.kind == "book" and g.arr_app == "readarr" for g in gaps)
    # the null-field record still maps (valid id) but with None metadata
    null_rec = next(g for g in gaps if g.arr_id == "404")
    assert null_rec.title is None and null_rec.artist_or_author is None
    # the bad records were logged, not raised
    assert any("skipping" in r.message.lower() or "missing id" in r.message.lower()
               for r in caplog.records)


def test_missing_api_key_raises(httpx_client):
    """CR-01: a None/empty READARR_API_KEY raises at construction (the caller catches this to skip
    Readarr) rather than building {"X-Api-Key": None} and failing opaquely on first request."""
    import pytest
    for bad in (None, ""):
        with pytest.raises(ValueError, match="READARR_API_KEY"):
            ReadarrAdapter("http://test-arr", bad, httpx_client({}))


def test_5xx_returns_empty():
    """ARR-02: a 5xx from Readarr is swallowed in _paged -> get_wanted() == [] (music unaffected)."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "readarr is down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).get_wanted() == []


def test_breaker_opens():
    """ARR-02: a hard-down Readarr trips the breaker -> get_wanted() returns [] and never raises."""
    class _AlwaysRaises:
        app = "readarr"

        def get_wanted(self):
            raise RuntimeError("readarr exploded")

    breaker = CircuitBreaker(_AlwaysRaises(), fail_threshold=3)
    # Call past the threshold; every call must return [] and never propagate the exception.
    for _ in range(breaker.fail_threshold + 2):
        assert breaker.get_wanted() == []
    assert breaker._open()              # breaker latched open after repeated faults
    assert breaker.app == "readarr"     # drop-in ArrAdapter identity preserved


def test_breaker_recovers_after_cooldown():
    """WR-04: once the cooldown elapses the breaker goes half-open, and a now-healthy inner call
    CLOSES it — books re-enable automatically without a process restart."""
    class _Flaky:
        app = "readarr"

        def __init__(self):
            self.healthy = False

        def get_wanted(self):
            if not self.healthy:
                raise RuntimeError("readarr down")
            return ["recovered"]

    inner = _Flaky()
    # reset_after=0 -> the cooldown is always 'elapsed', so the call after open is half-open.
    breaker = CircuitBreaker(inner, fail_threshold=2, reset_after=0.0)

    assert breaker.get_wanted() == []   # failure 1
    assert breaker.get_wanted() == []   # failure 2 -> tripped/open
    assert breaker._open()

    # Readarr recovers; the next (half-open) trial call succeeds and closes the breaker.
    inner.healthy = True
    assert breaker.get_wanted() == ["recovered"]
    assert not breaker._open()          # closed again — recovery is automatic (no restart)
    assert breaker.get_wanted() == ["recovered"]


def test_breaker_stays_open_during_cooldown():
    """WR-04: while the cooldown window has NOT elapsed, the breaker short-circuits to [] WITHOUT
    attempting the inner call (so a hard-down Readarr can't stall the run)."""
    calls = {"n": 0}

    class _Counting:
        app = "readarr"

        def get_wanted(self):
            calls["n"] += 1
            raise RuntimeError("down")

    # Large reset_after -> cooldown never elapses within the test.
    breaker = CircuitBreaker(_Counting(), fail_threshold=2, reset_after=10_000.0)
    breaker.get_wanted()   # failure 1 (inner called)
    breaker.get_wanted()   # failure 2 -> open (inner called)
    attempts_at_open = calls["n"]
    assert attempts_at_open == 2

    # Further calls while cooling down must NOT touch the inner adapter.
    for _ in range(3):
        assert breaker.get_wanted() == []
    assert calls["n"] == attempts_at_open   # inner never attempted during cooldown


# === Phase 3: best-effort get_quality_profile / get_manifest degrade, never gate music (ARR-02) ===

def test_get_quality_profile_normalizes_book_formats():
    """A Readarr book profile (EPUB+AZW3 allowed, cutoff=AZW3) maps to a neutral book-format Profile."""
    arr_json = {
        "id": 1, "name": "ebook",
        "cutoff": 30,   # AZW3 id
        "items": [
            {"allowed": True,  "quality": {"id": 40, "name": "EPUB"}},
            {"allowed": True,  "quality": {"id": 30, "name": "AZW3"}},
            {"allowed": False, "quality": {"id": 10, "name": "PDF"}},
        ],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if "/api/v1/qualityprofile/" in request.url.path:
            return httpx.Response(200, json=arr_json)
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    prof = _adapter(client).get_quality_profile(1)
    assert isinstance(prof, Profile)
    assert prof.allowed == frozenset({4, 3})   # EPUB(4) + AZW3(3)
    assert prof.cutoff_rank == 3               # AZW3


def test_get_quality_profile_degrades_on_fault_never_raises():
    """ARR-02: a 5xx / garbage profile response degrades to the empty-allowed safe default, no raise.

    An empty allowed-set means the book is simply never acquired — it NEVER gates music and NEVER
    propagates a fault into the loop (the load-bearing best-effort guarantee)."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "readarr down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    prof = _adapter(client).get_quality_profile(7)   # must NOT raise
    assert isinstance(prof, Profile)
    assert prof.allowed == frozenset()


def test_get_manifest_maps_book_to_neutral_manifest():
    """A book record maps author->artist, title->album, track_count=1, kind='book'.

    GET /api/v1/book has NO foreignBookId filter (Readarr ignores the param and returns the whole
    library), so the adapter must pick THIS book by foreignBookId — never just the first record."""
    library = [
        {"id": 1, "foreignBookId": "other", "title": "Emma", "author": {"authorName": "Jane Austen"}},
        {"id": 2, "foreignBookId": "foreign-book-1", "title": "Dune",
         "author": {"authorName": "Frank Herbert"}, "releaseDate": "1965-08-01T00:00:00Z"},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/v1/book"):
            return httpx.Response(200, json=library)
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    man = _adapter(client).get_manifest("foreign-book-1")
    assert isinstance(man, Manifest)
    assert man.artist == "Frank Herbert"
    assert man.album == "Dune"
    assert man.kind == "book"
    assert man.track_count == 1
    assert man.track_titles is None
    assert man.year == 1965


def test_get_manifest_unknown_book_is_unavailable():
    """A foreignBookId not in the library -> None (acquire marks it stuck WITHOUT a search), not the
    library's first book (the old payload[0] bug)."""
    library = [{"id": 1, "foreignBookId": "other", "title": "Emma", "author": {"authorName": "Jane Austen"}}]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=library)

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).get_manifest("missing") is None


def test_get_manifest_uses_wanted_cache_without_a_request():
    """get_wanted() caches each record; get_manifest() for that book needs no extra GET /book."""
    calls = []
    wanted = {"page": 1, "pageSize": 100, "totalRecords": 1, "records": [
        {"id": 5, "title": "Dune", "foreignBookId": "fb-5", "qualityProfileId": 1,
         "author": {"authorName": "Frank Herbert"}},
    ]}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if "/wanted/missing" in request.url.path:
            return httpx.Response(200, json=wanted)
        if "/wanted/cutoff" in request.url.path:
            return httpx.Response(200, json={"page": 1, "pageSize": 100, "totalRecords": 0, "records": []})
        return httpx.Response(500, json={})

    adapter = _adapter(httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr"))
    adapter.get_wanted()
    man = adapter.get_manifest("fb-5")
    assert man.album == "Dune" and man.artist == "Frank Herbert"
    assert not any(p.endswith("/api/v1/book") for p in calls)


def test_get_manifest_degrades_on_fault_never_raises():
    """ARR-02: a manifest fault degrades to None (book unavailable this pass), never raising."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).get_manifest("x") is None   # must NOT raise


def test_readarr_now_exposes_profile_and_manifest_methods(httpx_client):
    """Both new Phase-3 methods are callable on the concrete Readarr adapter (Protocol conformance)."""
    adapter = _adapter(httpx_client({}))
    assert callable(adapter.get_quality_profile)
    assert callable(adapter.get_manifest)


# === Phase 4: best-effort import methods — swallow->safe default, books never gate music (ARR-02) ===
# Readarr mirrors Lidarr's import shapes (manual_import_candidates / execute_import / verify_imported)
# but wraps each body in the readarr swallow block so ANY fault degrades to a safe default
# (Pitfall 5): [] for candidates, None for execute, False for verify. A false-negative verify is the
# SAFE choice — it forces quarantine; a false-positive would skip cleanup. The book-identity wire
# fields stay adapter-local (A5).

from adapters.base import GapItem


def _book_item(arr_id="401", foreign_id="fb1"):
    return GapItem(
        arr_app="readarr", arr_id=arr_id, kind="book", gap_type="missing",
        title="Dune", artist_or_author="Frank Herbert", foreign_id=foreign_id,
        quality_profile_id=1, raw={"id": int(arr_id), "foreignBookId": foreign_id},
    )


def test_manual_import_candidates_returns_importable_subset_on_success():
    """Only resources with no rejections AND a matched `book` survive. Readarr's ManualImportResource
    has NO `tracks` key (that was a Lidarr shape) — the old tracks filter dropped every book."""
    mapping = [
        {"id": 1, "path": "/data/x/dune.epub", "name": "dune.epub", "book": {"id": 9},
         "author": {"id": 3}, "foreignEditionId": "ed-90",
         "quality": {"quality": {"id": 4, "name": "EPUB"}}, "rejections": []},
        {"id": 2, "path": "/data/x/cover.jpg", "name": "cover.jpg", "book": None,
         "quality": {"quality": {"id": 0, "name": "Unknown"}},
         "rejections": [{"reason": "Unknown Quality", "type": "permanent"}]},
        {"id": 3, "path": "/data/x/odd.epub", "name": "odd.epub", "book": None, "rejections": []},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/v1/manualimport"):
            return httpx.Response(200, json=mapping)
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    candidates = _adapter(client).manual_import_candidates("/data/x", download_id="curator-readarr-1")
    assert [c["id"] for c in candidates] == [1]   # only the importable resource survives


def test_manual_import_candidates_drops_file_matched_to_a_different_book():
    """With expected_id, a file Readarr mapped to ANOTHER book is dropped (never imported over it)."""
    mapping = [{"id": 1, "path": "/data/x/a.epub", "name": "a.epub", "book": {"id": 77}, "rejections": []}]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=mapping)

    adapter = _adapter(httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr"))
    assert adapter.manual_import_candidates("/data/x/a.epub", expected_id="9") == []
    assert [c["id"] for c in adapter.manual_import_candidates("/data/x/a.epub", expected_id="77")] == [1]


def test_execute_import_posts_readarr_file_shape_and_waits_for_command():
    """The command body uses Readarr's ManualImportFile fields (bookId/authorId/foreignEditionId, no
    trackIds) and the adapter polls the async command until it completes."""
    import json as _json
    seen = {"body": None, "polls": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            seen["body"] = _json.loads(request.content)
            return httpx.Response(201, json={"id": 42, "status": "queued"})
        if request.url.path.endswith("/api/v1/command/42"):
            seen["polls"] += 1
            return httpx.Response(200, json={"id": 42, "status": "started" if seen["polls"] < 2 else "completed"})
        return httpx.Response(404, json={})

    adapter = _adapter(httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr"))
    adapter._command_poll_seconds = 0
    adapter.execute_import([{"path": "/data/x/dune.epub", "book": {"id": 9}, "author": {"id": 3},
                             "foreignEditionId": "ed-90", "quality": {"quality": {"id": 4}}}])
    f = seen["body"]["files"][0]
    assert (f["path"], f["bookId"], f["authorId"], f["foreignEditionId"]) == ("/data/x/dune.epub", 9, 3, "ed-90")
    assert "trackIds" not in f and seen["body"]["importMode"] == "move"
    assert seen["polls"] == 2


def test_manual_import_candidates_swallows_fault_to_empty():
    """ARR-02: a 5xx/timeout on the candidates GET returns [] (never raises into the loop)."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "readarr down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).manual_import_candidates("/data/x", download_id="x") == []


def test_execute_import_swallows_fault_to_none(caplog):
    """ARR-02: execute_import on a fault returns None and does not raise (a book outage can't gate
    music). The fault is logged at warning."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    with caplog.at_level(logging.WARNING):
        result = _adapter(client).execute_import([{"path": "/p", "book": {"id": 1}, "editionId": 2,
                                                   "tracks": [{"id": 3}], "quality": {},
                                                   "downloadId": "x"}])
    assert result is None
    assert any("readarr" in r.message.lower() for r in caplog.records)


def test_verify_imported_false_on_fault_is_safe():
    """Pitfall 5: verify_imported returns False on any fault — a false-negative forces quarantine
    (safe); a false-positive would skip cleanup. Never True on a fault, never raises."""
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).verify_imported(_book_item()) is False


def test_verify_imported_true_when_book_left_wanted_list():
    """On success, verify_imported returns True when the book id is absent from the wanted list."""
    def _handler(request: httpx.Request) -> httpx.Response:
        # wanted re-query returns OTHER books only (book 401 imported -> gone)
        if request.url.path.endswith("/api/v1/wanted/missing"):
            return httpx.Response(200, json={
                "page": 1, "pageSize": 100, "totalRecords": 1,
                "records": [{"id": 999, "title": "Other", "foreignBookId": "fb999",
                             "qualityProfileId": 1, "author": {"authorName": "Z"}}],
            })
        return httpx.Response(200, json={"page": 1, "pageSize": 100, "totalRecords": 0, "records": []})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://test-arr")
    assert _adapter(client).verify_imported(_book_item(arr_id="401")) is True


def test_readarr_exposes_import_methods(httpx_client):
    """Protocol conformance: the three Phase-4 import methods are callable on the Readarr adapter."""
    adapter = _adapter(httpx_client({}))
    assert callable(adapter.manual_import_candidates)
    assert callable(adapter.execute_import)
    assert callable(adapter.verify_imported)
