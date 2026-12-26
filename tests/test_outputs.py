"""Tests for scripts/_outputs.py: file naming, atomic writes, and rescue copies."""

from __future__ import annotations

import tempfile
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from scripts._gemini import OutputImage
    from scripts._outputs import OutputWriter

_PNG = b"\x89PNG\r\n\x1a\n"
_JPG = b"\xff\xd8\xff"


def _png(content: bytes = b"") -> OutputImage:
    from scripts._gemini import OutputImage

    return OutputImage(_PNG + content, "image/png")


def _writer(root: Path, *, is_draft: bool = False) -> OutputWriter:
    from scripts._outputs import OutputWriter

    return OutputWriter(root, is_draft)


def _names(writer: OutputWriter) -> list[str]:
    output = (writer.root / "output").resolve()
    return [path.resolve().relative_to(output).as_posix() for path in writer.paths]


class TestSplitExtension:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("a.png", ("a", ".png")),
            ("a.JPEG", ("a", ".JPEG")),
            ("a.tif", ("a", ".tif")),
            ("poster-v1.5", ("poster-v1.5", "")),
            ("logo.v2", ("logo.v2", "")),
            ("report.Q3", ("report.Q3", "")),
            ("plain", ("plain", "")),
            (".hidden", (".hidden", "")),
        ],
    )
    def test_only_real_extensions_are_split_off(
        self, name: str, expected: tuple[str, str]
    ) -> None:
        from scripts._outputs import split_extension

        assert split_extension(name) == expected


class TestAtomicWrite:
    def test_replaces_content_and_leaves_no_temporary_file(
        self, tmp_path: Path
    ) -> None:
        from scripts._outputs import atomic_write

        path = tmp_path / "x.txt"
        path.write_text("old")
        atomic_write(path, b"new")

        assert path.read_bytes() == b"new"
        assert list(tmp_path.iterdir()) == [path]

    def test_failure_keeps_the_old_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pathlib import Path as PathClass

        from scripts._outputs import atomic_write

        def half_written(self: Path, data: bytes) -> int:
            with self.open("wb") as handle:
                handle.write(data[:1])
            msg = "disk full"
            raise OSError(msg)

        path = tmp_path / "x.txt"
        path.write_text("precious")
        monkeypatch.setattr(PathClass, "write_bytes", half_written)
        with pytest.raises(OSError, match="disk full"):
            atomic_write(path, b"new")

        assert path.read_text() == "precious"
        assert list(tmp_path.iterdir()) == [path]

    def test_symlink_is_replaced_not_followed(self, tmp_path: Path) -> None:
        from scripts._outputs import atomic_write

        victim = tmp_path / "victim.txt"
        victim.write_text("untouched")
        link = tmp_path / "link.png"
        link.symlink_to(victim)

        atomic_write(link, _PNG)

        assert victim.read_text() == "untouched"
        assert not link.is_symlink()


class TestNaming:
    def test_typed_name_is_overwritten_but_made_up_names_are_not(
        self, tmp_path: Path
    ) -> None:
        first, second = _writer(tmp_path), _writer(tmp_path)
        for writer in (first, second):
            writer.save([(_png(), ""), (_png(), "_2")], tmp_path / "output/city.png")

        assert _names(first) == ["city.png", "city_2.png"]
        assert _names(second) == ["city.png", "city-2_2.png"]

    def test_a_set_moves_to_a_new_name_together(self, tmp_path: Path) -> None:
        """Filling gaps file by file would mix layers from two runs."""
        output = tmp_path / "output"
        output.mkdir()
        (output / "p_layer1.jpg").write_bytes(_JPG)

        writer = _writer(tmp_path)
        writer.save([(_png(), f"_layer{i}") for i in range(3)], output / "p.png")

        assert _names(writer) == [f"p-2_layer{i}.png" for i in range(3)]

    @pytest.mark.parametrize(
        ("typed", "data", "expected"),
        [
            ("a.tif", _PNG, ["a.png", "a_2.png"]),
            ("a.psd", _PNG, ["a.png", "a_2.png"]),
            ("a.jpeg", _JPG, ["a.jpeg", "a_2.jpeg"]),
            ("a.PNG", _PNG, ["a.PNG", "a_2.PNG"]),
            ("v1.5", _PNG, ["v1.5.png", "v1.5_2.png"]),
        ],
    )
    def test_one_image_and_several_follow_the_same_extension_rules(
        self, tmp_path: Path, typed: str, data: bytes, expected: list[str]
    ) -> None:
        from scripts._gemini import OutputImage

        mime = "image/png" if data == _PNG else "image/jpeg"
        image = OutputImage(data, mime)
        single = _writer(tmp_path / "one")
        single.save([(image, "")], tmp_path / typed)
        several = _writer(tmp_path / "two")
        several.save([(image, ""), (image, "_2")], tmp_path / typed)

        assert _names(single) == expected[:1]
        assert _names(several) == expected

    @pytest.mark.parametrize(
        ("name", "is_draft", "expected"),
        [
            ("x.png", False, "x.png"),
            ("x.png", True, "drafts/x.png"),
            ("x_final.png", False, "finals/x_final.png"),
        ],
    )
    def test_paths_outside_the_tree_are_filed_by_purpose(
        self, tmp_path: Path, name: str, is_draft: bool, expected: str
    ) -> None:
        writer = _writer(tmp_path, is_draft=is_draft)
        writer.save([(_png(), "")], tmp_path / "elsewhere" / name)

        assert _names(writer) == [expected]

    def test_wrong_mime_type_is_noted(self, tmp_path: Path) -> None:
        from scripts._gemini import OutputImage

        writer = _writer(tmp_path)
        writer.save([(OutputImage(_JPG, "image/png"), "")], tmp_path / "x.png")

        assert _names(writer) == ["x.jpg"]
        assert any("data is .jpg" in note for note in writer.notes)
        assert any("doesn't match actual format" in note for note in writer.notes)


