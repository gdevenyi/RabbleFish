"""The `rabblefish reprocess` command: the audio-file mapping, the word-to-Segment
events, the reprocessed log, and the failure cases. The offline transcription runs
against fakes: no GPU, no nemo-speech binary, no pyannote."""

import json
import sys
import wave
from pathlib import Path

import pytest

from rabblefish import cli, reprocess
from rabblefish.reprocess import (
    ReprocessError,
    label_words_with_turns,
    load_audio_files,
    pcm_to_wav,
    reprocess_session,
    words_to_events,
)
from rabblefish.store import LOG_NAME, read_events
from rabblefish.transcript import LanguageIdentifier, Transcript

LANGS = ("en", "fr")


def make_pcm(path: Path, seconds: float = 0.5, rate: int = 16000) -> None:
    path.write_bytes(b"\x00\x00" * int(rate * seconds))


def make_session(data_dir: Path, files=("mic-001",)) -> tuple[str, Path]:
    """One saved Session with saved audio; returns (id, session dir)."""
    sid = "2026-11-01T10-00-00"
    directory = data_dir / "sessions" / sid
    (directory / "audio").mkdir(parents=True)
    lines = []
    for i, name in enumerate(files):
        pcm = directory / "audio" / f"{name}.pcm"
        make_pcm(pcm)
        lines.append(
            {
                "type": "audio_file",
                "source_key": f"microphone:{name}",
                "path": f"audio/{name}.pcm",
                "start": 1.5 * i,
                "sample_rate": 16000,
                "format": "s16le",
            }
        )
    (directory / LOG_NAME).write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    return sid, directory


def fake_transcribe_result(words):
    """A `transcribe_file` stand-in that writes the given words to the output path."""

    def transcribe(binary, wav, asr_model, diar_model, out_json):
        Path(out_json).write_text(json.dumps({"words": words}), encoding="utf-8")
        return {"words": words}

    return transcribe


def test_pcm_to_wav_round_trips_the_samples(tmp_path):
    pcm = tmp_path / "a.pcm"
    pcm.write_bytes(b"\x01\x00\x02\x00\x03\x00\x04\x00")
    wav = tmp_path / "a.wav"
    pcm_to_wav(pcm, wav, 16000)
    with wave.open(str(wav), "rb") as wf:
        assert wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2
        assert wf.readframes(10) == b"\x01\x00\x02\x00\x03\x00\x04\x00"


def test_load_audio_files_maps_the_log_entries(tmp_path):
    sid, directory = make_session(tmp_path, files=("a", "b"))
    audio = load_audio_files(directory)
    got = [(a.source_key, a.start) for a in audio]
    assert got == [("microphone:a", 0.0), ("microphone:b", 1.5)]


def test_load_audio_files_reports_a_missing_file(tmp_path):
    sid, directory = make_session(tmp_path)
    (directory / "audio" / "mic-001.pcm").unlink()
    with pytest.raises(ReprocessError, match="missing"):
        load_audio_files(directory)


def test_load_audio_files_rejects_an_unknown_format(tmp_path):
    sid, directory = make_session(tmp_path)
    log = directory / LOG_NAME
    log.write_text(log.read_text(encoding="utf-8").replace('"s16le"', '"flac"'), encoding="utf-8")
    with pytest.raises(ReprocessError, match="unsupported audio format"):
        load_audio_files(directory)


def test_words_to_events_splits_at_speaker_changes_and_maps_the_times(tmp_path):
    lang = LanguageIdentifier(list(LANGS))
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.5, "speaker": 1},
        {"word": "à", "start": 0.5, "end": 0.6, "speaker": 1},
        {"word": "tous", "start": 0.6, "end": 0.9, "speaker": 1},
        {"word": "hello", "start": 1.2, "end": 1.4, "speaker": 2},
        {"word": "my", "start": 1.4, "end": 1.5, "speaker": 2},
        {"word": "friends", "start": 1.5, "end": 1.8, "speaker": 2},
    ]
    speakers, segments = words_to_events(words, "microphone:m", 3.25, lang)
    assert [s["label"] for s in speakers] == ["Speaker 1", "Speaker 2"]
    assert speakers[0]["id"] == "microphone:m#r1"
    assert [(s["id"], s["start"], s["end"], s["lang"]) for s in segments] == [
        ("microphone:m/r1", 3.45, 4.15, "fr"),
        ("microphone:m/r2", 4.45, 5.05, "en"),
    ]
    assert segments[0]["speaker_id"] == "microphone:m#r1"
    assert segments[0]["text"] == "bonjour à tous"


def test_words_to_events_gives_no_language_to_short_segments(tmp_path):
    lang = LanguageIdentifier(list(LANGS))
    speakers, segments = words_to_events(
        [{"word": "ok", "start": 0.0, "end": 0.3, "speaker": 1}], "s", 0.0, lang
    )
    assert len(speakers) == 1 and segments[0]["lang"] is None


def test_words_to_events_splits_one_speaker_at_a_long_pause(tmp_path):
    lang = LanguageIdentifier(list(LANGS))
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.5, "speaker": 1},
        {"word": "à", "start": 0.5, "end": 0.6, "speaker": 1},
        {"word": "tous", "start": 0.6, "end": 0.9, "speaker": 1},
        # 2 s of silence, same speaker: the live endpointing would have finalized.
        {"word": "alors", "start": 2.9, "end": 3.2, "speaker": 1},
        {"word": "on", "start": 3.2, "end": 3.3, "speaker": 1},
        {"word": "commence", "start": 3.3, "end": 3.7, "speaker": 1},
    ]
    speakers, segments = words_to_events(words, "s", 0.0, lang)
    assert len(speakers) == 1
    assert [(s["id"], s["start"], s["end"]) for s in segments] == [
        ("s/r1", 0.2, 0.9),
        ("s/r2", 2.9, 3.7),
    ]


