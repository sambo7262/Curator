"""Book (Readarr) acquisition path — the live 2026-11 'books are found but never downloaded' fix.

Root causes covered here:
  * the music matcher's track-count sub-distance capped EVERY ebook at 0.40 (0 audio files vs a
    1-"track" manifest) > strong_thresh 0.15, so the gate declined every book;
  * the quality gate graded audio files only, so a book passed with NO format check;
  * a peer's whole response (every format / an author's library folder) would have been enqueued;
  * the Readarr CircuitBreaker exposed only get_wanted, so the scheduler's first per-book call
    (get_queue_status) raised AttributeError and every book error-skipped before searching.
"""
from pathlib import Path

import pytest

from adapters.base import GapItem
from adapters.breaker import CircuitBreaker
from core import acquire, gate, staging
from core.candidate import Candidate, CandidateFile, book_candidates
from core.manifest import Manifest
from core.matching import MatchConfig
from core.quality import BOOK_RANK_EPUB, BOOK_RANK_PDF, Profile
from state.db import connect, run_migrations
from state.repo import get_gap, upsert_gap

EPUB_ONLY = Profile(allowed=frozenset({BOOK_RANK_EPUB}), cutoff_rank=BOOK_RANK_EPUB)
ANY_BOOK = Profile(allowed=frozenset({1, 2, 3, 4}), cutoff_rank=BOOK_RANK_PDF)


def _manifest(author="Andy Weir", title="Project Hail Mary"):
    return Manifest(artist=author, album=title, track_count=1, track_titles=None, kind="book")


def _resp(*filenames, username="peer", slots=1, speed=100_000):
    """A raw slskd-shaped per-peer response, built through the real factory."""
    return Candidate.from_slskd({
        "username": username, "freeUploadSlots": slots, "uploadSpeed": speed,
        "files": [{"filename": fn, "size": 2_000_000} for fn in filenames],
    })


def _evaluate(responses, manifest, profile):
    cands = [c for r in responses for c in book_candidates(r)]
    return gate.evaluate(cands, manifest, profile, cfg=MatchConfig(), min_kbps=400)


# --- matching -----------------------------------------------------------------------------------------

def test_perfect_ebook_is_accepted():
    """The live repro: an exact author/title epub was DECLINED at 0.40 by the music track-count term."""
    r = _evaluate([_resp("books\\Andy Weir\\Project Hail Mary\\Andy Weir - Project Hail Mary.epub")],
                  _manifest(), EPUB_ONLY)
    assert r.decision == "accept", r.reasons
    assert r.chosen.files[0].extension == "epub"
    assert r.distance == pytest.approx(0.0)


@pytest.mark.parametrize("path", [
    "ebooks\\Project Hail Mary - Andy Weir.epub",                 # Title - Author orientation
    "Books\\Andy Weir\\Project Hail Mary.epub",                   # author dir, bare title file
    "Books\\Weir, Andy\\Project Hail Mary (2021) [retail].epub",  # sort-name author dir + noise
    "Andy Weir - Standalone 01 - Project Hail Mary.epub",           # Calibre series-style name
])
def test_common_share_layouts_are_accepted(path):
    r = _evaluate([_resp(path)], _manifest(), EPUB_ONLY)
    assert r.decision == "accept", r.reasons


def test_subtitle_in_manifest_still_matches_plain_file():
    r = _evaluate([_resp("Andy Weir - Project Hail Mary.epub")],
                  _manifest(title="Project Hail Mary: A Novel"), EPUB_ONLY)
    assert r.decision == "accept", r.reasons


def test_sequel_is_not_accepted_for_the_wanted_book():
    """token_set would score 'Dune' == 'Dune Messiah' (subset); the strict title metric must not."""
    only_sequel = _evaluate([_resp("Frank Herbert - Dune Messiah.epub")],
                            _manifest("Frank Herbert", "Dune"), EPUB_ONLY)
    assert only_sequel.decision == "decline", only_sequel.reasons

    both = _evaluate([_resp("Frank Herbert - Dune Messiah.epub", username="a"),
                      _resp("Frank Herbert - Dune.epub", username="b")],
                     _manifest("Frank Herbert", "Dune"), EPUB_ONLY)
    assert both.decision == "accept", both.reasons
    assert both.chosen.files[0].filename.endswith("Dune.epub")


