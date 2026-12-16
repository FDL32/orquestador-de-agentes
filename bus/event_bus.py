from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


try:
    import msvcrt
except ImportError:  # pragma: no cover - only available on Windows
    msvcrt = None

try:
    import fcntl
except ImportError:  # pragma: no cover - unavailable on Windows
    fcntl = None

from bus.redact import redact_payload
from bus.state_machine import TicketState
from bus.ticket_id import is_valid_ticket_id


_EVENT_LOCK_TIMEOUT_S = 10.0
_EVENT_LOCK_RETRY_S = 0.05


def _try_event_file_lock(handle) -> None:
    """Try to acquire the event lock without waiting.

    Before: handle is an open binary lock file positioned at byte zero.
    During: the platform-specific non-blocking file-lock primitive is invoked.
    After: the lock is held, or the platform raises OSError on contention/failure.
    """
    handle.seek(0)
    if msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise OSError(errno.ENOSYS, "no hay backend de lock disponible")


def _release_event_file_lock(handle) -> None:
    """Release the event lock held by _try_event_file_lock.

    Before: handle remains open and owns the byte-zero OS lock.
    During: the platform-specific unlock primitive is invoked.
    After: the OS lock is released, or the platform propagates OSError.
    """
    handle.seek(0)
    if msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    elif fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _EventBusLock:
    """Combine per-instance thread exclusion with a fail-closed process lock.

    Before: multiple EventBus threads or processes may target one runtime directory.
    During: an RLock is acquired first, then a separate lock file is retried.
    After: both locks are released in reverse order; timeout never degrades silently.

    Known limits (WOT-2026-264a):
    - The RLock is per-instance, not per-path: two separate EventBus instances
      pointing at the same runtime_dir from the SAME process rely only on the
      OS file lock for exclusion, not on this RLock. The file lock still fails
      closed (TimeoutError) in that case, so correctness holds, but contention
      between same-process instances is not covered by a dedicated test.
    - Unlike filelock.FileLock, a nested `with` on the SAME instance within the
      SAME thread is not reentrant at the file-lock layer: the RLock would let
      the second entry through, but the OS lock retry would then time out
      against itself. No code path nests today (emit and
      archive_ticket_events are the only two call sites and do not call each
      other), so this is a latent constraint, not an active bug.
    """

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = _EVENT_LOCK_TIMEOUT_S,
        retry_interval: float = _EVENT_LOCK_RETRY_S,
    ) -> None:
        """Initialize the two-layer event lock.

        Before: path identifies a lock file under an existing runtime directory.
        During: stores timing configuration and creates the per-instance RLock.
        After: the lock is ready to be acquired by a with statement.
        """
        self.path = path
        self.timeout = timeout
        self.retry_interval = retry_interval
        self._thread_lock = threading.RLock()
        self._handle = None

    def __enter__(self) -> _EventBusLock:
        """Acquire the thread and process locks, failing explicitly on timeout.

        Before: this instance is not holding the event lock.
        During: the RLock is acquired, then the OS lock is retried until timeout.
        After: both layers are held by the current execution context.
        """
        self._thread_lock.acquire()
        try:
            self._handle = self.path.open("a+b")
            self._handle.seek(0, os.SEEK_END)
            if self._handle.tell() == 0:
                self._handle.write(b"0")
                self._handle.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    _try_event_file_lock(self._handle)
                    return self
                except OSError as exc:  # noqa: PERF203 - retry loop is the lock contract
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"no se pudo adquirir el lock del bus en {self.path} "
                            f"dentro de {self.timeout:g} s"
                        ) from exc
                    time.sleep(self.retry_interval)
        except Exception:
            if self._handle is not None:
                with contextlib.suppress(OSError):
                    self._handle.close()
                self._handle = None
            self._thread_lock.release()
            raise

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        """Release the process lock, file handle, and per-instance RLock.

        Before: both lock layers are held and the lock file is open.
        During: the OS lock is released, then the handle and RLock are released.
        After: no lock state or descriptor remains held by this context.
        """
        try:
            if self._handle is not None:
                _release_event_file_lock(self._handle)
        finally:
            if self._handle is not None:
                with contextlib.suppress(OSError):
                    self._handle.close()
                self._handle = None
            self._thread_lock.release()


