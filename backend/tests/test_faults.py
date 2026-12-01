"""Fault-injection tests for NeMo connection handling, capture recovery, backpressure,
session lifecycle concurrency, PipeWire watcher restarts, and slow WebSocket clients."""

import asyncio
import json
import sys
import threading
import time
from http import HTTPStatus

import pytest
import websockets
from conftest import FakeCapture
from fastapi.testclient import TestClient
from test_app import MIC, SPEAKER, fake_watcher
from test_sources import node
from websockets.asyncio.server import serve

from rabblefish import app as app_mod
from rabblefish import nemo as nemo_mod
from rabblefish import pipeline as pipeline_mod
from rabblefish.app import Hub, create_app
from rabblefish.capture import NS_PER_S, AudioChunk, Capture, CaptureError
from rabblefish.nemo import EndpointError, NemoConnection, NemoEndpoint
from rabblefish.pipeline import Session, SourcePipeline
from rabblefish.sources import Source
from rabblefish.store import LOG_NAME, SessionStore, read_events
from rabblefish.transcript import SourceMapper


@pytest.fixture(autouse=True)
def fast_retry(monkeypatch):
    monkeypatch.setattr(pipeline_mod, "RETRY_MIN_S", 0.03)
    monkeypatch.setattr(pipeline_mod, "RETRY_MAX_S", 0.1)


class ScriptedWsServer:
    """A minimal WebSocket server running scripted handlers per connection."""

    def __init__(self, handlers):
        self._handlers = list(handlers)
        self.connections = 0
        self.port = 0
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def _process_request(self, connection, request):
        if request.path == "/ready":
            return connection.respond(HTTPStatus.OK, json.dumps({"ready": True}))
        if request.path == "/v1/models":
            data = [
                {"id": "t", "capability": "transcription"},
                {"id": "d", "capability": "diarization"},
            ]
            return connection.respond(HTTPStatus.OK, json.dumps({"data": data}))
        return None

    async def _handler(self, ws):
        idx = self.connections
        self.connections += 1
        fn = self._handlers[min(idx, len(self._handlers) - 1)]
        await fn(ws)

    def _run(self):
        asyncio.set_event_loop(self._loop)

        async def main():
            async with serve(
                self._handler, "127.0.0.1", 0, process_request=self._process_request
            ) as srv:
                self.port = srv.sockets[0].getsockname()[1]
                self._stop = asyncio.Event()
                self._ready.set()
                await self._stop.wait()

        self._loop.run_until_complete(main())

    def __enter__(self):
        self._thread.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *args):
        self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(5)


def test_nemo_configure_timeout_and_malformed_json_are_normalized_and_retried(monkeypatch):
    monkeypatch.setattr(nemo_mod, "OPEN_TIMEOUT_S", 0.15)
    recovered = threading.Event()

    async def hang_on_configure(ws):
        await ws.recv()
        await asyncio.sleep(2.0)

    async def send_bad_json_on_configure(ws):
        await ws.recv()
        await ws.send("not json at all")

    async def send_non_dict_during_events(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "session.updated", "session": {}}))
        await ws.send("12345")
        await asyncio.sleep(0.5)

    async def healthy(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "session.updated", "session": {}}))
        recovered.set()
        async for msg in ws:
            if isinstance(msg, str) and json.loads(msg).get("type") == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed"}))
                return

    with ScriptedWsServer(
        [hang_on_configure, send_bad_json_on_configure, send_non_dict_during_events, healthy]
    ) as srv:
        app = create_app(
            watch=fake_watcher([MIC]),
            asr_endpoint_url=srv.url,
            capture_factory=FakeCapture,
            detect_language=lambda _t: "en",
        )
        with TestClient(app) as c:
            c.patch("/api/sources/microphone:mic", json={"selected": True})
            assert c.post("/api/session/start").status_code == 200
            assert recovered.wait(5.0), f"connection loop died after {srv.connections} attempts"
            assert srv.connections >= 4
            assert c.post("/api/session/stop").status_code == 200