def test_label_words_with_turns_takes_the_largest_overlap():
    words = [{"word": "a", "start": 0.2, "end": 0.8}, {"word": "b", "start": 0.8, "end": 1.2}]
    turns = [(0.0, 0.55, "A"), (0.55, 2.0, "B")]
    labeled = label_words_with_turns(words, turns)
    assert [w["speaker"] for w in labeled] == ["A", "B"]


def test_reprocess_session_writes_the_reprocessed_log(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path, files=("a", "b"))
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.5, "speaker": 1},
        {"word": "à", "start": 0.5, "end": 0.6, "speaker": 1},
        {"word": "tous", "start": 0.6, "end": 0.9, "speaker": 1},
    ]
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result(words))
    summary = reprocess_session(
        directory, binary="/bin/true", asr_model="m.gguf", diar_model="d.gguf", languages=LANGS
    )
    assert summary["files"] == 2 and summary["segments"] == 2 and summary["speakers"] == 2
    out = [json.loads(line) for line in (directory / "reprocessed.jsonl").read_text().splitlines()]
    assert out[0]["type"] == "reprocess" and out[0]["asr_model"] == "m.gguf"
    assert [e["type"] for e in out[1:-1]] == ["speaker", "speaker", "segment", "segment"]
    assert out[-1] == {"type": "reprocess", "state": "finished", "segments": 2, "speakers": 2}
    # The second file starts at Session time 1.5 s: the same words land later.
    second = [e for e in out[1:-1] if e.get("start") == 1.7]
    assert len(second) == 1


def test_reprocess_session_refuses_an_existing_output(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path)
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result([]))
    output = directory / "reprocessed.jsonl"
    output.write_text("{}", encoding="utf-8")
    with pytest.raises(ReprocessError, match="--overwrite"):
        reprocess_session(directory, binary="b", asr_model="m", diar_model="d", languages=LANGS)
    reprocess_session(
        directory,
        binary="b",
        asr_model="m",
        diar_model="d",
        languages=LANGS,
        overwrite=True,
        output=output,
    )
    assert "reprocess" in output.read_text(encoding="utf-8")


def test_reprocess_session_rejects_an_unknown_diarizer(tmp_path):
    sid, directory = make_session(tmp_path)
    with pytest.raises(ReprocessError, match="unknown diarizer"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            diarizer="vosk",
            languages=LANGS,
        )


def test_reprocess_session_pyannote_labels_the_words(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path)
    seen = {}
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.9},
        {"word": "à", "start": 0.9, "end": 1.1},
        {"word": "tous", "start": 1.1, "end": 1.4},
    ]

    def transcribe(binary, wav, asr_model, diar_model, out_json):
        seen["diar_model"] = diar_model
        Path(out_json).write_text(json.dumps({"words": words}), encoding="utf-8")
        return {"words": words}

    def diarize(wav, min_speakers, max_speakers):
        seen["speakers"] = (min_speakers, max_speakers)
        return [(0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01")]

    monkeypatch.setattr(reprocess, "transcribe_file", transcribe)
    monkeypatch.setattr(reprocess, "pyannote_turns", diarize)
    summary = reprocess_session(
        directory,
        binary="b",
        asr_model="m",
        diar_model="d",
        diarizer="pyannote",
        min_speakers=2,
        max_speakers=4,
        languages=LANGS,
    )
    assert seen["diar_model"] is None and seen["speakers"] == (2, 4)
    assert summary["speakers"] == 2
    lines = (directory / "reprocessed.jsonl").read_text().splitlines()
    assert json.loads(lines[1])["id"].endswith("#r1")


def test_cli_reprocess_unknown_session(capsys, tmp_path):
    code = cli.main(["reprocess", "2020-01-01T00-00-00"])
    out, err = capsys.readouterr()
    assert code == cli.EXIT_NOT_FOUND and "unknown session" in err


def test_cli_reprocess_writes_the_log(capsys, tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path / "data")
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result([]))
    code = cli.main(["reprocess", sid, "--nemo-speech", "/bin/true"])
    out, err = capsys.readouterr()
    assert code == 0 and "Wrote" in err and (directory / "reprocessed.jsonl").is_file()


def test_cli_reprocess_reports_a_failure(capsys, tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path / "data")

    def fail(*args, **kwargs):
        raise ReprocessError("no such binary")

    monkeypatch.setattr(reprocess, "reprocess_session", fail)
    code = cli.main(["reprocess", sid, "--nemo-speech", "/bin/true"])
    out, err = capsys.readouterr()
    assert code == cli.EXIT_USAGE and "reprocess: no such binary" in err


def test_cli_reprocess_session_store_loads_what_the_command_wrote(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path / "data")
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.5, "speaker": 1},
        {"word": "à", "start": 0.5, "end": 0.6, "speaker": 1},
        {"word": "tous", "start": 0.6, "end": 0.9, "speaker": 1},
    ]
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result(words))
    assert cli.main(["reprocess", sid, "--nemo-speech", "/bin/true"]) == 0
    # The reprocessed log is a separate file: the consumer applies it explicitly. Its
    # events must build the same Transcript as the live schema does.
    transcript = Transcript()
    for event in read_events(directory / "reprocessed.jsonl"):
        transcript.apply(event)
    assert [s["text"] for s in transcript.segments] == ["bonjour à tous"]
    assert "microphone:mic-001#r1" in transcript.speakers


