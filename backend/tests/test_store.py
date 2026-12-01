"""The event log, interrupted-session recovery, delete, and the audio files."""

import json

from rabblefish.audio import AudioRecorder
from rabblefish.capture import NS_PER_S, AudioChunk
from rabblefish.store import LOG_NAME, SessionStore, read_events

STARTED = {"type": "session", "state": "started", "started_at": 1000.0, "target_lang": "en"}
SPEAKER = {
    "type": "speaker",
    "id": "mon#1",
    "source_key": "mon",
    "label": "Speaker 1",
    "display_name": None,
}
SEGMENT = {
    "type": "segment",
    "id": "mon/1",
    "source_key": "mon",
    "speaker_id": "mon#1",
    "start": 1.0,
    "end": 4.5,
    "text": "bonjour à tous",
    "words": [],
    "lang": "fr",
}


def lines(path):
    return [json.loads(raw) for raw in path.read_text().splitlines()]


def test_log_saves_only_the_saved_event_types(tmp_path):
    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    events = [
        {"type": "hello", "version": "x"},
        {"type": "sources", "sources": []},
        STARTED,
        {"type": "source_status", "source_key": "mon", "state": "live", "message": None},
        {"type": "partial", "source_key": "mon", "text": "bon", "audio_time": 1.0},
        SPEAKER,
        SEGMENT,
        {"type": "translation", "segment_id": "mon/1", "text": "hello all", "target_lang": "en"},
        {"type": "translation_status", "state": "ready", "target_lang": "en", "message": None},
        {"type": "merge", "from_speaker_id": "mon#2", "into_speaker_id": "mon#1"},
        {"type": "heartbeat", "seq": 1, "server_time": 1.0},
        {"type": "audio_file", "source_key": "mon", "path": "audio/mon-001.pcm", "start": 0.0},
    ]
    for e in events:
        log.append(e)
    # Each event is on the disk at once (flushed), before the log is closed.
    saved = [e["type"] for e in lines(log.dir / LOG_NAME)]
    assert saved == [
        "session",
        "source_status",
        "speaker",
        "segment",
        "translation",
        "translation_status",
        "merge",
        "audio_file",
    ]
    log.close()
    log.append(SEGMENT)  # a closed log writes nothing
    assert len(lines(log.dir / LOG_NAME)) == len(saved)


def test_session_ids_follow_the_start_time(tmp_path):
    store = SessionStore(tmp_path)
    a, b = store.create(1000.0), store.create(1000.0)
    assert a.id != b.id and b.id == a.id + "-2"
    assert store.dir == tmp_path / "sessions"


def test_recover_closes_logs_with_no_stop_as_interrupted(tmp_path):
    store = SessionStore(tmp_path)
    crashed = store.create(1000.0)
    for e in (STARTED, SPEAKER, SEGMENT):
        crashed.append(e)
    # The crash cut the last write in the middle of a line.
    with (crashed.dir / LOG_NAME).open("a") as f:
        f.write('{"type":"segment","id":"mon/2","te')
    stopped = store.create(2000.0)
    stopped.append({**STARTED, "started_at": 2000.0})
    stopped.append({**STARTED, "state": "stopped", "started_at": 2000.0, "ended_at": 2010.0})
    for log in (crashed, stopped):
        log.close()

    assert store.recover() == [crashed.id]
    assert store.recover() == []  # closed once only
    events = read_events(crashed.dir / LOG_NAME)
    assert [e["type"] for e in events] == ["session", "speaker", "segment", "session"]
    assert events[-1] == {
        "type": "session",
        "state": "interrupted",
        "started_at": 1000.0,
        "target_lang": "en",
        "ended_at": 1004.5,  # the end of the last Segment
    }
    summary = store.load(crashed.id).summary()
    assert summary["interrupted"] and summary["state"] == "interrupted"
    assert summary["length"] == 4.5
    assert summary["speakers"] == [{"id": "mon#1", "label": "Speaker 1", "display_name": None}]
    other = store.load(stopped.id).summary()
    assert not other["interrupted"] and other["length"] == 10.0