def test_nemo_configure_send_closed_raises_endpoint_error():
    class DeadWs:
        async def send(self, _data):
            raise websockets.ConnectionClosedError(None, None)

        async def recv(self):
            raise AssertionError("should not recv")

    async def run():
        conn = NemoConnection(DeadWs())
        with pytest.raises(EndpointError, match="closed"):
            await conn.configure(False)

    asyncio.run(run())


def test_nemo_get_json_rejects_non_dict():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            data = b"[]"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ep = NemoEndpoint(f"ws://127.0.0.1:{srv.server_address[1]}")
        with pytest.raises(EndpointError, match="JSON object"):
            ep._get_json("/ready")
    finally:
        srv.shutdown()
        srv.server_close()


def test_capture_error_recovery_restores_live_status():
    class FlakyCapture:
        attempts = 0

        def __init__(self, source):
            self.source = source
            self.attempt = FlakyCapture.attempts
            FlakyCapture.attempts += 1
            self._stopped = asyncio.Event()

        async def chunks(self):
            t0 = time.monotonic_ns()
            if self.attempt == 0:
                yield AudioChunk(self.source.key, t0, b"\x00\x00" * 1600)
                await asyncio.sleep(0.05)
                raise CaptureError("usb unplugged")
            for i in range(5):
                yield AudioChunk(self.source.key, t0 + i * NS_PER_S // 10, b"\x00\x00" * 1600)
                await asyncio.sleep(0.01)
            await self._stopped.wait()

        async def stop(self):
            self._stopped.set()

    async def healthy(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "session.updated", "session": {}}))
        async for msg in ws:
            if isinstance(msg, str) and json.loads(msg).get("type") == "input_audio_buffer.commit":
                await ws.send(json.dumps({"type": "input_audio_buffer.committed"}))
                return

    async def run():
        with ScriptedWsServer([healthy]) as srv:
            events: list[dict] = []
            src = Source("microphone:m", "microphone", "m", "Mic", 1)
            sp = SourcePipeline(
                src,
                False,
                SourceMapper(src.key, src.description, False, time.monotonic_ns()),
                NemoEndpoint(srv.url),
                events.append,
                FlakyCapture,
            )
            sp.start()
            for _ in range(200):
                statuses = [
                    (e["state"], e["message"]) for e in events if e["type"] == "source_status"
                ]
                # Wait for live -> capture error -> restored live.
                if (
                    any(st == "error" and "capture:" in (msg or "") for st, msg in statuses)
                    and statuses[-1][0] == "live"
                ):
                    break
                await asyncio.sleep(0.02)
            await sp.stop()
            statuses = [(e["state"], e["message"]) for e in events if e["type"] == "source_status"]
            err_idx = next(
                i
                for i, (st, msg) in enumerate(statuses)
                if st == "error" and "capture:" in (msg or "")
            )
            assert any(st == "live" for st, _ in statuses[err_idx + 1 :])

    asyncio.run(run())


