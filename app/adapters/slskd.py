# Curator SlskdClient — the thin, hand-owned Curator→slskd REST surface (ACQ-01/02/03, IMPORT-05).
# This is Curator's FIRST and ONLY client for the slskd /api/v0 API: submit a search, poll its
# state, read its responses, enqueue a download, poll the transfer's state/bytes, and cancel.
#
# It mirrors lidarr.py's constructor and defensive posture exactly, with two slskd-specific
# differences: the base appends /api/v0 (not /api/v1) and the auth header is the CAPITALIZED
# X-API-Key (not the Servarr X-Api-Key). slskd is reached ONLY via gluetun's published port
# (http://<NAS-IP>:5030, Pitfall 7) — the host comes from settings.slskd_url, NEVER hardcoded
# and NEVER a container name (slskd runs network_mode: service:gluetun and is not on synobridge).
#
# Error posture: slskd is now the PRIMARY download path, so a hard fault must SURFACE
# (raise_for_status on every call) rather than being silently swallowed — exactly like
# lidarr.py (the primary music path). The CircuitBreaker seam already exists if Phase 5 wants
# to wrap transient slskd outages; this client deliberately does NOT wrap here.
#
# Every response field is read with .get() (never subscript): the JSON crosses an untrusted
# peer→slskd→Curator boundary, and one malformed/absent field must surface as a handled None,
# not a KeyError (T-04-06). The X-API-Key lives ONLY in self._headers, sourced from settings —
# never logged, never echoed into an exception message (T-04-07).
#
# The injected httpx.Client makes the whole surface offline-provable with httpx.MockTransport /
# respx (no live slskd) — see tests/test_slskd_client.py.
import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

import httpx

log = logging.getLogger(__name__)

# Transient HTTP statuses the slskd<->gluetun VPN reconnect window produces (slskd drops the Soulseek
# connection for ~1-2s when gluetun's status poll times out): a brief bounded retry rides it out so a
# flap no longer 409s a search, connection-resets the shares check, or aborts a whole cycle. Real 4xx
# (400/404) are NOT here — they surface to the caller unchanged.
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})  # 429 = slskd/Soulseek search rate-limit under MAX_CONCURRENT


@dataclass(frozen=True)
class TransferHandle:
    """An OPAQUE handle to an enqueued slskd transfer. acquire.py holds it across the watch/cancel
    calls WITHOUT ever reading a username (which is a SELECTOR-ONLY Candidate field) — the firewall
    boundary for the uploader identity. The username/transfer_id fields are slskd-internal addressing,
    not core vocabulary; acquire treats the whole handle as a token.

    `landing_dir_name` (A2 — pinned live 2026-05-31, 04-05-LIVE-PROBE.md) is the NEUTRAL leaf-of-the-
    remote-folder directory name slskd actually lands the files in under the downloads root. slskd
    uses ONLY the last path segment of the peer's remote folder (peer `music\\ZHU\\BLACK MIDAS (2026)`
    -> local `<downloads_root>/BLACK MIDAS (2026)/`), flat, with no `<username>/` or `<batchId>/`
    subdir. acquire reads this neutral string (NOT the wire `folder` key) to resolve the real import
    source + purge/quarantine target. It is a plain dir name, not *arr/slskd wire vocabulary.

    `filenames` is the tuple of enqueued file paths. slskd does NOT address a download by username
    (the prior `transfer_id=username` assumption 400'd live on 2026-05-31): each file gets its own
    GUID id, so progress/cancel are resolved by reading the per-user downloads list and matching OUR
    files by name. The client reads these wire keys; acquire only ever holds the handle as a token."""

    username: str
    filenames: tuple = ()
    landing_dir_name: str = ""

    @property
    def landing_file_names(self) -> tuple:
        """NEUTRAL basenames of the enqueued files as they land under landing_dir_name (slskd keeps
        the peer's file name). The book path imports + purges exactly this one file, not the dir."""
        return tuple(
            fn.replace("\\", "/").rsplit("/", 1)[-1] for fn in self.filenames if fn
        )