def two_files_on_one_source(data_dir: Path) -> tuple[str, Path]:
    """One Source with two files: the capture broke, so the recorder started a new file."""
    sid, directory = make_session(data_dir, files=("mic-001", "mic-002"))
    log = directory / LOG_NAME
    text = log.read_text(encoding="utf-8")
    log.write_text(
        text.replace("microphone:mic-001", "microphone:m").replace(
            "microphone:mic-002", "microphone:m"
        ),
        encoding="utf-8",
    )
    return sid, directory


def test_reprocess_session_ids_are_unique_across_the_files_of_one_source(tmp_path, monkeypatch):
    sid, directory = two_files_on_one_source(tmp_path)
    words = [
        {"word": "bonjour", "start": 0.2, "end": 0.5, "speaker": 1},
        {"word": "à", "start": 0.5, "end": 0.6, "speaker": 1},
        {"word": "hello", "start": 1.2, "end": 1.4, "speaker": 2},
    ]
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result(words))
    summary = reprocess_session(
        directory, binary="b", asr_model="m", diar_model="d", languages=LANGS
    )
    events = list(read_events(directory / "reprocessed.jsonl"))
    speakers = [e for e in events if e["type"] == "speaker"]
    segments = [e for e in events if e["type"] == "segment"]
    assert [s["id"] for s in speakers] == [f"microphone:m#r{n}" for n in (1, 2, 3, 4)]
    assert [s["label"] for s in speakers] == [f"Speaker {n}" for n in (1, 2, 3, 4)]
    assert [s["id"] for s in segments] == [f"microphone:m/r{n}" for n in (1, 2, 3, 4)]
    # Labels are per file: the same label in the second file is another Speaker.
    assert [s["speaker_id"] for s in segments] == [s["id"] for s in speakers]
    assert summary["speakers"] == 4 and summary["segments"] == 4


def test_label_words_with_turns_gives_a_word_outside_all_turns_the_nearest_turn():
    words = [
        {"word": "a", "start": 0.5, "end": 0.7},
        {"word": "after", "start": 6.8, "end": 6.9},  # touches the end of A, no overlap
        {"word": "before", "start": 8.5, "end": 8.8},  # nearer to the start of B
        {"word": "b", "start": 9.5, "end": 9.7},
    ]
    turns = [(0.0, 6.8, "A"), (9.0, 10.0, "B")]
    labeled = label_words_with_turns(words, turns)
    assert [w["speaker"] for w in labeled] == ["A", "A", "B", "B"]


def test_label_words_with_turns_handles_a_zero_length_word():
    labeled = label_words_with_turns([{"word": "a", "start": 1.0, "end": 1.0}], [(0.0, 2.0, "A")])
    assert labeled[0]["speaker"] == "A"


def test_label_words_with_turns_without_turns_gives_one_speaker():
    lang = LanguageIdentifier(list(LANGS))
    words = [{"word": "a", "start": 0.0, "end": 0.2}, {"word": "b", "start": 0.2, "end": 0.4}]
    speakers, segments = words_to_events(label_words_with_turns(words, []), "s", 0.0, lang)
    assert len(speakers) == 1 and len(segments) == 1


def test_reprocess_session_refuses_a_missing_output_directory_before_transcribing(
    tmp_path, monkeypatch
):
    sid, directory = make_session(tmp_path)

    def must_not_run(*args, **kwargs):
        raise AssertionError("the transcription started")

    monkeypatch.setattr(reprocess, "transcribe_file", must_not_run)
    with pytest.raises(ReprocessError, match="output directory"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=tmp_path / "none" / "out.jsonl",
        )