def test_stalled_nemo_send_does_not_block_capture_or_local_audio_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "SEND_QUEUE_MAX", 3)

    class StalledConn:
        def __init__(self, unblock: asyncio.Event):
            self.last_error: str | None = None
            self.closed = False
            self._unblock = unblock

        async def send_audio(self, _pcm: bytes) -> None:
            # Stall indefinitely until closed/cancelled.
            await self._unblock.wait()

        async def commit(self) -> None:
            pass

        async def events(self):
            await self._unblock.wait()
            if False:
                yield {}

        async def close(self) -> None:
            self.closed = True
            self._unblock.set()

    class StallingEndpoint:
        def __init__(self):
            self.connects = 0
            self.conns: list[StalledConn] = []

        async def check(self, _diarize: bool) -> None:
            pass

        async def connect(self, _diarize: bool) -> StalledConn:
            self.connects += 1
            conn = StalledConn(asyncio.Event())
            self.conns.append(conn)
            return conn

    class FastCapture:
        chunks_yielded = 0

        def __init__(self, source):
            self.source = source
            self._stopped = asyncio.Event()

        async def chunks(self):
            t0 = time.monotonic_ns()
            for i in range(25):
                if self._stopped.is_set():
                    return
                FastCapture.chunks_yielded += 1
                yield AudioChunk(self.source.key, t0 + i * NS_PER_S // 10, b"\x01\x00" * 1600)
                await asyncio.sleep(0.005)
            await self._stopped.wait()

        async def stop(self):
            self._stopped.set()

    async def run():
        ep = StallingEndpoint()
        events: list[dict] = []
        src = Source("microphone:m", "microphone", "m", "Mic", 1)
        session = Session(
            [(src, False)],
            ep,  # type: ignore[arg-type]
            events.append,
            capture_factory=FastCapture,
            audio_dir=tmp_path,
        )
        session.start()
        for _ in range(200):
            if FastCapture.chunks_yielded >= 25 and ep.connects >= 2:
                break
            await asyncio.sleep(0.01)
        await session.stop()
        assert FastCapture.chunks_yielded == 25
        assert ep.connects >= 2  # stalled connection was aborted and reconnected
        assert ep.conns[0].closed
        # All 25 chunks were recorded locally without blocking or dropping audio!
        audio_events = [e for e in events if e["type"] == "audio_file"]
        total_bytes = sum((tmp_path / e["path"]).stat().st_size for e in audio_events)
        assert total_bytes == 25 * 3200

    asyncio.run(run())


def test_capture_spawn_oserror_is_capture_error_and_terminate_kills_stubborn_child(monkeypatch):
    src = Source("microphone:m", "microphone", "m", "Mic", 1)

    async def run():
        # Missing binary raises CaptureError instead of FileNotFoundError.
        monkeypatch.setattr(
            "rabblefish.capture.pw_record_args", lambda _s: ["/nonexistent-pw-record-binary"]
        )
        cap = Capture(src)
        with pytest.raises(CaptureError, match="could not start"):
            async for _ in cap.chunks():
                pass

        # Stopping before chunks() does not spawn at all.
        cap2 = Capture(src)
        await cap2.stop()
        items = [c async for c in cap2.chunks()]
        assert items == []

        # Stubborn child that ignores SIGTERM gets SIGKILLed after TERMINATE_TIMEOUT_S.
        monkeypatch.setattr("rabblefish.capture.TERMINATE_TIMEOUT_S", 0.1)
        monkeypatch.setattr(
            "rabblefish.capture.pw_record_args",
            lambda _s: [
                sys.executable,
                "-c",
                "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                " sys.stdout.buffer.write(b'\\x00\\x00' * 1600); sys.stdout.buffer.flush();"
                " time.sleep(60)",
            ],
        )
        cap3 = Capture(src)
        t0 = time.monotonic()
        gen = cap3.chunks()
        first = await anext(gen)
        assert len(first.pcm) == 3200
        await cap3.stop()
        with pytest.raises(StopAsyncIteration):
            await anext(gen)
        assert time.monotonic() - t0 < 2.0

    asyncio.run(run())


def test_concurrent_stop_and_start_are_serialized_and_emit_stopped_once(
    fake_nemo, data_dir, monkeypatch
):
    nemo = fake_nemo()
    detector_builds = 0

    class SlowLanguageIdentifier:
        def __init__(self, langs):
            nonlocal detector_builds
            time.sleep(0.1)
            detector_builds += 1

        def __call__(self, _text: str) -> str:
            return "en"

    monkeypatch.setattr(app_mod, "LanguageIdentifier", SlowLanguageIdentifier)

    class SlowStopCapture(FakeCapture):
        async def stop(self) -> None:
            await asyncio.sleep(0.15)
            await super().stop()

    app = create_app(
        watch=fake_watcher([MIC]),
        asr_endpoint_url=nemo.url,
        capture_factory=SlowStopCapture,
        data_dir=data_dir,
    )
    with TestClient(app) as c:
        c.patch("/api/sources/microphone:mic", json={"selected": True})

        # Concurrent start requests: only one succeeds, the other gets 409,
        # and LanguageIdentifier is built only once.
        start_codes: list[int] = []

        def do_start():
            start_codes.append(c.post("/api/session/start").status_code)

        t1 = threading.Thread(target=do_start)
        t2 = threading.Thread(target=do_start)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sorted(start_codes) == [200, 409]
        assert detector_builds == 1

        # Concurrent stop requests while stop() takes ~150 ms: only one succeeds, one gets 409,
        # and only ONE "stopped" event is written to events.jsonl.
        stop_codes: list[int] = []

        def do_stop():
            stop_codes.append(c.post("/api/session/stop").status_code)

        t3 = threading.Thread(target=do_stop)
        t4 = threading.Thread(target=do_stop)
        t3.start()
        t4.start()
        t3.join()
        t4.join()
        assert sorted(stop_codes) == [200, 409]

    (d,) = list((data_dir / "sessions").iterdir())
    stopped = [
        e for e in read_events(d / LOG_NAME) if e["type"] == "session" and e["state"] == "stopped"
    ]
    assert len(stopped) == 1


def test_session_stop_is_idempotent():
    async def run():
        events: list[dict] = []
        src = Source("microphone:m", "microphone", "m", "Mic", 1)
        session = Session(
            [(src, False)],
            NemoEndpoint("ws://127.0.0.1:9"),
            events.append,
            capture_factory=FakeCapture,
        )
        session.start()
        await asyncio.gather(session.stop(), session.stop(), session.stop())
        stopped = [e for e in events if e["type"] == "session" and e["state"] == "stopped"]
        assert len(stopped) == 1

    asyncio.run(run())


def test_colliding_source_keys_write_distinct_audio_files_in_session(tmp_path):
    async def run():
        events: list[dict] = []
        s1 = Source("microphone:a:b", "microphone", "a:b", "Mic A", 1)
        s2 = Source("microphone:a/b", "microphone", "a/b", "Mic B", 2)

        class TaggedCapture:
            def __init__(self, source):
                self.source = source
                self._stopped = asyncio.Event()

            async def chunks(self):
                val = 1 if self.source.key.endswith("a:b") else 2
                yield AudioChunk(
                    self.source.key, time.monotonic_ns(), val.to_bytes(2, "little") * 1600
                )
                await self._stopped.wait()

            async def stop(self):
                self._stopped.set()

        session = Session(
            [(s1, False), (s2, False)],
            NemoEndpoint("ws://127.0.0.1:9"),
            events.append,
            capture_factory=TaggedCapture,
            audio_dir=tmp_path,
        )
        session.start()
        for _ in range(100):
            if sum(1 for e in events if e["type"] == "audio_file") == 2:
                break
            await asyncio.sleep(0.01)
        await session.stop()
        audio_files = {e["source_key"]: e["path"] for e in events if e["type"] == "audio_file"}
        assert len(audio_files) == 2
        assert audio_files["microphone:a:b"] != audio_files["microphone:a/b"]
        assert (tmp_path / audio_files["microphone:a:b"]).read_bytes() == b"\x01\x00" * 1600
        assert (tmp_path / audio_files["microphone:a/b"]).read_bytes() == b"\x02\x00" * 1600

    asyncio.run(run())


def test_watcher_restarts_after_pipewire_eof_and_clears_stale_sources(monkeypatch):
    monkeypatch.setattr(app_mod, "WATCHER_RETRY_MIN_S", 0.03)
    monkeypatch.setattr(app_mod, "WATCHER_RETRY_MAX_S", 0.1)
    runs = 0
    seen_cleared = threading.Event()
    reconnected = threading.Event()

    async def restarting_watch(registry, on_change):
        nonlocal runs
        runs += 1
        if runs == 1:
            registry.apply([MIC])
            await on_change(registry.sources())
            # Simulate PipeWire restart (pw-dump EOF).
            return
        if not registry.sources():
            seen_cleared.set()
        new_mic = node(99, 999, "Audio/Source", "mic", "Mic")
        registry.apply([new_mic])
        await on_change(registry.sources())
        reconnected.set()
        await asyncio.Event().wait()

    app = create_app(watch=restarting_watch)
    with TestClient(app) as c:
        assert reconnected.wait(3.0)
        assert seen_cleared.is_set()
        assert app.state.hub.registry.get("microphone:mic").serial == 999
        assert c.get("/api/sources").status_code == 200


def test_slow_ws_client_queue_overflow_disconnects_only_slow_client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "WS_CLIENT_QUEUE_MAX", 4)
    hub = Hub(SessionStore(tmp_path))
    slow, _ = hub.subscribe()
    fast, _ = hub.subscribe()
    for i in range(10):
        hub._broadcast({"type": "partial", "source_key": "m", "text": str(i), "audio_time": i})
        # Fast client keeps draining.
        if not fast.queue.empty():
            fast.queue.get_nowait()
    assert slow.overflowed is True
    assert slow not in hub._clients
    assert slow.queue.get_nowait() is None  # wake-up disconnect sentinel
    assert fast in hub._clients and not fast.overflowed


