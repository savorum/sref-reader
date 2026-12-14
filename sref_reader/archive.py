"""ZIP path validation, decompression limits, and digests for packages and bundles."""

from __future__ import annotations

import contextlib
import hashlib
import io
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .budget import Budget, ExhaustedError
from .limits import DEFAULT, Limits

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .errors import Report

_DRIVE_LETTER = re.compile(r"^[A-Za-z]:")
#: The external-attributes bits that say an entry is not a regular file. ZIP
#: stores Unix mode in the high sixteen bits; anything but a regular file is a
#: symlink, device, FIFO or socket, and none of those belong in a package.
_UNIX_MODE_SHIFT = 16
_S_IFMT = 0o170000
_S_IFREG = 0o100000

#: The same unsafe path is reported under a different category depending on the
#: container, because a bundle's conformance cases name the member rather than
#: the archive. The rule being enforced is identical.
_UNSAFE_PATH = "unsafe-archive-path"
_UNSAFE_PATH_BUNDLE = "unsafe-bundle-member-path"


@dataclass
class Entry:
    name: str
    size: int
    compressed_size: int


def _preflight_entries(data: bytes, maximum: int) -> bool:
    """Return False when the ZIP EOCD declares more than `maximum` entries."""
    end_size = 22
    if len(data) < end_size:
        return True
    # Match zipfile's record selection, including archives with trailing bytes.
    end = len(data) - end_size
    if data[end : end + 4] != b"PK\x05\x06" or data[-2:] != b"\x00\x00":
        end = data.rfind(b"PK\x05\x06", max(0, end - 0x10000))
    if end < 0 or end + end_size > len(data):
        return True
    entries = int.from_bytes(data[end + 10 : end + 12], "little")
    locator = end - 20
    if locator >= 56 and data[locator : locator + 4] == b"PK\x06\x07":
        zip64_offset = int.from_bytes(data[locator + 8 : locator + 16], "little")
        # zipfile versions can use either the locator offset or the adjacent record.
        zip64_counts = [
            int.from_bytes(data[offset + 32 : offset + 40], "little")
            for offset in {zip64_offset, locator - 56}
            if offset + 56 <= locator and data[offset : offset + 4] == b"PK\x06\x06"
        ]
        if zip64_counts:
            entries = max(zip64_counts)
    return entries <= maximum