def test_wrong_author_is_declined():
    r = _evaluate([_resp("Jane Doe - Project Hail Mary.epub")], _manifest(), EPUB_ONLY)
    assert r.decision == "decline", r.reasons


def test_differently_named_copies_from_many_peers_are_not_ambiguous():
    """Peers name the same book every which way; that must not trip the cross-release decline."""
    r = _evaluate([
        _resp("Andy Weir - Project Hail Mary.epub", username="a"),
        _resp("Project Hail Mary - Andy Weir.epub", username="b"),
        _resp("Books\\Andy Weir\\Project Hail Mary.epub", username="c"),
    ], _manifest(), EPUB_ONLY)
    assert r.decision == "accept", r.reasons


# --- quality --------------------------------------------------------------------------------------------

def test_disallowed_format_is_rejected_before_download():
    r = _evaluate([_resp("Andy Weir - Project Hail Mary.pdf")], _manifest(), EPUB_ONLY)
    assert r.decision == "decline"
    assert any("quality REJECT" in x for x in r.reasons)


def test_best_allowed_format_is_preferred():
    r = _evaluate([_resp("Andy Weir - Project Hail Mary.pdf",
                         "Andy Weir - Project Hail Mary.mobi",
                         "Andy Weir - Project Hail Mary.epub")], _manifest(), ANY_BOOK)
    assert r.decision == "accept", r.reasons
    assert r.chosen.files[0].extension == "epub"


def test_audiobook_only_response_yields_no_book_candidates():
    resp = _resp("Andy Weir - Project Hail Mary\\01.mp3", "Andy Weir - Project Hail Mary\\02.mp3")
    assert book_candidates(resp) == []


def test_book_candidates_one_per_ebook_file_and_keep_uploader():
    resp = _resp("lib\\Andy Weir - Project Hail Mary.epub", "lib\\Andy Weir - Artemis.epub",
                 "lib\\cover.jpg", username="u1", slots=3, speed=9)
    cands = book_candidates(resp)
    assert [len(c.files) for c in cands] == [1, 1]
    assert {c.username for c in cands} == {"u1"}
    assert cands[0].free_upload_slots == 3 and cands[0].upload_speed == 9


# --- breaker ---------------------------------------------------------------------------------------------

def test_breaker_forwards_non_wanted_adapter_methods():
    class Inner:
        app = "readarr"

        def get_queue_status(self, item):
            return False

        def get_manifest(self, fid):
            return "m"

    b = CircuitBreaker(Inner())
    assert b.get_queue_status(None) is False
    assert b.get_manifest("x") == "m"
    with pytest.raises(AttributeError):
        b.not_a_method


# --- staging -------------------------------------------------------------------------------------------

def test_purge_of_a_book_file_leaves_sibling_books(tmp_path):
    root = tmp_path / "data" / "downloads" / "soulseek"
    shared = root / "eBooks"
    shared.mkdir(parents=True)
    (shared / "mine.epub").write_text("x")
    (shared / "theirs.epub").write_text("y")
    staging.purge_staging(shared / "mine.epub", root)
    assert not (shared / "mine.epub").exists()
    assert (shared / "theirs.epub").exists()
    staging.purge_staging(shared / "theirs.epub", root)
    assert not shared.exists()          # empty landing dir is tidied away


def test_quarantine_of_a_book_file_moves_only_that_file(tmp_path):
    root = tmp_path / "data" / "downloads" / "soulseek"
    q = root / ".quarantine"
    shared = root / "eBooks"
    shared.mkdir(parents=True)
    q.mkdir()
    (shared / "mine.epub").write_text("x")
    (shared / "theirs.epub").write_text("y")
    dest = staging.quarantine_staging(shared / "mine.epub", q, "curator-readarr-1")
    assert (dest / "mine.epub").exists() and dest.is_dir()
    assert (shared / "theirs.epub").exists()


