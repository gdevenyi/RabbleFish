"""Live transcription and translation of PipeWire sources: backend."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("rabblefish")
except PackageNotFoundError:
    __version__ = "0.0.0+unknown"
