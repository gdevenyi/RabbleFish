"""The endpoint check at start-up and the `endpoint_status` event; `GET /api/config`."""

import time

from conftest import FakeCapture
from fastapi.testclient import TestClient
from test_app import MIC, fake_watcher

from rabblefish.app import create_app
from rabblefish.endpoint_status import check_endpoint
from rabblefish.settings import load_settings

DEAD = "http://127.0.0.1:9"  # nothing listens on the discard port


def http(url: str) -> str:
    return url.replace("ws://", "http://")


def test_ready_with_all_capabilities(fake_nemo):
    nemo = fake_nemo(capabilities=("transcription", "diarization", "translation"))
    s = check_endpoint(http(nemo.url), http(nemo.url))
    assert s["state"] == "ready" and s["message"] is None and s["missing"] == []
    assert s["capabilities"] == ["transcription", "diarization", "translation"]
    assert s["checked_at"] > 0


def test_ready_but_missing_capabilities(fake_nemo):
    nemo = fake_nemo(capabilities=("transcription",))
    s = check_endpoint(http(nemo.url), http(nemo.url))
    assert s["state"] == "ready"
    assert s["missing"] == ["diarization", "translation"]
    assert s["message"] == "no diarization or translation model"


def test_no_transcription_model_is_not_ready(fake_nemo):
    nemo = fake_nemo(capabilities=("translation",))
    s = check_endpoint(http(nemo.url), http(nemo.url))
    assert s["state"] == "not_ready" and "no transcription model" in s["message"]


def test_unreachable():
    s = check_endpoint(DEAD, DEAD)
    assert s["state"] == "unreachable" and s["capabilities"] == []
    assert s["message"].startswith(DEAD + "/ready")


def test_separate_translation_server(fake_nemo, fake_translator):
    nemo = fake_nemo(capabilities=("transcription", "diarization", "translation"))
    tr = fake_translator()
    s = check_endpoint(http(nemo.url), tr.url)
    assert s["state"] == "ready" and "translation" in s["capabilities"]
    # Only the translation server counts for translation.
    s = check_endpoint(http(nemo.url), DEAD)
    assert s["state"] == "ready" and s["missing"] == ["translation"]
    assert s["message"].startswith("translation endpoint: ")


def wait_for_check(c: TestClient) -> dict:
    for _ in range(100):
        status = c.get("/api/config").json()["endpoint_status"]
        if status["state"] != "checking":
            return status
        time.sleep(0.05)
    raise AssertionError("the endpoint check did not end")


def test_the_app_starts_with_no_endpoint_and_shows_the_state():
    app = create_app(fake_watcher([]))
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        status = wait_for_check(c)
        assert status["state"] == "unreachable"
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "hello"
            assert ws.receive_json()["type"] == "sources"
            assert ws.receive_json() == status


def test_the_app_shows_a_ready_endpoint(fake_nemo):
    nemo = fake_nemo()
    app = create_app(fake_watcher([]), asr_endpoint_url=nemo.url)
    with TestClient(app) as c:
        status = wait_for_check(c)
        assert status["state"] == "ready"
        assert status["capabilities"] == ["transcription", "diarization"]
        assert status["missing"] == ["translation"]


def test_a_session_start_checks_the_endpoint_again(fake_nemo):
    nemo = fake_nemo()
    app = create_app(
        fake_watcher([MIC]),
        asr_endpoint_url=nemo.url,
        capture_factory=FakeCapture,
        detect_language=lambda _text: None,
    )
    with TestClient(app) as c:
        first = wait_for_check(c)
        c.patch("/api/sources/microphone:mic", json={"selected": True})
        assert c.post("/api/session/start").status_code == 200
        for _ in range(100):
            again = c.get("/api/config").json()["endpoint_status"]
            if again["checked_at"] != first["checked_at"]:
                break
            time.sleep(0.05)
        assert again["checked_at"] > first["checked_at"] and again["state"] == "ready"
        assert c.post("/api/session/stop").status_code == 200


def test_config_gives_the_default_target_language(monkeypatch):
    monkeypatch.setenv("RABBLEFISH_DEFAULT_TARGET_LANGUAGE", "fr")
    monkeypatch.setenv("RABBLEFISH_LANGUAGES", "en,de")
    app = create_app(fake_watcher([]), settings=load_settings())
    with TestClient(app) as c:
        config = c.get("/api/config").json()
        assert config["default_target_language"] == "fr"
        assert config["detect_languages"] == ["en", "de"]
        assert config["asr_endpoint_url"] == "ws://127.0.0.1:9"
        assert config["translation_endpoint_url"] == "http://127.0.0.1:9"
        with c.websocket_connect("/ws") as ws:
            assert ws.receive_json()["default_target_language"] == "fr"


