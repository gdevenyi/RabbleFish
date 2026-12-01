# Inference engine and model landscape

RabbleFish never links or runs inference runtimes in-process (ADR-0001). Every
model task runs behind an **Endpoint** or an offline command, which lets you
swap engines and models per hardware profile without changing the app.

This guide compares the inference stacks that fit RabbleFish's three workloads
(**live streaming ASR + diarization**, **live Translation**, and **offline
Reprocessed transcript**) across an Intel Arc / Vulkan laptop, a CPU-only
machine, and a remote NVIDIA CUDA workstation.

All recommended engines and models are Apache-2.0 / MIT / BSD / permissible
weights compatible with ADR-0001 (no GPL/AGPL code in RabbleFish).

---

## 1. Live streaming ASR and diarization

| Engine | Model(s) | Live WebSocket | Diarization | Hardware | Best fit |
| --- | --- | --- | --- | --- | --- |
| **NeMo-Speech.cpp v0.3.0** (default) | Nemotron 3.5 ASR Streaming 0.6B + Nemotron 3 Diarization (Sortformer) | Native `/v1/audio/transcriptions/realtime` | Native (up to 8 speakers/stream) | Vulkan (Intel Arc / AMD), CUDA (CC >= 7.5), CPU | **Default on laptop and remote GPU.** Single binary, no Python/PyTorch, lowest latency. |
| **vLLM** | Voxtral Mini 4B Realtime | OpenAI Realtime API | Separate diarizer | CUDA | High multilingual accuracy on a dedicated CUDA GPU when single-speaker or paired with offline reprocess. |
| **SGLang-Omni / vLLM** | Qwen3-ASR 0.6B / 1.7B | OpenAI-compatible audio APIs | Separate diarizer | CUDA | Broad 52-language coverage when live languages go beyond Nemotron's set. |

### Why NeMo-Speech.cpp stays the live default

For live Sessions on a laptop with an integrated GPU (such as Intel Arc via
Vulkan), **NeMo-Speech.cpp v0.3.0** remains the only Apache-2.0 single-binary
engine that streams cache-aware RNNT ASR and Sortformer diarization in parallel
with zero Python/PyTorch overhead.

**Important quality upgrade (`--convert-asr`):** NeMo-Speech.cpp v0.3.0 fixed a
Q8_0 quantization bug in cache-aware RNNT models by keeping 48 pointwise
convolution tensors in F16, preventing intermittent dropped speech. The
prebuilt GGUF published on Hugging Face (`2026-09-10`) predates that fix. Run:

```sh
scripts/setup-endpoint.sh --backend vulkan --convert-asr
```

This converts `nvidia/nemotron-3.5-asr-streaming-0.6b` locally with v0.3.0's
`convert_model.py` into `nemotron-3.5-asr-streaming-0.6b.v0.3.0.q8_0.gguf`,
sharing the temporary conversion environment with Riva-Translate.

---

## 2. Live Translation

RabbleFish supports two Translation APIs via `translation_api` (`auto`, `nemo`,
`openai`):

| Engine | Model(s) | Direct non-English pairs (`de -> fr`) | Context & glossary | Approx. VRAM/RAM (Q4/Q8) | Best fit |
| --- | --- | --- | --- | --- | --- |
| **NeMo-Speech.cpp** (`/v1/translations`) | Riva-Translate-4B-Instruct-v2 | No (English on one side) | No | ~4.4 GB (Q8_0) | Simplest single-server setup for `en <-> *` meetings. |
| **llama-server** (`llama.cpp`, `/v1/chat/completions`) | **Hy-MT3 1.8B** | Yes | Yes (`translation_context_segments`, `translation_glossary`) | ~1.2–2.0 GB | **Best local Vulkan laptop upgrade.** Fast, lightweight, fits beside ASR in iGPU memory. |
| **llama-server** (`llama.cpp`, `/v1/chat/completions`) | **TranslateGemma 4B** | Yes | Yes | ~2.6–4.4 GB | Strong European and multilingual prose quality; direct non-English pairs. |
| **llama-server** (`llama.cpp`, `/v1/chat/completions`) | **Tower+ 2B / 9B** | Yes | Yes | ~1.5–6.5 GB | Dedicated translation tuning with reliable glossary adherence. |
| **llama-server / vLLM** (`/v1/chat/completions`) | **Qwen3 4B / 8B** (instruct) | Yes | Yes | ~2.8–5.5 GB | Flexible domain adaptation when heavy technical terminology matters (`<think>` blocks stripped automatically). |

