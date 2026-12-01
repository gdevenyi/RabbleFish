"""Translation of Segments (decided in gdevenyi/RabbleFish#12).

Each `segment` is translated once, after it is finalized and its language is detected.
Two endpoint protocols are supported:

- **NeMo-Speech.cpp (`nemo`):** `POST /v1/translations` with Riva-Translate-4B-Instruct-v2.
  English must be on one side of each pair (e.g. de -> fr is skipped); segments are
  translated standalone.
- **OpenAI-compatible chat (`openai`):** `POST /v1/chat/completions` (e.g. `llama-server`
  running `Hy-MT3 1.8B`, `TranslateGemma 4B`, `Tower+`, or `Qwen`). Supports direct
  non-English pairs (e.g. de -> fr), rolling recent-segment context, and optional glossary
  terms.

In `auto` mode (the default), `/v1/models` selects `nemo` if a model advertises
`capability: "translation"`, otherwise `openai` if a non-speech chat model is listed.

One worker translates one Segment at a time, so the transcription never waits. The
result is the `translation` event {segment_id, text, target_lang}. The state of the
endpoint is the `translation_status` event {state: ready | error, target_lang, message}.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

TRANSLATIONS_PATH = "/v1/translations"
CHAT_COMPLETIONS_PATH = "/v1/chat/completions"
CHECK_TIMEOUT_S = 5.0
TRANSLATE_TIMEOUT_S = 60.0  # a 4B model on a busy laptop can be slow
RECHECK_COOLDOWN_S = 10.0  # avoid hammering /v1/models on every Segment while down
DEFAULT_TARGET_LANGUAGE = "en"
DEFAULT_CONTEXT_SEGMENTS = 3
TRANSLATION_APIS = ("auto", "nemo", "openai")
SPEECH_CAPABILITIES = frozenset(
    {"transcription", "diarization", "asr", "tts", "speech-translation"}
)
_THINK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)

# Riva-Translate-4B-Instruct-v2: English, and the languages it translates to and from
# English. Keep in step with TARGET_LANGUAGES in frontend/src/languages.ts.
OTHER_LANGUAGES = (
    "cs da de el es-ES es-US fi fr hu it lt lv nl no pl pt-PT pt-BR ro ru sk sv "
    "zh-CN zh-TW ja hi ko et sl bg uk hr ar vi tr id th"
).split()
TARGET_LANGUAGES = ("en", *OTHER_LANGUAGES)
_SUPPORTED_BASES = {"en"} | {c.split("-")[0].lower() for c in OTHER_LANGUAGES}
# Codes from the language identifier (ISO 639-1) that Riva-Translate names differently.
_ALIASES = {"nb": "no", "nn": "no"}

LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "ar": "Arabic",
    "bg": "Bulgarian",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "es": "Spanish",
    "es-ES": "Spanish (Spain)",
    "es-US": "Spanish (Latin America)",
    "et": "Estonian",
    "fi": "Finnish",
    "fr": "French",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "pt-BR": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)",
    "ro": "Romanian",
    "ru": "Russian",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sv": "Swedish",
    "th": "Thai",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "vi": "Vietnamese",
    "zh": "Chinese",
    "zh-CN": "Chinese (Simplified)",
    "zh-TW": "Chinese (Traditional)",
}

Publish = Callable[[dict], None]


def normalize_target(code: str) -> str | None:
    """Return the Target language in its canonical form, or None if not supported."""
    by_lower = {c.lower(): c for c in TARGET_LANGUAGES}
    return by_lower.get(code.strip().lower())


def base(code: str) -> str:
    """The language without its region: "es-ES" -> "es"."""
    code = code.lower().split("-")[0]
    return _ALIASES.get(code, code)


def language_name(code: str) -> str:
    """Human-readable name for a language code (falls back to the code itself)."""
    return LANGUAGE_NAMES.get(code) or LANGUAGE_NAMES.get(base(code)) or code


def build_chat_prompt(
    text: str,
    source: str,
    target: str,
    *,
    context: Sequence[str] = (),
    glossary: Sequence[str] = (),
) -> str:
    """Single-user-message translation prompt compatible with Hy-MT, TranslateGemma,
    Tower+, and general chat models served via OpenAI `/v1/chat/completions`."""
    src_name = language_name(source)
    tgt_name = language_name(target)
    parts = [
        f"You are a professional {src_name} ({source}) to {tgt_name} ({target}) translator. "
        f"Produce only the {tgt_name} translation of the target segment, without any "
        "explanations, quotes, or commentary."
    ]
    clean_glossary = [term.strip() for term in glossary if term.strip()]
    if clean_glossary:
        parts.append(
            "Preserve these domain terms and names when applicable: " + ", ".join(clean_glossary)
        )
    clean_ctx = [line.strip() for line in context if line.strip()]
    if clean_ctx:
        ctx_block = "\n".join(f"- {line}" for line in clean_ctx)
        parts.append(f"Preceding context (for reference only, do not translate):\n{ctx_block}")
    parts.append(f"Translate ONLY the following {src_name} segment into {tgt_name}:\n\n{text}")
    return "\n\n".join(parts)


def _clean_chat_output(text: str) -> str:
    cleaned = _THINK_RE.sub("", text).strip()
    return cleaned


def find_chat_model(models: list) -> str | None:
    """Return the first non-speech model ID from an OpenAI/NeMo `/v1/models` data list."""
    for m in models:
        if not isinstance(m, dict):
            continue
        cap = m.get("capability")
        if isinstance(cap, str) and cap in SPEECH_CAPABILITIES:
            continue
        mid = m.get("id")
        if isinstance(mid, str) and mid.strip():
            return mid.strip()
    return None


class LanguageTracker:
    """Chooses the source language of each Segment, and the Segments to skip."""

    def __init__(self, target_lang: str, *, allow_non_english_pairs: bool = False) -> None:
        self.target_lang = target_lang
        self.allow_non_english_pairs = allow_non_english_pairs
        self._by_speaker: dict[str, str] = {}
        self._by_source: dict[str, str] = {}

    def source_language(
        self, segment: dict, *, allow_non_english_pairs: bool | None = None
    ) -> tuple[str | None, str]:
        """Return (source language, "") to translate, or (None, the reason to skip).

        Call it once for each Segment, in the order of the Segments: a Segment with a
        language updates the last language of its Speaker and of its Source.
        """
        direct = (
            self.allow_non_english_pairs
            if allow_non_english_pairs is None
            else allow_non_english_pairs
        )
        lang = segment.get("lang")
        speaker, source = segment.get("speaker_id"), segment.get("source_key")
        if lang:
            lang = base(lang)
            self._by_speaker[speaker] = lang
            self._by_source[source] = lang
        else:
            lang = self._by_speaker.get(speaker) or self._by_source.get(source)
        if lang is None:
            return None, "unknown language"
        if lang == base(self.target_lang):
            return None, "already in the target language"
        if not direct:
            if lang not in _SUPPORTED_BASES:
                return None, f"{lang} is not a Riva-Translate language"
            if "en" not in (lang, base(self.target_lang)):
                return None, f"{lang} -> {self.target_lang} has no English side"
        return lang, ""


class TranslationError(RuntimeError):
    """The translation endpoint is not reachable, has no model, or failed."""


class TranslationEndpoint:
    def __init__(
        self,
        url: str,
        *,
        api: str = "auto",
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        if api not in TRANSLATION_APIS:
            raise ValueError(
                f"translation_api must be one of {', '.join(TRANSLATION_APIS)}: {api!r}"
            )
        self.url = url.rstrip("/")
        self.api = api
        self.model = model.strip() if isinstance(model, str) and model.strip() else None
        self.api_key = api_key
        self._resolved_api: str | None = None if api == "auto" else api
        self._resolved_model: str | None = self.model
        try:
            parts = urllib.parse.urlsplit(self.url)
            port = parts.port
        except ValueError as e:
            raise ValueError(f"translation_endpoint_url is invalid: {url}") from e
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or any(c.isspace() for c in parts.netloc)
            or port == 0
        ):
            raise ValueError(
                f"translation_endpoint_url must be http:// or https:// with a host: {url}"
            )

    @property
    def resolved_api(self) -> str | None:
        return self._resolved_api

    @property
    def supports_direct_pairs(self) -> bool:
        return (self._resolved_api or self.api) == "openai"

    def _request(self, path: str, body: dict | None, timeout: float) -> dict:
        url = self.url + path
        data = None if body is None else json.dumps(body).encode()
        headers: dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                parsed = json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = ""
            with contextlib.suppress(Exception):
                detail = e.read().decode(errors="replace")[:200]
            raise TranslationError(f"{url}: HTTP {e.code} {detail}".strip()) from e
        except (OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            raise TranslationError(f"{url}: {reason}") from e
        if not isinstance(parsed, dict):
            raise TranslationError(f"{url}: expected a JSON object")
        return parsed

    def _check(self) -> None:
        models = self._request("/v1/models", None, CHECK_TIMEOUT_S).get("data")
        if not isinstance(models, list):
            raise TranslationError(f"{self.url}/v1/models: no translation model")
        has_nemo = any(isinstance(m, dict) and m.get("capability") == "translation" for m in models)
        chat_model = find_chat_model(models)
        if self.api == "nemo":
            if not has_nemo:
                raise TranslationError(f"{self.url}/v1/models: no translation model")
            self._resolved_api = "nemo"
            return
        if self.api == "openai":
            chosen = self.model or chat_model
            if not chosen:
                raise TranslationError(f"{self.url}/v1/models: no chat translation model")
            self._resolved_api = "openai"
            self._resolved_model = chosen
            return
        # auto: prefer NeMo's dedicated /v1/translations if advertised, else OpenAI chat model.
        if has_nemo:
            self._resolved_api = "nemo"
            return
        if chat_model:
            self._resolved_api = "openai"
            self._resolved_model = self.model or chat_model
            return
        raise TranslationError(f"{self.url}/v1/models: no translation model")

    async def check(self) -> None:
        """Raise TranslationError unless `/v1/models` has a usable translation model."""
        await asyncio.to_thread(self._check)

    def _translate(
        self,
        text: str,
        source: str,
        target: str,
        *,
        context: Sequence[str] = (),
        glossary: Sequence[str] = (),
    ) -> str:
        mode = self._resolved_api or ("openai" if self.api == "openai" else "nemo")
        if mode == "openai":
            prompt = build_chat_prompt(text, source, target, context=context, glossary=glossary)
            body = {
                "model": self._resolved_model or self.model or "default",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
            }
            out = self._request(CHAT_COMPLETIONS_PATH, body, TRANSLATE_TIMEOUT_S)
            try:
                translated = out["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as e:
                raise TranslationError(f"{self.url}{CHAT_COMPLETIONS_PATH}: bad response") from e
            if not isinstance(translated, str):
                raise TranslationError(f"{self.url}{CHAT_COMPLETIONS_PATH}: bad response")
            return _clean_chat_output(translated)
        body = {"input": text, "source_language": source, "target_language": target}
        out = self._request(TRANSLATIONS_PATH, body, TRANSLATE_TIMEOUT_S)
        try:
            translated = out["translations"][0]["text"]
        except (KeyError, IndexError, TypeError) as e:
            raise TranslationError(f"{self.url}{TRANSLATIONS_PATH}: bad response") from e
        if not isinstance(translated, str):
            raise TranslationError(f"{self.url}{TRANSLATIONS_PATH}: bad response")
        return translated

    async def translate(
        self,
        text: str,
        source: str,
        target: str,
        *,
        context: Sequence[str] = (),
        glossary: Sequence[str] = (),
    ) -> str:
        return await asyncio.to_thread(
            self._translate, text, source, target, context=context, glossary=glossary
        )


class Translator:
    """Translates the Segments of one Session in a background task, one at a time."""

    def __init__(
        self,
        endpoint: TranslationEndpoint,
        target_lang: str,
        publish: Publish,
        *,
        context_segments: int = DEFAULT_CONTEXT_SEGMENTS,
        glossary: Sequence[str] = (),
    ) -> None:
        self.endpoint = endpoint
        self.target_lang = target_lang
        self.publish = publish
        self.context_segments = max(0, context_segments)
        self.glossary = tuple(glossary)
        self.languages = LanguageTracker(target_lang)
        self._recent: deque[str] = deque(maxlen=self.context_segments)
        self._queue: asyncio.Queue[tuple[dict, str, float, tuple[str, ...]]] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._state: str | None = None
        self._message: str | None = None
        self._cooldown_until: float = 0.0
        self._consecutive_translate_errors: int = 0

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def _allow_direct_on_submit(self) -> bool:
        resolved = getattr(self.endpoint, "resolved_api", None)
        if resolved is not None:
            return resolved == "openai"
        return getattr(self.endpoint, "api", "nemo") in ("openai", "auto")

    def _allowed_for_nemo(self, source: str) -> tuple[bool, str]:
        if source not in _SUPPORTED_BASES:
            return False, f"{source} is not a Riva-Translate language"
        if "en" not in (source, base(self.target_lang)):
            return False, f"{source} -> {self.target_lang} has no English side"
        return True, ""

    def submit(self, segment: dict) -> None:
        """Queue a Segment for translation, or skip it. It does not wait."""
        context = tuple(self._recent)
        text = (segment.get("text") or "").strip()
        if text and self.context_segments > 0:
            self._recent.append(text)
        source, reason = self.languages.source_language(
            segment, allow_non_english_pairs=self._allow_direct_on_submit()
        )
        if source is None:
            log.debug("segment %s not translated: %s", segment["id"], reason)
            return
        self._queue.put_nowait((segment, source, time.monotonic(), context))

    async def stop(self, drain_s: float) -> None:
        """Translate the queued Segments for up to `drain_s` seconds, then stop."""
        if self._task is None:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._queue.join(), drain_s)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    def _status(self, state: str, message: str | None = None) -> None:
        if (state, message) == (self._state, self._message):
            return
        self._state, self._message = state, message
        self.publish(
            {
                "type": "translation_status",
                "state": state,
                "target_lang": self.target_lang,
                "message": message,
            }
        )

    async def _check(self) -> bool:
        try:
            await self.endpoint.check()
        except TranslationError as e:
            log.warning("translation: %s", e)
            self._status("error", str(e))
            self._cooldown_until = time.monotonic() + RECHECK_COOLDOWN_S
            return False
        self._cooldown_until = 0.0
        self._status("ready")
        return True

    async def _run(self) -> None:
        ready = await self._check()
        while True:
            segment, source, queued, context = await self._queue.get()
            try:
                if not ready:
                    if time.monotonic() < self._cooldown_until:
                        continue
                    ready = await self._check()
                    if not ready:
                        continue
                supports_direct = bool(getattr(self.endpoint, "supports_direct_pairs", False))
                if not supports_direct:
                    ok, reason = self._allowed_for_nemo(source)
                    if not ok:
                        log.debug("segment %s not translated: %s", segment["id"], reason)
                        continue
                t0 = time.monotonic()
                try:
                    if supports_direct:
                        text = await self.endpoint.translate(
                            segment["text"],
                            source,
                            self.target_lang,
                            context=context,
                            glossary=self.glossary,
                        )
                    else:
                        text = await self.endpoint.translate(
                            segment["text"], source, self.target_lang
                        )
                except TranslationError as e:
                    log.warning("translation of %s: %s", segment["id"], e)
                    self._status("error", str(e))
                    ready = False
                    self._consecutive_translate_errors += 1
                    if self._consecutive_translate_errors >= 2:
                        self._cooldown_until = time.monotonic() + RECHECK_COOLDOWN_S
                    continue
                self._consecutive_translate_errors = 0
                now = time.monotonic()
                log.info(
                    "translated %s (%s -> %s) in %.2f s, %.2f s after the segment",
                    segment["id"],
                    source,
                    self.target_lang,
                    now - t0,
                    now - queued,
                )
                self._status("ready")
                self.publish(
                    {
                        "type": "translation",
                        "segment_id": segment["id"],
                        "text": text.strip(),
                        "target_lang": self.target_lang,
                    }
                )
            finally:
                self._queue.task_done()