def test_replay_gives_the_snapshot_of_a_stopped_session(tmp_path):
    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    for e in (STARTED, SPEAKER, SEGMENT, {**STARTED, "state": "stopped", "ended_at": 1005.0}):
        log.append(e)
    log.close()
    snap = store.load(log.id).transcript().snapshot()
    assert snap[0]["state"] == "stopped"
    assert [e["type"] for e in snap] == ["session", "speaker", "segment"]


def test_delete_removes_log_and_audio_and_rejects_bad_ids(tmp_path):
    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    log.append(STARTED)
    log.close()
    (log.dir / "audio").mkdir()
    (log.dir / "audio" / "mon-001.pcm").write_bytes(b"\0\0")
    for bad in ("..", "../sessions", "x", "", log.id + "/../.."):
        assert store.load(bad) is None
        assert not store.delete(bad)
    assert store.ids() == [log.id]
    assert store.delete(log.id)
    assert not log.dir.exists() and store.ids() == []
    assert store.dir.is_dir()


def chunk(start_s: float, value: int = 1, n: int = 1600) -> AudioChunk:
    sample = value.to_bytes(2, "little", signed=True)
    return AudioChunk("monitor:spk", round(start_s * NS_PER_S), sample * n)


def test_audio_recorder_starts_a_new_file_after_each_break(tmp_path):
    events = []
    rec = AudioRecorder(tmp_path, "monitor:spk", 0, events.append)
    rec.write(chunk(0.5))
    rec.write(chunk(0.6))  # contiguous
    rec.write(chunk(2.0, 2))  # the capture moved its anchor: a gap of 1.3 s
    rec.capture_break()  # the capture restarted
    rec.write(chunk(3.0, 3))
    rec.close()
    assert [e["path"] for e in events] == [
        "audio/monitor_spk-001.pcm",
        "audio/monitor_spk-002.pcm",
        "audio/monitor_spk-003.pcm",
    ]
    assert [e["start"] for e in events] == [0.5, 2.0, 3.0]
    assert all(
        e["type"] == "audio_file"
        and e["source_key"] == "monitor:spk"
        and e["sample_rate"] == 16000
        and e["format"] == "s16le"
        for e in events
    )
    sizes = [(tmp_path / e["path"]).stat().st_size for e in events]
    assert sizes == [6400, 3200, 3200]
    assert (tmp_path / events[1]["path"]).read_bytes()[:2] == b"\x02\x00"


def test_syncer_close_releases_fd_when_fsync_fails(tmp_path, monkeypatch):
    import errno
    import os

    import pytest

    from rabblefish.store import Syncer

    s = Syncer(tmp_path / "a.pcm", auto_sync=False)
    fd = s._fd
    s.write(b"\x01\x02")
    monkeypatch.setattr(
        os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full"))
    )
    with pytest.raises(OSError):
        s.close()
    assert s.closed
    # FD must actually be closed (no leak).
    with pytest.raises(OSError) as exc:
        os.fstat(fd)
    assert exc.value.errno == errno.EBADF


