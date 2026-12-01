"""Saving the captured audio of a Session (issue #29).

Raw PCM16 little-endian, 16 kHz mono (`.pcm`), one file for each Source, and a new file
after each break in the capture: a restart of the capture, or a chunk that does not
follow the one before it on the monotonic clock (the capture moved its anchor after lost
audio). All captured audio is saved, also while the NeMo connection is down, so that a
gap can be transcribed again later.

Each file gets an `audio_file` event {source_key, path, start, sample_rate, format}:
`path` is relative to the Session directory and `start` is the Session time of the first
sample.
"""

import contextlib
import hashlib
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path

from rabblefish.capture import NS_PER_S, SAMPLE_RATE, AudioChunk
from rabblefish.store import AUDIO_DIR, Syncer
from rabblefish.transcript import CONTINUITY_TOLERANCE_NS

log = logging.getLogger(__name__)

AUDIO_FORMAT = "s16le"

Publish = Callable[[dict], None]


def file_stem(source_key: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", source_key)
    return stem if stem.strip(".") else "source"


def unique_stems(source_keys: Iterable[str]) -> dict[str, str]:
    """Map each Source key to a filename stem, disambiguating collisions with a short
    deterministic hash suffix so two Sources never write to the same `.pcm` file."""
    keys = list(dict.fromkeys(source_keys))
    raw = {k: file_stem(k) for k in keys}
    counts = Counter(raw.values())
    used: set[str] = set()
    out: dict[str, str] = {}
    for k, stem in raw.items():
        candidate = stem
        if counts[stem] > 1 or candidate in used:
            digest = hashlib.sha256(k.encode("utf-8")).hexdigest()
            width = 8
            candidate = f"{stem}-{digest[:width]}"
            while candidate in used:
                width += 4
                candidate = f"{stem}-{digest[:width]}"
        used.add(candidate)
        out[k] = candidate
    return out


class AudioRecorder:
    """Writes the audio of one Source to `.pcm` files in `<session dir>/audio/`."""

    def __init__(
        self,
        session_dir: Path,
        source_key: str,
        session_start_ns: int,
        publish: Publish,
        *,
        stem: str | None = None,
        auto_sync: bool = True,
    ) -> None:
        self.session_dir = session_dir
        self.source_key = source_key
        self._stem = stem or file_stem(source_key)
        self._auto_sync = auto_sync
        self.session_start_ns = session_start_ns
        self.publish = publish
        self.files: list[Path] = []
        self._file: Syncer | None = None
        self._next_ns: int | None = None  # where the next chunk starts if it is contiguous
        self._failed = False

    def detach_if_discontinuous(self, chunk: AudioChunk) -> Syncer | None:
        """If `chunk` breaks continuity with the open file, detach and return that `Syncer`
        so an async caller can close (and fsync) it in a worker thread."""
        if (
            self._failed
            or self._file is None
            or self._next_ns is None
            or abs(chunk.start_ns - self._next_ns) <= CONTINUITY_TOLERANCE_NS
        ):
            return None
        f = self._file
        self._file = None
        self._next_ns = None
        return f

    def write(self, chunk: AudioChunk) -> None:
        if self._failed:
            return
        try:
            if self._file is None or (
                self._next_ns is not None
                and abs(chunk.start_ns - self._next_ns) > CONTINUITY_TOLERANCE_NS
            ):
                self._open(chunk.start_ns)
            assert self._file is not None
            self._file.write(chunk.pcm)
        except OSError as e:
            log.error("%s: cannot save the audio: %s", self.source_key, e)
            self._failed = True
            with contextlib.suppress(OSError):
                self.close()
            return
        self._next_ns = chunk.start_ns + chunk.duration_ns

    def capture_break(self) -> None:
        """The capture stopped: the next chunk goes to a new file."""
        with contextlib.suppress(OSError):
            self.close()

    def _open(self, start_ns: int) -> None:
        self.close()
        directory = self.session_dir / AUDIO_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self._stem}-{len(self.files) + 1:03d}.pcm"
        self._file = Syncer(path, auto_sync=self._auto_sync)
        self.files.append(path)
        self.publish(
            {
                "type": "audio_file",
                "source_key": self.source_key,
                "path": path.relative_to(self.session_dir).as_posix(),
                "start": round((start_ns - self.session_start_ns) / NS_PER_S, 3),
                "sample_rate": SAMPLE_RATE,
                "format": AUDIO_FORMAT,
            }
        )

    def sync(self) -> None:
        f = self._file
        if f is not None:
            f.sync()

    def close(self) -> None:
        f = self._file
        self._file = None
        self._next_ns = None
        if f is not None:
            f.close()
