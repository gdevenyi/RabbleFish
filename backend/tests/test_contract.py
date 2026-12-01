"""Cross-language contract checks between backend, frontend, and helper scripts."""

import json
import re
import subprocess
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import rabblefish
from rabblefish.export import FOLD_AFTER_S
from rabblefish.translation import DEFAULT_TARGET_LANGUAGE, TARGET_LANGUAGES

ROOT = Path(__file__).resolve().parents[2]


def test_target_languages_match_between_backend_and_frontend():
    ts = (ROOT / "frontend" / "src" / "languages.ts").read_text(encoding="utf-8")
    frontend_codes = re.findall(r"code:\s*'([^']+)'", ts)
    assert len(frontend_codes) == len(set(frontend_codes))
    assert set(frontend_codes) == set(TARGET_LANGUAGES)
    m = re.search(r"DEFAULT_TARGET_LANGUAGE\s*=\s*'([^']+)'", ts)
    assert m is not None and m.group(1) == DEFAULT_TARGET_LANGUAGE


def test_fold_after_s_matches_between_backend_and_frontend():
    ts = (ROOT / "frontend" / "src" / "timeline" / "timeScale.ts").read_text(encoding="utf-8")
    m = re.search(r"export const FOLD_AFTER_S\s*=\s*(\d+(?:\.\d+)?)", ts)
    assert m is not None
    assert float(m.group(1)) == FOLD_AFTER_S


