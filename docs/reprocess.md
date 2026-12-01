# Reprocessing a saved Session

`rabblefish reprocess SESSION_ID` re-transcribes the audio that a Session saved with
**Save audio** (`docs/endpoint.md`, issue #29). It runs the ASR and the diarization
offline, with full context, and writes the result to
`<session dir>/reprocessed.jsonl`. The live log `events.jsonl` is never touched.

Offline transcription recovers what live streaming truncates or drops: on a saved call
of 43 minutes, the reprocess produced the same number of words as the live pass but with
whole sentences where the live segments were cut. Both `sherpa-onnx` and `pyannote`
diarizers (as well as remote joint ASR+diarization endpoints) remove Sortformer's
8-speaker cap per file.

```sh
rabblefish sessions list                       # find the ID
rabblefish reprocess 2026-10-30T10-30-10       # writes <session>/reprocessed.jsonl
```

By default, a reprocess runs the local `nemo-speech` binary of the endpoint
installation, on the machine that holds the Session directory (no running endpoint
needed). On a mid-range GPU it runs at roughly 50× real time; a Session of one hour
takes a few minutes. `--nemo-speech`, `--asr-model` and `--diar-model` override the
binary and the models (the defaults prefer a locally converted
`nemotron-3.5-asr-streaming-0.6b.v0.3.0.q8_0.gguf` from `--convert-asr`, then the
downloaded GGUFs; without them, Hugging Face IDs are used and downloaded on first use).

Pass `--endpoint URL` to offload transcription to a remote OpenAI-compatible HTTP
server instead of running the local `nemo-speech` binary (see below).

## The three diarizers

| | `--diarizer sortformer` (default) | `--diarizer sherpa-onnx` | `--diarizer pyannote` |
| --- | --- | --- | --- |
| Model | `nvidia/Nemotron-3-Diarization` (locally) or the remote `--endpoint` diarizer | ONNX segmentation (`sherpa-onnx-pyannote-segmentation-3-0`) + speaker embedding (`3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx`) | [pyannote/speaker-diarization-community-1](https://huggingface.co/pyannote/speaker-diarization-community-1) |
| Speakers | at most 8 per file locally (depends on server with `--endpoint`) | no cap | no cap |
| Runtime | `nemo-speech` binary (or remote server) | ONNX Runtime (`cpu`, `cuda`, `vulkan`) — **no PyTorch** | PyTorch (`cuda` / `cpu`) |
| Install | nothing (the endpoint has the model) | optional extra: `uv tool install './backend[sherpa]'` | optional extra: `uv tool install './backend[pyannote]'` (pulls in PyTorch; add `--torch-backend cpu` without NVIDIA GPU) |
| Access | none | public ONNX model downloads (no HF gate) | gated model: accept on Hugging Face and run `hf auth login` |
| Hints | none | `--num-speakers`, `--sherpa-threshold`, `--sherpa-provider` | `--min-speakers`, `--max-speakers`, `--num-speakers` |

All three label the words (or segments, for segment-only endpoints) of the new
transcription and group them into Segments like the live pipeline does. With
`sherpa-onnx` or `pyannote`, a word outside all speaker turns gets the label of the
nearest turn.

### Setting up `sherpa-onnx` models

Install the optional extra:

```sh
uv tool install './backend[sherpa]'
```

Place the two ONNX files under `~/.local/share/rabblefish/endpoint/models/sherpa-onnx/`
(or pass `--sherpa-seg-model` and `--sherpa-emb-model` explicitly):

- `sherpa-onnx-pyannote-segmentation-3-0/model.onnx`
- `3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx`

```sh
rabblefish reprocess 2026-10-30T10-30-10 \
  --diarizer sherpa-onnx \
  --sherpa-provider cpu \
  --num-speakers 4
```

Omit `--num-speakers` to cluster automatically (tune sensitivity with
`--sherpa-threshold`, default `0.5`).

## Remote HTTP reprocessing (`--endpoint`)

Pass `--endpoint URL` to send each saved audio file to any OpenAI-compatible
`POST /v1/audio/transcriptions` server (`response_format=verbose_json`,
`timestamp_granularities[]=word`). Both word-level responses (`words`) and
segment-level responses (`segments`, e.g. joint ASR + diarization models without word
timestamps) are supported.

Examples (see `docs/inference-landscape.md` for full tradeoffs):

```sh
# 1. Remote NeMo-Speech.cpp serving Nemotron-3.5-Transcribe-30B-A4B-GGUF
rabblefish reprocess 2026-10-30T10-30-10 \
  --endpoint http://gpu-host:8080

# 2. SGLang-Omni serving OpenMOSS-Team/MOSS-Transcribe-Diarize (joint ASR + diarization)
rabblefish reprocess 2026-10-30T10-30-10 \
  --endpoint http://gpu-host:8000 \
  --asr-model OpenMOSS-Team/MOSS-Transcribe-Diarize

# 3. vLLM serving Voxtral Transcribe 3 / Granite Speech 4.1 + vocabulary prompt + local sherpa-onnx diarization
rabblefish reprocess 2026-10-30T10-30-10 \
  --endpoint http://gpu-host:8000 \
  --asr-model mistralai/Voxtral-Transcribe-3 \
  --prompt "PipeWire, Sortformer, RabbleFish" \
  --diarizer sherpa-onnx
```

Additional flags:

- `--api-key KEY` (or environment variable `RABBLEFISH_REPROCESS_API_KEY`): sends an
  `Authorization: Bearer <KEY>` header to `--endpoint`.
- `--prompt TEXT`: passes a domain/vocabulary bias prompt to `--endpoint`.
- `--force-diarize`: runs diarization on all saved audio files, even Sources originally
  recorded in `single` speaker mode (by default, `single` Sources skip diarization and
  keep one Speaker labeled with the Source description).

An empty audio file is skipped with a warning.

## What the output is

`reprocessed.jsonl` is an event log in the same schema as `events.jsonl`, with three
differences:

- a `reprocess` event first (model, diarizer, file count) and one at the end
  (`state: "finished"`),
- the Speaker and Segment IDs carry an `r` (`<source>#r1`, `<source>/r1`), so they
  never collide with the live ones or with each other: the numbers of a Source continue
  across its audio files,
- it is a separate file. `rabblefish export` reads the live log; to build a Transcript
  from the reprocess, apply its events:

```python
from rabblefish.store import read_events
from rabblefish.transcript import Transcript

t = Transcript()
for event in read_events(session_dir / "reprocessed.jsonl"):
    t.apply(event)
```

Renames and speaker merges recorded during the live Session do not carry over: they
refer to live IDs. Speaker labels of a reprocess are per audio file, like the live
labels are per connection; the same two persons in two files get two Speakers, and a
consumer merges them by ID as the UI does.