def test_transcribe_file_reports_the_cause_of_a_failure(tmp_path):
    binary = tmp_path / "nemo-speech"
    binary.write_text(
        "#!/bin/sh\n"
        "echo '[nemo-speech] transcribe session started' >&2\n"
        "echo 'nemo-speech transcribe: ASR model file does not exist: /m.gguf' >&2\n"
        "echo '[nemo-speech] transcribe session failed (exit code 3)' >&2\n"
        "exit 3\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    with pytest.raises(ReprocessError, match="ASR model file does not exist: /m.gguf"):
        reprocess.transcribe_file(
            str(binary), tmp_path / "a.wav", "/m.gguf", None, tmp_path / "a.json"
        )


def test_pyannote_install_hint_is_a_command_that_exists(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pyannote.audio", None)
    with pytest.raises(ReprocessError) as e:
        reprocess.pyannote_turns(tmp_path / "a.wav", None, None)
    assert "uv tool install './backend[pyannote]'" in str(e.value)
    assert "--extras" not in str(e.value) and "pip install" not in str(e.value)


@pytest.mark.parametrize("flag", ["--min-speakers", "--max-speakers"])
def test_cli_reprocess_refuses_speaker_hints_with_sortformer(capsys, tmp_path, monkeypatch, flag):
    sid, directory = make_session(tmp_path / "data")

    def must_not_run(*args, **kwargs):
        raise AssertionError("the reprocess started")

    monkeypatch.setattr(reprocess, "reprocess_session", must_not_run)
    code = cli.main(["reprocess", sid, "--nemo-speech", "/bin/true", flag, "3"])
    out, err = capsys.readouterr()
    assert code == cli.EXIT_USAGE and flag in err and "pyannote" in err


def test_reprocess_session_skips_an_empty_audio_file(tmp_path, monkeypatch, caplog):
    sid, directory = make_session(tmp_path, files=("a", "b"))
    (directory / "audio" / "a.pcm").write_bytes(b"")
    seen = []
    words = [{"word": "ok", "start": 0.0, "end": 0.3, "speaker": 1}]

    def transcribe(binary, wav, asr_model, diar_model, out_json):
        seen.append(wav)
        return {"words": words}

    monkeypatch.setattr(reprocess, "transcribe_file", transcribe)
    with caplog.at_level("WARNING", logger="rabblefish.reprocess"):
        summary = reprocess_session(
            directory, binary="b", asr_model="m", diar_model="d", languages=LANGS
        )
    assert len(seen) == 1 and summary["files"] == 1 and summary["segments"] == 1
    assert "a.pcm" in caplog.text


def test_reprocess_session_refuses_a_session_with_only_empty_audio(tmp_path):
    sid, directory = make_session(tmp_path)
    (directory / "audio" / "mic-001.pcm").write_bytes(b"")
    with pytest.raises(ReprocessError, match="empty"):
        reprocess_session(directory, binary="b", asr_model="m", diar_model="d", languages=LANGS)


@pytest.mark.parametrize("target", [LOG_NAME, "audio/mic-001.pcm"])
def test_reprocess_session_never_writes_over_the_session_inputs(tmp_path, monkeypatch, target):
    sid, directory = make_session(tmp_path)
    before = (directory / target).read_bytes()

    def must_not_run(*args, **kwargs):
        raise AssertionError("the transcription started")

    monkeypatch.setattr(reprocess, "transcribe_file", must_not_run)
    with pytest.raises(ReprocessError, match="input of the reprocess"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=directory / target,
            overwrite=True,
        )
    assert (directory / target).read_bytes() == before


def test_words_to_events_fills_missing_speaker_labels_from_neighbours():
    lang = LanguageIdentifier(list(LANGS))
    words = [
        {"word": "one", "start": 0.1, "end": 0.2, "speaker": None},
        {"word": "two", "start": 0.2, "end": 0.3, "speaker": 1},
        {"word": "three", "start": 0.3, "end": 0.4, "speaker": None},
        {"word": "four", "start": 0.4, "end": 0.5, "speaker": 1},
    ]
    speakers, segments = words_to_events(words, "monitor:m", 0.0, lang)
    assert len(speakers) == 1
    assert len(segments) == 1
    assert segments[0]["text"] == "one two three four"


def test_reprocess_session_works_with_readonly_session_dir_and_writable_output(
    tmp_path, monkeypatch
):
    sid, directory = make_session(tmp_path / "ro")
    out_dir = tmp_path / "writable"
    out_dir.mkdir()
    output = out_dir / "out.jsonl"
    words = [{"word": "hello", "start": 0.1, "end": 0.3, "speaker": 1}]
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result(words))
    directory.chmod(0o555)
    try:
        summary = reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            output=output,
            languages=LANGS,
        )
        assert summary["segments"] == 1
        assert output.is_file()
    finally:
        directory.chmod(0o755)


def test_reprocess_session_validates_diarizer_before_converting_audio(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path)

    def must_not_run(*args, **kwargs):
        raise AssertionError("conversion started before diarizer validation")

    monkeypatch.setattr(reprocess, "pcm_to_wav", must_not_run)
    with pytest.raises(ReprocessError, match="unknown diarizer"):
        reprocess_session(
            directory, binary="b", asr_model="m", diar_model="d", diarizer="bad", languages=LANGS
        )


@pytest.mark.parametrize(
    "flags",
    [
        ["--min-speakers", "0"],
        ["--max-speakers", "-2"],
        ["--min-speakers", "5", "--max-speakers", "2"],
    ],
)
def test_cli_reprocess_rejects_invalid_speaker_bounds(capsys, tmp_path, monkeypatch, flags):
    sid, _ = make_session(tmp_path / "data")

    def must_not_run(*args, **kwargs):
        raise AssertionError("reprocess started with invalid speaker bounds")

    monkeypatch.setattr(reprocess, "reprocess_session", must_not_run)
    code = cli.main(
        ["reprocess", sid, "--diarizer", "pyannote", "--nemo-speech", "/bin/true", *flags]
    )
    _, err = capsys.readouterr()
    assert code == cli.EXIT_USAGE and "reprocess:" in err


def test_reprocess_session_copies_session_event_and_respects_single_mode(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path, files=("mic-001", "mic-002", "mon-001"))
    # Rewrite log with session event recording mic as single-speaker and mon as diarize.
    events = [
        {
            "type": "session",
            "state": "started",
            "started_at": 1000.0,
            "target_lang": "en",
            "sources": [
                {"key": "microphone:mic", "description": "Desk Mic", "mode": "single"},
                {"key": "monitor:mon", "description": "Monitor of Speakers", "mode": "diarize"},
            ],
        },
        {
            "type": "audio_file",
            "source_key": "microphone:mic",
            "path": "audio/mic-001.pcm",
            "start": 0.0,
            "sample_rate": 16000,
            "format": "s16le",
        },
        {
            "type": "audio_file",
            "source_key": "microphone:mic",
            "path": "audio/mic-002.pcm",
            "start": 5.0,
            "sample_rate": 16000,
            "format": "s16le",
        },
        {
            "type": "audio_file",
            "source_key": "monitor:mon",
            "path": "audio/mon-001.pcm",
            "start": 1.0,
            "sample_rate": 16000,
            "format": "s16le",
        },
        {
            "type": "session",
            "state": "stopped",
            "started_at": 1000.0,
            "target_lang": "en",
            "ended_at": 1020.0,
        },
    ]
    (directory / LOG_NAME).write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )

    diar_models_seen = []

    def transcribe(binary, wav, asr_model, diar_model, out_json):
        diar_models_seen.append(diar_model)
        return {"words": [{"word": "hello", "start": 0.1, "end": 0.3, "speaker": 1}]}

    monkeypatch.setattr(reprocess, "transcribe_file", transcribe)
    reprocess_session(directory, binary="b", asr_model="m", diar_model="d.gguf", languages=LANGS)
    # Single-speaker mic files skip diarization; monitor file uses diar_model.
    assert diar_models_seen == [None, None, "d.gguf"]
    out = list(read_events(directory / "reprocessed.jsonl"))
    t = Transcript()
    for e in out:
        t.apply(e)
    assert t.session is not None and t.session["state"] == "stopped"
    assert len(t.session["sources"]) == 2
    assert t.snapshot()[0]["type"] == "session"
    # Single-speaker mic gets one Speaker (#r0) labelled with its saved description across files.
    assert t.speakers["microphone:mic#r0"]["label"] == "Desk Mic"
    assert [s["speaker_id"] for s in t.segments if s["source_key"] == "microphone:mic"] == [
        "microphone:mic#r0",
        "microphone:mic#r0",
    ]
    assert "monitor:mon#r1" in t.speakers


