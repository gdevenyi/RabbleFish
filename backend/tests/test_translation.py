"""Translation of Segments: the source-language rule, the skips, and a Session against a
fake translation endpoint."""

import pytest
from conftest import FakeCapture
from fastapi.testclient import TestClient
from test_app import MIC, SPEAKER, fake_watcher
from test_session import count, receive_until

from rabblefish import pipeline
from rabblefish.app import create_app
from rabblefish.translation import LanguageTracker, normalize_target

FRENCH = {"le", "je", "de", "et", "à", "mais", "la", "dans"}


@pytest.fixture(autouse=True)
def fast_retry(monkeypatch):
    monkeypatch.setattr(pipeline, "RETRY_MIN_S", 0.05)


def detect(text):
    return "fr" if FRENCH & set(text.lower().split()) else "en"


def make_client(nemo_url, translation_url):
    app = create_app(
        watch=fake_watcher([MIC, SPEAKER]),
        asr_endpoint_url=nemo_url,
        capture_factory=FakeCapture,
        detect_language=detect,
        translation_endpoint_url=translation_url,
    )
    return TestClient(app)


def seg(sid, lang, speaker="s#1", source="s"):
    return {"id": sid, "speaker_id": speaker, "source_key": source, "lang": lang, "text": "x"}


# The source-language rule and the skips


def test_source_language_is_the_segment_language():
    t = LanguageTracker("en")
    assert t.source_language(seg("1", "fr")) == ("fr", "")


def test_fallback_to_the_speaker_then_the_source():
    t = LanguageTracker("en")
    t.source_language(seg("1", "fr", speaker="s#1"))
    t.source_language(seg("2", "de", speaker="s#2"))
    # A Segment with no language: the last language of its Speaker.
    assert t.source_language(seg("3", None, speaker="s#1")) == ("fr", "")
    # A new Speaker: the last language of its Source (here, of s#2).
    assert t.source_language(seg("4", None, speaker="s#3")) == ("de", "")
    # A Source with no language yet: no translation.
    lang, reason = t.source_language(seg("5", None, speaker="o#1", source="o"))
    assert lang is None and reason == "unknown language"


def test_skip_segments_in_the_target_language():
    t = LanguageTracker("en")
    assert t.source_language(seg("1", "en")) == (None, "already in the target language")
    # The fallback language counts too.
    assert t.source_language(seg("2", None))[0] is None
    # The region of the Target language does not matter.
    assert LanguageTracker("es-ES").source_language(seg("3", "es"))[0] is None


def test_skip_pairs_with_no_english_side():
    t = LanguageTracker("fr")
    lang, reason = t.source_language(seg("1", "de"))
    assert lang is None and "no English side" in reason
    assert t.source_language(seg("2", "en")) == ("en", "")


def test_skip_languages_that_riva_translate_does_not_have():
    lang, reason = LanguageTracker("en").source_language(seg("1", "eu"))
    assert lang is None and "not a Riva-Translate language" in reason


def test_target_language_names():
    assert normalize_target("en") == "en"
    assert normalize_target("es-es") == "es-ES"
    assert normalize_target("ZH-cn") == "zh-CN"
    assert normalize_target("es") is None
    assert normalize_target("eu") is None


# A Session with translation


