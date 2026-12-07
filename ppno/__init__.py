"""PPNO - Pressurized Pipe Network Optimizer (calculation engine and CLI)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ppno")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "0+unknown"