def test_reprocess_session_loads_pyannote_pipeline_once_and_unlinks_temp_wavs(
    tmp_path, monkeypatch
):
    sid, directory = make_session(tmp_path, files=("a", "b", "c"))
    loads = 0
    wavs_at_step = []

    class FakeTrack:
        def __init__(self, start, end):
            self.start, self.end = start, end

    class FakeAnn:
        def itertracks(self, yield_label=True):
            return [(FakeTrack(0.0, 1.0), None, "SPEAKER_00")]

    class FakeOut:
        speaker_diarization = FakeAnn()

    def fake_pipe(wav_path, **kwargs):
        wav = Path(wav_path)
        wavs_at_step.append(len(list(wav.parent.glob("*.wav"))))
        return FakeOut()

    def load_once():
        nonlocal loads
        loads += 1
        return fake_pipe

    monkeypatch.setattr(reprocess, "load_pyannote_pipeline", load_once)
    monkeypatch.setattr(
        reprocess,
        "transcribe_file",
        fake_transcribe_result([{"word": "hi", "start": 0.1, "end": 0.2}]),
    )
    summary = reprocess_session(
        directory, binary="b", asr_model="m", diar_model="d", diarizer="pyannote", languages=LANGS
    )
    assert summary["files"] == 3
    assert loads == 1
    assert wavs_at_step == [1, 1, 1]  # previous temp WAVs were deleted before creating the next


def test_label_words_with_turns_matches_bruteforce_reference_on_random_inputs():
    import random

    def brute_force(words, turns):
        out = []
        for w in words:
            start, end = w.get("start") or 0.0, w.get("end") or 0.0
            best, best_overlap = None, 0.0
            for t_start, t_end, label in turns:
                overlap = min(end, t_end) - max(start, t_start)
                if overlap > best_overlap:
                    best, best_overlap = label, overlap
            if best is None and turns:
                best = min(turns, key=lambda t: max(t[0] - end, start - t[1]))[2]
            out.append({**w, "speaker": best})
        return out

    rng = random.Random(42)
    for _ in range(200):
        n_turns = rng.randint(0, 20)
        turns = []
        for idx in range(n_turns):
            s = round(rng.uniform(0, 30), 2)
            dur = 0.0 if rng.random() < 0.1 else round(rng.uniform(0.05, 5.0), 2)
            turns.append((s, round(s + dur, 2), f"S{idx % 5}"))
        words = []
        for idx in range(rng.randint(1, 30)):
            s = round(rng.uniform(-1, 35), 2)
            dur = 0.0 if rng.random() < 0.15 else round(rng.uniform(0.05, 2.0), 2)
            words.append({"word": f"w{idx}", "start": s, "end": round(s + dur, 2)})
        assert label_words_with_turns(words, turns) == brute_force(words, turns)