def test_non_dict_json_from_endpoint_is_not_ready():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    payload = b"null"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        for body in (b"null", b"[]", b"123", b'"ok"'):
            payload = body
            s = check_endpoint(url, url)
            assert s["state"] == "not_ready" and "JSON object" in s["message"]
        payload = b'{"ready": true, "data": "not-a-list"}'
        s = check_endpoint(url, url)
        assert s["state"] == "not_ready" and "unexpected models list" in s["message"]
        payload = b'{"ready": true, "data": [{"capability": ["unhashable"]}]}'
        s = check_endpoint(url, url)
        assert s["state"] == "not_ready" and "no transcription model" in s["message"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_endpoint_loop_rechecks_when_missing_capabilities_or_after_stop(monkeypatch):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import rabblefish.app as app_mod

    monkeypatch.setattr(app_mod, "RECHECK_S", 0.05)
    monkeypatch.setattr(app_mod, "READY_RECHECK_S", 0.05)

    caps = ["transcription"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/ready":
                body = json.dumps({"ready": True}).encode()
            elif self.path == "/v1/models":
                body = json.dumps({"data": [{"id": c, "capability": c} for c in caps]}).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    ws_url = f"ws://127.0.0.1:{srv.server_address[1]}"
    try:
        app = create_app(fake_watcher([]), asr_endpoint_url=ws_url)
        with TestClient(app) as c:
            first = wait_for_check(c)
            assert first["state"] == "ready"
            assert first["missing"] == ["diarization", "translation"]
            # Endpoint gains the missing capabilities while ready: loop picks them up.
            caps[:] = ["transcription", "diarization", "translation"]
            for _ in range(100):
                cur = c.get("/api/config").json()["endpoint_status"]
                if cur["missing"] == []:
                    break
                time.sleep(0.02)
            assert cur["state"] == "ready" and cur["missing"] == []
            # Endpoint goes away while idle: loop detects it without needing a Session start.
            srv.shutdown()
            srv.server_close()
            for _ in range(100):
                cur = c.get("/api/config").json()["endpoint_status"]
                if cur["state"] == "unreachable":
                    break
                time.sleep(0.02)
            assert cur["state"] == "unreachable"
    finally:
        srv.shutdown()
        srv.server_close()


def test_separate_openai_chat_translation_server_is_detected(fake_nemo):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    nemo = fake_nemo(capabilities=("transcription", "diarization"))

    class ChatModelsHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = json.dumps({"data": [{"id": "hy-mt3-1.8b.q8_0.gguf"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ChatModelsHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    chat_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        s_auto = check_endpoint(http(nemo.url), chat_url, translation_api="auto")
        assert s_auto["state"] == "ready"
        assert "translation" in s_auto["capabilities"]
        assert s_auto["missing"] == []

        s_openai = check_endpoint(http(nemo.url), chat_url, translation_api="openai")
        assert s_openai["state"] == "ready" and s_openai["missing"] == []

        # Explicit translation_api="nemo" requires capability="translation".
        s_nemo = check_endpoint(http(nemo.url), chat_url, translation_api="nemo")
        assert s_nemo["state"] == "ready" and s_nemo["missing"] == ["translation"]

        # Same NeMo server without NMT still reports missing translation under "auto".
        s_same = check_endpoint(http(nemo.url), http(nemo.url), translation_api="auto")
        assert s_same["state"] == "ready" and s_same["missing"] == ["translation"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_config_exposes_translation_settings(monkeypatch):
    monkeypatch.setenv("RABBLEFISH_TRANSLATION_API", "openai")
    monkeypatch.setenv("RABBLEFISH_TRANSLATION_MODEL", "hy-mt3")
    monkeypatch.setenv("RABBLEFISH_TRANSLATION_CONTEXT_SEGMENTS", "4")
    monkeypatch.setenv("RABBLEFISH_TRANSLATION_GLOSSARY", "PipeWire, Sortformer")
    app = create_app(fake_watcher([]), settings=load_settings())
    with TestClient(app) as c:
        cfg = c.get("/api/config").json()
        assert cfg["translation_api"] == "openai"
        assert cfg["translation_model"] == "hy-mt3"
        assert cfg["translation_context_segments"] == 4
        assert cfg["translation_glossary"] == ["PipeWire", "Sortformer"]
