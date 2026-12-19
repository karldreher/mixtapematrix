import logging
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

import click
from eyed3.id3 import Genre, Tag

from ..cache import TAG_FIELDS, TAG_INDEX, Entry, TagCache, TagField, Tags
from ..config import MatrixConfig, Mp3Match
from ..progress import ProgressFactory, no_progress
from .files import (
    glob_prefix,
    is_glob,
    make_exclusion_test,
    search_files,
    subtree_test,
)

_EYED3_LOGGER = logging.getLogger("eyed3")
_eyed3_handlers: list[logging.Handler] = []
# The file being parsed on this thread, so every eyed3 message can name it.
_current_file: ContextVar[str | None] = ContextVar("current_file", default=None)


class _FilePrefix(logging.Filter):
    """Prefixes each eyed3 log record with the file being read on this thread."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record's message in place; always lets the record through."""
        if path := _current_file.get():
            # Bake the formatted message into msg and clear args, so the handler
            # does not apply %-formatting a second time.
            record.msg, record.args = f"{path}: {record.getMessage()}", None
        return True


def configure_tag_logging(verbose: bool = False) -> None:
    """
    eyed3 reports tag quirks (non-standard genres, unparseable dates, unsupported
    frames) as warnings. They do not stop a tag from being read, so they are shown
    only when verbose. Genuinely unreadable files still surface via _load_tag.
    """
    while _eyed3_handlers:
        _EYED3_LOGGER.removeHandler(_eyed3_handlers.pop())
    if verbose:
        handler = logging.StreamHandler()  # binds the current sys.stderr
        handler.addFilter(_FilePrefix())
        _eyed3_handlers.append(handler)
        _EYED3_LOGGER.addHandler(handler)
        _EYED3_LOGGER.setLevel(logging.WARNING)
    else:
        _EYED3_LOGGER.setLevel(logging.CRITICAL + 1)


def _load_tag(path: str) -> Tag | None:
    """
    Read only the ID3 tag of an MP3, skipping audio stream parsing.
    Returns None (and reports) if the file cannot be read or has no tag.
    """
    try:
        tag = Tag()
        return tag if tag.parse(path) else None
    except Exception as e:  # noqa: BLE001
        # eyed3 can raise almost anything on a malformed tag (struct.error,
        # IndexError, ...). One bad file must not abort the whole scan.
        click.echo(f"Error loading {path}: {e}")
        return None


def read_tags(path: str) -> Tags | None:
    """The values of TAG_FIELDS for an MP3, or None if it has no readable tag."""
    # eyed3 parses frames lazily (genre on access), so the file stays current
    # until the values are read, not just until the parse returns.
    token = _current_file.set(path)
    try:
        tag = _load_tag(path)
        if tag is None:
            return None
        # Genre is a special case: the tag is a Genre object (or None), compare by name.
        # isinstance narrows the type: eyed3's setter accepts ints, the getter returns Genre | None.
        genre = tag.genre
        return (
            tag.artist,
            tag.album,
            genre.name if isinstance(genre, Genre) else None,
            tag.album_artist,
        )
    finally:
        _current_file.reset(token)


def _tag_matches(tags: Tags, key: TagField, values: list[str]) -> bool:
    """Case-insensitive match of a single tag (genre, artist, album, ...) against any of the values."""
    tag_value = tags[TAG_INDEX[key]]
    return tag_value is not None and tag_value.lower() in {v.lower() for v in values}


def _entry_matches(tags: Tags, path: str, entry: Mp3Match) -> bool:
    """
    An entry matches when any of its own tags match, or its folder holds the (absolute)
    path, its include block (if any) does too, and its exclude block does not. Include and
    exclude blocks are evaluated the same way, so they nest to any depth.
    """
    own = [(k, v) for k in TAG_FIELDS if (v := getattr(entry, k)) is not None]
    if not (
        any(_tag_matches(tags, k, v) for k, v in own)
        or (entry.folder is not None and subtree_test(entry.folder)(path))
    ):
        return False
    if entry.include is not None and not _entry_matches(tags, path, entry.include):
        return False
    return entry.exclude is None or not _entry_matches(tags, path, entry.exclude)