### Running `llama-server` alongside NeMo-Speech.cpp

1. Start `nemo-speech serve` without `--nmt.model.path` on port `8080` (use
   `scripts/setup-endpoint.sh --backend vulkan --no-translation` if you do not
   need Riva-Translate).
2. Start `llama-server` on port `8081` with a translation GGUF:

   ```sh
   llama-server \
     --model ~/models/hy-mt3-1.8b-q8_0.gguf \
     --host 127.0.0.1 --port 8081 \
     --ctx-size 4096 --jinja -ngl 99
   ```

3. Configure `~/.config/rabblefish/config.toml`:

   ```toml
   asr_endpoint_url = "ws://127.0.0.1:8080"
   translation_endpoint_url = "http://127.0.0.1:8081"
   translation_api = "auto"            # detects /v1/chat/completions automatically
   translation_context_segments = 3    # pass 3 prior segments as context
   translation_glossary = ["PipeWire", "Sortformer", "RabbleFish"]
   ```

When `translation_api = "auto"`, RabbleFish inspects `GET /v1/models` on
`translation_endpoint_url`. A model advertising `capability: "translation"` uses
NeMo's `/v1/translations`; a chat/LLM endpoint (such as `llama-server` or
`vLLM`) uses `/v1/chat/completions`, unlocks direct non-English pairs, and
injects recent-segment context and glossary terms.

---

## 3. Offline reprocessing (`rabblefish reprocess`)

Live streaming trades accuracy and long-range speaker consistency for low
latency. `rabblefish reprocess SESSION_ID` re-transcribes saved audio offline
into `reprocessed.jsonl` and now supports **local binaries**, **PyTorch-free
ONNX diarization**, and **remote HTTP transcription endpoints**.

### Diarization options

| Diarizer | Runtime | Speaker cap | Gated HF model? | Hints | Best fit |
| --- | --- | --- | --- | --- | --- |
| `sortformer` (default) | `nemo-speech` (local) or remote `--endpoint` (`diarization=true`) | 8/file locally (depends on server remotely) | No | None | Fast default; also delegates to native joint diarizers on `--endpoint`. |
| `sherpa-onnx` | ONNX Runtime (`cpu`, `cuda`, `vulkan`), **no PyTorch** | Unlimited | No (standard ONNX downloads) | `--num-speakers`, `--sherpa-threshold` | **Best local multi-speaker (>8 voices) diarizer** on laptops or light hosts without PyTorch. |
| `pyannote` | PyTorch (`cuda` / `cpu`) | Unlimited | Yes (`hf auth login`) | `--min-speakers`, `--max-speakers`, `--num-speakers` | Highest standalone offline diarization accuracy when PyTorch + CUDA are available. |

### Transcription backends for `reprocess`