# --- acquire end-to-end (real gate) -----------------------------------------------------------------

def _book_item():
    return GapItem(arr_app="readarr", arr_id="9", kind="book", gap_type="missing",
                   title="Project Hail Mary: A Novel", artist_or_author="Andy Weir",
                   foreign_id="fb-9", quality_profile_id=1, raw={"id": 9})


class _Slskd:
    def __init__(self, responses):
        self._responses = responses
        self.searches, self.enqueued = [], []

    def search(self, text):
        self.searches.append(text)
        return f"sid-{len(self.searches)}"

    def search_is_complete(self, sid):
        return True

    def search_responses(self, sid):
        return list(self._responses)

    def enqueue_candidate(self, cand):
        from adapters.slskd import TransferHandle, _remote_folder_leaf

        self.enqueued.append([f.filename for f in cand.files])
        return TransferHandle(username=cand.username,
                              filenames=tuple(f.filename for f in cand.files),
                              landing_dir_name=_remote_folder_leaf(cand.folder))

    def transfer_progress(self, handle):
        return acquire.TransferProgress(terminal="success", bytes_done=1)

    def cancel_transfer(self, handle, remove=True):
        pass


class _Readarr:
    app = "readarr"

    def __init__(self):
        self.import_calls = []

    def get_manifest(self, fid):
        return _manifest(title="Project Hail Mary: A Novel")

    def get_quality_profile(self, pid):
        return EPUB_ONLY

    def manual_import_candidates(self, path, download_id=None, expected_id=None):
        self.import_calls.append((path, expected_id))
        Path(path).unlink()                 # Readarr's move takes the file out of staging
        return [{"path": path}]

    def execute_import(self, decisions):
        pass

    def verify_imported(self, item):
        return True

    def imported_track_count(self, item):
        return 0


def test_acquire_downloads_and_imports_only_the_one_book_file(tmp_path):
    from config import Settings

    root = tmp_path / "data" / "downloads" / "soulseek"
    (root / ".quarantine").mkdir(parents=True)
    settings = Settings(staging_root=str(root), quarantine_root=str(root / ".quarantine"),
                        acq_search_window_seconds=10.0, acq_stall_seconds=100.0,
                        acq_poll_seconds=0.0, quarantine_ttl_seconds=1000.0)
    conn = connect(str(tmp_path / "s.sqlite"))
    run_migrations(conn)
    item = _book_item()
    upsert_gap(conn, item)

    peer = _resp("eBooks\\Andy Weir - Project Hail Mary.pdf",
                 "eBooks\\Andy Weir - Project Hail Mary.epub",
                 "eBooks\\Andy Weir - Artemis.epub",
                 "Audio\\Project Hail Mary\\01.mp3")
    slskd = _Slskd([peer])
    adapter = _Readarr()

    # slskd lands the chosen file in the shared leaf dir, beside another (concurrent) book's file.
    landing = root / "eBooks"
    landing.mkdir()
    (landing / "Andy Weir - Project Hail Mary.epub").write_text("book")
    (landing / "someone-elses.epub").write_text("other")

    out = acquire.acquire_item(item, adapter, slskd, conn, settings, poll_hook=lambda: None)

    assert out == "imported"
    assert slskd.searches == ["Andy Weir Project Hail Mary"]          # subtitle stripped
    assert slskd.enqueued == [["eBooks\\Andy Weir - Project Hail Mary.epub"]]   # ONE file only
    assert adapter.import_calls == [(str(landing / "Andy Weir - Project Hail Mary.epub"), "9")]
    assert (landing / "someone-elses.epub").exists()                # sibling untouched by purge
    assert get_gap(conn, "readarr", "9")["status"] == "imported"


def test_book_relaxed_retry_searches_title_alone():
    item = _book_item()
    assert acquire._search_query(item) == "Andy Weir Project Hail Mary"
    assert acquire._relaxed_query(item, acquire._search_query(item)) == "Project Hail Mary"