def test_ws_heartbeat_does_not_burst_after_slow_send(monkeypatch):
    from fastapi import WebSocketDisconnect

    monkeypatch.setattr(app_mod, "HEARTBEAT_INTERVAL_S", 0.15)
    app = create_app(watch=fake_watcher([MIC, SPEAKER]))
    ws_route = next(r for r in app.routes if getattr(r, "path", None) == "/ws")

    class SlowSendWs:
        def __init__(self):
            self.beat_times: list[float] = []

        async def accept(self):
            pass

        async def close(self, code=1000, reason=""):
            pass

        async def send_json(self, data):
            if data.get("type") == "heartbeat":
                if len(self.beat_times) == 0:
                    # Simulate a slow TCP write taking 3x HEARTBEAT_INTERVAL_S.
                    await asyncio.sleep(0.45)
                self.beat_times.append(time.monotonic())
                if len(self.beat_times) >= 3:
                    raise WebSocketDisconnect()

    async def run():
        ws = SlowSendWs()
        await ws_route.endpoint(ws)
        return ws.beat_times

    times = asyncio.run(run())
    assert len(times) == 3
    # Every subsequent heartbeat after the slow write must still be spaced by ~HEARTBEAT_INTERVAL_S.
    assert times[1] - times[0] >= 0.10
    assert times[2] - times[1] >= 0.10