def open_archive(
    data: bytes,
    report: Report,
    limits: Limits = DEFAULT,
    *,
    bundle: bool = False,
) -> zipfile.ZipFile | None:
    """Check the archive size and declared entry count before opening it."""
    ceiling = limits.bundle_bytes if bundle else limits.archive_bytes
    invalid = "invalid-zip-bundle" if bundle else "invalid-zip"
    if len(data) > ceiling:
        report.add("archive-bytes-limit", "archive exceeds the reader's size limit")
        return None
    if not _preflight_entries(data, limits.entries):
        report.add("archive-entries-limit", "archive exceeds the reader's entry limit")
        return None
    try:
        archive = zipfile.ZipFile(_BytesReader(data))
    except (EOFError, OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        report.add(invalid, f"not a readable ZIP archive: {exc}")
        return None
    return archive


def check_entries(
    archive: zipfile.ZipFile,
    report: Report,
    budget: Budget,
    *,
    bundle: bool = False,
) -> list[Entry] | None:
    """Validate the central directory and return its regular-file entries.

    Bundle members share one entry budget. Declared sizes support early refusal,
    and `read_entry` charges the expanded bytes.
    """
    limits = budget.limits
    infos = archive.infolist()
    budget.spend_entries(len(infos))

    entries: list[Entry] = []
    seen: set[str] = set()
    declared = 0
    for info in infos:
        name = info.filename
        if len(name) > limits.path_length:
            report.add(
                _UNSAFE_PATH_BUNDLE if bundle else _UNSAFE_PATH,
                f"archive path is longer than {limits.path_length} characters",
            )
            return None
        if info.flag_bits & 0x1:
            report.add("nonregular-archive-entry", f"{name!r} is encrypted")
            return None
        if not _check_path(name, report, bundle=bundle):
            return None
        if name.endswith("/"):
            # An explicit directory entry carries no content. Readers may
            # ignore them; writers must not emit them.
            continue
        if not _regular_file(info):
            report.add("nonregular-archive-entry", f"{name!r} is not a regular file")
            return None

        normalized = unicodedata.normalize("NFC", name).casefold()
        if normalized in seen:
            # NFC + casefold catches paths that collide on case-insensitive or
            # Unicode-normalizing filesystems.
            report.add("duplicate-archive-entry", f"{name!r} appears more than once")
            return None
        seen.add(normalized)

        if info.file_size > limits.bytes_per_entry:
            report.add("entry-bytes-limit", f"{name!r} expands beyond the per-entry limit")
            return None
        declared += info.file_size
        budget.check_expanded(declared, name)
        if (
            info.compress_size > 0
            and info.file_size / info.compress_size > limits.compression_ratio
        ):
            report.add(
                "compression-ratio-limit",
                f"{name!r} expands more than {limits.compression_ratio}:1",
            )
            return None
        entries.append(Entry(name=name, size=info.file_size, compressed_size=info.compress_size))
    return entries


def read_entry(
    archive: zipfile.ZipFile,
    name: str,
    limit: int,
    budget: Budget | None = None,
    *,
    code: str = "entry-bytes-limit",
) -> tuple[bytes, str]:
    """Read and hash one entry under the decompression limits.

    `code` identifies the caller's per-entry byte limit.
    """
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    ratio = (budget.limits if budget is not None else DEFAULT).compression_ratio
    with _unreadable(name):
        compressed = archive.getinfo(name).compress_size
        if isinstance(archive.fp, _BytesReader) and compressed > archive.fp.size:
            raise UnreadableEntryError(name, ValueError("compressed size exceeds archive size"))
        stream = archive.open(name)
    with stream:
        while True:
            with _unreadable(name):
                chunk = stream.read(64 << 10)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ArchiveTooLargeError(budget.where(name) if budget is not None else name, code)
            if total > compressed * ratio:
                where = budget.where(name) if budget is not None else name
                raise ExhaustedError(
                    "compression-ratio-limit", f"{where!r} expands more than {ratio}:1"
                )
            if budget is not None:
                budget.spend_expanded(len(chunk), name)
            digest.update(chunk)
            chunks.append(chunk)
    return b"".join(chunks), digest.hexdigest()


_DECODE_FAILURES = (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, ValueError)


class UnreadableEntryError(Exception):
    """An entry's bytes could not be decoded, so the archive is not readable ZIP."""

    def __init__(self, name: str, cause: BaseException):
        super().__init__(f"{name!r} cannot be read: {cause}")
        self.name = name


@contextlib.contextmanager
def _unreadable(name: str) -> Iterator[None]:
    """Turns a decode failure while reading one entry into `UnreadableEntryError`."""
    try:
        yield
    except _DECODE_FAILURES as exc:
        raise UnreadableEntryError(name, exc) from exc


class ArchiveTooLargeError(ExhaustedError):
    """One entry alone exceeded what the caller allowed.

    An `ExhaustedError`, because every way of running out of allowance has to reach
    a caller as a violation rather than as an exception escaping `validate_*`.
    """

    def __init__(self, name: str, code: str = "entry-bytes-limit") -> None:
        self.name = name
        super().__init__(code, f"{name!r} exceeds the reader's limit for it")


def _check_path(name: str, report: Report, *, bundle: bool = False) -> bool:
    unsafe = _UNSAFE_PATH_BUNDLE if bundle else _UNSAFE_PATH
    if name.startswith("/"):
        report.add("absolute-archive-path", f"{name!r} is absolute")
        return False
    if "\\" in name:
        report.add("backslash-archive-path", f"{name!r} contains a backslash")
        return False
    if _DRIVE_LETTER.match(name):
        report.add("drive-letter-archive-path", f"{name!r} names a drive letter")
        return False
    if any(character < " " or character == "\x7f" for character in name):
        report.add("control-character-archive-path", f"{name!r} contains a control character")
        return False
    segments = name.removesuffix("/").split("/")
    for segment in segments:
        if segment == "":
            report.add("empty-archive-path-segment", f"{name!r} has an empty path segment")
            return False
        if segment in (".", ".."):
            report.add(unsafe, f"{name!r} contains a {segment!r} segment")
            return False
    return True


def _regular_file(info: zipfile.ZipInfo) -> bool:
    """Reject links and devices without rejecting archives that record no mode.

    Many writers, including Python's own, store permission bits and leave the
    file-type field zero. Absence of a type is not evidence of a link, so only
    an explicitly non-regular type is refused.
    """
    mode = info.external_attr >> _UNIX_MODE_SHIFT
    file_type = mode & _S_IFMT
    return file_type in (0, _S_IFREG)


class _BytesReader:
    """A minimal seekable reader so zipfile never sees a filesystem path."""

    def __init__(self, data: bytes) -> None:
        self.size = len(data)
        self._stream = io.BytesIO(data)

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - delegation
        return getattr(self._stream, name)


def entry_names(entries: Iterator[Entry]) -> set[str]:
    return {entry.name for entry in entries}
