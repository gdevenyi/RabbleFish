"""Saved Sessions: one append-only JSON Lines event log for each Session (issue #29).

Layout: `<base>/sessions/<YYYY-MM-DDTHH-MM-SS>/events.jsonl`, and the saved audio in
`audio/` next to it. The directory name is the local time of the Session start, with
`-2`, `-3`, ... when two Sessions start in the same second. `<base>` is the `data_dir`
setting (see `rabblefish.settings`; by default `$XDG_DATA_HOME/rabblefish`).

Each line is one event, exactly as on `/ws`. Only the event types in `SAVED_TYPES` are
saved. Each event is written and flushed when it happens, so an app crash loses nothing;
`fsync` runs at most every `FSYNC_INTERVAL_S` (and at stop), so a power failure loses at
most about that much.

A log with no `session` "stopped" or "interrupted" line is an Interrupted session (the
app ended without a stop). At start-up `SessionStore.recover()` closes each one with:

    {"type": "session", "state": "interrupted", "started_at": ..., "target_lang": ...,
     "ended_at": ...}

where `ended_at` is `started_at` plus the last known Session time (the end of the last
Segment, gap or audio file). An Interrupted session is never continued.

To open a saved Session, its log is replayed through `Transcript`, the same code that
builds the `/ws` snapshot.
"""

import errno
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from rabblefish.capture import BYTES_PER_SAMPLE, SAMPLE_RATE
from rabblefish.transcript import Transcript

log = logging.getLogger(__name__)

LOG_NAME = "events.jsonl"
AUDIO_DIR = "audio"
FSYNC_INTERVAL_S = 2.0
SAVED_TYPES = frozenset(
    {
        "session",
        "speaker",
        "segment",
        "translation",
        "translation_status",
        "merge",
        "source_status",
        "audio_file",
    }
)
CLOSED_STATES = ("stopped", "interrupted")
SESSION_ID = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}(-\d+)?$")


class Syncer:
    """An append-only file that is flushed at each write and fsynced at most every
    `FSYNC_INTERVAL_S`. `sync()` fsyncs the writes that are not on the disk yet."""

    def __init__(self, path: Path, *, auto_sync: bool = True, create: bool = True) -> None:
        self.path = path
        # Unbuffered: each write goes to the kernel at once, so a crash loses nothing.
        flags = os.O_WRONLY | os.O_APPEND | (os.O_CREAT if create else 0)
        self._fd = os.open(path, flags, 0o644)
        self._dirty = False
        self._last_sync = time.monotonic()
        self._auto_sync = auto_sync
        self._cond = threading.Condition()
        self._syncing = False

    def write(self, data: bytes) -> None:
        with self._cond:
            if self._fd < 0:
                raise OSError(errno.EBADF, "file is closed")
            fd = self._fd
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            self._dirty = True
            should_sync = self._auto_sync and (
                time.monotonic() - self._last_sync >= FSYNC_INTERVAL_S
            )
        if should_sync:
            self.sync()

    def sync(self) -> None:
        with self._cond:
            while self._syncing:
                self._cond.wait()
            if not self._dirty or self._fd < 0:
                self._last_sync = time.monotonic()
                return
            fd = self._fd
            self._syncing = True
            self._dirty = False
        try:
            os.fsync(fd)
        except BaseException:
            with self._cond:
                self._dirty = True
                self._syncing = False
                self._cond.notify_all()
            raise
        with self._cond:
            self._last_sync = time.monotonic()
            self._syncing = False
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            while self._syncing:
                self._cond.wait()
            if self._fd < 0:
                return
            fd = self._fd
            dirty = self._dirty
            self._fd = -1
            self._dirty = False
        try:
            if dirty:
                os.fsync(fd)
        finally:
            os.close(fd)

    @property
    def closed(self) -> bool:
        return self._fd < 0


