"""Tests for scripts/_preflight.py: local checks on real image files."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image


def _save(path: Path, size: tuple[int, int], mode: str = "RGB", color: Any = 0) -> Path:
    Image.new(mode, size, color).save(path)
    return path


def _save_rotated(path: Path, size: tuple[int, int], orientation: int) -> Path:
    exif = Image.Exif()
    exif[0x0112] = orientation
    Image.new("RGB", size).save(path, exif=exif)
    return path


class TestUpscaleSizeWarning:
    @pytest.mark.parametrize(
        ("dimensions", "size", "expected"),
        [
            ((1024, 1024), "2K", None),
            ((1536, 1536), "2K", None),
            ((2048, 2048), "2K", "Use --size 4K"),
            ((2720, 1530), "2K", "Use --size 4K"),
            ((2048, 2048), "4K", None),
            ((5440, 3060), "4K", "Use --size 8K"),
            ((8192, 8192), "8K", "adds no pixels."),
            # A tier that would add nothing either is not suggested.
            ((4096, 4096), "2K", "Use --size 8K"),
            ((8192, 8192), "2K", "adds no pixels."),
            ((8192, 8192), "4K", "adds no pixels."),
        ],
    )
    def test_warns_only_when_nothing_can_be_gained(
        self,
        monkeypatch: pytest.MonkeyPatch,
        dimensions: tuple[int, int],
        size: str,
        expected: str | None,
    ) -> None:
        from scripts import _preflight

        monkeypatch.setattr(
            _preflight, "read_dimensions", MagicMock(return_value=dimensions)
        )
        warning = _preflight.upscale_size_warning(Path("x.png"), size)

        if expected is None:
            assert warning is None
        else:
            assert warning is not None
            assert warning.endswith(
                "adds no pixels."
                if expected == "adds no pixels."
                else f"{expected} to enlarge it."
            )


class TestReadDimensions:
    @pytest.mark.parametrize(
        ("orientation", "expected"),
        [(1, (40, 20)), (3, (40, 20)), (5, (20, 40)), (6, (20, 40)), (8, (20, 40))],
    )
    def test_applies_exif_rotation(
        self, tmp_path: Path, orientation: int, expected: tuple[int, int]
    ) -> None:
        from scripts._preflight import read_dimensions

        path = _save_rotated(tmp_path / "phone.jpg", (40, 20), orientation)

        assert read_dimensions(path) == expected

    def test_decompression_bomb_raises_file_io_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts._config import FileIOError
        from scripts._preflight import read_dimensions

        path = _save(tmp_path / "bomb.png", (100, 100))
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)

        with pytest.raises(FileIOError, match=r"bomb\.png"):
            read_dimensions(path)

    @pytest.mark.parametrize("content", [None, b"not an image"])
    def test_unreadable_file_raises_file_io_error(
        self, tmp_path: Path, content: bytes | None
    ) -> None:
        from scripts._config import FileIOError
        from scripts._preflight import read_dimensions

        path = tmp_path / "bad.png"
        if content is not None:
            path.write_bytes(content)

        with pytest.raises(FileIOError, match=r"bad\.png"):
            read_dimensions(path)


class TestCheckUpscaleSource:
    @pytest.mark.parametrize(
        ("size", "target"),
        [
            ((16, 16), "2K"),
            ((1024, 1024), "4K"),
            ((800, 100), "4K"),
            ((2048, 1025), "8K"),
            ((4096, 512), "8K"),
        ],
    )
    def test_accepts(self, tmp_path: Path, size: tuple[int, int], target: str) -> None:
        from scripts._preflight import check_upscale_source

        check_upscale_source(_save(tmp_path / "in.png", size), target)

    @pytest.mark.parametrize(
        ("size", "target", "message"),
        [
            ((15, 100), "2K", "between 16 and 16384"),
            ((801, 100), "2K", "8:1"),
            ((16385, 2100), "4K", "between 16 and 16384"),
            ((2048, 1024), "8K", "Upscale it to 2K first"),
        ],
    )
    def test_rejects(
        self, tmp_path: Path, size: tuple[int, int], target: str, message: str
    ) -> None:
        from scripts._config import ConfigError
        from scripts._preflight import check_upscale_source

        with pytest.raises(ConfigError, match=message):
            check_upscale_source(_save(tmp_path / "in.png", size), target)

    def test_rejects_more_pixels_than_8k(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts import _preflight
        from scripts._config import ConfigError

        monkeypatch.setattr(_preflight, "_UPSCALE_MAX_PIXELS", 100 * 100)
        with pytest.raises(ConfigError, match="already larger than 8K"):
            _preflight.check_upscale_source(
                _save(tmp_path / "in.png", (101, 100)), "4K"
            )


class TestCheckMask:
    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            ((512, 512), "1K"),
            ((1024, 1024), "1K"),
            ((1376, 768), "1K"),
            ((3072, 384), "1K"),
            ((1600, 900), "2K"),
            ((1920, 1080), "2K"),
            ((2048, 2048), "2K"),
            ((768, 6144), "2K"),
        ],
    )
    def test_valid_pair_returns_output_size(
        self, tmp_path: Path, size: tuple[int, int], expected: str
    ) -> None:
        from scripts._preflight import check_mask

        base = _save(tmp_path / "base.png", size)
        mask = _save(tmp_path / "mask.png", size, "L", 255)

        assert check_mask(base, mask) == expected

    @pytest.mark.parametrize(
        ("size", "changes", "message"),
        [
            ((600, 600), {"mask_name": "m.jpg"}, "must be a PNG"),
            ((600, 600), {"mask_size": (599, 600)}, "match exactly"),
            ((600, 600), {"white": 127}, "no white pixels"),
            ((600, 600), {"base_mode": "RGBA"}, "transparent pixels"),
            ((500, 500), {}, "at least 512x512"),
            ((3000, 300), {}, "8:1"),
            ((4032, 3024), {}, "up to 2K"),
        ],
    )
    def test_invalid_pair_raises(
        self,
        tmp_path: Path,
        size: tuple[int, int],
        changes: dict[str, Any],
        message: str,
    ) -> None:
        from scripts._config import ConfigError
        from scripts._preflight import check_mask

        base = _save(tmp_path / "base.png", size, changes.get("base_mode", "RGB"))
        mask = _save(
            tmp_path / changes.get("mask_name", "m.png"),
            changes.get("mask_size", size),
            "L",
            changes.get("white", 255),
        )

        with pytest.raises(ConfigError, match=message):
            check_mask(base, mask)

    def test_mask_matches_the_displayed_size_and_counts_128_as_white(
        self, tmp_path: Path
    ) -> None:
        from scripts._preflight import check_mask

        base = _save_rotated(tmp_path / "phone.jpg", (800, 600), 6)
        mask = _save(tmp_path / "mask.png", (600, 800), "L", 128)

        assert check_mask(base, mask) == "1K"

    def test_missing_mask_raises_file_io_error(self, tmp_path: Path) -> None:
        from scripts._config import FileIOError
        from scripts._preflight import check_mask

        base = _save(tmp_path / "base.png", (600, 600))
        with pytest.raises(FileIOError, match="Cannot read mask pair"):
            check_mask(base, tmp_path / "gone.png")


class TestFileHasTransparency:
    @pytest.mark.parametrize(
        ("mode", "color", "expected"),
        [
            ("RGB", (0, 0, 0), False),
            ("RGBA", (0, 0, 0, 255), False),
            ("RGBA", (0, 0, 0, 254), True),
        ],
    )
    def test_reads_alpha_values_not_just_the_mode(
        self, tmp_path: Path, mode: str, color: Any, expected: bool
    ) -> None:
        from scripts._preflight import file_has_transparency

        path = _save(tmp_path / "x.png", (4, 4), mode, color)

        assert file_has_transparency(path) is expected

    def test_reads_transparency_of_palette_images(self, tmp_path: Path) -> None:
        from scripts._preflight import file_has_transparency

        path = tmp_path / "x.png"
        Image.new("P", (4, 4), 0).save(path, transparency=0)

        assert file_has_transparency(path) is True

    def test_uninspectable_file_returns_none(self, tmp_path: Path) -> None:
        from scripts._preflight import file_has_transparency

        path = tmp_path / "x.png"
        path.write_bytes(b"nope")

        assert file_has_transparency(path) is None


class TestNearestAspectRatio:
    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            ((1000, 1000), "1:1"),
            ((1920, 1080), "16:9"),
            ((1080, 1920), "9:16"),
            ((1000, 700), "3:2"),
            ((4000, 100), "8:1"),
        ],
    )
    def test_picks_closest(
        self, tmp_path: Path, size: tuple[int, int], expected: str
    ) -> None:
        from scripts._config import ASPECT_RATIOS
        from scripts._preflight import nearest_aspect_ratio

        path = _save(tmp_path / "x.png", size)

        assert nearest_aspect_ratio(path, ASPECT_RATIOS) == expected