class TagRouter:
    def __init__(
        self,
        matrix_config: MatrixConfig,
        cache: TagCache | None = None,
        progress: ProgressFactory = no_progress,
    ):
        self.matrix_config = matrix_config
        self.cache = cache
        self.progress = progress

    def _fresh(
        self, mp3_paths: list[str], cached: dict[str, Entry]
    ) -> Iterator[tuple[str, str, int, Entry | None]]:
        """
        (path, path relative to the source, mtime, cache entry) for every MP3 that
        can be stat'ed. The entry is None unless the cache holds it at this mtime.
        """
        root = self.matrix_config.source_path
        for path in mp3_paths:
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError as e:
                click.echo(f"Error reading {path}: {e}")
                continue
            rel = os.path.relpath(path, root)
            hit = cached.get(rel)
            yield path, rel, mtime, hit if hit and hit[0] == mtime else None

    def _read_all(
        self, paths: list[str], label: str
    ) -> Iterator[tuple[str, Tags | None]]:
        """(path, tags) for every path, in order, read in parallel behind a bar."""
        # Tag reads are I/O-bound, so overlap them; map() preserves input order.
        with ThreadPoolExecutor() as pool, self.progress(label, len(paths)) as bar:
            for path, tags in zip(paths, pool.map(read_tags, paths), strict=True):
                bar.update(1)
                yield path, tags

    def _discover_tags(self, mp3_paths: list[str]) -> dict[str, Entry]:
        """
        Tags for every MP3, keyed by path relative to the source. Files whose mtime
        matches the cache are not re-read. The cache is rewritten when anything changed.
        """
        cached = self.cache.load() if self.cache else {}
        found: dict[str, Entry] = {}
        misses: dict[str, tuple[str, int]] = {}  # path -> (rel, mtime)
        for path, rel, mtime, hit in self._fresh(mp3_paths, cached):
            if hit:
                found[rel] = hit
            else:
                misses[path] = (rel, mtime)

        label = f"Discovering files in {self.matrix_config.source_path}"
        for path, tags in self._read_all(list(misses), label):
            rel, mtime = misses[path]
            found[rel] = (mtime, tags)

        if self.cache and (misses or found.keys() != cached.keys()):
            self.cache.save(found)
        return found

    def _check_source(self) -> None:
        if os.path.isfile(self.matrix_config.source_path):
            raise ValueError(
                f"{self.matrix_config.source_path} is not a directory. TagRouter only works on directories, not individual files."
            )
        root = os.path.abspath(self.matrix_config.source_path)
        for entry in self.matrix_config.mp3_files:
            for folder in entry.folders():
                # Like exclude_paths, glob entries need not exist; plain ones must.
                if not is_glob(folder) and not os.path.isdir(folder):
                    raise ValueError(f"Folder {folder} is not an existing directory")
                inside = (
                    glob_prefix(folder).startswith(os.path.join(root, ""))
                    if is_glob(folder)
                    else subtree_test(root)(os.path.abspath(folder))
                )
                if not inside:
                    raise ValueError(f"Folder {folder} is not inside {root}")

    def _mp3_paths(self) -> list[str]:
        """Every non-excluded MP3 under the source directory."""
        self._check_source()
        return [
            p
            for p in search_files(
                self.matrix_config.source_path, self.matrix_config.exclude_paths
            )
            if p.lower().endswith(".mp3")
        ]

    def cached_entries(self) -> Iterator[tuple[str, Tags]] | None:
        """
        (absolute path, tags) of every tagged MP3 the tag cache lists, or None when
        there is no usable cache (missing, expired, outdated, corrupt or empty).

        This trusts the cache: the source is not walked and no file is stat'ed, so
        files added, deleted or retagged since the cache was written are not seen.
        The current exclude_paths are still applied, because the cache may have been
        built under different ones. Nothing is written back to the cache.
        """
        self._check_source()
        cached = self.cache.load() if self.cache else {}
        if not cached:
            return None
        return self._from_cache(cached)

    def _from_cache(self, cached: dict[str, Entry]) -> Iterator[tuple[str, Tags]]:
        root = os.path.abspath(self.matrix_config.source_path)  # so paths join absolute
        is_excluded = make_exclusion_test(self.matrix_config.exclude_paths)
        dirs: dict[str, bool] = {"": False}  # relative dir -> excluded, by memo

        def dir_excluded(rel_dir: str) -> bool:
            # Like the walk: a directory is removed if it, or any directory above it
            # beneath the source, is. The source directory itself is never tested.
            if rel_dir not in dirs:
                dirs[rel_dir] = dir_excluded(os.path.dirname(rel_dir)) or is_excluded(
                    os.path.join(root, rel_dir), True
                )
            return dirs[rel_dir]

        for rel, (_, tags) in cached.items():
            if tags is None:
                continue
            path = os.path.join(root, rel)
            if dir_excluded(os.path.dirname(rel)) or is_excluded(path, False):
                continue
            yield path, tags

    def entries(self, refresh: bool = False) -> Iterator[tuple[str, Tags]]:
        """
        (absolute path, tags) of every tagged MP3, regardless of the matrix filters.
        A valid tag cache is read as is, without touching the source. With `refresh`
        (or without a usable cache) the source is walked, every file is checked
        against the cache, and discovery refills it.
        """
        if not refresh and (cached := self.cached_entries()) is not None:
            yield from cached
            return
        root = self.matrix_config.source_path
        for path, (_, tags) in self._discover_tags(self._mp3_paths()).items():
            if tags is not None:
                yield os.path.abspath(os.path.join(root, path)), tags

    def untagged(self) -> list[str]:
        """
        Absolute paths, in no particular order, of every MP3 that has no readable ID3 tag.

        The tag cache is used here only to skip files, never to answer: a file whose
        cache entry still matches its mtime and holds tags is known to be tagged, so
        it is not opened. The cache also records untagged files as (mtime, None), but
        a recorded "no tag" is not trusted, so those files are read again, as are
        files missing from the cache. Nothing is written back to the cache: this
        pass reads only the files that can be untagged, so it is not a complete
        discovery and must not be saved as one.
        """
        cached = self.cache.load() if self.cache else {}
        # A file cached as tagged and unchanged cannot be untagged, so it is skipped.
        unknown = [
            path
            for path, _, _, hit in self._fresh(self._mp3_paths(), cached)
            if not (hit and hit[1] is not None)
        ]
        label = f"Checking files in {self.matrix_config.source_path}"
        return [
            os.path.abspath(path)
            for path, tags in self._read_all(unknown, label)
            if tags is None
        ]

    @property
    def source(self) -> Iterator[str]:
        """
        A property that returns a generator of files that match the tag criteria.
        This uses the matrix_config to determine the tag and value to search for.
        No arguments are needed, as the matrix_config is already set in the constructor.
        """
        source_path = self.matrix_config.source_path
        root = os.path.abspath(source_path)
        found = self._discover_tags(self._mp3_paths())
        for rel, (_, tags) in found.items():
            if tags is None:
                continue  # No ID3 tag: this tool only works with tagged files.
            absolute = os.path.join(root, rel)
            if any(
                _entry_matches(tags, absolute, entry)
                for entry in self.matrix_config.mp3_files
            ):
                yield os.path.join(source_path, rel)
