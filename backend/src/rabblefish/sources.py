"""PipeWire source discovery: microphones and sink monitors, from `pw-dump --monitor`.

A Source (see GLOSSARY.md) is a microphone (`Audio/Source*` node) or the monitor of an
output device (`Audio/Sink` node, captured with `stream.capture.sink=true`). Its key uses
`node.name`, not `object.serial`, so a selection survives a device that goes away and
comes back with a new serial.

A Source is muted when PipeWire reports the node as muted (`pactl set-sink-mute` or
`set-source-mute`, or the mute in a volume control). pw-dump sends the node again when
this changes.
"""

import asyncio
import codecs
import contextlib
import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

SourceKind = Literal["microphone", "monitor"]

NODE_TYPE = "PipeWire:Interface:Node"
MICROPHONE_CLASSES = ("Audio/Source", "Audio/Source/Virtual")
SINK_CLASS = "Audio/Sink"
TERMINATE_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class Source:
    key: str  # "<kind>:<node.name>"
    kind: SourceKind
    node_name: str
    description: str
    serial: int  # target for pw-record; changes when the device comes back
    muted: bool = False  # see node_muted()


def _param(params: list, name: str):
    """The value of `name` in a flat [name, value, name, value, ...] list, or None."""
    for i in range(0, len(params) - 1, 2):
        if params[i] == name:
            return params[i + 1]
    return None


def node_muted(info: dict, kind: SourceKind) -> bool:
    """True if the `Props` params of a node say that the captured audio is muted.

    A microphone is muted by its `mute`. The monitor of a sink is muted by the sink's
    `mute` when `monitor.channel-volumes` is on (the monitor then follows the sink volume,
    as in PulseAudio; this is the usual setting), and by `monitorMute`.
    """
    params = info.get("params")
    props = params.get("Props") if isinstance(params, dict) else None
    if not isinstance(props, list):
        return False
    muted = False
    for p in props:
        if not isinstance(p, dict):
            continue
        if kind == "microphone":
            muted |= p.get("mute") is True
            continue
        p_params = p.get("params")
        follows = (
            _param(p_params, "monitor.channel-volumes") if isinstance(p_params, list) else None
        )
        muted |= p.get("monitorMute") is True
        muted |= p.get("mute") is True and follows is not False
    return muted


def source_from_node(obj: dict) -> Source | None:
    """Return the Source for a pw-dump node object, or None if it is not one."""
    info = obj.get("info")
    if obj.get("type") != NODE_TYPE or not isinstance(info, dict):
        return None
    props = info.get("props")
    if not isinstance(props, dict):
        return None
    media_class = props.get("media.class")
    if media_class in MICROPHONE_CLASSES:
        kind: SourceKind = "microphone"
    elif media_class == SINK_CLASS:
        kind = "monitor"
    else:
        return None
    name = props.get("node.name")
    serial = props.get("object.serial")
    if not isinstance(name, str) or not name or isinstance(serial, bool):
        return None
    if not isinstance(serial, int | str):
        return None
    try:
        serial_int = int(serial)
    except ValueError:
        return None
    raw_desc = props.get("node.description")
    raw_nick = props.get("node.nick")
    description = (
        raw_desc
        if isinstance(raw_desc, str) and raw_desc
        else raw_nick
        if isinstance(raw_nick, str) and raw_nick
        else name
    )
    if kind == "monitor":
        description = f"Monitor of {description}"
    muted = node_muted(info, kind)
    return Source(f"{kind}:{name}", kind, name, description, serial_int, muted)


class PwDumpStream:
    """Split the `pw-dump --monitor` output, a sequence of JSON arrays, into arrays."""

    def __init__(self) -> None:
        self._buf = ""
        self._decoder = json.JSONDecoder()

    def feed(self, text: str) -> list[list[dict]]:
        self._buf += text
        out = []
        while True:
            stripped = self._buf.lstrip()
            if not stripped:
                self._buf = ""
                return out
            try:
                value, end = self._decoder.raw_decode(stripped)
            except json.JSONDecodeError:
                self._buf = stripped  # incomplete: wait for more text
                return out
            self._buf = stripped[end:]
            if isinstance(value, list):
                out.append(value)


class SourceRegistry:
    """The current Sources, kept up to date from pw-dump objects.

    pw-dump sends a full object when a node appears or changes, and
    `{"id": N, "info": null}` when an object goes away. Removals carry only the id,
    so the registry maps PipeWire ids to Sources.
    """

    def __init__(self) -> None:
        self._by_id: dict[int, Source] = {}

    def apply(self, objects: Iterable[dict]) -> bool:
        """Apply one pw-dump update. Return True if the Source list changed."""
        before = self.sources()
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            obj_id = obj.get("id")
            if isinstance(obj_id, bool) or not isinstance(obj_id, int):
                continue
            if obj.get("info") is None:
                self._by_id.pop(obj_id, None)
                continue
            source = source_from_node(obj)
            if source is not None:
                self._by_id[obj_id] = source
            elif obj.get("type") == NODE_TYPE:
                self._by_id.pop(obj_id, None)
        return self.sources() != before

    def sources(self) -> list[Source]:
        return sorted(self._by_id.values(), key=lambda s: (s.kind, s.description))

    def get(self, key: str) -> Source | None:
        return next((s for s in self._by_id.values() if s.key == key), None)

    def clear(self) -> bool:
        """Drop all known nodes (e.g. when PipeWire restarts). Return True if any existed."""
        if not self._by_id:
            return False
        self._by_id.clear()
        return True


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), TERMINATE_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


async def list_sources() -> list[Source]:
    """Return the current Sources once (`pw-dump` without monitoring)."""
    proc = await asyncio.create_subprocess_exec(
        "pw-dump", "-N", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await proc.communicate()
    except BaseException:
        await _terminate(proc)
        raise
    if proc.returncode != 0:
        detail = err.decode("utf-8", errors="replace").strip()
        msg = f"pw-dump exited with code {proc.returncode}"
        if detail:
            msg = f"{msg}: {detail}"
        raise RuntimeError(msg)
    if not out or not out.strip():
        raise RuntimeError("pw-dump produced empty output")
    try:
        objects = json.loads(out)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise RuntimeError(f"pw-dump produced invalid JSON: {e}") from e
    if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects):
        raise RuntimeError("pw-dump produced unexpected JSON (expected a list of objects)")
    registry = SourceRegistry()
    registry.apply(objects)
    return registry.sources()


async def watch_sources(
    registry: SourceRegistry, on_change: Callable[[list[Source]], Awaitable[None]]
) -> None:
    """Keep `registry` up to date until cancelled; call `on_change` after each change."""
    proc = await asyncio.create_subprocess_exec(
        "pw-dump", "-m", "-N", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    assert proc.stdout is not None
    stream = PwDumpStream()
    decoder = codecs.getincrementaldecoder("utf-8")()
    eof = False
    try:
        while chunk := await proc.stdout.read(65536):
            changed = False
            for objects in stream.feed(decoder.decode(chunk)):
                changed |= registry.apply(objects)
            if changed:
                await on_change(registry.sources())
        eof = True
    finally:
        if eof:
            try:
                await asyncio.wait_for(proc.wait(), TERMINATE_TIMEOUT_S)
            except TimeoutError:
                await _terminate(proc)
        else:
            await _terminate(proc)