def test_audio_recorder_survives_disk_full_during_write_and_cleanup(tmp_path, monkeypatch):
    import errno
    import os

    events = []
    rec = AudioRecorder(tmp_path, "monitor:spk", 0, events.append, auto_sync=False)
    rec.write(chunk(0.0))

    def fail_write(_fd, _data):
        raise OSError(errno.ENOSPC, "No space left on device")

    def fail_fsync(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", fail_write)
    monkeypatch.setattr(os, "fsync", fail_fsync)
    # Must not raise even though both os.write and cleanup os.fsync fail.
    rec.write(chunk(0.1))
    assert rec._failed is True
    assert rec._file is None
    # Further writes are no-ops.
    rec.write(chunk(0.2))


def test_unique_stems_disambiguates_colliding_source_keys(tmp_path):
    from rabblefish.audio import unique_stems

    stems = unique_stems(["mic:a:b", "mic:a/b", "monitor:spk"])
    assert stems["monitor:spk"] == "monitor_spk"
    assert stems["mic:a:b"] != stems["mic:a/b"]
    assert stems["mic:a:b"].startswith("mic_a_b-")
    assert stems["mic:a/b"].startswith("mic_a_b-")
    # Deterministic across calls.
    assert unique_stems(["mic:a/b", "mic:a:b"])["mic:a:b"] == stems["mic:a:b"]


def test_last_time_ignores_empty_or_directory_audio_file_path(tmp_path):
    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    log.append(STARTED)
    log.append({"type": "audio_file", "source_key": "mon", "path": "", "start": 0.0})
    log.append({"type": "audio_file", "source_key": "mon", "path": ".", "start": 0.0})
    log.append({"type": "audio_file", "source_key": "mon", "path": "../outside", "start": 0.0})
    log.close()
    saved = store.load(log.id)
    assert saved is not None and saved.last_time() == 0.0


def test_store_summary_cache_hits_and_invalidates_on_append_and_delete(tmp_path, monkeypatch):
    from rabblefish import store as store_mod

    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    for e in (STARTED, SPEAKER, SEGMENT, {**STARTED, "state": "stopped", "ended_at": 1005.0}):
        log.append(e)
    log.close()

    reads = 0
    real_read = store_mod.read_events

    def counting_read(path):
        nonlocal reads
        reads += 1
        return real_read(path)

    monkeypatch.setattr(store_mod, "read_events", counting_read)
    first = store.summaries()
    second = store.summaries()
    assert first == second and reads == 1  # second call used the cache
    # Appending a rename invalidates the cache.
    store.append(log.id, {**SPEAKER, "display_name": "Alice"})
    third = store.summaries()
    assert reads == 2
    assert third[0]["speakers"][0]["display_name"] == "Alice"
    assert store.delete(log.id) is True
    assert store.summaries() == []


def test_syncer_sync_waits_and_fsyncs_writes_arriving_during_concurrent_sync(tmp_path, monkeypatch):
    import os
    import threading

    from rabblefish.store import Syncer

    s = Syncer(tmp_path / "events.jsonl", auto_sync=False)
    fsync_calls = 0
    in_first = threading.Event()
    release_first = threading.Event()
    real_fsync = os.fsync

    def slow_fsync(fd):
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 1:
            in_first.set()
            assert release_first.wait(5)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    try:
        s.write(b"first\n")
        t1 = threading.Thread(target=s.sync)
        t1.start()
        assert in_first.wait(2)
        s.write(b"critical-stop\n")

        t2_done = threading.Event()

        def second_sync():
            s.sync()
            t2_done.set()

        t2 = threading.Thread(target=second_sync)
        t2.start()
        # Second sync must wait until the first completes rather than returning with dirty data.
        assert not t2_done.wait(0.05)
        release_first.set()
        t1.join(2)
        t2.join(2)
        assert t2_done.is_set()
        assert fsync_calls == 2
        assert s._dirty is False
    finally:
        s.close()


def test_store_delete_handles_concurrent_removal_without_crashing(tmp_path, monkeypatch):
    import shutil

    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    log.append(STARTED)
    log.close()

    real_rmtree = shutil.rmtree

    def racing_rmtree(path, *args, **kwargs):
        real_rmtree(path, *args, **kwargs)
        raise FileNotFoundError(path)

    monkeypatch.setattr(shutil, "rmtree", racing_rmtree)
    assert store.delete(log.id) is False


def test_store_append_raises_keyerror_without_recreating_deleted_log(tmp_path, monkeypatch):
    import pytest

    store = SessionStore(tmp_path)
    log = store.create(1000.0)
    log.append(STARTED)
    log.close()

    real_path = store.path

    def racing_path(session_id: str):
        d = real_path(session_id)
        if d is not None:
            (d / LOG_NAME).unlink()
        return d

    monkeypatch.setattr(store, "path", racing_path)
    with pytest.raises(KeyError):
        store.append(log.id, SPEAKER)
    assert not (log.dir / LOG_NAME).exists()
