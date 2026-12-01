"""The `rabblefish` command (issue #31): `serve`, `sessions list`, `export` and `config`.

All commands read the settings (`rabblefish.settings`): the config file, then the RABBLEFISH_*
environment variables. `sessions list` and `export` only read the saved Sessions; they
never change a log.
"""

import argparse
import ipaddress
import json
import logging
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from rabblefish import __version__
from rabblefish.export import SessionExport, format_duration
from rabblefish.settings import Settings, SettingsError, config_path, load_settings
from rabblefish.store import SessionStore

EXIT_USAGE = 2
EXIT_NOT_FOUND = 1


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _url(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else "[::1]" if host == "::" else host
    if ":" in shown and not shown.startswith("["):
        shown = f"[{shown}]"
    return f"http://{shown}:{port}"


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    import uvicorn

    from rabblefish.app import create_app

    settings = settings.with_overrides(host=args.host, port=args.port)
    host, port = settings.host, settings.port
    print(f"rabblefish {__version__}: open {_url(host, port)}", flush=True)
    if host in ("0.0.0.0", "::"):
        print(f"  (listening on all network interfaces, port {port})", flush=True)
    if not is_loopback(host):
        print(
            f"WARNING: host is {host!r}, not 127.0.0.1. The app has no login: all persons "
            "who can reach this port can see the transcripts and start a Session. Use it "
            "only on a network that you trust.",
            file=sys.stderr,
            flush=True,
        )
    print(f"  endpoint: {settings.asr_endpoint_url} (the UI shows its state)", flush=True)
    print(f"  data: {settings.data_dir}", flush=True)
    # The app log (for example the endpoint state) in the same form as the uvicorn log.
    logging.basicConfig(format="%(levelname)s:     %(name)s: %(message)s")
    logging.getLogger("rabblefish").setLevel(args.log_level.upper())
    uvicorn.run(create_app(settings=settings), host=host, port=port, log_level=args.log_level)
    return 0


def _date(started_at: float | None) -> str:
    if started_at is None:
        return "-"
    return datetime.fromtimestamp(started_at).strftime("%Y-%m-%d %H:%M")


def _speakers(summary: dict) -> str:
    names = [s.get("display_name") or s.get("label") or s["id"] for s in summary["speakers"]]
    return ", ".join(names) or "-"


def cmd_sessions_list(_args: argparse.Namespace, settings: Settings) -> int:
    store = SessionStore(settings.data_dir)
    rows = []
    for sid in store.ids():
        saved = store.load(sid)
        if saved is None:
            continue
        s = saved.summary()
        # "started": the log has no stop line. The Session runs now, or the app ended
        # without a stop and `rabblefish serve` marks it "interrupted" at its next start.
        rows.append(
            (
                s["id"],
                _date(s["started_at"]),
                format_duration(s["length"]),
                s["state"],
                _speakers(s),
            )
        )
    if not rows:
        print(f"No saved sessions in {store.dir}", file=sys.stderr)
        return 0
    header = ("ID", "DATE", "LENGTH", "STATE", "SPEAKERS")
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(4)]
    for r in [header, *rows]:
        print("  ".join(c.ljust(w) for c, w in zip(r[:4], widths, strict=True)) + "  " + r[4])
    return 0