@dataclass(slots=True)
class EventRecord:
    event_id: str
    event_type: str
    ticket_id: str
    actor: str
    timestamp: str
    payload: dict
    schema_version: str = "1.0"
    sequence_number: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> EventRecord:
        return cls(
            event_id=str(data.get("event_id", "")),
            event_type=str(data.get("event_type", "")),
            ticket_id=str(data.get("ticket_id", "")),
            actor=str(data.get("actor", "")),
            timestamp=str(data.get("timestamp", "")),
            payload=dict(data.get("payload") or {}),
            schema_version=str(data.get("schema_version", "1.0")),
            sequence_number=int(data.get("sequence_number", 0)),
        )


# WOT-2026-058j: non-transitional event types live next to the state-mapped
# ones so the reentry-guard contract is visible in one place.
# `_reentry_target_state` maps STATE_CHANGED / REVIEW_DECISION /
# APPROVAL_RESOLVED to a TicketState and returns None for every other
# event_type, so SESSION_CLOSE_RECORDED never triggers the reentry guard.
# It is emitted by session closeout when a session delivered commits without
# writing bus events: the NEXT session's detection window consumes it, so the
# window is no longer silently empty (stale work_plan fallback -> refusal).
SESSION_CLOSE_RECORDED = "SESSION_CLOSE_RECORDED"


