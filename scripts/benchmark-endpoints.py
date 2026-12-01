#!/usr/bin/env python3
"""Benchmark ASR and translation endpoints compatible with RabbleFish.

Subcommands:
  asr-realtime  Stream a 16 kHz mono PCM16 WAV over WebSocket (/v1/audio/transcriptions/realtime).
  asr-batch     Upload a WAV over HTTP multipart POST (/v1/audio/transcriptions).
  translate     Benchmark /v1/translations (NeMo) or /v1/chat/completions (OpenAI / llama-server).

`asr-batch` and `translate` use only the Python standard library so they can run on any
host without installing the RabbleFish package. `asr-realtime` uses `websockets` (run with
`uv run --project backend python scripts/benchmark-endpoints.py asr-realtime ...`).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

SPEECH_CAPABILITIES = frozenset(
    {"transcription", "diarization", "asr", "tts", "speech-translation"}
)
THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)

LANGUAGE_NAMES = {
    "en": "English",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "it": "Italian",
    "pt": "Portuguese",
    "nl": "Dutch",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
}

DEFAULT_TRANSLATION_CORPUS: list[tuple[str, str, str]] = [
    ("fr", "en", "Bonjour à tous, merci de rejoindre la réunion technique aujourd'hui."),
    ("fr", "en", "Le serveur Vulkan traite deux flux audio simultanés sans perte de paquets."),
    ("fr", "en", "Nous allons tester Sortformer et PipeWire avant la mise en production."),
    ("en", "fr", "Let's review the latency numbers for the new streaming ASR model."),
    ("en", "fr", "Offline reprocessing recovered every sentence that was clipped live."),
    ("en", "fr", "Please keep the glossary terms unchanged in the translated transcript."),
    ("de", "fr", "Die Spracherkennung läuft lokal auf der integrierten Grafikkarte."),
    ("de", "fr", "Wir vergleichen heute verschiedene Übersetzungsmodelle direkt ohne Englisch."),
]


class BenchError(RuntimeError):
    """Benchmark request or input error."""


def _wav_info(path: Path) -> tuple[bytes, int, float]:
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        frames = wf.getnframes()
        pcm = wf.readframes(frames)
    if channels != 1 or width != 2:
        raise BenchError(
            f"{path}: expected mono 16-bit PCM WAV (got channels={channels}, sampwidth={width})"
        )
    duration = frames / rate if rate > 0 else 0.0
    return pcm, rate, duration


def _multipart_form(
    fields: list[tuple[str, str]], file_field: str, filename: str, payload: bytes
) -> tuple[bytes, str]:
    boundary = f"rabblefish-bench-{secrets.token_hex(12)}"
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    safe = filename.replace('"', "_").replace("\r", "").replace("\n", "")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode()
    )
    parts.append(payload)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _http_json(
    url: str,
    *,
    payload: dict | None = None,
    api_key: str | None = None,
    timeout: float = 60.0,
) -> dict:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):
            detail = e.read().decode(errors="replace")[:300].strip()
        raise RuntimeError(f"{url}: HTTP {e.code} {detail}".strip()) from e
    except (OSError, ValueError) as e:
        raise BenchError(f"{url}: {getattr(e, 'reason', e)}") from e
    if not isinstance(body, dict):
        raise BenchError(f"{url}: expected JSON object")
    return body


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[idx]


def _extract_asr_stats(data: dict) -> dict[str, object]:
    words = [
        w
        for w in (data.get("words") or [])
        if isinstance(w, dict) and (w.get("word") or "").strip()
    ]
    segments = [s for s in (data.get("segments") or []) if isinstance(s, dict)]
    speakers: set[object] = set()
    for w in words:
        spk = w.get("speaker")
        if spk is not None and spk != "":
            speakers.add(spk)
    for s in segments:
        spk = s.get("speaker") if "speaker" in s else s.get("speaker_id")
        if spk is not None and spk != "":
            speakers.add(spk)
    text = str(data.get("text") or "").strip()
    if not text and words:
        text = " ".join(str(w["word"]).strip() for w in words)
    elif not text and segments:
        text = " ".join(str(s.get("text") or "").strip() for s in segments if s.get("text"))
    word_count = len(words) if words else len(text.split())
    return {
        "words": word_count,
        "segments": len(segments) if segments else (1 if text else 0),
        "speakers": len(speakers),
        "sample_text": text[:160],
    }


def cmd_asr_batch(args: argparse.Namespace) -> int:
    wav = Path(args.wav)
    if not wav.is_file():
        print(f"error: WAV file not found: {wav}", file=sys.stderr)
        return 2
    _, rate, duration_s = _wav_info(wav)
    base = args.url.strip().rstrip("/")
    url = base if base.endswith("/v1/audio/transcriptions") else f"{base}/v1/audio/transcriptions"
    fields: list[tuple[str, str]] = [
        ("response_format", "verbose_json"),
        ("timestamp_granularities[]", "word"),
        ("diarization", "true" if args.diarize else "false"),
    ]
    if args.model:
        fields.append(("model", args.model))
    if args.prompt:
        fields.append(("prompt", args.prompt))
    body, content_type = _multipart_form(fields, "file", wav.name, wav.read_bytes())
    headers = {"Content-Type": content_type}
    api_key = args.api_key or os.environ.get("RABBLEFISH_REPROCESS_API_KEY") or None
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):
            detail = e.read().decode(errors="replace")[:300].strip()
        print(f"error: {url}: HTTP {e.code} {detail}".strip(), file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print(f"error: {url}: {getattr(e, 'reason', e)}", file=sys.stderr)
        return 1
    elapsed_s = time.perf_counter() - t0
    if not isinstance(data, dict):
        print(f"error: {url}: expected JSON object", file=sys.stderr)
        return 1
    stats = _extract_asr_stats(data)
    rtf = elapsed_s / duration_s if duration_s > 0 else 0.0
    result = {
        "mode": "asr-batch",
        "url": url,
        "wav": str(wav),
        "sample_rate": rate,
        "audio_s": round(duration_s, 3),
        "wall_s": round(elapsed_s, 3),
        "rtf": round(rtf, 4),
        "x_realtime": round(duration_s / elapsed_s, 2) if elapsed_s > 0 else 0.0,
        **stats,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"asr-batch {url}\n"
            f"  audio:    {result['audio_s']:.2f} s ({rate} Hz)\n"
            f"  elapsed:  {result['wall_s']:.2f} s (RTF {result['rtf']:.3f}, "
            f"{result['x_realtime']:.1f}x realtime)\n"
            f"  output:   {result['words']} words, {result['segments']} segments, "
            f"{result['speakers']} speakers\n"
            f"  sample:   {result['sample_text']!r}"
        )
    return 0


async def _run_asr_realtime(
    args: argparse.Namespace, pcm: bytes, rate: int, duration_s: float
) -> dict[str, object]:
    try:
        import websockets
    except ImportError as e:
        raise BenchError(
            "websockets is required for asr-realtime; run with "
            "`uv run --project backend python scripts/benchmark-endpoints.py asr-realtime ...`"
        ) from e

    base = args.url.strip().rstrip("/")
    ws_url = (
        base
        if base.endswith("/v1/audio/transcriptions/realtime")
        else f"{base}/v1/audio/transcriptions/realtime"
    )
    bytes_per_chunk = int(rate * 2 * args.chunk_ms / 1000)
    if bytes_per_chunk <= 0:
        raise BenchError(f"--chunk-ms must be positive (got {args.chunk_ms})")

    deltas = 0
    segments = 0
    words = 0
    speakers: set[object] = set()
    finals: list[str] = []
    ttft_s: float | None = None
    first_final_s: float | None = None
    send_done = asyncio.Event()
    t_start = 0.0

    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "input_audio_format": "pcm16",
                        "sample_rate": rate,
                        "diarization": {"enabled": bool(args.diarize)},
                        "endpointing_ms": args.endpointing_ms,
                    },
                }
            )
        )

        async def receiver() -> None:
            nonlocal deltas, segments, words, ttft_s, first_final_s
            while True:
                timeout = args.drain_s if send_done.is_set() else None
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                except (TimeoutError, websockets.ConnectionClosed):
                    break
                msg = json.loads(raw)
                kind = msg.get("type", "")
                now = time.perf_counter() - t_start if t_start else 0.0
                if kind == "conversation.item.input_audio_transcription.delta":
                    deltas += 1
                    if ttft_s is None and (msg.get("delta") or "").strip():
                        ttft_s = now
                elif kind == "conversation.item.input_audio_transcription.completed":
                    text = (msg.get("transcript") or msg.get("text") or "").strip()
                    if ttft_s is None and text:
                        ttft_s = now
                    if first_final_s is None and text:
                        first_final_s = now
                    if text:
                        segments += 1
                        finals.append(text)
                    msg_words = msg.get("words") or []
                    if msg_words:
                        words += len(msg_words)
                        for w in msg_words:
                            if isinstance(w, dict) and w.get("speaker") is not None:
                                speakers.add(w["speaker"])
                    else:
                        words += len(text.split())
                elif kind == "error":
                    raise BenchError(f"endpoint error: {msg}")

        recv_task = asyncio.create_task(receiver())
        t_start = time.perf_counter()
        try:
            for offset in range(0, len(pcm), bytes_per_chunk):
                chunk = pcm[offset : offset + bytes_per_chunk]
                await ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                )
                if args.speed > 0:
                    target_t = (offset + len(chunk)) / (rate * 2) / args.speed
                    wait = target_t - (time.perf_counter() - t_start)
                    if wait > 0:
                        await asyncio.sleep(wait)
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            send_done.set()
            await recv_task
        except BaseException:
            recv_task.cancel()
            raise

    wall_s = time.perf_counter() - t_start
    sample = " ".join(finals)[:160]
    return {
        "mode": "asr-realtime",
        "url": ws_url,
        "wav": str(args.wav),
        "audio_s": round(duration_s, 3),
        "wall_s": round(wall_s, 3),
        "rtf": round(wall_s / duration_s, 4) if duration_s > 0 else 0.0,
        "ttft_s": round(ttft_s, 3) if ttft_s is not None else None,
        "first_final_s": round(first_final_s, 3) if first_final_s is not None else None,
        "deltas": deltas,
        "segments": segments,
        "words": words,
        "speakers": len(speakers),
        "sample_text": sample,
    }


def cmd_asr_realtime(args: argparse.Namespace) -> int:
    wav = Path(args.wav)
    if not wav.is_file():
        print(f"error: WAV file not found: {wav}", file=sys.stderr)
        return 2
    try:
        pcm, rate, duration_s = _wav_info(wav)
        if rate != 16000:
            raise BenchError(f"{wav}: realtime endpoint expects 16000 Hz PCM16 (got {rate} Hz)")
        result = asyncio.run(_run_asr_realtime(args, pcm, rate, duration_s))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        ttft = f"{result['ttft_s']:.3f} s" if result["ttft_s"] is not None else "n/a"
        first_fin = (
            f"{result['first_final_s']:.3f} s" if result["first_final_s"] is not None else "n/a"
        )
        print(
            f"asr-realtime {result['url']}\n"
            f"  audio:        {result['audio_s']:.2f} s\n"
            f"  wall:         {result['wall_s']:.2f} s (RTF {result['rtf']:.3f})\n"
            f"  ttft:         {ttft} (first final: {first_fin})\n"
            f"  output:       {result['words']} words, {result['segments']} segments, "
            f"{result['deltas']} deltas, {result['speakers']} speakers\n"
            f"  sample:       {result['sample_text']!r}"
        )
    return 0


def _detect_translation_api(
    base_url: str, api: str, explicit_model: str | None, api_key: str | None
) -> tuple[str, str | None]:
    models_resp = _http_json(f"{base_url}/v1/models", api_key=api_key, timeout=15.0)
    models = [m for m in (models_resp.get("data") or []) if isinstance(m, dict)]
    if api == "nemo":
        for m in models:
            if m.get("capability") == "translation":
                return "nemo", m.get("id")
        raise RuntimeError(f"{base_url}/v1/models reports no NeMo translation model")
    if api == "openai":
        if explicit_model:
            return "openai", explicit_model
        for m in models:
            cap = str(m.get("capability") or "").lower()
            mid = m.get("id")
            if cap not in SPEECH_CAPABILITIES and isinstance(mid, str) and mid.strip():
                return "openai", mid.strip()
        raise RuntimeError(f"{base_url}/v1/models reports no OpenAI chat model")
    # auto
    for m in models:
        if m.get("capability") == "translation":
            return "nemo", m.get("id")
    if explicit_model:
        return "openai", explicit_model
    for m in models:
        cap = str(m.get("capability") or "").lower()
        mid = m.get("id")
        if cap not in SPEECH_CAPABILITIES and isinstance(mid, str) and mid.strip():
            return "openai", mid.strip()
    raise RuntimeError(
        f"{base_url}/v1/models reports neither a NeMo nor an OpenAI translation model"
    )


def _build_chat_prompt(
    text: str,
    source_lang: str,
    target_lang: str,
    context: list[str],
    glossary: list[str],
) -> str:
    src = LANGUAGE_NAMES.get(source_lang, source_lang)
    tgt = LANGUAGE_NAMES.get(target_lang, target_lang)
    lines = [
        f"Translate the following transcript segment from {src} to {tgt}.",
        "Return ONLY the translation, with no explanation, quotes, or extra commentary.",
    ]
    if glossary:
        lines.append(
            "Preserve these domain terms or spellings when relevant: " + ", ".join(glossary)
        )
    if context:
        lines.append("")
        lines.append("Previous context (for reference only, do not translate):")
        for item in context:
            lines.append(f"- {item}")
    lines.append("")
    lines.append("Segment to translate:")
    lines.append(text)
    return "\n".join(lines)


def cmd_translate(args: argparse.Namespace) -> int:
    base = args.url.strip().rstrip("/")
    api_key = args.api_key or os.environ.get("RABBLEFISH_TRANSLATION_API_KEY") or None
    try:
        resolved_api, model = _detect_translation_api(base, args.api, args.model, api_key)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    pair_filter = (
        {p.strip().lower() for p in args.pairs.split(",") if p.strip()} if args.pairs else None
    )
    items = [
        item
        for item in DEFAULT_TRANSLATION_CORPUS
        if pair_filter is None or f"{item[0]}-{item[1]}" in pair_filter
    ]
    if not items:
        print("error: no corpus entries matched --pairs", file=sys.stderr)
        return 2

    latencies_ms: list[float] = []
    samples: list[dict[str, object]] = []
    skipped = 0
    errors = 0
    history: list[str] = []

    for _run in range(args.runs):
        for src, tgt, text in items:
            if resolved_api == "nemo" and src != "en" and tgt != "en":
                skipped += 1
                continue
            t0 = time.perf_counter()
            try:
                if resolved_api == "nemo":
                    resp = _http_json(
                        f"{base}/v1/translations",
                        payload={"input": text, "source_language": src, "target_language": tgt},
                        api_key=api_key,
                        timeout=args.timeout,
                    )
                    out_text = str(resp.get("text") or "").strip()
                else:
                    ctx = history[-args.context :] if args.context > 0 else []
                    prompt = _build_chat_prompt(text, src, tgt, ctx, args.glossary or [])
                    payload: dict[str, object] = {
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.0,
                    }
                    if model:
                        payload["model"] = model
                    resp = _http_json(
                        f"{base}/v1/chat/completions",
                        payload=payload,
                        api_key=api_key,
                        timeout=args.timeout,
                    )
                    choices = resp.get("choices") or []
                    raw = ""
                    if choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message") or {}
                        raw = str(msg.get("content") or "")
                    out_text = THINK_BLOCK.sub("", raw).strip()
                dt_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(dt_ms)
                history.append(text)
                if len(samples) < len(items):
                    samples.append(
                        {
                            "pair": f"{src}->{tgt}",
                            "ms": round(dt_ms, 1),
                            "input": text,
                            "output": out_text,
                        }
                    )
            except RuntimeError as e:
                errors += 1
                print(f"warning: {src}->{tgt} failed: {e}", file=sys.stderr)

    mean_ms = sum(latencies_ms) / len(latencies_ms) if latencies_ms else 0.0
    result = {
        "mode": "translate",
        "url": base,
        "resolved_api": resolved_api,
        "model": model,
        "completed": len(latencies_ms),
        "skipped": skipped,
        "errors": errors,
        "p50_ms": round(_percentile(latencies_ms, 50), 1),
        "p95_ms": round(_percentile(latencies_ms, 95), 1),
        "mean_ms": round(mean_ms, 1),
        "samples": samples,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"translate {base} (api={resolved_api}, model={model})\n"
            f"  completed: {result['completed']} (skipped={skipped}, errors={errors})\n"
            f"  latency:   p50={result['p50_ms']:.1f} ms, p95={result['p95_ms']:.1f} ms, "
            f"mean={result['mean_ms']:.1f} ms"
        )
        for s in samples[:4]:
            print(f"  [{s['pair']} {s['ms']} ms] {s['output']}")
    return 0 if errors == 0 and latencies_ms else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="benchmark-endpoints.py",
        description="Benchmark ASR and translation endpoints for RabbleFish.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    rt = sub.add_parser("asr-realtime", help="benchmark streaming WebSocket ASR + diarization")
    rt.add_argument("wav", help="path to a 16 kHz mono 16-bit PCM WAV file")
    rt.add_argument("--url", default="ws://127.0.0.1:8080", help="WebSocket endpoint base URL")
    rt.add_argument(
        "--diarize",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="request speaker diarization (default: true)",
    )
    rt.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="playback pacing multiplier (1.0 = realtime, 0 = send as fast as possible)",
    )
    rt.add_argument("--chunk-ms", type=int, default=80, help="audio frame size in ms (default: 80)")
    rt.add_argument(
        "--endpointing-ms", type=int, default=800, help="endpointing pause in ms (default: 800)"
    )
    rt.add_argument(
        "--drain-s",
        type=float,
        default=3.0,
        help="idle timeout after commit to wait for trailing finals (default: 3.0)",
    )
    rt.add_argument("--json", action="store_true", help="emit JSON output")
    rt.set_defaults(func=cmd_asr_realtime)

    batch = sub.add_parser("asr-batch", help="benchmark HTTP POST /v1/audio/transcriptions")
    batch.add_argument("wav", help="path to a mono 16-bit PCM WAV file")
    batch.add_argument("--url", default="http://127.0.0.1:8080", help="HTTP endpoint base URL")
    batch.add_argument("--model", help="optional model field for the transcription request")
    batch.add_argument(
        "--diarize",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="pass diarization=true (default: true)",
    )
    batch.add_argument("--prompt", help="optional vocabulary/context prompt")
    batch.add_argument("--api-key", help="Bearer token (default: RABBLEFISH_REPROCESS_API_KEY)")
    batch.add_argument("--timeout", type=float, default=600.0, help="HTTP timeout in seconds")
    batch.add_argument("--json", action="store_true", help="emit JSON output")
    batch.set_defaults(func=cmd_asr_batch)

    tr = sub.add_parser("translate", help="benchmark NeMo or OpenAI chat translation endpoint")
    tr.add_argument("--url", default="http://127.0.0.1:8080", help="HTTP endpoint base URL")
    tr.add_argument("--api", choices=["auto", "nemo", "openai"], default="auto")
    tr.add_argument("--model", help="explicit model ID for OpenAI /v1/chat/completions")
    tr.add_argument("--api-key", help="Bearer token (default: RABBLEFISH_TRANSLATION_API_KEY)")
    tr.add_argument("--runs", type=int, default=1, help="repeat the built-in corpus N times")
    tr.add_argument(
        "--context",
        type=int,
        default=0,
        help="OpenAI only: number of previous segments to include as context (default: 0)",
    )
    tr.add_argument(
        "--glossary",
        action="append",
        help="OpenAI only: domain term to preserve (may be repeated)",
    )
    tr.add_argument(
        "--pairs",
        help="comma-separated language pairs to run from the corpus (default: fr-en,en-fr,de-fr)",
    )
    tr.add_argument("--timeout", type=float, default=60.0, help="per-request HTTP timeout in s")
    tr.add_argument("--json", action="store_true", help="emit JSON output")
    tr.set_defaults(func=cmd_translate)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