def cmd_export(args: argparse.Namespace, settings: Settings) -> int:
    store = SessionStore(settings.data_dir)
    saved = store.load(args.session_id)
    if saved is None:
        print(
            f"rabblefish: unknown session: {args.session_id} (see `rabblefish sessions list`)",
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND
    export = SessionExport(saved.transcript(), args.session_id, now=time.time())
    body = export.json() if args.format == "json" else export.markdown()
    if args.output in (None, "-"):
        sys.stdout.write(body)
        if not body.endswith("\n"):
            sys.stdout.write("\n")
    else:
        try:
            Path(args.output).write_text(body, encoding="utf-8")
        except OSError as e:
            print(f"rabblefish: export: cannot write {args.output}: {e}", file=sys.stderr)
            return EXIT_NOT_FOUND
        print(f"Wrote {args.output}", file=sys.stderr)
    return 0


def cmd_reprocess(args: argparse.Namespace, settings: Settings) -> int:
    from rabblefish.reprocess import (
        ASR_MODEL_FILENAMES,
        ReprocessError,
        reprocess_session,
        resolve_binary,
        resolve_model,
    )

    hints = {"--min-speakers": args.min_speakers, "--max-speakers": args.max_speakers}
    given = [flag for flag, value in hints.items() if value is not None]
    if given and args.diarizer != "pyannote":
        print(
            f"rabblefish: reprocess: {' and '.join(given)} needs --diarizer pyannote",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.num_speakers is not None:
        if args.diarizer not in ("sherpa-onnx", "pyannote"):
            print(
                "rabblefish: reprocess: --num-speakers needs --diarizer sherpa-onnx"
                " or --diarizer pyannote",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if given:
            print(
                "rabblefish: reprocess: --num-speakers cannot be combined with"
                " --min-speakers or --max-speakers",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if args.num_speakers <= 0:
            print(
                f"rabblefish: reprocess: --num-speakers must be at least 1"
                f" (got {args.num_speakers})",
                file=sys.stderr,
            )
            return EXIT_USAGE
    for flag, value in hints.items():
        if value is not None and value <= 0:
            print(
                f"rabblefish: reprocess: {flag} must be at least 1 (got {value})",
                file=sys.stderr,
            )
            return EXIT_USAGE
    if (
        args.min_speakers is not None
        and args.max_speakers is not None
        and args.min_speakers > args.max_speakers
    ):
        print(
            f"rabblefish: reprocess: --min-speakers ({args.min_speakers}) cannot be greater"
            f" than --max-speakers ({args.max_speakers})",
            file=sys.stderr,
        )
        return EXIT_USAGE
    sherpa_flags = {
        "--sherpa-seg-model": args.sherpa_seg_model,
        "--sherpa-emb-model": args.sherpa_emb_model,
        "--sherpa-provider": args.sherpa_provider,
        "--sherpa-threshold": args.sherpa_threshold,
    }
    sherpa_given = [flag for flag, value in sherpa_flags.items() if value is not None]
    if sherpa_given and args.diarizer != "sherpa-onnx":
        print(
            f"rabblefish: reprocess: {' and '.join(sherpa_given)} needs --diarizer sherpa-onnx",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.sherpa_threshold is not None and (
        not math.isfinite(args.sherpa_threshold) or args.sherpa_threshold <= 0
    ):
        print(
            f"rabblefish: reprocess: --sherpa-threshold must be a positive number"
            f" (got {args.sherpa_threshold})",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.endpoint:
        if args.nemo_speech:
            print(
                "rabblefish: reprocess: --nemo-speech cannot be combined with --endpoint",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if args.diar_model:
            print(
                "rabblefish: reprocess: --diar-model cannot be combined with --endpoint",
                file=sys.stderr,
            )
            return EXIT_USAGE
    else:
        if args.prompt:
            print(
                "rabblefish: reprocess: --prompt requires --endpoint",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if args.api_key:
            print(
                "rabblefish: reprocess: --api-key requires --endpoint",
                file=sys.stderr,
            )
            return EXIT_USAGE

    store = SessionStore(settings.data_dir)
    saved = store.load(args.session_id)
    if saved is None:
        print(
            f"rabblefish: unknown session: {args.session_id} (see `rabblefish sessions list`)",
            file=sys.stderr,
        )
        return EXIT_NOT_FOUND
    try:
        if args.endpoint:
            resolved_binary: str | None = None
            asr_model: str | None = args.asr_model
            diar_model: str | None = None
            api_key = (
                args.api_key
                if args.api_key is not None
                else (os.environ.get("RABBLEFISH_REPROCESS_API_KEY") or None)
            )
        else:
            resolved_binary = resolve_binary(args.nemo_speech or None, settings.data_dir)
            asr_model = resolve_model(
                args.asr_model,
                settings.data_dir,
                ASR_MODEL_FILENAMES,
                "nvidia/nemotron-3.5-asr-streaming-0.6b",
            )
            diar_model = resolve_model(
                args.diar_model,
                settings.data_dir,
                "Nemotron-3-Diarization.q8_0.gguf",
                "nvidia/Nemotron-3-Diarization",
            )
            api_key = None
        summary = reprocess_session(
            saved.dir,
            binary=resolved_binary,
            asr_model=asr_model,
            diar_model=diar_model,
            diarizer=args.diarizer,
            output=Path(args.output) if args.output else None,
            overwrite=args.overwrite,
            languages=settings.detect_languages,
            min_speakers=args.min_speakers,
            max_speakers=args.max_speakers,
            num_speakers=args.num_speakers,
            endpoint=args.endpoint,
            prompt=args.prompt,
            api_key=api_key,
            force_diarize=args.force_diarize,
            sherpa_seg_model=Path(args.sherpa_seg_model) if args.sherpa_seg_model else None,
            sherpa_emb_model=Path(args.sherpa_emb_model) if args.sherpa_emb_model else None,
            sherpa_provider=args.sherpa_provider or "cpu",
            sherpa_threshold=0.5 if args.sherpa_threshold is None else args.sherpa_threshold,
            data_dir=settings.data_dir,
        )
    except ReprocessError as e:
        print(f"rabblefish: reprocess: {e}", file=sys.stderr)
        return EXIT_USAGE
    print(
        f"Wrote {summary['output']}: {summary['segments']} segments, {summary['speakers']}"
        f" speakers, {summary['files']} audio files, {summary['seconds']:.0f} s of audio",
        file=sys.stderr,
    )
    return 0


def cmd_config(_args: argparse.Namespace, settings: Settings) -> int:
    path = config_path()
    print(f"# config file: {path}{'' if path.is_file() else ' (not found: defaults)'}")
    rows = [
        (k, json.dumps(list(v)) if isinstance(v, tuple) else str(v), src)
        for k, v, src in settings.effective()
    ]
    kw = max(len(r[0]) for r in rows)
    vw = max(len(r[1]) for r in rows)
    for k, v, src in rows:
        print(f"{k.ljust(kw)}  {v.ljust(vw)}  # {src}")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rabblefish",
        description="Live transcription and translation of PipeWire sources.",
        epilog=(
            f"Settings: {config_path()} and the RABBLEFISH_* environment variables"
            " (see `rabblefish config`)."
        ),
    )
    p.add_argument("--version", action="version", version=f"rabblefish {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND", required=True)

    serve = sub.add_parser("serve", help="start the web UI and the API")
    serve.add_argument("--host", help="the address to listen on (default: setting host)")
    serve.add_argument("--port", type=int, help="the port to listen on (default: setting port)")
    serve.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="default: info",
    )
    serve.set_defaults(func=cmd_serve)

    sessions = sub.add_parser("sessions", help="the saved Sessions")
    sessions_sub = sessions.add_subparsers(
        dest="sessions_command", metavar="COMMAND", required=True
    )
    listing = sessions_sub.add_parser(
        "list", help="list the saved Sessions (ID, date, length, state, Speakers)"
    )
    listing.set_defaults(func=cmd_sessions_list)

    export = sub.add_parser("export", help="export one saved Session as Markdown or JSON")
    export.add_argument(
        "session_id", metavar="SESSION_ID", help="an ID from `rabblefish sessions list`"
    )
    export.add_argument("--format", "-f", choices=["md", "json"], default="md", help="default: md")
    export.add_argument("--output", "-o", metavar="FILE", help="write to FILE (default: stdout)")
    export.set_defaults(func=cmd_export)

    reprocess = sub.add_parser(
        "reprocess",
        help="re-transcribe the saved audio of one Session, offline, with speakers",
    )
    reprocess.add_argument(
        "session_id", metavar="SESSION_ID", help="an ID from `rabblefish sessions list`"
    )
    reprocess.add_argument(
        "--diarizer",
        choices=["sortformer", "pyannote", "sherpa-onnx"],
        default="sortformer",
        help="sortformer: the endpoint diarizer (local Sortformer, <=8 speakers/file; with"
        " --endpoint, asks the remote server to diarize);"
        " sherpa-onnx: PyTorch-free ONNX Runtime diarizer, no speaker cap (extra: sherpa);"
        " pyannote: offline pyannote pipeline, no speaker cap (extra: pyannote)."
        " default: sortformer",
    )
    reprocess.add_argument(
        "--endpoint",
        metavar="URL",
        help="remote OpenAI-compatible HTTP endpoint (POST /v1/audio/transcriptions),"
        " e.g. NeMo-Speech.cpp, SGLang-Omni (MOSS-Transcribe-Diarize), or vLLM (Voxtral 3)",
    )
    reprocess.add_argument(
        "--prompt",
        metavar="TEXT",
        help="--endpoint only: vocabulary or context prompt sent with the transcription request",
    )
    reprocess.add_argument(
        "--api-key",
        metavar="KEY",
        help="--endpoint only: Bearer token (default: RABBLEFISH_REPROCESS_API_KEY env var)",
    )
    reprocess.add_argument(
        "--force-diarize",
        action="store_true",
        help="diarize all saved audio files, even Sources recorded in single-speaker mode",
    )
    reprocess.add_argument(
        "--asr-model",
        metavar="MODEL",
        help="GGUF path or Hugging Face ID (or remote model name with --endpoint)",
    )
    reprocess.add_argument(
        "--diar-model",
        metavar="MODEL",
        help="Sortformer GGUF path or Hugging Face ID (default: the endpoint installation's)",
    )
    reprocess.add_argument(
        "--nemo-speech",
        metavar="PATH",
        help="the nemo-speech binary (default: the endpoint installation, then the PATH)",
    )
    reprocess.add_argument(
        "--output",
        "-o",
        metavar="FILE",
        help="write to FILE (default: <session>/reprocessed.jsonl)",
    )
    reprocess.add_argument(
        "--overwrite", action="store_true", help="replace an existing reprocessed.jsonl"
    )
    reprocess.add_argument(
        "--num-speakers",
        type=int,
        metavar="N",
        help="sherpa-onnx or pyannote: exact speaker count (overrides automatic clustering)",
    )
    reprocess.add_argument(
        "--min-speakers",
        type=int,
        metavar="N",
        help="pyannote only: the smallest speaker count to try",
    )
    reprocess.add_argument(
        "--max-speakers",
        type=int,
        metavar="N",
        help="pyannote only: the largest speaker count to try",
    )
    reprocess.add_argument(
        "--sherpa-provider",
        choices=["cpu", "cuda", "vulkan"],
        help="sherpa-onnx only: ONNX Runtime execution provider (default: cpu)",
    )
    reprocess.add_argument(
        "--sherpa-seg-model",
        metavar="PATH",
        help="sherpa-onnx only: path to segmentation ONNX model",
    )
    reprocess.add_argument(
        "--sherpa-emb-model",
        metavar="PATH",
        help="sherpa-onnx only: path to speaker embedding ONNX model",
    )
    reprocess.add_argument(
        "--sherpa-threshold",
        type=float,
        metavar="FLOAT",
        help="sherpa-onnx only: clustering threshold when --num-speakers is unset (default: 0.5)",
    )
    reprocess.set_defaults(func=cmd_reprocess)

    config = sub.add_parser("config", help="show the effective settings and their sources")
    config.set_defaults(func=cmd_config)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        settings = load_settings()
        return args.func(args, settings)
    except SettingsError as e:
        print(f"rabblefish: bad setting: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