class SessionLog:
    """The event log of one Session; it writes only the saved event types."""

    def __init__(self, session_id: str, directory: Path, *, auto_sync: bool = True) -> None:
        self.id = session_id
        self.dir = directory
        self._auto_sync = auto_sync
        self._file = Syncer(directory / LOG_NAME, auto_sync=auto_sync)

    def append(self, event: dict) -> None:
        if event.get("type") not in SAVED_TYPES or self._file.closed:
            return
        self._file.write(_line(event))
        if self._auto_sync and event["type"] == "session" and event.get("state") in CLOSED_STATES:
            self._file.sync()

    def sync(self) -> None:
        self._file.sync()

    def close(self) -> None:
        self._file.close()


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def read_events(path: Path) -> list[dict]:
    """The events of a log. A line that is not valid JSON (a write cut by a crash) is
    left out."""
    events = []
    with path.open("rb") as f:
        for raw in f:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and "type" in event:
                events.append(event)
    return events


@dataclass
class SavedSession:
    id: str
    dir: Path
    events: list[dict]

    def transcript(self) -> Transcript:
        t = Transcript()
        for e in self.events:
            t.apply(e)
        return t

    def start_event(self) -> dict | None:
        return next((e for e in self.events if e["type"] == "session"), None)

    def end_event(self) -> dict | None:
        return next(
            (
                e
                for e in reversed(self.events)
                if e["type"] == "session" and e.get("state") in CLOSED_STATES
            ),
            None,
        )

    def last_time(self) -> float:
        """The last known Session time: the end of the last Segment, gap or audio file."""
        end = 0.0
        for e in self.events:
            kind = e["type"]
            if kind == "segment" and isinstance(e.get("end"), int | float):
                end = max(end, e["end"])
            elif kind == "source_status" and isinstance(e.get("gap"), dict):
                end = max(end, e["gap"].get("end") or 0.0)
            elif kind == "audio_file":
                rel = e.get("path")
                rate = e.get("sample_rate") or SAMPLE_RATE
                seconds = 0.0
                if (
                    isinstance(rel, str)
                    and rel.strip()
                    and not Path(rel).is_absolute()
                    and not isinstance(rate, bool)
                    and isinstance(rate, int | float)
                    and math.isfinite(rate)
                    and rate > 0
                ):
                    try:
                        base_dir = self.dir.resolve()
                        resolved = (self.dir / rel).resolve()
                        if resolved.is_relative_to(base_dir) and resolved.is_file():
                            seconds = resolved.stat().st_size / BYTES_PER_SAMPLE / rate
                    except OSError:
                        seconds = 0.0
                start = e.get("start")
                start_s = (
                    float(start)
                    if not isinstance(start, bool)
                    and isinstance(start, int | float)
                    and math.isfinite(start)
                    else 0.0
                )
                end = max(end, start_s + seconds)
        return round(end, 3)

    def summary(self) -> dict:
        """Date, length, Speakers and the interrupted flag, for the past-sessions list."""
        start = self.start_event() or {}
        end = self.end_event()
        started_at = start.get("started_at")
        ended_at = end.get("ended_at") if end else None
        if started_at is not None and ended_at is not None:
            length = max(0.0, ended_at - started_at)
        else:
            length = self.last_time()
        t = self.transcript()
        speakers = [
            {"id": s["id"], "label": s["label"], "display_name": s.get("display_name")}
            for s in t.speakers.values()
            if not t.merged_away(s["id"])
        ]
        return {
            "id": self.id,
            "started_at": started_at,
            "ended_at": ended_at,
            "length": round(length, 3),
            "state": end["state"] if end else "started",
            "interrupted": bool(end and end["state"] == "interrupted"),
            "target_lang": start.get("target_lang"),
            "speakers": speakers,
            "segments": len(t.segments),
            "audio_files": len(t.audio_files),
        }