def start(c, target=None):
    c.patch("/api/sources/monitor:spk", json={"selected": True})
    body = None if target is None else {"target_language": target}
    r = c.post("/api/session/start", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_french_segments_get_english_translations(fake_nemo, fake_translator):
    nemo, tr = fake_nemo(), fake_translator()
    with make_client(nemo.url, tr.url) as c:
        with c.websocket_connect("/ws") as ws:
            assert start(c)["target_lang"] == "en"  # the default
            events = receive_until(ws, lambda ev: count(ev, "translation") >= 4)
        segments = {e["id"]: e for e in events if e["type"] == "segment"}
        translations = [e for e in events if e["type"] == "translation"]
        for t in translations:
            s = segments[t["segment_id"]]
            assert s["lang"] == "fr"
            assert t == {
                "type": "translation",
                "segment_id": s["id"],
                "text": f"[en] {s['text']}",
                "target_lang": "en",
            }
        assert all(r["source_language"] == "fr" for r in tr.requests)
        assert all(r["target_language"] == "en" for r in tr.requests)
        assert [e for e in events if e["type"] == "translation_status"][0]["state"] == "ready"

        # A UI that connects now gets the translations in the snapshot.
        with c.websocket_connect("/ws") as ws:
            snap = receive_until(ws, lambda ev: count(ev, "translation_status") >= 1)
            assert count(snap, "translation") >= 4
            assert snap[2]["type"] == "session" and snap[2]["target_lang"] == "en"
            kinds = [e["type"] for e in snap]
            assert kinds.index("segment") < kinds.index("translation")
        assert c.post("/api/session/stop").status_code == 200


def test_target_french_translates_the_english_segments(fake_nemo, fake_translator):
    nemo, tr = fake_nemo(), fake_translator()
    with make_client(nemo.url, tr.url) as c, c.websocket_connect("/ws") as ws:
        assert start(c, "fr")["target_lang"] == "fr"
        events = receive_until(ws, lambda ev: count(ev, "translation") >= 3)
        c.post("/api/session/stop")
    segments = {e["id"]: e for e in events if e["type"] == "segment"}
    for t in (e for e in events if e["type"] == "translation"):
        assert t["target_lang"] == "fr"
        assert segments[t["segment_id"]]["lang"] in ("en", None)  # None: the fallback
    assert all(r["source_language"] == "en" for r in tr.requests)


def test_unsupported_target_language_is_400(fake_nemo, fake_translator):
    with make_client(fake_nemo().url, fake_translator().url) as c:
        c.patch("/api/sources/monitor:spk", json={"selected": True})
        r = c.post("/api/session/start", json={"target_language": "eu"})
        assert r.status_code == 400 and "unsupported target language" in r.text
        r = c.post("/api/session/start", json={"target_language": "es-es"})
        assert r.status_code == 200 and r.json()["target_lang"] == "es-ES"
        c.post("/api/session/stop")


def test_no_translation_model_does_not_stop_the_session(fake_nemo, fake_translator):
    nemo, tr = fake_nemo(), fake_translator(capabilities=("transcription",))
    with make_client(nemo.url, tr.url) as c, c.websocket_connect("/ws") as ws:
        start(c)
        events = receive_until(
            ws,
            lambda ev: (
                count(ev, "translation_status", state="error") >= 1
                and count(ev, "segment", lang="fr") >= 3
            ),
        )
        assert c.post("/api/session/stop").status_code == 200
    status = next(e for e in events if e["type"] == "translation_status")
    assert status["state"] == "error" and "no translation model" in status["message"]
    assert count(events, "translation") == 0 and tr.requests == []
    assert count(events, "translation_status") == 1  # sent once, not for each Segment


def test_endpoint_error_does_not_stop_the_session(fake_nemo, fake_translator):
    nemo, tr = fake_nemo(), fake_translator(fail=1)  # only the first request fails
    with make_client(nemo.url, tr.url) as c, c.websocket_connect("/ws") as ws:
        start(c)
        events = receive_until(ws, lambda ev: count(ev, "translation") >= 1)
        assert c.post("/api/session/stop").status_code == 200
    states = [e["state"] for e in events if e["type"] == "translation_status"]
    assert states[:3] == ["ready", "error", "ready"]
    error = next(e for e in events if e["type"] == "translation_status" and e["state"] == "error")
    assert "HTTP 500" in error["message"]
    first_fr = next(e for e in events if e["type"] == "segment" and e["lang"] == "fr")
    assert all(e["segment_id"] != first_fr["id"] for e in events if e["type"] == "translation")


def test_translation_endpoint_rejects_non_dict_and_non_string_text():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from rabblefish.translation import TranslationEndpoint, TranslationError

    body = b"null"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._reply()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self._reply()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    ep = TranslationEndpoint(f"http://127.0.0.1:{srv.server_address[1]}")
    try:
        body = b"[]"
        with pytest.raises(TranslationError, match="JSON object"):
            ep._check()
        body = json.dumps({"translations": [{"text": None}]}).encode()
        with pytest.raises(TranslationError, match="bad response"):
            ep._translate("bonjour", "fr", "en")
        body = json.dumps({"translations": [{"text": 123}]}).encode()
        with pytest.raises(TranslationError, match="bad response"):
            ep._translate("bonjour", "fr", "en")
    finally:
        srv.shutdown()
        srv.server_close()


def test_translator_recheck_cooldown_avoids_check_storm():
    import asyncio

    from rabblefish.translation import TranslationError, Translator

    class CountingDownEndpoint:
        def __init__(self):
            self.checks = 0

        async def check(self):
            self.checks += 1
            raise TranslationError("down")

        async def translate(self, text, source, target):
            raise AssertionError("should not translate while down")

    async def run():
        ep = CountingDownEndpoint()
        events = []
        tr = Translator(ep, "en", events.append)
        tr.start()
        for i in range(10):
            tr.submit(
                {"id": f"s/{i}", "speaker_id": "s#1", "source_key": "s", "lang": "fr", "text": "x"}
            )
        await tr.stop(2.0)
        return ep.checks, events

    checks, events = asyncio.run(run())
    # Only the initial check ran; the 10 segments during cooldown did not hammer /v1/models.
    assert checks == 1
    assert len(events) == 1 and events[0]["state"] == "error"


# OpenAI-compatible chat translation (/v1/chat/completions), direct pairs, context & glossary


def test_direct_non_english_pairs_allowed_for_openai_chat():
    t = LanguageTracker("fr", allow_non_english_pairs=True)
    assert t.source_language(seg("1", "de")) == ("de", "")
    assert t.source_language(seg("2", "eu")) == ("eu", "")
    # Same language as target is still skipped.
    assert t.source_language(seg("3", "fr")) == (None, "already in the target language")


def test_build_chat_prompt_and_strip_think_tags():
    from rabblefish.translation import _clean_chat_output, build_chat_prompt

    prompt = build_chat_prompt(
        "Bonjour PipeWire",
        "fr",
        "en",
        context=("Premier segment", "Deuxième segment"),
        glossary=("PipeWire", "Sortformer"),
    )
    assert "French (fr)" in prompt and "English (en)" in prompt
    assert "PipeWire, Sortformer" in prompt
    assert "- Premier segment" in prompt and "- Deuxième segment" in prompt
    assert "Bonjour PipeWire" in prompt
    assert _clean_chat_output("<think>reasoning\nhere</think>\n  Hello PipeWire  ") == (
        "Hello PipeWire"
    )
    assert _clean_chat_output("Plain reply") == "Plain reply"


def _make_fake_openai_server(models_data: list[dict], *, reply_prefix: str = "[chat] "):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests_seen: list[dict] = []
    auth_seen: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, code: int, payload: dict):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                self._json(200, {"data": models_data})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            requests_seen.append(body)
            auth_seen.append(self.headers.get("Authorization"))
            if self.path == "/v1/chat/completions":
                user_msg = body["messages"][0]["content"]
                target_line = user_msg.rsplit("\n\n", 1)[-1]
                self._json(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": f"<think>plan</think>\n{reply_prefix}{target_line}",
                                }
                            }
                        ]
                    },
                )
            else:
                self._json(404, {"error": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, url, requests_seen, auth_seen


def test_openai_endpoint_auto_detect_context_glossary_and_direct_pair():
    import asyncio

    from rabblefish.translation import TranslationEndpoint, TranslationError, Translator

    srv, url, seen, auth_seen = _make_fake_openai_server(
        [{"id": "hy-mt3-1.8b.q8_0.gguf", "object": "model"}]
    )
    try:
        ep = TranslationEndpoint(url, api="auto", api_key="secret-key")
        ep._check()
        assert ep.resolved_api == "openai"
        assert ep.supports_direct_pairs is True
        out = ep._translate(
            "Hallo Welt",
            "de",
            "fr",
            context=("Vorheriger Satz",),
            glossary=("PipeWire",),
        )
        assert out == "[chat] Hallo Welt"
        assert seen[0]["model"] == "hy-mt3-1.8b.q8_0.gguf"
        assert "German (de)" in seen[0]["messages"][0]["content"]
        assert "French (fr)" in seen[0]["messages"][0]["content"]
        assert "Vorheriger Satz" in seen[0]["messages"][0]["content"]
        assert "PipeWire" in seen[0]["messages"][0]["content"]
        assert auth_seen[0] == "Bearer secret-key"

        # Explicit api="nemo" rejects a chat-only server.
        with pytest.raises(TranslationError, match="no translation model"):
            TranslationEndpoint(url, api="nemo")._check()

        # Translator uses auto-detected OpenAI direct pairs and rolling context window.
        seen.clear()
        events: list[dict] = []

        async def run():
            tr = Translator(
                TranslationEndpoint(url, api="auto"),
                "fr",
                events.append,
                context_segments=2,
                glossary=("Sortformer",),
            )
            tr.start()
            tr.submit(
                {"id": "s/1", "speaker_id": "s#1", "source_key": "s", "lang": "de", "text": "Eins"}
            )
            tr.submit(
                {"id": "s/2", "speaker_id": "s#1", "source_key": "s", "lang": "de", "text": "Zwei"}
            )
            tr.submit(
                {"id": "s/3", "speaker_id": "s#1", "source_key": "s", "lang": "de", "text": "Drei"}
            )
            await tr.stop(5.0)

        asyncio.run(run())
        translations = [e for e in events if e["type"] == "translation"]
        assert [t["text"] for t in translations] == [
            "[chat] Eins",
            "[chat] Zwei",
            "[chat] Drei",
        ]
        # Third call sees context ["Eins", "Zwei"] (window=2) and glossary "Sortformer".
        third_prompt = seen[2]["messages"][0]["content"]
        assert "- Eins" in third_prompt and "- Zwei" in third_prompt
        assert "Sortformer" in third_prompt
    finally:
        srv.shutdown()
        srv.server_close()


def test_openai_endpoint_does_not_misclassify_speech_only_nemo_server():
    from rabblefish.translation import TranslationEndpoint, TranslationError

    srv, url, _, _ = _make_fake_openai_server(
        [
            {"id": "nemotron-asr", "capability": "transcription"},
            {"id": "sortformer", "capability": "diarization"},
        ]
    )
    try:
        with pytest.raises(TranslationError, match="no translation model"):
            TranslationEndpoint(url, api="auto")._check()
        with pytest.raises(TranslationError, match="no chat translation model"):
            TranslationEndpoint(url, api="openai")._check()
    finally:
        srv.shutdown()
        srv.server_close()


def test_session_with_openai_chat_translation_endpoint(fake_nemo, tmp_path):
    from rabblefish.settings import load_settings

    nemo = fake_nemo()
    srv, chat_url, seen, _ = _make_fake_openai_server([{"id": "translategemma-4b"}])
    try:
        settings = load_settings(
            {
                "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
                "XDG_DATA_HOME": str(tmp_path / "data"),
                "RABBLEFISH_ASR_ENDPOINT_URL": nemo.url,
                "RABBLEFISH_TRANSLATION_ENDPOINT_URL": chat_url,
                "RABBLEFISH_TRANSLATION_API": "auto",
                "RABBLEFISH_TRANSLATION_CONTEXT_SEGMENTS": "2",
                "RABBLEFISH_TRANSLATION_GLOSSARY": "PipeWire",
            }
        )
        app = create_app(
            watch=fake_watcher([MIC, SPEAKER]),
            settings=settings,
            capture_factory=FakeCapture,
            detect_language=detect,
        )
        with TestClient(app) as c, c.websocket_connect("/ws") as ws:
            assert start(c)["target_lang"] == "en"
            events = receive_until(ws, lambda ev: count(ev, "translation") >= 2)
            assert c.post("/api/session/stop").status_code == 200
        translations = [e for e in events if e["type"] == "translation"]
        assert all(t["text"].startswith("[chat] ") for t in translations)
        assert any("PipeWire" in req["messages"][0]["content"] for req in seen)
    finally:
        srv.shutdown()
        srv.server_close()
