"""
The music library behind the web builder.

Discovery goes through TagRouter, the same backend the CLI uses, so a config with a
`cache:` block shares one tag cache between `mixtape` commands and the builder. On
top of that, results are kept in memory for the life of the server, so a source is
discovered once however often the page asks for it.
"""

import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta

import click

from mixtapematrix.cache import TagCache, Tags
from mixtapematrix.config import MatrixConfig
from mixtapematrix.lock import LockError, single_instance
from mixtapematrix.routers.mp3_router import TagRouter


@dataclass(frozen=True)
class Library:
    root: str
    """Absolute path of the source directory."""
    tracks: list[tuple[str, Tags]]
    """(path relative to root, tags) of every tagged MP3, sorted by path."""


class _ScanBar:
    def __init__(self, progress: dict):
        self.progress = progress

    def update(self, n_steps: int) -> None:
        self.progress["done"] += n_steps


class LibraryIndex:
    """Discovered libraries, one per source directory."""

    def __init__(self) -> None:
        self._libraries: dict[str, Library] = {}
        # One scan at a time: concurrent requests for a source wait for the first
        # and then reuse its result.
        self._lock = threading.Lock()
        self.progress = {"done": 0, "total": 0}

    @contextmanager
    def _progress(self, label: str, total: int):
        self.progress = {"done": 0, "total": total}
        yield _ScanBar(self.progress)

    def get(
        self,
        source_path: str,
        config_path: str,
        ttl: timedelta | None = None,
        refresh: bool = False,
    ) -> Library:
        """
        The library under `source_path`. With a `ttl` the CLI's tag cache is read
        and filled; without one nothing is written to disk. `refresh` rescans.
        """
        if not os.path.isdir(source_path):
            raise ValueError(f"{source_path} is not an existing directory")
        root = os.path.abspath(source_path)
        with self._lock:
            if not refresh and (library := self._libraries.get(root)):
                return library
            self.progress = {"done": 0, "total": 0}
            library = self._discover(root, config_path, ttl, refresh)
            self._libraries[root] = library
            return library

    def _discover(
        self, root: str, config_path: str, ttl: timedelta | None, refresh: bool
    ) -> Library:
        # No exclude_paths here: the builder shows the whole library and marks what
        # the draft excludes, so editing exclusions never needs a rescan.
        matrix = MatrixConfig(source_path=root, destination_path="", mp3_files=[])
        cache = TagCache(config_path, root, ttl, log=click.echo) if ttl else None
        router = TagRouter(matrix, cache=cache, progress=self._progress)
        with _write_lock():
            tracks = sorted(
                (os.path.relpath(path, root), tags)
                for path, tags in router.entries(refresh=refresh)
            )
        return Library(root=root, tracks=tracks)


@contextmanager
def _write_lock():
    """
    The CLI's single-instance lock, held only while the cache may be written, so an
    open builder does not make every other `mixtape` command warn.
    """
    lock = single_instance()
    try:
        lock.__enter__()
    except LockError as e:
        click.echo(f"Warning: {e} Continuing anyway.", err=True)
        lock = None
    try:
        yield
    finally:
        if lock:
            lock.__exit__(None, None, None)