class EventBus:
    # Default maximum consecutive duplicate events allowed
    MAX_CONSECUTIVE_DUPLICATES = 3

    # De-duplication window size for counting recent duplicates
    DUPLICATE_WINDOW_SIZE = 20

    # Maximum duplicates allowed in window before blocking
    MAX_DUPLICATES_IN_WINDOW = 3

    # Maximum number of duplicate block warnings to print to stderr per session
    STDERR_BLOCK_LIMIT = 5

    def __init__(
        self,
        runtime_dir: Path,
        max_consecutive_duplicates: int | None = None,
        window_size: int | None = None,
        max_duplicates: int | None = None,
    ):
        self.runtime_dir = Path(runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.runtime_dir / "events.jsonl"
        self.schema_path = self.runtime_dir / "events.schema.json"
        self._event_lock = _EventBusLock(self.runtime_dir / "events.lock")
        # max_duplicates and max_consecutive_duplicates are aliases for the same
        # threshold (count of identical events in the recent window). max_duplicates
        # wins if both are passed; legacy parameter kept for backward compatibility.
        if max_duplicates is not None:
            threshold = max_duplicates
        elif max_consecutive_duplicates is not None:
            threshold = max_consecutive_duplicates
        else:
            threshold = self.MAX_DUPLICATES_IN_WINDOW
        self.max_duplicates = threshold
        self.max_consecutive_duplicates = threshold  # legacy alias
        self.window_size = (
            window_size if window_size is not None else self.DUPLICATE_WINDOW_SIZE
        )
        # Session counter for rate-limiting stderr output
        self._session_block_count = 0

    def _read_raw_events(self) -> list[EventRecord]:
        if not self.events_path.exists():
            return []
        records: list[EventRecord] = []
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                records.append(EventRecord.from_dict(json.loads(line)))
            except json.JSONDecodeError:
                continue
        return records

    def _serialize_payload(self, payload: dict | None) -> str:
        """Serialize payload for comparison."""
        return json.dumps(payload or {}, sort_keys=True, ensure_ascii=False)

    def _count_recent_duplicates(
        self,
        records: list[EventRecord],
        event_type: str,
        ticket_id: str,
        actor: str,
        payload: dict | None,
    ) -> int:
        """
        Count identical events in the last 'window_size' records.
        This detects both consecutive and interleaved duplicates.
        """
        if not records:
            return 0
        serialized_payload = self._serialize_payload(payload)
        count = 0
        # Only check the last window_size records to keep it fast and localized
        recent_records = records[-self.window_size :]
        for record in reversed(recent_records):
            if (
                record.event_type == event_type
                and record.ticket_id == ticket_id
                and record.actor == actor
                and self._serialize_payload(record.payload) == serialized_payload
            ):
                count += 1
        return count

    def emit(
        self,
        event_type: str,
        *,
        ticket_id: str,
        actor: str,
        payload: dict | None = None,
        allow_reentry: bool = False,
        event_id: str | None = None,
        timestamp: str | None = None,
    ) -> EventRecord | None:
        """
        Emit an event to the bus with anti-duplicate protection.

        Returns None if the event would exceed the maximum consecutive duplicates
        threshold (same event_type, ticket_id, actor, and payload).

        Returns None if the event attempts to reopen a ticket from an approved/terminal
        state (READY_TO_CLOSE, COMPLETED) to a work state, unless allow_reentry=True
        is passed explicitly by a human-controlled recovery path.
        """
        with self._event_lock:
            records = self._read_raw_events()

            # Redact before dedupe so the comparison key matches what is persisted
            # (stored payloads are redacted; raw incoming payload with a secret would
            # otherwise never match the stored redacted history, defeating dedupe).
            redacted_payload = redact_payload(payload or {})

            # WP-2026-116: Ready-to-close reentry guard.
            # Block any event whose RESULTING state would reopen a ticket from an
            # approved/terminal state into a work state. The guard reasons about the
            # derived target state, not the event_type: both a direct STATE_CHANGED
            # and an indirect REVIEW_DECISION (decision=changes -> IN_PROGRESS, etc.)
            # can reopen a ticket, so both routes must be checked.
            reentry_target = self._reentry_target_state(event_type, payload)
            if (
                not allow_reentry
                and reentry_target
                and self._is_reentry_blocked(ticket_id, reentry_target)
            ):
                self._record_blocked_reentry(ticket_id, reentry_target.value)
                return None

            dup_count = self._count_recent_duplicates(
                records, event_type, ticket_id, actor, redacted_payload
            )
            if dup_count >= self.max_duplicates:
                self._record_blocked_emit(event_type, ticket_id, actor, dup_count)
                return None

            record = EventRecord(
                event_id=event_id or str(uuid4()),
                event_type=event_type,
                ticket_id=ticket_id,
                actor=actor,
                timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
                payload=redacted_payload,
                sequence_number=(records[-1].sequence_number if records else 0) + 1,
            )

            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            return record

    @property
    def _block_log_path(self) -> Path:
        """Path to the duplicate block log file."""
        return self.runtime_dir / "logs" / "event_bus_blocks.jsonl"

    @property
    def _reentry_log_path(self) -> Path:
        """Path to the reentry block log file."""
        return self.runtime_dir / "logs" / "event_bus_reentry_blocks.jsonl"

    def _get_current_state(self, ticket_id: str) -> TicketState | None:
        """Get the current state of a ticket from event history.

        Returns None if no state events found for the ticket.
        """
        ticket_events = [e for e in self._read_raw_events() if e.ticket_id == ticket_id]
        if not ticket_events:
            return None

        # Derive state from the last relevant event
        for event in reversed(ticket_events):
            if event.event_type == "STATE_CHANGED":
                return self._state_from_state_changed(event.payload)
            if event.event_type == "CLOSE_CONFIRMED":
                return TicketState.COMPLETED
            if event.event_type == "REVIEW_DECISION":
                return self._state_from_review_decision(event.payload)
            if event.event_type == "APPROVAL_RESOLVED":
                return self._state_from_approval_resolved(event.payload)
        return None

    @staticmethod
    def _state_from_state_changed(payload: dict | None) -> TicketState | None:
        state_str = str((payload or {}).get("to_state", "")).upper()
        return TicketState.__members__.get(state_str)

    @staticmethod
    def _state_from_review_decision(payload: dict | None) -> TicketState | None:
        decision = str((payload or {}).get("decision", "")).lower()
        return {
            "changes": TicketState.IN_PROGRESS,
            "approve": TicketState.READY_TO_CLOSE,
            "inspect": TicketState.HUMAN_GATE,
        }.get(decision)

    @staticmethod
    def _state_from_approval_resolved(payload: dict | None) -> TicketState | None:
        status = str((payload or {}).get("status", "")).lower()
        return {
            "expired": TicketState.BLOCKED,
            "approved": TicketState.READY_FOR_REVIEW,
            "rejected": TicketState.BLOCKED,
            "cancelled": TicketState.BLOCKED,
        }.get(status)

    @staticmethod
    def _reentry_target_state(
        event_type: str, payload: dict | None
    ) -> TicketState | None:
        """Derive the ticket state an event would produce, for reentry checking.

        Returns the target TicketState for events that can change a ticket's
        state, or None for events that cannot. Mirrors StateMachine's derivation
        rules so the guard covers every route into a work state:
        - STATE_CHANGED -> payload.to_state
        - REVIEW_DECISION -> changes->IN_PROGRESS, approve->READY_TO_CLOSE,
          inspect->HUMAN_GATE

        WP-2026-116 follow-up: the original guard only inspected STATE_CHANGED,
        leaving REVIEW_DECISION as an unguarded reentry route.
        """
        if not payload:
            return None
        if event_type == "STATE_CHANGED":
            return EventBus._state_from_state_changed(payload)
        if event_type == "REVIEW_DECISION":
            return EventBus._state_from_review_decision(payload)
        if event_type == "APPROVAL_RESOLVED":
            return EventBus._state_from_approval_resolved(payload)
        return None

    def _is_reentry_blocked(self, ticket_id: str, to_state: TicketState) -> bool:
        """Check if a transition should be blocked as illegal reentry.

        Blocks transitions from approved/terminal states (READY_TO_CLOSE, COMPLETED)
        to work states (IN_PROGRESS, READY_FOR_REVIEW, BLOCKED, HUMAN_GATE).

        Returns True if the transition should be blocked, False otherwise.
        """
        # Only block if current state is approved/terminal AND target is work state
        current_state = self._get_current_state(ticket_id)
        if current_state is None:
            return False

        return TicketState.is_approved_or_terminal(
            current_state
        ) and TicketState.is_work_state(to_state)

    def _record_blocked_reentry(
        self,
        ticket_id: str,
        to_state: str,
    ) -> None:
        """
        Record a blocked reentry attempt for observability.

        Writes a structured JSONL entry to _reentry_log_path and prints to stderr.
        """
        # Ensure log directory exists
        log_path = self._reentry_log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)

        # Write forensic log entry
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "ticket_id": ticket_id,
            "attempted_to_state": to_state,
            "reason": "Reentry from approved/terminal state blocked",
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # Console output (stderr)
        print(
            f"[event_bus] BLOCKED reentry attempt: ticket={ticket_id}, "
            f"to_state={to_state} (cannot reopen approved/terminal ticket)",
            file=sys.stderr,
        )

    def _record_blocked_emit(
        self,
        event_type: str,
        ticket_id: str,
        actor: str,
        dup_count: int,
    ) -> None:
        """
        Record a blocked duplicate emit for observability.

        - Increments session block counter.
        - Writes a structured JSONL entry to _block_log_path.
        - Prints to stderr if under STDERR_BLOCK_LIMIT.
        - Prints suppression warning when limit is exceeded.
        """
        # Increment session counter
        self._session_block_count += 1

        # Ensure log directory exists
        log_path = self._block_log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)

        # Write forensic log entry
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "ticket_id": ticket_id,
            "actor": actor,
            "duplicate_count": dup_count,
            "window_size": self.window_size,
            "threshold": self.max_duplicates,
            "session_block_number": self._session_block_count,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # Console output (stderr) with rate limiting
        if self._session_block_count <= self.STDERR_BLOCK_LIMIT:
            print(
                f"[event_bus] BLOCKED duplicate event: type={event_type}, "
                f"ticket={ticket_id}, actor={actor}, dup_count={dup_count} "
                f"(window={self.window_size}, threshold={self.max_duplicates})",
                file=sys.stderr,
            )
        elif self._session_block_count == self.STDERR_BLOCK_LIMIT + 1:
            print(
                f"[event_bus] Further duplicate blocks suppressed for this session. "
                f"See {log_path} for full log.",
                file=sys.stderr,
            )

    # WOT-2026-007f: valid gap types for CONTRACT_GAP events.
    VALID_GAP_TYPES: frozenset[str] = frozenset(
        {"premise_false", "forbidden_surface_needed", "missing_acceptance"}
    )

    def emit_contract_gap(
        self,
        *,
        ticket_id: str,
        gap_type: str,
        cg_file_path: str,
        actor: str = "BUILDER",
    ) -> EventRecord | None:
        """Emit a CONTRACT_GAP event with reentry guard.

        Before:
            - ticket_id must be a valid canonical ticket id (is_valid_ticket_id);
              this also forecloses path-guard bypass via a crafted ticket_id such
              as "../outside".
            - gap_type must be one of: premise_false, forbidden_surface_needed,
              missing_acceptance.
            - cg_file_path must be the canonical *relative* path to the CG file,
              exactly ``contract_gaps/CG-<ticket_id>.md`` (not its contents).
              Absolute paths and parent traversal (``..``) are rejected so the
              coherence validator can locate the file deterministically.

        During:
            - Validates ticket_id against is_valid_ticket_id; returns None on invalid.
            - Validates gap_type against VALID_GAP_TYPES; returns None on invalid.
            - Validates cg_file_path against the canonical relative form; returns
              None on any non-canonical value (absolute, traversal, wrong name).
            - Checks event history: if a CONTRACT_GAP event with the same
              ticket_id and gap_type already exists in the bus, returns None
              (reentry guard — prevents spurious duplicates for the same gap).
            - Builds a payload with exactly {ticket_id, gap_type, cg_file_path}
              (the stored cg_file_path is the normalized canonical form) and
              calls the standard emit().

        After:
            - Returns the EventRecord if the event was written to the bus.
            - Returns None if ticket_id, gap_type or cg_file_path is invalid, or
              if a duplicate was detected by the reentry guard.
            - The bus remains append-only; this method never removes events.
        """
        if not is_valid_ticket_id(ticket_id):
            print(
                f"[event_bus] BLOCKED CONTRACT_GAP: invalid ticket_id '{ticket_id}'. "
                "Must match the canonical ticket-id pattern.",
                file=sys.stderr,
            )
            return None

        if gap_type not in self.VALID_GAP_TYPES:
            print(
                f"[event_bus] BLOCKED CONTRACT_GAP: invalid gap_type '{gap_type}'. "
                f"Valid: {sorted(self.VALID_GAP_TYPES)}",
                file=sys.stderr,
            )
            return None

        # Canonical path guard (WOT-2026-007f review): the payload must carry the
        # canonical relative CG path so the coherence validator can resolve it.
        # Reject absolute paths, parent traversal, and any non-canonical form.
        canonical_cg_path = f"contract_gaps/CG-{ticket_id}.md"
        normalized_cg_path = cg_file_path.replace("\\", "/").strip()
        if normalized_cg_path != canonical_cg_path:
            print(
                f"[event_bus] BLOCKED CONTRACT_GAP: non-canonical cg_file_path "
                f"'{cg_file_path}'. Expected '{canonical_cg_path}'.",
                file=sys.stderr,
            )
            return None

        # Reentry guard: one CONTRACT_GAP per (ticket_id, gap_type) pair.
        existing = self.read_events(ticket_id=ticket_id, event_type="CONTRACT_GAP")
        for record in existing:
            if record.payload.get("gap_type") == gap_type:
                print(
                    f"[event_bus] BLOCKED CONTRACT_GAP reentry: ticket={ticket_id}, "
                    f"gap_type={gap_type} already recorded in bus.",
                    file=sys.stderr,
                )
                return None

        payload = {
            "ticket_id": ticket_id,
            "gap_type": gap_type,
            "cg_file_path": canonical_cg_path,
        }
        return self.emit(
            event_type="CONTRACT_GAP",
            ticket_id=ticket_id,
            actor=actor,
            payload=payload,
        )

    def read_events(
        self,
        *,
        ticket_id: str | None = None,
        event_type: str | None = None,
    ) -> list[EventRecord]:
        records = self._read_raw_events()
        if ticket_id is not None:
            records = [record for record in records if record.ticket_id == ticket_id]
        if event_type is not None:
            records = [record for record in records if record.event_type == event_type]
        return records

    def latest_event(
        self,
        *,
        ticket_id: str | None = None,
        event_type: str | None = None,
    ) -> EventRecord | None:
        events = self.read_events(ticket_id=ticket_id, event_type=event_type)
        return events[-1] if events else None

    def read_archived_events(self, ticket_id: str) -> list[EventRecord]:
        """Read events previously archived for ticket_id, if any.

        Before: ticket_id identifies a ticket that may or may not have an
            archive file under runtime_dir/archive/.
        During: reads events.<ticket_id>.jsonl (exact path, never a glob).
        After: returns the parsed records in file order, or [] if the
            archive file does not exist. Never mutates any file.
        """
        archive_path = self.runtime_dir / "archive" / f"events.{ticket_id}.jsonl"
        if not archive_path.exists():
            return []
        records: list[EventRecord] = []
        for line in archive_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                records.append(EventRecord.from_dict(json.loads(line)))
            except json.JSONDecodeError:
                continue
        return records

    def read_events_live_and_archived(self, ticket_id: str) -> list[EventRecord]:
        """Union of ticket_id's archived (older) and live (recent) events.

        Before: ticket_id may have history in the archive, in the live bus,
            in both, or in neither.
        During: archive_ticket_events moves events via os.replace, so the
            two sources are mutually exclusive -- no risk of duplicates.
            Archive order (older) is preserved first, then live (recent).
        After: returns the chronological union. Read-only.
        """
        return self.read_archived_events(ticket_id) + self.read_events(
            ticket_id=ticket_id
        )

    def archive_ticket_events(self, ticket_id: str) -> dict:
        """Archive ticket events while serializing the complete move.

        Before: the live event file may contain events for ticket_id and the archive
            may already contain an earlier batch.
        During: a common file lock covers every read and both atomic replacements.
        After: the ticket's events are present in the archive once and absent from
            the live file; unrelated live events are preserved.
        """
        with self._event_lock:
            return self._archive_ticket_events_locked(ticket_id)

    def _archive_ticket_events_locked(self, ticket_id: str) -> dict:
        """
        Archive all events for a closed ticket to historical storage.

        Moves events belonging to ticket_id from the active bus to
        .agent/runtime/events/archive/events.<ticket_id>.jsonl, merging with
        any events already archived for that ticket (WOT-2026-079e: a prior
        archive pass must never be overwritten/truncated by a later one).

        Uses atomic write (os.replace) to prevent corruption.

        Returns dict with:
            - ticket_id: the ticket just archived (WOT-2026-088f: callers that
              fan out over multiple tickets, e.g. archive_event_bus.py
              --all-terminal, need this to know WHICH archive file to
              `git add -f` afterwards -- the dry-run branch already included
              it, this real branch did not, making the real path a silent
              no-op for any consumer that only recognized the dry-run shape)
            - archived_count: number of events moved in THIS call
            - archive_path: path to archive file
            - kept_count: number of events remaining in active bus

        Known limits (WOT-2026-264a):
        - A hard crash between the archive file's os.replace and the live
          file's os.replace can leave an orphaned `events_*.jsonl.tmp` file in
          runtime_dir (the live-file temp was created but never replaced nor
          cleaned up by the except-handler, which a hard crash never runs).
          This is disk litter, not data loss or corruption: the live file
          still holds every event the archive now has too, and the dedupe
          below makes a retry converge without duplicating them.
        - archived_count and message still report len(ticket_events) (the
          live events found for this ticket in THIS call), not the count
          after the event_id dedupe against existing_archived. This matches
          the pre-existing contract and the tests that assert on it; it can
          read as "more than what was actually new" on a retry after a
          partial failure.
        """
        # Ensure archive directory exists
        archive_dir = self.runtime_dir / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)

        # Read all events
        all_records = self._read_raw_events()

        # Separate events by ticket_id
        ticket_events = [r for r in all_records if r.ticket_id == ticket_id]
        remaining_events = [r for r in all_records if r.ticket_id != ticket_id]

        if not ticket_events:
            return {
                "ticket_id": ticket_id,
                "archived_count": 0,
                "archive_path": None,
                "kept_count": len(remaining_events),
                "message": f"No events found for ticket {ticket_id}",
            }

        # Write archive file as the UNION of what was already archived plus
        # the newly-moved events, never just the new batch (WOT-2026-079e).
        archive_path = archive_dir / f"events.{ticket_id}.jsonl"
        existing_archived = self.read_archived_events(ticket_id)
        archived_event_ids = {
            record.event_id for record in existing_archived if record.event_id
        }
        union_events = existing_archived + [
            record
            for record in ticket_events
            if not record.event_id or record.event_id not in archived_event_ids
        ]

        archive_fd, archive_temp_path = tempfile.mkstemp(
            dir=str(archive_dir),
            prefix=f"events.{ticket_id}.",
            suffix=".jsonl.tmp",
        )
        try:
            with os.fdopen(archive_fd, "w", encoding="utf-8") as f:
                for record in union_events:
                    f.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            os.replace(archive_temp_path, str(archive_path))
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(archive_temp_path)
            raise

        # Write remaining events atomically via temp file
        fd, temp_path = tempfile.mkstemp(
            dir=str(self.runtime_dir),
            prefix="events_",
            suffix=".jsonl.tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for record in remaining_events:
                    f.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
            # Atomic replace
            os.replace(temp_path, str(self.events_path))
        except Exception:
            # Clean up temp file on failure
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise

        return {
            "ticket_id": ticket_id,
            "archived_count": len(ticket_events),
            "archive_path": str(archive_path),
            "kept_count": len(remaining_events),
            "message": f"Archived {len(ticket_events)} events for {ticket_id}",
        }