def test_load_audio_files_rejects_path_traversal_and_bad_sample_rate(tmp_path):
    secret = tmp_path / "secret.pcm"
    make_pcm(secret)
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    for bad_path in ("../secret.pcm", str(secret), "", "   "):
        (session_dir / LOG_NAME).write_text(
            json.dumps({"type": "audio_file", "source_key": "m", "path": bad_path, "start": 0.0})
            + "\n",
            encoding="utf-8",
        )
        with pytest.raises(ReprocessError, match="invalid audio_file path"):
            load_audio_files(session_dir)

    audio_dir = session_dir / "audio"
    audio_dir.mkdir()
    make_pcm(audio_dir / "m.pcm")
    for bad_rate in (0, -16000, True, "16000"):
        (session_dir / LOG_NAME).write_text(
            json.dumps(
                {
                    "type": "audio_file",
                    "source_key": "m",
                    "path": "audio/m.pcm",
                    "start": 0.0,
                    "sample_rate": bad_rate,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with pytest.raises(ReprocessError, match="invalid sample_rate"):
            load_audio_files(session_dir)


def test_reprocess_session_rejects_directory_output_before_converting(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path)
    out_dir = tmp_path / "already_a_dir"
    out_dir.mkdir()

    def must_not_run(*args, **kwargs):
        raise AssertionError("conversion started before output path check")

    monkeypatch.setattr(reprocess, "pcm_to_wav", must_not_run)
    with pytest.raises(ReprocessError, match="is a directory"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            output=out_dir,
            overwrite=True,
            languages=LANGS,
        )


def test_transcribe_file_rejects_non_dict_json(tmp_path, monkeypatch):
    import subprocess

    out_json = tmp_path / "out.json"
    out_json.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
    )
    with pytest.raises(ReprocessError, match="expected a JSON object"):
        reprocess.transcribe_file("nemo-speech", tmp_path / "a.wav", "m", None, out_json)


def test_reprocess_session_never_writes_over_an_empty_input_pcm(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path, files=("a", "b"))
    empty_pcm = directory / "audio" / "a.pcm"
    empty_pcm.write_bytes(b"")

    def must_not_run(*args, **kwargs):
        raise AssertionError("the transcription started")

    monkeypatch.setattr(reprocess, "transcribe_file", must_not_run)
    with pytest.raises(ReprocessError, match="input of the reprocess"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=empty_pcm,
            overwrite=True,
        )
    assert empty_pcm.read_bytes() == b""

    # Symlink and relative path pointing at the empty input PCM are rejected too.
    link = tmp_path / "out-link.jsonl"
    link.symlink_to(empty_pcm)
    with pytest.raises(ReprocessError, match="input of the reprocess"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=link,
            overwrite=True,
        )
    monkeypatch.chdir(directory)
    with pytest.raises(ReprocessError, match="input of the reprocess"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=Path("audio/a.pcm"),
            overwrite=True,
        )
    assert empty_pcm.read_bytes() == b""

    # Even when all audio files are empty, targeting an empty input is still rejected as an input.
    (directory / "audio" / "b.pcm").write_bytes(b"")
    with pytest.raises(ReprocessError, match="input of the reprocess"):
        reprocess_session(
            directory,
            binary="b",
            asr_model="m",
            diar_model="d",
            languages=LANGS,
            output=empty_pcm,
            overwrite=True,
        )


def test_resolve_model_prefers_converted_v030_asr_gguf(tmp_path):
    models_dir = tmp_path / "endpoint" / "models"
    models_dir.mkdir(parents=True)
    old = models_dir / "nemotron-3.5-asr-streaming-0.6b.q8_0.gguf"
    old.write_bytes(b"GGUF")
    assert reprocess.resolve_model(None, tmp_path, reprocess.ASR_MODEL_FILENAMES, "hf/asr") == str(
        old
    )
    converted = models_dir / "nemotron-3.5-asr-streaming-0.6b.v0.3.0.q8_0.gguf"
    converted.write_bytes(b"GGUF")
    assert reprocess.resolve_model(None, tmp_path, reprocess.ASR_MODEL_FILENAMES, "hf/asr") == str(
        converted
    )


def test_sherpa_install_hint_and_missing_models(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    with pytest.raises(ReprocessError) as e:
        reprocess.load_sherpa_diarizer(tmp_path / "seg.onnx", tmp_path / "emb.onnx")
    assert "uv tool install './backend[sherpa]'" in str(e.value)

    with pytest.raises(ReprocessError, match="--sherpa-seg-model"):
        reprocess.resolve_sherpa_models(None, None, tmp_path)

    seg = tmp_path / "seg.onnx"
    seg.write_bytes(b"onnx")
    with pytest.raises(ReprocessError, match="--sherpa-emb-model"):
        reprocess.resolve_sherpa_models(seg, None, tmp_path)


def test_run_sherpa_reads_wav_and_checks_sample_rate(tmp_path):
    class FakeSeg:
        def __init__(self, start, end, speaker):
            self.start, self.end, self.speaker = start, end, speaker

    class FakeDiarizer:
        sample_rate = 16000

        def __init__(self):
            self.seen_len = 0

        def process(self, samples):
            self.seen_len = len(samples)
            return [FakeSeg(0.0, 0.25, 0), FakeSeg(0.25, 0.5, 2)]

    pcm = tmp_path / "a.pcm"
    make_pcm(pcm, seconds=0.5, rate=16000)
    wav = tmp_path / "a.wav"
    pcm_to_wav(pcm, wav, 16000)
    diar = FakeDiarizer()
    turns = reprocess._run_sherpa(diar, wav)
    assert diar.seen_len == 8000
    assert turns == [(0.0, 0.25, "SPEAKER_00"), (0.25, 0.5, "SPEAKER_02")]

    wav8k = tmp_path / "a8k.wav"
    pcm_to_wav(pcm, wav8k, 8000)
    with pytest.raises(ReprocessError, match="sample rate mismatch"):
        reprocess._run_sherpa(diar, wav8k)


def test_reprocess_session_sherpa_loads_once_and_labels_words(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path, files=("a", "b", "c"))
    seg_model = tmp_path / "seg.onnx"
    emb_model = tmp_path / "emb.onnx"
    seg_model.write_bytes(b"seg")
    emb_model.write_bytes(b"emb")

    load_calls: list[dict] = []

    class FakeSeg:
        def __init__(self, start, end, speaker):
            self.start, self.end, self.speaker = start, end, speaker

    class FakeDiarizer:
        sample_rate = 16000

        def process(self, _samples):
            return [FakeSeg(0.0, 0.4, 0), FakeSeg(0.4, 1.0, 1)]

    def fake_load(seg, emb, *, provider="cpu", num_clusters=-1, threshold=0.5):
        load_calls.append(
            {
                "seg": seg,
                "emb": emb,
                "provider": provider,
                "num_clusters": num_clusters,
                "threshold": threshold,
            }
        )
        return FakeDiarizer()

    words = [
        {"word": "bonjour", "start": 0.1, "end": 0.35},
        {"word": "hello", "start": 0.5, "end": 0.8},
    ]
    monkeypatch.setattr(reprocess, "load_sherpa_diarizer", fake_load)
    monkeypatch.setattr(reprocess, "transcribe_file", fake_transcribe_result(words))

    summary = reprocess_session(
        directory,
        binary="b",
        asr_model="m",
        diar_model="d",
        diarizer="sherpa-onnx",
        num_speakers=4,
        sherpa_seg_model=seg_model,
        sherpa_emb_model=emb_model,
        sherpa_provider="vulkan",
        sherpa_threshold=0.65,
        languages=LANGS,
    )
    assert len(load_calls) == 1
    assert load_calls[0] == {
        "seg": seg_model,
        "emb": emb_model,
        "provider": "vulkan",
        "num_clusters": 4,
        "threshold": 0.65,
    }
    assert summary["files"] == 3 and summary["speakers"] == 6 and summary["segments"] == 6
    out = list(read_events(directory / "reprocessed.jsonl"))
    assert out[0]["diarizer"] == "sherpa-onnx"


def _make_fake_transcribe_server(response_factory):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests_seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            requests_seen.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "authorization": self.headers.get("Authorization"),
                    "body": raw,
                }
            )
            status, payload = response_factory(self.path, raw)
            body = json.dumps(payload).encode() if isinstance(payload, (dict, list)) else payload
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", requests_seen


def test_reprocess_session_endpoint_word_level_prompt_and_auth(tmp_path):
    sid, directory = make_session(tmp_path, files=("a",))

    def respond(_path, _raw):
        return (
            200,
            {
                "words": [
                    {"word": "bonjour", "start": 0.1, "end": 0.3, "speaker": 0},
                    {"word": "à", "start": 0.3, "end": 0.4, "speaker": 0},
                    {"word": "tous", "start": 0.4, "end": 0.6, "speaker": 0},
                ]
            },
        )

    srv, url, seen = _make_fake_transcribe_server(respond)
    try:
        summary = reprocess_session(
            directory,
            endpoint=url,
            asr_model="Nemotron-3.5-Transcribe-30B-A4B",
            prompt="PipeWire, Sortformer",
            api_key="tok-123",
            languages=LANGS,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert summary["segments"] == 1 and summary["speakers"] == 1
    assert len(seen) == 1
    assert seen[0]["path"] == "/v1/audio/transcriptions"
    assert seen[0]["authorization"] == "Bearer tok-123"
    body = seen[0]["body"]
    assert b'name="response_format"\r\n\r\nverbose_json' in body
    assert b'name="timestamp_granularities[]"\r\n\r\nword' in body
    assert b'name="diarization"\r\n\r\ntrue' in body
    assert b'name="model"\r\n\r\nNemotron-3.5-Transcribe-30B-A4B' in body
    assert b'name="prompt"\r\n\r\nPipeWire, Sortformer' in body
    assert b"RIFF" in body  # WAV payload uploaded

    events = list(read_events(directory / "reprocessed.jsonl"))
    assert events[0]["endpoint"] == url
    assert events[0]["asr_model"] == "Nemotron-3.5-Transcribe-30B-A4B"


def test_reprocess_session_endpoint_segment_only_and_hybrid_sherpa(tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path, files=("a", "b"))

    def respond_moss(_path, _raw):
        return (
            200,
            {
                "segments": [
                    {
                        "start": 0.0,
                        "end": 1.0,
                        "text": "Bonjour à tous dans cette réunion",
                        "speaker": "S1",
                    },
                    {
                        "start": 1.1,
                        "end": 2.0,
                        "text": "Hello everyone welcome to the meeting",
                        "speaker": "S2",
                    },
                ]
            },
        )

    srv, url, seen = _make_fake_transcribe_server(respond_moss)
    try:
        summary = reprocess_session(
            directory,
            endpoint=url,
            asr_model="OpenMOSS-Team/MOSS-Transcribe-Diarize",
            languages=LANGS,
        )
        assert summary["segments"] == 4 and summary["speakers"] == 4
        t = Transcript()
        for e in read_events(directory / "reprocessed.jsonl"):
            t.apply(e)
        assert [s["text"] for s in t.segments[:2]] == [
            "Bonjour à tous dans cette réunion",
            "Hello everyone welcome to the meeting",
        ]
        assert [s["lang"] for s in t.segments[:2]] == ["fr", "en"]
        assert all(s["words"] == [] for s in t.segments)

        # Hybrid mode: remote ASR (diarization=false) + local sherpa-onnx diarizer.
        seen.clear()
        out2 = directory / "hybrid.jsonl"
        monkeypatch.setattr(
            reprocess,
            "sherpa_turns",
            lambda wav, seg, emb, **kw: [(0.0, 2.5, "SPEAKER_00")],
        )
        summary2 = reprocess_session(
            directory,
            endpoint=url,
            diarizer="sherpa-onnx",
            output=out2,
            languages=LANGS,
        )
        assert summary2["speakers"] == 2  # one merged speaker per file from sherpa turns
        assert all(b'name="diarization"\r\n\r\nfalse' in req["body"] for req in seen)
    finally:
        srv.shutdown()
        srv.server_close()


def test_result_to_events_nested_words_and_plain_text():
    lang = LanguageIdentifier(list(LANGS))
    nested = {
        "segments": [
            {
                "start": 0.0,
                "end": 0.9,
                "text": "bonjour à tous",
                "speaker": "S1",
                "words": [
                    {"word": "bonjour", "start": 0.0, "end": 0.3},
                    {"word": "à", "start": 0.3, "end": 0.5},
                    {"word": "tous", "start": 0.5, "end": 0.9},
                ],
            }
        ]
    }
    spks, segs = reprocess.result_to_events(nested, "m", 2.0, lang)
    assert len(spks) == 1 and len(segs) == 1
    assert segs[0]["start"] == 2.0 and len(segs[0]["words"]) == 3

    plain = {"text": "Hello my dear friends", "duration": 1.5}
    spks2, segs2 = reprocess.result_to_events(plain, "m", 1.0, lang)
    assert len(spks2) == 1 and segs2[0]["start"] == 1.0 and segs2[0]["end"] == 2.5
    assert segs2[0]["text"] == "Hello my dear friends" and segs2[0]["lang"] == "en"


def test_reprocess_session_endpoint_errors_and_force_diarize(tmp_path):
    sid, directory = make_session(tmp_path, files=("mic-001",))
    # Write session event with single-speaker mic source.
    events = [
        {
            "type": "session",
            "state": "started",
            "started_at": 1000.0,
            "target_lang": "en",
            "sources": [{"key": "microphone:mic-001", "description": "Desk Mic", "mode": "single"}],
        },
        {
            "type": "audio_file",
            "source_key": "microphone:mic-001",
            "path": "audio/mic-001.pcm",
            "start": 0.0,
            "sample_rate": 16000,
            "format": "s16le",
        },
    ]
    (directory / LOG_NAME).write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )

    with pytest.raises(ReprocessError, match="http:// or https://"):
        reprocess_session(directory, endpoint="ws://127.0.0.1:8080", languages=LANGS)

    srv_err, url_err, _ = _make_fake_transcribe_server(lambda _p, _b: (500, {"error": "boom"}))
    try:
        with pytest.raises(ReprocessError, match="HTTP 500"):
            reprocess_session(directory, endpoint=url_err, languages=LANGS)
    finally:
        srv_err.shutdown()
        srv_err.server_close()

    srv_ok, url_ok, seen = _make_fake_transcribe_server(
        lambda _p, _b: (
            200,
            {
                "words": [
                    {"word": "one", "start": 0.1, "end": 0.2, "speaker": 0},
                    {"word": "two", "start": 0.3, "end": 0.4, "speaker": 1},
                ]
            },
        )
    )
    try:
        summary = reprocess_session(directory, endpoint=url_ok, force_diarize=True, languages=LANGS)
        assert summary["speakers"] == 2
        assert b'name="diarization"\r\n\r\ntrue' in seen[0]["body"]
    finally:
        srv_ok.shutdown()
        srv_ok.server_close()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--nemo-speech", "/bin/true", "--num-speakers", "3"], "--num-speakers"),
        (
            [
                "--diarizer",
                "pyannote",
                "--nemo-speech",
                "/bin/true",
                "--num-speakers",
                "2",
                "--min-speakers",
                "1",
            ],
            "cannot be combined",
        ),
        (["--nemo-speech", "/bin/true", "--sherpa-provider", "cpu"], "--diarizer sherpa-onnx"),
        (["--nemo-speech", "/bin/true", "--sherpa-threshold", "0.4"], "--diarizer sherpa-onnx"),
        (
            ["--diarizer", "sherpa-onnx", "--nemo-speech", "/bin/true", "--sherpa-threshold", "0"],
            "positive number",
        ),
        (["--nemo-speech", "/bin/true", "--prompt", "terms"], "--prompt requires --endpoint"),
        (["--nemo-speech", "/bin/true", "--api-key", "k"], "--api-key requires --endpoint"),
        (
            ["--endpoint", "http://127.0.0.1:8080", "--nemo-speech", "/bin/true"],
            "--nemo-speech cannot be combined",
        ),
        (
            ["--endpoint", "http://127.0.0.1:8080", "--diar-model", "d.gguf"],
            "--diar-model cannot be combined",
        ),
    ],
)
def test_cli_reprocess_flag_validation(capsys, tmp_path, monkeypatch, argv, expected):
    sid, _ = make_session(tmp_path / "data")
    monkeypatch.setattr(
        reprocess, "reprocess_session", lambda *a, **kw: (_ for _ in ()).throw(AssertionError())
    )
    code = cli.main(["reprocess", sid, *argv])
    _, err = capsys.readouterr()
    assert code == cli.EXIT_USAGE and expected in err