| Backend | How to invoke | Output shape | Strengths |
| --- | --- | --- | --- |
| Local `nemo-speech` (`Nemotron 3.5 ASR 0.6B`) | `rabblefish reprocess <ID>` | Word-level timestamps | Fast (~50x RT on GPU), works offline, automatically picks locally converted `v0.3.0` GGUF if present. |
| Remote **NeMo-Speech.cpp** (`Nemotron-3.5-Transcribe-30B-A4B-GGUF`) | `rabblefish reprocess <ID> --endpoint http://gpu:8080` | Word-level + Sortformer (or hybrid `--diarizer sherpa-onnx`) | Sparse MoE ASR (30B total / 4B active): major WER improvement over 0.6B using the same GGUF ecosystem. |
| Remote **SGLang-Omni** (`OpenMOSS-Team/MOSS-Transcribe-Diarize`) | `rabblefish reprocess <ID> --endpoint http://gpu:8000 --asr-model OpenMOSS-Team/MOSS-Transcribe-Diarize` | Segment-level timestamps + native speakers | Joint ASR + diarization over long audio (up to 90 min context), no 8-speaker cap, strong overlap handling. |
| Remote **vLLM** (`Voxtral Transcribe 3` / `Granite Speech 4.1 Plus`) | `rabblefish reprocess <ID> --endpoint http://gpu:8000 --asr-model <model> --prompt "PipeWire, Sortformer"` | Word-level or segment-level | Top multilingual WER and domain vocabulary biasing via `--prompt`; pair with `--diarizer sherpa-onnx` when the model is ASR-only. |

> **Watching:** `VibeVoice-ASR` / `VibeASR.cpp` also targets long-context joint
> ASR + diarization in C++ and works with `rabblefish reprocess --endpoint` as
> soon as exposed behind an OpenAI `/v1/audio/transcriptions` facade.

---

## 4. Recommended setups by hardware

### Laptop with Intel Arc / AMD Vulkan iGPU (16–32 GB RAM)
- **Live ASR + diarization:** `NeMo-Speech.cpp v0.3.0` (`--backend vulkan --convert-asr --no-translation`)
- **Live Translation:** `llama-server` (`-ngl 99`, Vulkan) running `Hy-MT3 1.8B` (or `TranslateGemma 4B` if RAM allows)
- **Offline Reprocess (>8 speakers):** local `nemo-speech` + `--diarizer sherpa-onnx`

### Laptop + remote NVIDIA CUDA workstation (over SSH tunnel or WireGuard)
- **Live ASR + diarization:** `NeMo-Speech.cpp v0.3.0` (`--backend cuda --convert-asr`) on the CUDA box
- **Live Translation:** `llama-server` or `vLLM` serving `TranslateGemma 4B` / `Tower+ 9B` with `translation_context_segments = 3` and `translation_glossary`
- **Offline Reprocess:** `rabblefish reprocess <ID> --endpoint http://127.0.0.1:8080` against `Nemotron-3.5-Transcribe-30B-A4B-GGUF`, `MOSS-Transcribe-Diarize` (`SGLang-Omni`), or `Voxtral Transcribe 3` (`vLLM`)

### CPU-only host
- **Live ASR:** `NeMo-Speech.cpp v0.3.0` (`--backend cpu --convert-asr --no-translation`, use 1 Source at a time)
- **Live Translation:** `llama-server` with a small Q4_K_M `Hy-MT3 1.8B` model
- **Offline Reprocess:** local `nemo-speech` + `--diarizer sherpa-onnx --sherpa-provider cpu`

---

## 5. Benchmarking on your own hardware

Use `scripts/benchmark-endpoints.py` to measure latency, real-time factor
(RTF), and translation speed directly against running endpoints:

```sh
# 1. Measure live streaming ASR TTFT and RTF on a 16 kHz mono WAV
uv run --project backend python scripts/benchmark-endpoints.py asr-realtime sample.wav \
  --url ws://127.0.0.1:8080

# 2. Measure offline batch transcription (NeMo-Speech.cpp, SGLang-Omni, or vLLM)
python3 scripts/benchmark-endpoints.py asr-batch sample.wav \
  --url http://127.0.0.1:8080

# 3. Compare NeMo /v1/translations vs llama-server /v1/chat/completions
python3 scripts/benchmark-endpoints.py translate --url http://127.0.0.1:8080 --runs 2
python3 scripts/benchmark-endpoints.py translate --url http://127.0.0.1:8081 --context 3 --runs 2
```

Add `--json` to any subcommand for machine-readable output when comparing
quantizations, backends, or models side by side.
