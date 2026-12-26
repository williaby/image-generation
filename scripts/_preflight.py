"""Local checks on image files before a paid API call, and on results after one.

Each input rule here mirrors a documented HTTP 400 from the Gemini API. Checking
locally turns a generic "invalid argument" into a message that says which file is
wrong and how to fix it. Only rules that Google states without ambiguity are
enforced; anything softer is left for the API to decide.

Unlike ``scripts._images`` this module opens files, using Pillow.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from PIL import Image

from scripts._config import ConfigError, FileIOError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

# The API measures images in 32x32 px patches.
_PATCH_PX = 32
# Above this many patches, or at this long side, an image counts as 2K-tier.
_2K_TIER_MIN_PATCHES = 2048
_2K_TIER_MIN_LONG_SIDE = 4096
_UPSCALE_MIN_SIDE = 16
_UPSCALE_MAX_SIDE = 16_384
_UPSCALE_MAX_PIXELS = 8192 * 8192
_MASK_BASE_MIN_PIXELS = 512 * 512
# Google limits a mask base to "the 2K patch budget" without giving a number. This
# is the largest 2K image any supported model returns (768x6144, 1:8).
_MASK_BASE_MAX_PATCHES = 4608
# The same for 1K. A larger base would come back smaller than it went in at 1K.
_1K_MAX_PATCHES = 1152
_MAX_ASPECT = 8.0
# Patches in a square image of each tier. Other shapes of the same tier come within
# a few percent, hence the margin.
_TIER_PATCHES = {"2K": 4096, "4K": 16_384, "8K": 65_536}
_NEARLY = 0.95
# Mask pixels strictly above this are editable; the rest are preserved.
_MASK_WHITE_THRESHOLD = 127
_OPAQUE_ALPHA = 255
_EXIF_ORIENTATION_TAG = 0x0112
# These EXIF orientations rotate by 90 degrees, which swaps width and height.
_ROTATED_ORIENTATIONS = frozenset({5, 6, 7, 8})

# Pillow signals a bad file with several unrelated exception types.
_PILLOW_ERRORS = (
    OSError,
    SyntaxError,
    ValueError,
    Image.DecompressionBombError,
)


def _oriented_size(image: Image.Image) -> tuple[int, int]:
    """Return (width, height) as displayed, after EXIF rotation."""
    if image.getexif().get(_EXIF_ORIENTATION_TAG) in _ROTATED_ORIENTATIONS:
        return image.height, image.width
    return image.width, image.height


def read_dimensions(path: Path) -> tuple[int, int]:
    """Return the displayed (width, height) of an image file.

    Args:
        path: Image file to read.

    Returns:
        Width and height after applying EXIF rotation.

    Raises:
        FileIOError: If the file is missing or is not a readable image.

    """
    try:
        with Image.open(path) as image:
            return _oriented_size(image)
    except _PILLOW_ERRORS as exc:
        msg = f"Cannot read image {path}: {exc}"
        raise FileIOError(msg) from exc


def _patches(width: int, height: int) -> int:
    """Return how many 32x32 px patches cover an image."""
    return math.ceil(width / _PATCH_PX) * math.ceil(height / _PATCH_PX)


def _is_2k_tier(width: int, height: int) -> bool:
    """Return True when an image is large enough to count as 2K-tier input."""
    return (
        _patches(width, height) > _2K_TIER_MIN_PATCHES
        or max(width, height) >= _2K_TIER_MIN_LONG_SIDE
    )


def upscale_size_warning(path: Path, size: str) -> str | None:
    """Return a warning when ``path`` is already as large as the ``size`` tier.

    Such a request is valid and billed, but cannot add any pixels.
    """
    width, height = read_dimensions(path)
    patches = _patches(width, height)
    if patches < _TIER_PATCHES[size] * _NEARLY:
        return None
    larger = next(
        (
            tier
            for tier, full in _TIER_PATCHES.items()
            if full > _TIER_PATCHES[size] and patches < full * _NEARLY
        ),
        None,
    )
    hint = f" Use --size {larger} to enlarge it." if larger else ""
    return (
        f"Warning: {path} is already {width}x{height}, so a {size} upscale adds no "
        f"pixels.{hint}"
    )


def check_upscale_source(path: Path, target_size: str) -> None:
    """Check that an image can be upscaled directly to ``target_size``.

    Args:
        path: Image to upscale.
        target_size: ``"2K"``, ``"4K"``, or ``"8K"``.

    Raises:
        ConfigError: If the image is outside the limits the API documents.

    """
    width, height = read_dimensions(path)
    if min(width, height) < _UPSCALE_MIN_SIDE or max(width, height) > _UPSCALE_MAX_SIDE:
        msg = (
            f"{path} is {width}x{height}; each side must be between "
            f"{_UPSCALE_MIN_SIDE} and {_UPSCALE_MAX_SIDE} px to upscale."
        )
        raise ConfigError(msg)
    if width * height > _UPSCALE_MAX_PIXELS:
        msg = f"{path} is {width}x{height}, which is already larger than 8K."
        raise ConfigError(msg)
    if max(width, height) / min(width, height) > _MAX_ASPECT:
        msg = f"{path} is {width}x{height}; the limit for upscaling is 8:1."
        raise ConfigError(msg)
    if target_size == "8K" and not _is_2k_tier(width, height):
        msg = (
            f"{path} is {width}x{height}, too small to upscale straight to 8K. "
            "Upscale it to 2K first, then upscale that result to 8K."
        )
        raise ConfigError(msg)


def check_mask(base: Path, mask: Path) -> str:
    """Check a hard-mask pair and pick an output size that keeps its detail.

    Args:
        base: Image to edit.
        mask: Black and white PNG; white marks the editable area.

    Returns:
        ``"1K"`` when the base image is no larger than a 1K output, otherwise
        ``"2K"``. The API defaults to 1K, which would shrink a larger base image
        and defeat the point of preserving its unmasked pixels.

    Raises:
        FileIOError: If either file is missing or unreadable.
        ConfigError: If the pair breaks a documented mask requirement.

    """
    try:
        with Image.open(base) as base_image:
            size = _oriented_size(base_image)
            has_transparency = has_transparent_pixels(base_image)
        with Image.open(mask) as mask_image:
            mask_format = mask_image.format
            mask_size = mask_image.size
            histogram = mask_image.convert("L").histogram()
    except _PILLOW_ERRORS as exc:
        msg = f"Cannot read mask pair {base} / {mask}: {exc}"
        raise FileIOError(msg) from exc

    width, height = size
    if mask_format != "PNG":
        msg = f"Mask {mask} must be a PNG file, got {mask_format}."
        raise ConfigError(msg)
    if mask_size != size:
        msg = (
            f"Mask {mask} is {mask_size[0]}x{mask_size[1]} but {base} is "
            f"{width}x{height}; they must match exactly."
        )
        raise ConfigError(msg)
    if not any(histogram[_MASK_WHITE_THRESHOLD + 1 :]):
        msg = f"Mask {mask} has no white pixels, so nothing would be editable."
        raise ConfigError(msg)
    if has_transparency:
        msg = f"{base} has transparent pixels; mask editing needs an opaque image."
        raise ConfigError(msg)
    if width * height < _MASK_BASE_MIN_PIXELS:
        msg = f"{base} is {width}x{height}; mask editing needs at least 512x512."
        raise ConfigError(msg)
    patches = _patches(width, height)
    if patches > _MASK_BASE_MAX_PATCHES:
        msg = (
            f"{base} is {width}x{height}; mask editing takes images up to 2K (about "
            "2048x2048). Shrink the image and its mask, then --upscale the result."
        )
        raise ConfigError(msg)
    if max(width, height) / min(width, height) > _MAX_ASPECT:
        msg = f"{base} is {width}x{height}; the limit for mask editing is 8:1."
        raise ConfigError(msg)
    return "1K" if patches <= _1K_MAX_PATCHES else "2K"


def has_transparent_pixels(image: Image.Image) -> bool:
    """Return True when at least one pixel is not fully opaque.

    The color mode alone is not enough: an opaque PNG can still be stored as
    RGBA with every alpha value at 255.
    """
    if "A" not in image.getbands() and "transparency" not in image.info:
        return False
    histogram = image.convert("RGBA").getchannel("A").histogram()
    return any(histogram[:_OPAQUE_ALPHA])


def file_has_transparency(path: Path) -> bool | None:
    """Return whether a saved image has transparent pixels.

    Args:
        path: Image file to inspect.

    Returns:
        ``None`` when the file cannot be inspected. Callers use this to decide
        whether to warn about an image that is already saved, so a failure here
        must never look like a failed generation.

    """
    try:
        with Image.open(path) as image:
            return has_transparent_pixels(image)
    except _PILLOW_ERRORS:
        return None


def nearest_aspect_ratio(path: Path, supported: Sequence[str]) -> str:
    """Return the supported ratio closest to an image's own shape.

    Args:
        path: Image whose shape should be matched.
        supported: Ratios to choose from, written like ``"16:9"``.

    Returns:
        The closest ratio, compared on a log scale so that 1:2 and 2:1 are
        equally far from 1:1.

    """
    width, height = read_dimensions(path)
    target = math.log(width / height)

    def distance(ratio: str) -> float:
        ratio_width, ratio_height = ratio.split(":")
        return abs(math.log(int(ratio_width) / int(ratio_height)) - target)

    return min(supported, key=distance)
