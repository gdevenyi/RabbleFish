import asyncio
import json

import pytest

from rabblefish.sources import PwDumpStream, SourceRegistry, list_sources, source_from_node


def node(obj_id, serial, media_class, name, description=None):
    props = {"media.class": media_class, "node.name": name, "object.serial": serial}
    if description:
        props["node.description"] = description
    return {"id": obj_id, "type": "PipeWire:Interface:Node", "info": {"props": props}}


MIC = node(58, 58, "Audio/Source", "alsa_input.mic", "Digital Microphone")
SPEAKER = node(54, 54, "Audio/Sink", "alsa_output.speaker", "Speaker")
OUR_STREAM = node(300, 9100, "Stream/Input/Audio", "pw-record")


def test_microphone_and_monitor_are_sources():
    mic = source_from_node(MIC)
    mon = source_from_node(SPEAKER)
    assert (mic.kind, mic.key, mic.serial) == ("microphone", "microphone:alsa_input.mic", 58)
    assert (mon.kind, mon.description) == ("monitor", "Monitor of Speaker")


def test_streams_and_other_objects_are_not_sources():
    assert source_from_node(OUR_STREAM) is None
    assert source_from_node({"id": 1, "type": "PipeWire:Interface:Port", "info": {}}) is None


def test_stream_parser_handles_split_arrays():
    text = json.dumps([MIC]) + "\n" + json.dumps([SPEAKER])
    stream = PwDumpStream()
    first = stream.feed(text[:30])
    rest = stream.feed(text[30:])
    assert first == []
    assert [len(a) for a in rest] == [1, 1]


def test_registry_add_change_remove():
    reg = SourceRegistry()
    assert reg.apply([MIC, SPEAKER, OUR_STREAM]) is True
    assert {s.kind for s in reg.sources()} == {"microphone", "monitor"}
    assert reg.apply([MIC]) is False  # same object again: no change
    assert reg.apply([{"id": 58, "info": None}]) is True
    assert [s.kind for s in reg.sources()] == ["monitor"]


def test_key_survives_new_serial():
    reg = SourceRegistry()
    reg.apply([MIC])
    reg.apply([{"id": 58, "info": None}, node(70, 9200, "Audio/Source", "alsa_input.mic")])
    src = reg.get("microphone:alsa_input.mic")
    assert src is not None and src.serial == 9200


class _FakeProc:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr


def test_list_sources_parses_valid_output(monkeypatch):
    async def fake_exec(*args, **kwargs):
        return _FakeProc(0, json.dumps([MIC, SPEAKER, OUR_STREAM]).encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    sources = asyncio.run(list_sources())
    assert [s.key for s in sources] == ["microphone:alsa_input.mic", "monitor:alsa_output.speaker"]


def test_list_sources_accepts_empty_json_array(monkeypatch):
    async def fake_exec(*args, **kwargs):
        return _FakeProc(0, b"[]")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(list_sources()) == []


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "match"),
    [
        (1, b"[]", b"can't connect: Host is down\n", "exited with code 1: can't connect"),
        (2, b"", b"", "exited with code 2"),
        (0, b"", b"", "empty output"),
        (0, b"   \n", b"", "empty output"),
        (0, b"{not json", b"", "invalid JSON"),
        (0, b"\xff\xfe", b"", "invalid JSON"),
        (0, b"{}", b"", "expected a list of objects"),
        (0, b"null", b"", "expected a list of objects"),
        (0, b"[1, 2]", b"", "expected a list of objects"),
    ],
)
def test_list_sources_rejects_nonzero_exit_and_invalid_output(
    monkeypatch, returncode, stdout, stderr, match
):
    async def fake_exec(*args, **kwargs):
        return _FakeProc(returncode, stdout, stderr)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError, match=match):
        asyncio.run(list_sources())


def test_list_sources_ignores_malformed_nested_node_fields(monkeypatch):
    malformed = [
        {"id": [], "info": {}},
        {"id": True, "type": "PipeWire:Interface:Node", "info": {"props": {}}},
        {"id": 1, "type": "PipeWire:Interface:Node", "info": {"props": "not-a-dict"}},
        {
            "id": 2,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {"media.class": "Audio/Source", "node.name": "m", "object.serial": "bad"}
            },
        },
        {
            "id": 3,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "s",
                    "object.serial": 3,
                    "node.description": 123,
                },
                "params": "not-a-dict",
            },
        },
        MIC,
    ]

    async def fake_exec(*args, **kwargs):
        return _FakeProc(0, json.dumps(malformed).encode())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    sources = asyncio.run(list_sources())
    assert [s.key for s in sources] == ["microphone:alsa_input.mic", "monitor:s"]
    assert sources[1].description == "Monitor of s"


def test_list_sources_cancellation_terminates_hanging_subprocess(monkeypatch):
    import sys

    from rabblefish import sources as sources_mod

    orig_exec = asyncio.create_subprocess_exec
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_exec(*args, **kwargs):
        proc = await orig_exec(
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(sources_mod, "TERMINATE_TIMEOUT_S", 0.1)

    async def run():
        task = asyncio.create_task(list_sources())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(spawned) == 1
    assert spawned[0].returncode is not None