def test_versions_match_across_package_manifests_and_runtime():
    pyproject = tomllib.loads((ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    frontend_pkg = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert rabblefish.__version__ == pyproject["project"]["version"]
    assert frontend_pkg["version"] == pyproject["project"]["version"]


def test_setup_endpoint_script_validation_json_parsing_416_and_ampersand(tmp_path):
    script_path = ROOT / "scripts" / "setup-endpoint.sh"
    for bad_host in ('127.0.0.1" EVIL=1', "--evil", "-x"):
        r = subprocess.run(
            ["bash", str(script_path), "--backend", "cpu", "--host", bad_host],
            capture_output=True,
            text=True,
        )
        assert r.returncode != 0 and "--host must be" in r.stderr

    r2 = subprocess.run(
        ["bash", str(script_path), "--backend", "cpu", "--prefix", '/tmp/a"b'],
        capture_output=True,
        text=True,
    )
    assert r2.returncode != 0 and "prefix must not" in r2.stderr

    r3 = subprocess.run(
        ["bash", str(script_path), "--backend", "cpu", "--prefix="],
        capture_output=True,
        text=True,
    )
    assert r3.returncode != 0 and "--prefix must not be empty" in r3.stderr

    # Verify hf_file_info (pretty-printed JSON, path before lfs), fetch HTTP 416 retry,
    # and patsub_replacement disabled for '&' in unit_prefix.
    oid = "a" * 64
    calls: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("Range")))
            if self.path == "/api/models/org/repo/tree/main":
                data = json.dumps(
                    [
                        {"path": "m.gguf", "lfs": {"size": 42, "oid": oid}},
                        {"path": "bad_oid.gguf", "lfs": {"size": 99, "oid": "z" * 64}},
                        {"path": "bool_size.gguf", "size": True},
                    ],
                    indent=2,
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif self.path == "/file.bin":
                if self.headers.get("Range"):
                    self.send_response(416)
                    self.end_headers()
                else:
                    data = b"HELLO_WORLD"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def do_HEAD(self):
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # Strip the final 5 top-level execution lines to exercise helper functions directly.
        body = "\n".join(script_path.read_text(encoding="utf-8").splitlines()[:-5])
        (tmp_path / "out.bin.part").write_bytes(b"X" * 100)
        harness = f"""
{body}
curl() {{
    local args=()
    for a in "$@"; do
        args+=("${{a//https:\\/\\/huggingface.co/{base}}}")
    done
    command curl "${{args[@]}}"
}}
echo "INFO:$(hf_file_info org/repo m.gguf)"
echo "BADOID:$(hf_file_info org/repo bad_oid.gguf)"
echo "BOOLSZ:$(hf_file_info org/repo bool_size.gguf)"
fetch "{base}/file.bin" "{tmp_path}/out.bin"
echo "DATA:$(cat "{tmp_path}/out.bin")"
default_prefix="%h/.local/share/rabblefish/endpoint"
unit_prefix="/opt/a&b/endpoint"
tpl="EnvironmentFile=%h/.local/share/rabblefish/endpoint/endpoint.env"
echo "SUB:${{tpl//"$default_prefix"/$unit_prefix}}"
"""
        harness_path = tmp_path / "harness.sh"
        harness_path.write_text(harness, encoding="utf-8")
        res = subprocess.run(
            ["bash", str(harness_path), "--backend", "cpu", "--prefix", str(tmp_path / "p")],
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert f"INFO:{oid} 42" in res.stdout
        assert "BADOID:- 99" in res.stdout
        assert "BOOLSZ:\n" in res.stdout
        assert "DATA:HELLO_WORLD" in res.stdout
        assert "SUB:EnvironmentFile=/opt/a&b/endpoint/endpoint.env" in res.stdout
        assert any(p == "/file.bin" and rng is not None for p, rng in calls)
        assert any(p == "/file.bin" and rng is None for p, rng in calls)
    finally:
        srv.shutdown()
        srv.server_close()


def test_setup_endpoint_convert_asr_writes_converted_model_and_cleans_up(tmp_path):
    script_path = ROOT / "scripts" / "setup-endpoint.sh"
    body = "\n".join(script_path.read_text(encoding="utf-8").splitlines()[:-5])
    prefix = tmp_path / "ep"
    harness = f"""
{body}
fetch_model() {{
    local _repo=$1 file=$2
    printf 'GGUF_DUMMY' >"$models/$file"
    (cd "$models" && sha256sum "$file" >"$file.sha256")
}}
ensure_convert_env() {{
    local work="$prefix/work/convert"
    mkdir -p "$work/src" "$work/venv/bin" "$work/hf/hub"
    cat >"$work/venv/bin/python" <<'PY'
#!/usr/bin/env bash
out=""
while (($#)); do
    if [[ $1 == --outfile ]]; then out=$2; shift 2; else shift; fi
done
printf 'GGUF_CONVERTED' >"$out"
PY
    chmod +x "$work/venv/bin/python"
    touch "$work/src/convert_model.py"
    export HF_HOME="$work/hf"
    convert_env_ready=1
}}
step_models
step_translation
step_env
"""
    harness_path = tmp_path / "convert_harness.sh"
    harness_path.write_text(harness, encoding="utf-8")
    res = subprocess.run(
        [
            "bash",
            str(harness_path),
            "--backend",
            "cpu",
            "--prefix",
            str(prefix),
            "--convert-asr",
            "--no-translation",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    converted = prefix / "models" / "nemotron-3.5-asr-streaming-0.6b.v0.3.0.q8_0.gguf"
    assert converted.is_file() and converted.read_bytes() == b"GGUF_CONVERTED"
    assert (prefix / "models" / f"{converted.name}.sha256").is_file()
    assert not (prefix / "work").exists()
    env_text = (prefix / "endpoint.env").read_text(encoding="utf-8")
    assert f'RABBLEFISH_ENDPOINT_ASR_MODEL="{converted}"' in env_text

    # Re-running without --convert-asr warns that the converted file exists.
    res2 = subprocess.run(
        [
            "bash",
            str(harness_path),
            "--backend",
            "cpu",
            "--prefix",
            str(prefix),
            "--no-translation",
        ],
        capture_output=True,
        text=True,
    )
    assert res2.returncode == 0, res2.stderr
    assert "warning:" in res2.stderr and "--convert-asr was not passed" in res2.stderr


def test_benchmark_endpoints_script_asr_batch_and_translate(tmp_path):
    import sys
    import wave

    bench = ROOT / "scripts" / "benchmark-endpoints.py"
    wav = tmp_path / "sample.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)  # 1.0 s

    mode = "openai"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, payload: dict):
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                if mode == "nemo":
                    self._json({"data": [{"id": "riva", "capability": "translation"}]})
                else:
                    self._json({"data": [{"id": "hy-mt3-1.8b"}]})
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/v1/audio/transcriptions":
                self._json(
                    {
                        "words": [
                            {"word": "hello", "start": 0.1, "end": 0.4, "speaker": 0},
                            {"word": "world", "start": 0.5, "end": 0.8, "speaker": 1},
                        ]
                    }
                )
            elif self.path == "/v1/chat/completions":
                body = json.loads(raw)
                self._json(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "<think>ok</think>translated:"
                                    + body["messages"][0]["content"].splitlines()[-1]
                                }
                            }
                        ]
                    }
                )
            elif self.path == "/v1/translations":
                body = json.loads(raw)
                self._json({"text": f"nemo:{body['input']}"})
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        r_batch = subprocess.run(
            [sys.executable, str(bench), "asr-batch", str(wav), "--url", url, "--json"],
            capture_output=True,
            text=True,
        )
        assert r_batch.returncode == 0, r_batch.stderr
        bdata = json.loads(r_batch.stdout)
        assert bdata["words"] == 2 and bdata["speakers"] == 2 and bdata["audio_s"] == 1.0

        r_openai = subprocess.run(
            [
                sys.executable,
                str(bench),
                "translate",
                "--url",
                url,
                "--context",
                "1",
                "--glossary",
                "PipeWire",
                "--json",
            ],
            capture_output=True,
            text=True,
        )
        assert r_openai.returncode == 0, r_openai.stderr
        tdata = json.loads(r_openai.stdout)
        assert tdata["resolved_api"] == "openai"
        assert tdata["completed"] == 8 and tdata["skipped"] == 0 and tdata["errors"] == 0

        mode = "nemo"
        r_nemo = subprocess.run(
            [sys.executable, str(bench), "translate", "--url", url, "--json"],
            capture_output=True,
            text=True,
        )
        assert r_nemo.returncode == 0, r_nemo.stderr
        ndata = json.loads(r_nemo.stdout)
        assert ndata["resolved_api"] == "nemo"
        assert ndata["completed"] == 6 and ndata["skipped"] == 2 and ndata["errors"] == 0
    finally:
        srv.shutdown()
        srv.server_close()