class TestOnlyTheTypedNameIsReplaced:
    @pytest.fixture(autouse=True)
    def _older_files(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        output = tmp_path / "output"
        output.mkdir()
        for name in ("logo.png", "hero.jpg", "badge.svg"):
            (output / name).write_text("paid for earlier")
        monkeypatch.chdir(tmp_path)

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ("logo.png", "logo.png"),
            ("output/logo.png", "logo.png"),
            # No extension typed, so "logo.png" is not the name that was typed.
            ("logo", "logo-2.png"),
            # Moved under output/, so it is not the file that was named.
            ("client/logo.png", "logo-2.png"),
            ("../logo.png", "logo-2.png"),
            # Not an image extension, so it is part of the name.
            ("logo.v2", "logo.v2.png"),
        ],
    )
    def test_png_result(self, tmp_path: Path, typed: str, expected: str) -> None:
        from pathlib import Path as PathClass

        writer = _writer(tmp_path)
        writer.save([(_png(), "")], PathClass(typed))

        assert _names(writer) == [expected]
        kept = (tmp_path / "output/logo.png").read_bytes() == b"paid for earlier"
        assert kept is (expected != "logo.png")

    @pytest.mark.parametrize(
        ("typed", "expected", "older"),
        [
            ("hero.png", "hero-2.jpg", "hero.jpg"),
            ("badge.png", "badge-2.svg", "badge.svg"),
        ],
    )
    def test_corrected_extension(
        self, tmp_path: Path, typed: str, expected: str, older: str
    ) -> None:
        from pathlib import Path as PathClass

        from scripts._gemini import OutputImage

        data = _JPG if expected.endswith(".jpg") else b"<svg></svg>"
        writer = _writer(tmp_path)
        writer.save([(OutputImage(data, "image/png"), "")], PathClass(typed))

        assert _names(writer) == [expected]
        assert (tmp_path / "output" / older).read_text() == "paid for earlier"
        assert any(f"Saving as: {expected}" in note for note in writer.notes)

    def test_made_up_name_is_never_replaced(self, tmp_path: Path) -> None:
        writer = _writer(tmp_path)
        writer.save([(_png(), "")], tmp_path / "output/logo.png", replace=False)

        assert _names(writer) == ["logo-2.png"]

    def test_names_differing_only_in_case_count_as_taken(self, tmp_path: Path) -> None:
        """On a case-insensitive file system they are the same file."""
        writer = _writer(tmp_path)
        writer.save([(_png(), "")], tmp_path / "output/Logo.png", replace=False)

        assert _names(writer) == ["Logo-2.png"]

    def test_default_name_is_not_replaced_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts import _outputs

        monkeypatch.setattr(_outputs, "_default_name", MagicMock(return_value="logo"))
        writer = _writer(tmp_path)
        writer.save([(_png(), "")], None)

        assert _names(writer) == ["logo-2.png"]

    def test_bare_output_directory_name_stays_inside_output(
        self, tmp_path: Path
    ) -> None:
        """``-o output/`` once wrote ./output.png, beside the output directory."""
        from pathlib import Path as PathClass

        writer = _writer(tmp_path)
        writer.save([(_png(), "")], PathClass("output/"))

        assert _names(writer) == ["output.png"]
        assert not (tmp_path / "output.png").exists()

    def test_link_named_like_the_stem_does_not_lead_out_of_output(
        self, tmp_path: Path
    ) -> None:
        from pathlib import Path as PathClass

        from scripts._outputs import reanchor

        (tmp_path / "output/drafts").mkdir()
        (tmp_path / "latest").symlink_to(tmp_path / "output/drafts")

        assert reanchor(PathClass("latest"), tmp_path) == tmp_path / "output/latest"

    def test_uppercase_extensions_count_as_taken(self, tmp_path: Path) -> None:
        first, second = _writer(tmp_path), _writer(tmp_path)
        for writer in (first, second):
            writer.save([(_png(), "_layer0")], tmp_path / "output/p.PNG")

        assert _names(first) == ["p_layer0.PNG"]
        assert _names(second) == ["p-2_layer0.PNG"]