def test_cli_reprocess_endpoint_forwards_env_api_key(capsys, tmp_path, monkeypatch):
    sid, directory = make_session(tmp_path / "data")
    seen: dict = {}

    def fake_run(session_dir, **kwargs):
        seen.update(kwargs)
        return {
            "output": session_dir / "reprocessed.jsonl",
            "files": 1,
            "seconds": 0.5,
            "segments": 1,
            "speakers": 1,
        }

    monkeypatch.setenv("RABBLEFISH_REPROCESS_API_KEY", "env-secret")
    monkeypatch.setattr(reprocess, "reprocess_session", fake_run)
    code = cli.main(
        [
            "reprocess",
            sid,
            "--endpoint",
            "http://gpu.lan:8000",
            "--asr-model",
            "OpenMOSS-Team/MOSS-Transcribe-Diarize",
            "--prompt",
            "PipeWire",
            "--force-diarize",
        ]
    )
    _, err = capsys.readouterr()
    assert code == 0 and "Wrote" in err
    assert seen["binary"] is None
    assert seen["endpoint"] == "http://gpu.lan:8000"
    assert seen["asr_model"] == "OpenMOSS-Team/MOSS-Transcribe-Diarize"
    assert seen["prompt"] == "PipeWire"
    assert seen["api_key"] == "env-secret"
    assert seen["force_diarize"] is True