class SessionStore:
    """The saved Sessions under `<base>/sessions`. Nothing touches the disk until the
    first call that needs it."""

    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        self.dir = self.base / "sessions"
        self._summary_cache: dict[str, tuple[int, int, dict]] = {}
        self._cache_lock = threading.Lock()

    def create(self, started_at: float, *, auto_sync: bool = True) -> SessionLog:
        """Make the directory of a new Session and open its log."""
        self.dir.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(started_at))
        candidate, n = name, 1
        while True:
            try:
                (self.dir / candidate).mkdir()
                break
            except FileExistsError:
                n += 1
                candidate = f"{name}-{n}"
        return SessionLog(candidate, self.dir / candidate, auto_sync=auto_sync)

    def path(self, session_id: str) -> Path | None:
        """The directory of a saved Session, or None for an unknown or invalid ID."""
        if not SESSION_ID.match(session_id):
            return None
        d = self.dir / session_id
        if not (d / LOG_NAME).is_file():
            return None
        return d

    def ids(self) -> list[str]:
        if not self.dir.is_dir():
            return []
        return sorted(
            (d.name for d in self.dir.iterdir() if self.path(d.name) is not None), reverse=True
        )

    def load(self, session_id: str) -> SavedSession | None:
        d = self.path(session_id)
        if d is None:
            return None
        try:
            return SavedSession(session_id, d, read_events(d / LOG_NAME))
        except FileNotFoundError:
            return None

    def summary(self, session_id: str) -> dict | None:
        """Cached summary for a closed Session; invalidated automatically when its log changes."""
        d = self.path(session_id)
        if d is None:
            return None
        log_path = d / LOG_NAME
        try:
            st = log_path.stat()
        except OSError:
            return None
        with self._cache_lock:
            cached = self._summary_cache.get(session_id)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]
        try:
            saved = SavedSession(session_id, d, read_events(log_path))
        except FileNotFoundError:
            return None
        result = saved.summary()
        # Cache only closed sessions whose length comes purely from the log timestamps.
        if (
            result["state"] in CLOSED_STATES
            and result["started_at"] is not None
            and result["ended_at"] is not None
        ):
            with self._cache_lock:
                self._summary_cache[session_id] = (st.st_mtime_ns, st.st_size, result)
        return result

    def summaries(self, *, skip: str | None = None) -> list[dict]:
        """Summaries of all saved Sessions (newest first), excluding `skip`."""
        sids = self.ids()
        valid = set(sids)
        with self._cache_lock:
            for stale in set(self._summary_cache) - valid:
                del self._summary_cache[stale]
        out = []
        for sid in sids:
            if sid == skip:
                continue
            item = self.summary(sid)
            if item is not None:
                out.append(item)
        return out

    def recover(self, skip: str | None = None) -> list[str]:
        """Close each log that has no "stopped" line as an Interrupted session.

        Call it at start-up, before any Session runs. Return the IDs it closed.
        """
        closed = []
        for sid in self.ids():
            if sid == skip:
                continue
            saved = self.load(sid)
            if saved is None or saved.end_event() is not None:
                continue
            start = saved.start_event() or {}
            started_at = start.get("started_at")
            marker = {
                "type": "session",
                "state": "interrupted",
                "started_at": started_at,
                "target_lang": start.get("target_lang"),
                "ended_at": None
                if started_at is None
                else round(started_at + saved.last_time(), 3),
            }
            self.append(sid, marker)
            log.warning("session %s was interrupted; closed it", sid)
            closed.append(sid)
        return closed

    def append(self, session_id: str, event: dict) -> None:
        """Append one event to a saved Session's log, and fsync it."""
        d = self.path(session_id)
        if d is None:
            raise KeyError(session_id)
        path = d / LOG_NAME
        try:
            f = Syncer(path, create=False)
        except FileNotFoundError:
            raise KeyError(session_id) from None
        try:
            # A crash can leave a cut last line: start the new event on a new line.
            try:
                size = path.stat().st_size
                if size:
                    with path.open("rb") as r:
                        r.seek(size - 1)
                        if r.read(1) != b"\n":
                            f.write(b"\n")
            except FileNotFoundError:
                raise KeyError(session_id) from None
            f.write(_line(event))
        finally:
            f.close()
        with self._cache_lock:
            self._summary_cache.pop(session_id, None)

    def delete(self, session_id: str) -> bool:
        """Delete a saved Session: its log and its audio."""
        d = self.path(session_id)
        if d is None:
            return False
        try:
            shutil.rmtree(d)
        except FileNotFoundError:
            with self._cache_lock:
                self._summary_cache.pop(session_id, None)
            return False
        with self._cache_lock:
            self._summary_cache.pop(session_id, None)
        return True