class TestWriteNew:
    def test_name_taken_after_the_check_is_not_replaced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts._outputs import write_new

        (tmp_path / "a.png").write_text("older")
        monkeypatch.setattr("os.path.lexists", MagicMock(return_value=False))

        path = write_new(tmp_path, "a", ".png", _PNG)

        assert path.name == "a-2.png"
        assert (tmp_path / "a.png").read_text() == "older"

    def test_skips_files_and_dangling_links(self, tmp_path: Path) -> None:
        from scripts._outputs import write_new

        (tmp_path / "a.png").write_text("older")
        (tmp_path / "a-2.png").symlink_to(tmp_path / "elsewhere")

        path = write_new(tmp_path, "a", ".png", _PNG)

        assert path.name == "a-3.png"
        assert (tmp_path / "a.png").read_text() == "older"
        assert not (tmp_path / "elsewhere").exists()

    def test_failure_leaves_no_partial_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pathlib import Path as PathClass

        from scripts._outputs import write_new

        real_open = PathClass.open

        def full_disk(self: Path, mode: str = "r", *args: object) -> object:
            handle = real_open(self, mode, *args)  # type: ignore[call-overload]
            handle.write = MagicMock(side_effect=OSError("disk full"))
            return handle

        monkeypatch.setattr(PathClass, "open", full_disk)
        with pytest.raises(OSError, match="disk full"):
            write_new(tmp_path, "a", ".png", _PNG)

        assert list(tmp_path.iterdir()) == []


class TestForbiddenColon:
    @pytest.mark.parametrize(
        "text",
        [
            "output/9:16.png",
            "9:16.png",
            "output/c:logo.png",
            "./c:logo.png",
            "out:put/logo.png",
            "output/logo.png:stream",
            "output/c:",
            "C:/pictures/a:b.png",
        ],
    )
    def test_refused_on_windows(
        self, text: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts._outputs import has_forbidden_colon

        monkeypatch.setattr("scripts._outputs._IS_WINDOWS", True)

        assert has_forbidden_colon(PureWindowsPath(text))

    @pytest.mark.parametrize(
        "text",
        [
            "output/logo.png",
            "C:/pictures/logo.png",
            "c:logo.png",
            "//server/share/logo.png",
            "//?/C:/pictures/logo.png",
        ],
    )
    def test_drives_are_allowed(
        self, text: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts._outputs import has_forbidden_colon

        monkeypatch.setattr("scripts._outputs._IS_WINDOWS", True)

        assert not has_forbidden_colon(PureWindowsPath(text))

    def test_colon_is_ordinary_elsewhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from scripts._outputs import has_forbidden_colon

        monkeypatch.setattr("scripts._outputs._IS_WINDOWS", False)

        assert not has_forbidden_colon(PurePosixPath("output/9:16.png"))


class TestFailures:
    def test_one_blocked_file_does_not_stop_the_others(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rescue = tmp_path / "rescue"
        rescue.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(rescue))
        (tmp_path / "output/a.png").mkdir(parents=True)

        writer = _writer(tmp_path)
        images = [_png(b"1"), _png(b"2")]
        writer.save([(images[0], ""), (images[1], "_2")], tmp_path / "output/a.png")

        assert _names(writer) == ["a_2.png"]
        [failure] = writer.failures
        [copy] = rescue.rglob("*.png")
        assert str(copy) in failure
        assert copy.read_bytes() == images[0].data

    def test_says_so_when_no_copy_could_be_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
        (tmp_path / "output/a.png").mkdir(parents=True)

        writer = _writer(tmp_path)
        writer.save([(_png(), "")], tmp_path / "output/a.png")

        assert "could not be saved anywhere else" in writer.failures[0]
