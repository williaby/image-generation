"""Naming and writing of output files.

Every image here has been paid for and, because requests are not stored, cannot
be fetched again. So nothing in this module prints and one failed write never
stops the next one. A file is replaced only when it has exactly the name the user
typed: a made-up name, a corrected extension, or a path moved under ``output/``
never replaces anything.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import secrets
import string
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from scripts._images import EXT_TO_MIME, detect_image_format, get_extension_for_mime

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import PurePath

    from scripts._gemini import OutputImage

_IS_WINDOWS = os.name == "nt"
_IMAGE_EXTENSIONS = (*EXT_TO_MIME, ".jpeg")
# Only these count as an extension in a typed name, so that the ".v2" in
# "logo.v2" stays part of the name.
_TYPED_EXTENSIONS = frozenset(
    {*_IMAGE_EXTENSIONS, ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif", ".psd"}
)


def split_extension(name: str) -> tuple[str, str]:
    """Split a file name into its stem and image extension; either may be empty."""
    # Not Path.suffix: it reads names such as "..png" differently from Python 3.14.
    head, dot, tail = name.rpartition(".")
    if head and f"{dot}{tail}".lower() in _TYPED_EXTENSIONS:
        return head, f"{dot}{tail}"
    return name, ""


def has_forbidden_colon(path: PurePath) -> bool:
    """Tell whether Windows would misread a ``:`` in ``path``.

    Only a drive may carry one. Elsewhere ``output/c:logo.png`` loses its folder
    when the path is rebuilt, and ``logo.png:x`` names a hidden data stream.
    Always ``False`` on other systems, where ``:`` is an ordinary character.
    """
    if not _IS_WINDOWS:
        return False
    if not isinstance(path, PureWindowsPath):
        path = PureWindowsPath(str(path))
    # EDGE: Python 3.12 and later read "9:16.png" as drive "9:"; 3.11 does not.
    # VERIFY: tests/test_outputs.py::TestForbiddenColon on every supported version.
    letter, colon, _ = path.drive.partition(":")
    if colon and len(letter) == 1 and letter not in string.ascii_letters:
        return True
    first = 1 if path.anchor else 0
    return any(":" in part for part in path.parts[first:])


def atomic_write(path: Path, data: bytes) -> None:
    """Write a file completely or not at all.

    The data goes to a temporary file that then takes the place of ``path``. A
    full disk therefore cannot truncate an existing file, and a symlink at
    ``path`` is replaced instead of followed.

    Args:
        path: File to create or replace. Its directory must exist.
        data: Complete contents.

    Raises:
        OSError: If the file cannot be written. ``path`` is then unchanged.

    """
    temporary = path.with_name(f".{secrets.token_hex(8)}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def reanchor(path: Path, root: Path, *, is_draft: bool = False) -> Path:
    """Move a path that resolves outside ``root/output`` back inside it.

    Security boundary: a user-supplied path like ``output/../../../etc/cron.d/x``
    is textually rooted at ``output`` but resolves outside the tree. Resolving
    both sides and comparing with ``is_relative_to`` (rather than a string
    ``startswith`` check) is what closes that path-traversal gap; any path that
    escapes is re-anchored by its base name.
    """
    output_dir = root / "output"
    try:
        # The parent is what matters: the extension is appended afterwards, so
        # "output" itself would otherwise become "output.png" outside the tree.
        if path.parent.resolve().is_relative_to(output_dir.resolve()):
            return path
    except (OSError, RuntimeError):
        # A symlink loop or a name the file system rejects cannot be resolved.
        # Treat it as outside the tree.
        pass
    if is_draft:
        return output_dir / "drafts" / path.name
    if "final" in path.stem.lower():
        return output_dir / "finals" / path.name
    return output_dir / path.name


def _numbered(stem: str) -> Iterator[str]:
    """Yield ``stem``, ``stem-2``, ``stem-3``, and so on."""
    yield stem
    for number in itertools.count(2):
        yield f"{stem}-{number}"


def _image_stems(directory: Path) -> set[str]:
    """Return the casefolded stems of the images in ``directory``."""
    try:
        names = [entry.name for entry in directory.iterdir()]
    except OSError:
        return set()  # missing or unreadable; writing will report real problems
    return {
        stem.casefold()
        for stem, ext in map(split_extension, names)
        if ext.lower() in _IMAGE_EXTENSIONS
    }


def free_stem(directory: Path, stem: str, labels: Iterable[str] = ("",)) -> str:
    """Return ``stem``, or ``stem-2``, ``stem-3``..., so no labelled file exists.

    All labels share one stem because the files belong together: taking the next
    free number for each file would mix the layers of two runs.
    """
    taken = _image_stems(directory)
    wanted = list(labels)
    return next(
        candidate
        for candidate in _numbered(stem)
        if not any(f"{candidate}{label}".casefold() in taken for label in wanted)
    )


def write_new(directory: Path, stem: str, suffix: str, data: bytes) -> Path:
    """Create a file called ``stem + suffix`` without replacing anything.

    If the name is taken, even by a file another run created a moment ago, the
    next of ``stem-2``, ``stem-3``... is used.

    Raises:
        OSError: If the file cannot be written. No partial file is left.

    """
    candidates = _numbered(stem)
    while True:
        path = directory / f"{next(candidates)}{suffix}"
        # Windows creates through a dangling link even with "x"; POSIX does not.
        # "x" still covers a file that another run creates after this check.
        if os.path.lexists(path):
            continue
        try:
            handle = path.open("xb")
        except FileExistsError:
            continue
        try:
            with handle:
                handle.write(data)
        except BaseException:
            with contextlib.suppress(OSError):
                path.unlink()
            raise
        return path


def _default_name(*, is_draft: bool) -> str:
    """Build a unique name for a run that did not name its output."""
    timestamp = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    # Random suffix makes default filenames non-guessable when the
    # output/ directory is later served or shared. Avoids reliance
    # on second-resolution timestamps for uniqueness.
    token = secrets.token_hex(16)
    return f"{'draft' if is_draft else 'generated'}_{timestamp}_{token}"


def rescue(data: bytes, ext: str) -> Path | None:
    """Save an image to the system temp directory; ``None`` if that fails too."""
    try:
        path = Path(tempfile.mkdtemp(prefix="generate-image-")) / f"image{ext}"
        path.write_bytes(data)
    except OSError:
        return None
    return path


@dataclass
class OutputWriter:
    """Saves the images of one response and records what to tell the user.

    Attributes:
        root: Repository root; files go under ``root/output``.
        is_draft: File re-anchored and unnamed images under ``output/drafts``.
        saved: Images written, with their paths, in the order given.
        notes: Messages about names and formats, for the caller to print.
        failures: One message per image that could not be written as asked.

    """

    root: Path
    is_draft: bool = False
    saved: list[tuple[OutputImage, Path]] = field(
        default_factory=list["tuple[OutputImage, Path]"]
    )
    notes: list[str] = field(default_factory=list[str])
    failures: list[str] = field(default_factory=list[str])

    @property
    def paths(self) -> list[Path]:
        """Paths of the saved images."""
        return [path for _, path in self.saved]

    def save(
        self,
        labelled: Sequence[tuple[OutputImage, str]],
        output_path: Path | None,
        *,
        replace: bool = True,
    ) -> None:
        """Save images under one base name.

        Args:
            labelled: Each image with the suffix that tells it apart.
            output_path: The requested name, or ``None`` to make one up.
            replace: Whether the user typed ``output_path``. The image with an
                empty suffix may then replace a file, but only if it ends up at
                exactly that name. Every other image gets a free name.

        """
        if output_path is None:
            output_path = Path(_default_name(is_draft=self.is_draft))
            replace = False
        stem, typed_ext = split_extension(output_path.name)
        requested = output_path.with_name(stem)
        base = reanchor(requested, self.root, is_draft=self.is_draft)
        # A bare name is still the user's name wherever it is filed. A directory
        # they typed that got dropped makes it a different file.
        kept_place = replace and (requested.parent == Path() or base == requested)
        planned: list[tuple[OutputImage, str, str, bool]] = []
        for image, label in labelled:
            ext = self._extension(image, typed_ext)
            # Without a matching extension, this is not the name that was typed.
            replaces = kept_place and not label and ext == typed_ext
            planned.append((image, label, ext, replaces))
        made_up = free_stem(
            base.parent,
            base.name,
            [label for _, label, _, replaces in planned if not replaces],
        )
        if made_up != base.name:
            self.notes.append(
                f"Note: {base.name} is already in use; new files start with {made_up}."
            )
        for image, label, ext, replaces in planned:
            name = base.name if replaces else made_up
            suffix = f"{label}{ext}"
            path = self._write(image, base.parent, name, suffix, replace=replaces)
            if path and not label and typed_ext and ext != typed_ext:
                self.notes.append(
                    f"Warning: Specified extension {typed_ext.lower()} doesn't match "
                    f"actual format {ext}\n  Saving as: {path.name}"
                )

    def _extension(self, image: OutputImage, typed_ext: str) -> str:
        """Return the extension for an image, as the user spelled it if it fits."""
        ext = detect_image_format(image.data)
        mime_ext = get_extension_for_mime(image.mime_type or "image/png")
        if ext != mime_ext:
            self.notes.append(
                f"Note: API returned MIME type for {mime_ext}, but data is {ext}\n"
                f"  Using detected format: {ext}"
            )
        lowered = typed_ext.lower()
        if lowered == ext or (lowered == ".jpeg" and ext == ".jpg"):
            return typed_ext
        return ext

    def _write(
        self,
        image: OutputImage,
        directory: Path,
        stem: str,
        suffix: str,
        *,
        replace: bool,
    ) -> Path | None:
        """Write one image; record it, or the failure and where a copy went."""
        path = directory / f"{stem}{suffix}"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if replace:
                atomic_write(path, image.data)
            else:
                path = write_new(directory, stem, suffix, image.data)
        except OSError as exc:
            rescued = rescue(image.data, detect_image_format(image.data))
            outcome = (
                f"Saved it to {rescued} instead."
                if rescued
                else "It could not be saved anywhere else either."
            )
            self.failures.append(f"Failed to write image to {path}: {exc}. {outcome}")
            return None
        self.saved.append((image, path))
        return path