def _remote_folder_leaf(remote_dir: str) -> str:
    """Return the last path segment of a slskd remote folder, splitting on BOTH `\\` and `/`.

    slskd reports peer paths with `\\` (backslash) separators (e.g. `music\\ZHU\\BLACK MIDAS (2026)`)
    and lands the files locally under ONLY that last segment (A2). Pure, defensive string logic; an
    empty/odd input yields "" (the caller falls back to its own deterministic label)."""
    if not isinstance(remote_dir, str):
        return ""
    leaf = remote_dir.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return leaf.strip()


def _basename(path: str) -> str:
    """Last path segment of a slskd file path (splits on BOTH `\\` and `/`); "" on non-str."""
    if not isinstance(path, str):
        return ""
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()


def _iter_file_records(node):
    """Recursively yield every dict carrying a 'filename' key out of a slskd downloads payload.

    slskd's GET /transfers/downloads/{username} nests per-file records under user/directory wrappers
    (`{username, directories:[{files:[{id, filename, state, bytesTransferred, size}]}]}`), but the
    exact nesting is an [ASSUMED] shape until live-verified. Walking the JSON for any dict with a
    'filename' key makes progress/cancel robust to whichever wrapper shape (dict-of-user, bare list,
    or directories nesting) slskd actually returns — one bad/odd level can never hide our files."""
    if isinstance(node, dict):
        if "filename" in node:
            yield node
        for v in node.values():
            yield from _iter_file_records(v)
    elif isinstance(node, list):
        for v in node:
            yield from _iter_file_records(v)

# --- Transfer terminal-state substrings (A3 — PINNED LIVE 2026-05-31, see 04-05-LIVE-PROBE.md) ---
# slskd reports a transfer's lifecycle as a compound flag `state` string "<phase>, <completion>".
# LIVE-OBSERVED terminal success on the NAS = "Completed, Succeeded" (ZHU – BLACK MIDAS, 14 FLAC
# tracks, 2026-05-31). The neutral progress interpretation (terminal success vs failure vs
# in-progress) lives in acquire.py (04-04) — this client only EXPOSES the raw transfer dict and
# interprets the state here in transfer_progress. These named constants are pinned HERE in ONE place;
# the fixtures (slskd/transfer_*.json) use the same literals. Do NOT bury state parsing in the
# client beyond this module-level vocabulary.
#
# ROBUST RULE (the substring rule is authoritative, not the exact literals): a transfer is
# TERMINAL iff its state contains "Completed"; SUCCESS iff it also contains "Succeeded"; any other
# terminal "Completed, *" (e.g. "Completed, Errored", "Completed, Cancelled") is a FAILURE -> fall
# to the next candidate. Only the success family was observed live; the failure family is inferred,
# so we keep the substring rule (not an unobserved exact literal) but retain named constants for the
# expected failure/cancelled strings as documentation.
STATE_COMPLETED_SUCCEEDED = "Completed, Succeeded"   # [LIVE-OBSERVED A3] terminal success
STATE_IN_PROGRESS = "InProgress"                     # still-transferring (no "Completed")
STATE_FAILED = "Completed, Errored"                  # [inferred A3] terminal failure family
STATE_CANCELLED = "Completed, Cancelled"             # [inferred A3] terminal cancelled family
# The substrings acquire.py's progress seam tests the live `state` against. "Completed" gates
# terminality; the success/failure substrings then disambiguate the completion half (A3 rule):
TERMINAL_PHASE_SUBSTRING = "Completed"
TERMINAL_SUCCESS_SUBSTRINGS = ("Succeeded",)
TERMINAL_FAILURE_SUBSTRINGS = ("Errored", "Failed", "Cancelled", "Rejected", "Aborted")


