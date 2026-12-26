"""Pure image-format helpers (no I/O, no module-global state).

These functions inspect raw bytes / MIME strings and return file extensions.
They are kept side-effect free and dependency free so they are trivially unit
testable. File-reading loaders that enforce ``MAX_INPUT_IMAGE_BYTES`` live in
``scripts.generate_image`` because their size cap is a patch seam exercised by
the test suite via ``monkeypatch.setattr(mod, "MAX_INPUT_IMAGE_BYTES", ...)``.
"""

# Canonical extension <-> MIME map. ``MIME_TO_EXT`` is derived as the inverse so
# the two directions can never drift. Unknown values fall back to PNG, matching
# ``detect_image_format``'s default.
EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
MIME_TO_EXT = {mime: ext for ext, mime in EXT_TO_MIME.items()}


# An SVG has no magic number: the root element can follow an XML declaration, a
# doctype, or comments. Only this many leading bytes are searched for it.
_SVG_SNIFF_BYTES = 1024


def _looks_like_svg(data: bytes) -> bool:
    """Return True when the payload is an XML document with an ``<svg`` root."""
    head = data[:_SVG_SNIFF_BYTES].removeprefix(b"\xef\xbb\xbf").lstrip()
    return head.startswith(b"<") and b"<svg" in head


def detect_image_format(data: bytes) -> str:
    """Detect actual image format from magic bytes.

    Returns file extension (with dot) based on file signature.
    """
    # Check magic bytes (file signatures)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:2] == b"\xff\xd8":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if _looks_like_svg(data):
        return ".svg"
    # Default to PNG if unknown
    return ".png"


# ISO media brands that mark HEIC (HEVC-coded) and generic HEIF files.
_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx"})
_HEIF_BRANDS = frozenset({b"mif1", b"msf1", b"heif"})
_AVIF_BRANDS = frozenset({b"avif", b"avis"})


def _detect_heif_mime(data: bytes) -> str | None:
    """Return the MIME type of a HEIC or HEIF file, or None for anything else."""
    if data[4:8] != b"ftyp":
        return None
    box = data[8 : min(int.from_bytes(data[:4], "big"), 256)]
    # Bytes 4 to 8 of the box are a version number; the rest are 4-byte brands.
    brands = {box[i : i + 4] for i in range(0, len(box), 4) if i != 4}  # noqa: PLR2004
    if brands & _AVIF_BRANDS:
        return None  # AVIF files also list mif1, but Gemini does not take AVIF
    if brands & _HEIC_BRANDS:
        return "image/heic"
    return "image/heif" if brands & _HEIF_BRANDS else None


def detect_input_mime(data: bytes) -> str | None:
    """Return the MIME type of an input image, or None when it is not recognized.

    Unlike :func:`detect_image_format` this never guesses: labelling an unknown
    file as PNG would send Gemini an image it cannot read.
    """
    ext = detect_image_format(data)
    if ext != ".png" or data.startswith(b"\x89PNG\r\n\x1a\n"):
        return EXT_TO_MIME[ext]
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    return _detect_heif_mime(data)


def get_extension_for_mime(mime_type: str) -> str:
    """Get file extension for a MIME type."""
    return MIME_TO_EXT.get(mime_type, ".png")


def get_mime_for_extension(ext: str) -> str:
    """Get the MIME type for a dot-prefixed file extension."""
    return EXT_TO_MIME.get(ext, "image/png")