def test_nemo_check_ignores_unhashable_capability_and_rejects_bad_urls():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rabblefish.translation import TranslationEndpoint

    for bad_ws in ("ws://[::1", "ws://bad host:8080", "ws://localhost:0", "ws://localhost:99999"):
        with pytest.raises(ValueError):
            NemoEndpoint(bad_ws)
    for bad_http in (
        "http://[::1",
        "http://bad host:8080",
        "http://localhost:0",
        "http://localhost:99999",
    ):
        with pytest.raises(ValueError):
            TranslationEndpoint(bad_http)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/ready":
                body = b'{"ready": true}'
            else:
                body = json.dumps({"data": [{"capability": ["unhashable"]}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ep = NemoEndpoint(f"ws://127.0.0.1:{srv.server_address[1]}")
        with pytest.raises(EndpointError, match="no transcription model"):
            ep._check(False)
    finally:
        srv.shutdown()
        srv.server_close()


def test_pipeline_stop_and_reanchor_run_audio_fsync_off_event_loop(tmp_path, monkeypatch):
    import os

    loop_tid: list[int] = []
    fsync_tids: list[int] = []
    real_fsync = os.fsync

    def tracking_fsync(fd):
        fsync_tids.append(threading.get_ident())
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", tracking_fsync)

    class ReanchoringCapture:
        def __init__(self, source):
            self.source = source
            self._stopped = asyncio.Event()

        async def chunks(self):
            t0 = time.monotonic_ns()
            yield AudioChunk(self.source.key, t0, b"\x01\x00" * 1600)
            # Discontinuous jump triggers closing the previous file and opening a new one.
            yield AudioChunk(self.source.key, t0 + 2 * NS_PER_S, b"\x02\x00" * 1600)
            await self._stopped.wait()

        async def stop(self):
            self._stopped.set()

    async def run():
        loop_tid.append(threading.get_ident())
        events: list[dict] = []
        src = Source("microphone:m", "microphone", "m", "Mic", 1)
        session = Session(
            [(src, False)],
            NemoEndpoint("ws://127.0.0.1:9"),
            events.append,
            capture_factory=ReanchoringCapture,
            audio_dir=tmp_path,
        )
        session.start()
        for _ in range(100):
            if sum(1 for e in events if e["type"] == "audio_file") >= 2:
                break
            await asyncio.sleep(0.01)
        await session.stop()

    asyncio.run(run())
    assert len(fsync_tids) >= 2
    assert all(tid != loop_tid[0] for tid in fsync_tids)


def test_concurrent_delete_session_returns_204_and_404_without_500(fake_nemo, data_dir):
    nemo = fake_nemo()
    app = create_app(
        watch=fake_watcher([MIC]),
        asr_endpoint_url=nemo.url,
        capture_factory=FakeCapture,
        detect_language=lambda _t: "en",
        data_dir=data_dir,
    )
    with TestClient(app) as c:
        c.patch("/api/sources/microphone:mic", json={"selected": True})
        assert c.post("/api/session/start").status_code == 200
        assert c.post("/api/session/stop").status_code == 200
        (sid,) = [s["id"] for s in c.get("/api/sessions").json()]
        codes: list[int] = []

        def do_del():
            codes.append(c.delete(f"/api/sessions/{sid}").status_code)

        t1 = threading.Thread(target=do_del)
        t2 = threading.Thread(target=do_del)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sorted(codes) == [204, 404]


def test_rename_and_merge_past_session_return_404_when_deleted_before_append(
    fake_nemo, data_dir, monkeypatch
):
    from test_session import count, receive_until, select_both

    nemo = fake_nemo()
    app = create_app(
        watch=fake_watcher([MIC, SPEAKER]),
        asr_endpoint_url=nemo.url,
        capture_factory=FakeCapture,
        detect_language=lambda _t: "en",
        data_dir=data_dir,
    )
    with TestClient(app) as c:
        select_both(c)
        # Create two older past sessions so neither is hub.log (forces store.append path).
        past_ids = []
        for _ in range(2):
            with c.websocket_connect("/ws") as ws:
                c.post("/api/session/start")
                receive_until(ws, lambda ev: count(ev, "segment", source_key="monitor:spk") >= 5)
                c.post("/api/session/stop")
            past_ids = sorted(d.name for d in (data_dir / "sessions").iterdir())
        # Third session becomes hub.log; the first two are purely on-disk past sessions.
        c.post("/api/session/start")
        c.post("/api/session/stop")

        store = app.state.hub.store
        real_load = store.load

        def delete_after_load(session_id: str):
            saved = real_load(session_id)
            if saved is not None:
                store.delete(session_id)
            return saved

        monkeypatch.setattr(store, "load", delete_after_load)

        r_rename = c.patch(
            f"/api/sessions/{past_ids[0]}/speakers/monitor:spk%231",
            json={"display_name": "Alice"},
        )
        assert r_rename.status_code == 404

        r_merge = c.post(
            f"/api/sessions/{past_ids[1]}/speakers/merge",
            json={"from_speaker_id": "monitor:spk#2", "into_speaker_id": "monitor:spk#1"},
        )
        assert r_merge.status_code == 404