class SlskdClient:
    """Thin defensive client over the slskd /api/v0 search + transfer API.

    Constructed with the slskd base URL (settings.slskd_url, gluetun-published), the API key
    (settings.slskd_api_key), and an injected httpx.Client (offline-testable). A None/empty key
    is a hard, clearly-reported construction error — slskd is the primary download path, so a
    misconfigured key must fail loudly at startup, not produce an opaque header-encoding error on
    the first request (mirrors LidarrAdapter's CR-01 fail-fast).
    """

    app = "slskd"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        client: httpx.Client,
        *,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        search_min_interval: float = 0.0,
    ):
        if not api_key:
            raise ValueError("SLSKD_API_KEY is required (slskd is the primary download path)")
        self._base = base_url.rstrip("/") + "/api/v0"
        self._client = client
        self._headers = {"X-API-Key": api_key}   # slskd auth header: CAPITAL API (not Servarr's X-Api-Key)
        self._max_retries = max_retries
        self._backoff_base = backoff_base         # 0 in tests to skip the sleep
        # Slow-burn search throttle (owner 2026-06: speed is NOT a requirement). A global min gap
        # between search SUBMITs across ALL concurrent workers smooths the cycle-start CPU burst that
        # both bursts 429s and starves slskd's gluetun status poll (the "VPN gone down" flap). The lock
        # serializes only the brief gate (sleep + timestamp), NOT the HTTP call — workers still run
        # their collection windows concurrently. 0 (the constructor default, and what tests use) disables
        # it; production wires settings.slskd_search_min_interval_seconds via build_acquire_clients.
        self._search_min_interval = search_min_interval
        self._search_gate = threading.Lock()
        self._last_search_at = 0.0                 # monotonic ts of the last submit (0 = never)
        # Searches gc_searches saw still in progress on the previous sweep. Seen incomplete twice means
        # slskd has hung it (typically a Soulseek disconnect mid-search during a VPN flap). Delete it.
        self._gc_incomplete_seen: set = set()

    def _send(self, method: str, url: str, *, retry: bool = True, retry_status=(), **kwargs):
        """Issue one slskd request, riding out the VPN-reconnect window with a bounded retry.

        Retries (up to max_retries, exponential backoff from backoff_base) on a transport-level fault
        (connection reset / read-timeout / connect-error — the flap signature) and on a transient
        status (502/503/504, plus any caller-named `retry_status` such as the flap-induced 409 on a
        search submit). A normal HTTP response (incl. real 4xx like 400/404) is returned to the caller
        UNCHANGED — the per-method raise_for_status / status checks below are untouched. `retry=False`
        (the enqueue POST) disables transport retry so a non-idempotent submit is never duplicated."""
        attempt = 0
        while True:
            try:
                r = self._client.request(method, url, headers=self._headers, **kwargs)
            except httpx.TransportError:
                if not retry or attempt >= self._max_retries:
                    raise
                self._backoff(attempt)
                attempt += 1
                continue
            if (
                attempt < self._max_retries
                and (r.status_code in _RETRYABLE_STATUS or r.status_code in retry_status)
            ):
                self._backoff(attempt)
                attempt += 1
                continue
            return r

    def _backoff(self, attempt: int) -> None:
        if self._backoff_base:
            time.sleep(self._backoff_base * (2 ** attempt))

    def _throttle_search(self) -> None:
        """Block until at least search_min_interval has elapsed since the last submit (global, across
        threads). The gate lock is held across the sleep so two concurrent workers can't both pass at
        once — each is paced behind the prior one — but the lock is released before the HTTP call so
        the actual searches still overlap. A no-op when the interval is 0 (tests / disabled)."""
        if self._search_min_interval <= 0:
            return
        with self._search_gate:
            wait = self._search_min_interval - (time.monotonic() - self._last_search_at)
            if wait > 0:
                time.sleep(wait)
            self._last_search_at = time.monotonic()

    # --- search ---------------------------------------------------------------------------------

    def search(self, text: str) -> Optional[str]:
        """POST /searches with {"searchText": text}; return the new search id (.get(), None-safe).

        A response missing `id` yields None rather than a KeyError — the caller (04-04) treats a
        None search id as a failed submit and surfaces/retries it.

        Throttled (slow-burn): before submitting, wait out any remaining slice of
        search_min_interval since the last submit so concurrent workers never fire a herd of searches
        at once (the cycle-start CPU spike behind the 429 bursts + the slskd↔gluetun poll-timeout flap).
        """
        self._throttle_search()
        r = self._send(
            "POST",
            f"{self._base}/searches",
            json={"searchText": text},
            timeout=30.0,
            retry_status=(409,),   # the VPN-flap 409 on submit: retry through the reconnect, don't fail the item
        )
        r.raise_for_status()
        body = r.json()
        if not isinstance(body, dict):
            return None
        return body.get("id")

    def search_state(self, search_id: str) -> dict:
        """GET /searches/{id}; return the state dict (isComplete/responseCount/fileCount readable)."""
        r = self._send("GET", f"{self._base}/searches/{search_id}", timeout=30.0)
        r.raise_for_status()
        body = r.json()
        return body if isinstance(body, dict) else {}

    def search_is_complete(self, search_id: str) -> bool:
        """NEUTRAL seam over search_state: True iff slskd reports the search complete.

        This is the firewall boundary for the collection-window poll: the *arr/slskd wire key
        `isComplete` is read HERE (in the client) and only the neutral bool crosses to core/acquire.py.
        A malformed/absent flag reads as False (keep polling until the window deadline — T-04-06).
        """
        return bool(self.search_state(search_id).get("isComplete"))

    def delete_search(self, search_id: str) -> None:
        """DELETE /searches/{id}; drop the search from slskd's tracked set (best-effort cleanup).

        slskd RETAINS every search it tracks and rejects a NEW search whose `searchText` collides with
        a tracked one with 409 Conflict. The acquisition loop therefore deletes its own search once
        responses are read so the tracked-search set never accumulates and a later duplicate query
        (same album/artist, or the same stuck item re-searched) does not 409. A 404 (already gone) is
        fine; the caller wraps this in a best-effort try/except so a cleanup hiccup never breaks
        acquisition."""
        r = self._send("DELETE", f"{self._base}/searches/{search_id}", timeout=30.0)
        if r.status_code == 404:
            return  # already absent — nothing to clean up
        r.raise_for_status()

    def gc_searches(self) -> int:
        """Sweep slskd's tracked searches: DELETE every one slskd reports COMPLETE. Returns the count
        deleted. Best-effort — never raises (a cleanup hiccup must never break the cycle).

        This replaces the old delete-the-instant-responses-are-read cleanup (eb4540c), which raced
        slskd's own search finalize: deleting a search while slskd was still writing its final state
        row made slskd log `Failed to finalize search ... expected 1 row affected 0` on nearly every
        search and could clip late responses. The scheduler now calls this BETWEEN batches instead —
        by then every search in the just-finished batch has fully finalized, so the DELETE is clean and
        the tracked set still never accumulates across the drain (the 409-on-duplicate guard the
        original delete protected). An in-progress search is left alone on first sighting; one still in
        progress on the NEXT sweep is hung (slskd lost the Soulseek connection mid-search) and is deleted."""
        try:
            r = self._send("GET", f"{self._base}/searches", timeout=30.0)
            r.raise_for_status()
            body = r.json()
        except Exception as e:  # listing failed — skip this sweep, retry next batch (never raise)
            log.debug("search GC list skipped (%s)", e)
            return 0
        if not isinstance(body, list):
            return 0
        deleted = 0
        still_incomplete = set()
        for s in body:
            if not isinstance(s, dict):
                continue
            sid = s.get("id")
            if not sid:
                continue
            if not s.get("isComplete"):
                # A search from the batch that just ended normally finishes within seconds, so a
                # first sighting is left alone (deleting mid-finalize is the race noted above). Still
                # incomplete on the next sweep means slskd hung it; without this it sat there forever.
                if sid not in self._gc_incomplete_seen:
                    still_incomplete.add(sid)
                    continue
                log.info("search GC: deleting hung search %s (in progress across two sweeps)", sid)
            try:
                self.delete_search(sid)
                deleted += 1
            except Exception as e:  # one stuck delete must not abort the sweep
                log.debug("search GC delete of %s skipped (%s)", sid, e)
        self._gc_incomplete_seen = still_incomplete
        return deleted

    def search_responses(self, search_id: str) -> list:
        """GET /searches/{id}/responses; return the list of per-peer response items.

        A non-list body (malformed/unexpected) degrades to [] (T-04-06) so one bad response can
        never crash the collection window in 04-04.
        """
        r = self._send("GET", f"{self._base}/searches/{search_id}/responses", timeout=30.0)
        r.raise_for_status()
        body = r.json()
        return body if isinstance(body, list) else []

    # --- transfers (enqueue / watch / cancel) ---------------------------------------------------

    def enqueue(self, username: str, files: list) -> None:
        """POST /transfers/downloads/{username} with the files list as the body (enqueue download).

        `files` is the list of {filename, size} dicts the caller selected (the gate-chosen
        candidate's files). slskd is primary: a non-2xx surfaces via raise_for_status.
        """
        # retry=False: enqueue is non-idempotent — a transport fault must not risk a double-enqueue
        # (the item simply error-skips and retries next cycle, with no duplicate download).
        r = self._send(
            "POST",
            f"{self._base}/transfers/downloads/{username}",
            json=files,
            timeout=30.0,
            retry=False,
        )
        r.raise_for_status()

    def transfer(self, username: str, transfer_id: str) -> dict:
        """GET /transfers/downloads/{username}/{id}; return the transfer dict.

        `state` + `bytesTransferred` are read by the caller via .get() (absent → None, never a
        KeyError) so the 04-04 stall watch interprets progress defensively (T-04-06).
        """
        r = self._send("GET", f"{self._base}/transfers/downloads/{username}/{transfer_id}", timeout=30.0)
        r.raise_for_status()
        body = r.json()
        return body if isinstance(body, dict) else {}

    def enqueue_candidate(self, candidate) -> "TransferHandle":
        """NEUTRAL enqueue seam: take a whole neutral Candidate and enqueue its files as a download.

        The uploader identity (Candidate.username — a SELECTOR-ONLY field) and the slskd wire keys
        (`filename`, `size`) are read HERE, in the client, NEVER in core/acquire.py: the loop hands
        across the chosen Candidate and gets back an OPAQUE TransferHandle to watch/cancel, so the
        firewall (and the matching!=selection grep) holds over acquire.py. Returns the handle that
        addresses this transfer for transfer_progress()/cancel().
        """
        files = candidate.audio_files() or candidate.files
        body = [{"filename": f.filename, "size": f.size_bytes} for f in files]
        self.enqueue(candidate.username, body)
        # A2: resolve the dir slskd will actually land the files in — the leaf of the peer's remote
        # folder. Prefer the candidate's folder; if absent, derive it from a file's directory portion
        # (slskd filenames use `\` separators). The handle carries this NEUTRAL dir name so acquire
        # can point the import + purge at the real landing folder without reading any wire key.
        leaf = _remote_folder_leaf(candidate.folder)
        if not leaf and files:
            first = files[0].filename or ""
            parent = first.replace("\\", "/").rstrip("/").rsplit("/", 1)
            leaf = _remote_folder_leaf(parent[0]) if len(parent) > 1 else ""
        # The handle carries the enqueued filenames so progress/cancel can find OUR files in slskd's
        # per-user downloads list (slskd has no username-keyed transfer; each file gets its own id).
        return TransferHandle(
            username=candidate.username,
            filenames=tuple(f.filename for f in files if f.filename),
            landing_dir_name=leaf,
        )

    def _user_downloads(self, username: str) -> object:
        """GET /transfers/downloads/{username} -> the raw downloads payload for that user (404 -> {}).

        slskd lists a user's in-flight + completed transfers here; _matching_files walks it for OUR
        enqueued files. A 404 (the user has no downloads yet) degrades to an empty payload (no files)
        rather than raising — right after enqueue the list may not be populated for a beat."""
        r = self._send("GET", f"{self._base}/transfers/downloads/{username}", timeout=30.0)
        if r.status_code == 404:
            return {}
        r.raise_for_status()
        return r.json()

    def _matching_files(self, handle: "TransferHandle") -> list:
        """The slskd file records for THIS handle's enqueued files (matched by full name or basename).

        Matching tolerates path-separator / prefix drift between what we enqueued and what slskd echoes
        by also comparing basenames — a name mismatch must never silently hide a real transfer (which
        would look like a permanent stall)."""
        wanted = set(handle.filenames)
        wanted_base = {_basename(f) for f in handle.filenames}
        out = []
        for rec in _iter_file_records(self._user_downloads(handle.username)):
            name = rec.get("filename")
            if name in wanted or _basename(name) in wanted_base:
                out.append(rec)
        return out

    def transfer_progress(self, handle: "TransferHandle"):
        """NEUTRAL progress seam over transfer(): return acquire.TransferProgress(terminal, bytes_done).

        Takes the opaque TransferHandle (so acquire never names a username) and interprets the slskd
        wire keys (`state`, `bytesTransferred`) + the A3 terminal-state substrings HERE, handing core
        only the neutral shape:
          terminal   : "success" | "failure" | None (still in progress)
          bytes_done : the monotonically-non-decreasing byte counter the stall watch diffs

        TERMINAL_SUCCESS/FAILURE_SUBSTRINGS are the module-level named constants 04-05 re-pins live.
        An absent counter reads as 0 (no progress) — never a KeyError (T-04-06).
        """
        from core.acquire import TransferProgress

        files = self._matching_files(handle)
        if not files:
            # Not listed yet (just enqueued) or already cleared — no progress this poll, not terminal.
            return TransferProgress(terminal=None, bytes_done=0)

        states = [(rec.get("state") or "") for rec in files]
        bytes_done = sum((rec.get("bytesTransferred") or 0) for rec in files)

        def _is_terminal(s: str) -> bool:
            return TERMINAL_PHASE_SUBSTRING in s

        def _is_success(s: str) -> bool:
            return any(sub in s for sub in TERMINAL_SUCCESS_SUBSTRINGS)

        # A3 robust rule, aggregated across the album's files: a transfer is TERMINAL once its state
        # contains "Completed"; "Succeeded" => success, any other terminal => failure. ANY failed file
        # fails the whole grab (fall to the next candidate); success requires ALL files completed-
        # succeeded; otherwise some are still running -> terminal None (keep watching).
        if any(_is_terminal(s) and not _is_success(s) for s in states):
            terminal = "failure"
        elif all(_is_terminal(s) and _is_success(s) for s in states):
            terminal = "success"
        else:
            terminal = None
        return TransferProgress(terminal=terminal, bytes_done=bytes_done)

    def cancel_transfer(self, handle: "TransferHandle", remove: bool = True) -> None:
        """NEUTRAL cancel seam: cancel every file of the transfer addressed by the opaque handle
        (remove=True drops the partials from slskd's own list). acquire calls THIS (never naming a
        username). Resolves each file's real slskd id from the per-user list, then DELETEs by id."""
        for rec in self._matching_files(handle):
            tid = rec.get("id")
            if tid:
                self.cancel(handle.username, tid, remove=remove)

    def cancel(self, username: str, transfer_id: str, remove: bool = True) -> None:
        """DELETE /transfers/downloads/{username}/{id}?remove={bool}; cancel (and optionally remove).

        remove=true tells slskd to also drop the partial from its own download list; the caller
        (04-04) owns the staging-dir purge separately via core.staging.
        """
        r = self._send(
            "DELETE",
            f"{self._base}/transfers/downloads/{username}/{transfer_id}",
            params={"remove": "true" if remove else "false"},
            timeout=30.0,
        )
        r.raise_for_status()

    def clear_all_downloads(self) -> int:
        """Cancel+remove EVERY tracked download — the startup orphan sweep (REL-02 cross-restart).

        Curator is the ONLY initiator of slskd DOWNLOADS (uploads are a separate, untouched queue), and
        startup reconcile already resets every in-flight ledger item to 'pending' for a clean re-attempt
        — so any download slskd is still tracking on a fresh boot is an ABANDONED transfer from a prior
        run (a redeploy/crash mid-download). Clearing them here stops the orphan from completing as
        un-imported junk and prevents the duplicate re-download. Called ONLY at startup, before any
        watch is active, so it can never race a live acquisition. Best-effort per file (an already-gone
        transfer is skipped); returns the count cancelled. The per-user/file wire shape is walked
        defensively via _iter_file_records (robust to slskd's nesting)."""
        r = self._send("GET", f"{self._base}/transfers/downloads", timeout=30.0)
        if r.status_code == 404:
            return 0
        r.raise_for_status()
        body = r.json()
        users = body if isinstance(body, list) else [body]
        n = 0
        for user in users:
            if not isinstance(user, dict):
                continue
            username = user.get("username")
            if not username:
                continue
            for rec in _iter_file_records(user):
                tid = rec.get("id")
                if not tid:
                    continue
                try:
                    self.cancel(username, tid, remove=True)
                    n += 1
                except Exception as e:  # already gone / transient — keep clearing the rest
                    log.warning("clear_all_downloads: cancel of one transfer hiccuped (ignored): %s", e)
        return n

    # --- Phase 5: shares ensure / self-heal (SHARE-01/02, D-10) ---------------------------------
    # The slskd `shares.files` count read + the rescan trigger live HERE (the firewall): core/shares.py
    # (05-03) consumes ONLY the neutral int + bool these return, never an *arr/slskd wire key. Same
    # posture as the rest of the client: self._base (gluetun-published settings.slskd_url, NEVER a
    # container name — Pitfall 7), self._headers (capital X-API-Key, never logged/echoed — T-05-05),
    # .get()-defensive reads, raise_for_status primary (the caller classifies a transport fault as
    # infra — REL-02). Curator NEVER rewrites slskd.yml (D-10) — it only reads the count + rescans.
    #
    # Endpoints (RESEARCH §slskd Shares API):
    #   GET /api/v0/application -> body["shares"]["files"]  (int; `shares.files` [VERIFIED] via the
    #       maintained gethomepage/homepage slskd widget; full body live-confirmed in plan 05-05).
    #   PUT /api/v0/shares      -> 204 (scan started) / 409 (a scan is already in progress).

    def get_shared_file_count(self) -> int:
        """SHARE-02: read slskd's current shared-file count from the application state.

        GET /api/v0/application -> body['shares']['files'] (.get()-defensive: an absent/non-dict
        shares or a non-int files reads as 0 — T-05-06, a malformed response never crashes). slskd
        is primary, so a transport/HTTP fault surfaces (raise_for_status) for the caller to classify
        as infra (REL-02). The `shares`/`files` wire keys stay in this method (the firewall)."""
        r = self._send("GET", f"{self._base}/application", timeout=30.0)
        r.raise_for_status()
        body = r.json()
        if not isinstance(body, dict):
            return 0
        shares = body.get("shares")
        if not isinstance(shares, dict):
            return 0
        files = shares.get("files")
        return files if isinstance(files, int) else 0

    def rescan_shares(self) -> bool:
        """SHARE-02 self-heal: PUT /api/v0/shares to initiate a scan.

        204 -> True (scan started); 409 -> False (a scan is already in progress — treated as
        'already healing', NOT an error); any other non-2xx surfaces via raise_for_status (slskd is
        primary). The rescan is async in slskd (the PUT returns immediately and the scan runs in the
        background), so the ensure/self-heal cycle (05-03) re-checks the count on a LATER cycle
        (eventually-consistent, Pitfall 6)."""
        r = self._send("PUT", f"{self._base}/shares", timeout=30.0)
        if r.status_code == 409:
            return False
        r.raise_for_status()
        return True
