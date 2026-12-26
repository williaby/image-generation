"""Tests for the generation modes added with Nano Banana 3.

These run ``main()`` or the public functions end to end with only the network
client replaced, and with real image files, so naming, preflight checks, option
defaults, and the outgoing request are covered together.
"""

from __future__ import annotations

import base64
import io
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
from PIL import Image

_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><text>EST. 1998</text></svg>'


def _image_bytes(
    size: tuple[int, int] = (64, 64), mode: str = "RGB", fmt: str = "PNG"
) -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size).save(buffer, fmt)
    return buffer.getvalue()


def _block(data: bytes, mime_type: str = "image/png") -> dict[str, Any]:
    encoded = base64.standard_b64encode(data).decode("ascii")
    return {"type": "image", "mime_type": mime_type, "data": encoded}


class _Gemini:
    """The replaced network client: scripted output, recorded requests."""

    def __init__(self, root: Path) -> None:
        self.output = root / "output"
        self.create = MagicMock()
        self.respond([_block(_image_bytes())])

    def respond(
        self,
        content: list[dict[str, Any]],
        before: list[dict[str, Any]] | None = None,
        **fields: Any,
    ) -> None:
        from google.genai import interactions

        self.create.return_value = interactions.Interaction.model_validate(
            {
                "id": "v1_abc",
                "status": "completed",
                "steps": [
                    *(before or []),
                    {"type": "model_output", "content": content},
                ],
                **fields,
            }
        )

    @property
    def request(self) -> dict[str, Any]:
        return dict(self.create.call_args.kwargs)

    def saved(self) -> list[str]:
        files = (p for p in self.output.rglob("*") if p.is_file())
        return sorted(p.relative_to(self.output).as_posix() for p in files)


@pytest.fixture
def gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Gemini:
    """Run the CLI against a temporary repo root and a scripted client."""
    from scripts import generate_image as mod

    fake = _Gemini(tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "examples").mkdir()
    monkeypatch.setattr(mod, "__file__", str(tmp_path / "scripts/generate_image.py"))
    client = MagicMock(interactions=fake)
    monkeypatch.setattr(mod.genai, "Client", MagicMock(return_value=client))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    return fake


def _main(monkeypatch: pytest.MonkeyPatch, *argv: object) -> int:
    from scripts import generate_image as mod

    monkeypatch.setattr("sys.argv", ["generate_image.py", *map(str, argv)])
    with pytest.raises(SystemExit) as exc_info:
        mod.main()
    code = exc_info.value.code
    assert isinstance(code, int)
    return code


@pytest.fixture
def photo(tmp_path: Path) -> Path:
    """A 1600x900 opaque source image outside the output tree."""
    path = tmp_path / "photo.png"
    path.write_bytes(_image_bytes((1600, 900)))
    return path


class TestEntryPoint:
    def test_script_runs_as_documented(self, tmp_path: Path) -> None:
        """The README runs the file directly; importing it hides path bugs."""
        script = Path(__file__).resolve().parent.parent / "scripts/generate_image.py"

        result = subprocess.run(  # noqa: S603 -- fixed argv, own script
            [sys.executable, str(script), "--list-models"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

        assert result.returncode == 0, result.stderr
        assert "gemini-nano-banana-3" in result.stdout


class TestDefaults:
    def test_default_request_is_nb3_png_and_not_stored(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _main(monkeypatch, "a cat", "-o", "cat.png") == 0

        assert gemini.request == {
            "model": "gemini-nano-banana-3",
            "input": [{"type": "text", "text": "a cat"}],
            "store": False,
            "response_format": {"type": "image", "mime_type": "image/png"},
        }
        assert gemini.saved() == ["cat.png"]

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["-o", "x.jpg"], "image/jpeg"),
            (["-o", "x.JPEG"], "image/jpeg"),
            (["-o", "x.jpg", "--format", "png"], "image/png"),
            (["-o", "x.jpg", "--background", "transparent"], "image/png"),
            (["--format", "jpeg"], "image/jpeg"),
        ],
    )
    def test_output_format_follows_flags_then_file_name(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        expected: str,
    ) -> None:
        _main(monkeypatch, "a cat", *argv)

        assert gemini.request["response_format"]["mime_type"] == expected

    def test_jpeg_extension_spelling_is_kept(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gemini.respond([_block(_image_bytes(fmt="JPEG"), "image/jpeg")])

        _main(monkeypatch, "a cat", "-o", "x.jpeg")

        assert gemini.saved() == ["x.jpeg"]

    def test_format_is_not_sent_to_models_without_it(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _main(monkeypatch, "a cat", "--model", "pro", "-o", "x.png")

        assert gemini.request["response_format"] == {"type": "image"}

    def test_registry_records_only_settings_that_were_sent(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _main(monkeypatch, "plain", "-o", "a.png")
        _main(monkeypatch, "wide", "-o", "b.png", "--aspect", "21:9", "--search")

        registry = (tmp_path / "examples/PROMPTS.md").read_text(encoding="utf-8")
        assert "| a.png | Nano Banana 3 |" in registry
        assert "| plain | model defaults |" in registry
        assert "| wide | --aspect 21:9 --search |" in registry

    def test_registry_records_format_and_storage(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _main(monkeypatch, "one", "-o", "a.png", "--format", "jpeg", "--store")
        _main(monkeypatch, "two", "-o", "b.png", "--continue", "v1_private")

        registry = (tmp_path / "examples/PROMPTS.md").read_text(encoding="utf-8")
        assert "| one | --format jpeg --store |" in registry
        assert "| two | --continue |" in registry
        assert "v1_private" not in registry

    def test_heic_photo_is_labelled_as_heic(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        photo = tmp_path / "phone.heic"
        photo.write_bytes(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic")

        assert _main(monkeypatch, "x", "-r", photo) == 0

        assert gemini.request["input"][0]["mime_type"] == "image/heic"

    def test_unrecognized_reference_fails_before_paying(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        notes = tmp_path / "notes.png"
        notes.write_text("not an image")

        assert _main(monkeypatch, "x", "-r", notes) == 1

        assert "not an image format Gemini accepts" in capsys.readouterr().err
        gemini.create.assert_not_called()

    def test_verbose_asks_for_thoughts_and_shows_all_billed_tokens(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        usage = {
            "total_input_tokens": 17,
            "total_output_tokens": 1680,
            "total_thought_tokens": 1072,
        }
        gemini.respond([_block(_image_bytes())], usage=usage)

        _main(monkeypatch, "x", "--verbose")

        assert gemini.request["generation_config"] == {"thinking_summaries": "auto"}
        assert "Tokens: 17 in, 1680 out, 1072 thinking" in capsys.readouterr().out


class TestMultipleImages:
    def test_first_image_keeps_the_requested_name(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gemini.respond([_block(_image_bytes((n, n))) for n in (8, 9, 10)])

        assert _main(monkeypatch, "three cats", "-o", "cat.png") == 0

        assert gemini.saved() == ["cat.png", "cat_2.png", "cat_3.png"]
        with Image.open(gemini.output / "cat.png") as image:
            assert image.size == (8, 8)

    def test_unnamed_images_share_one_base_name(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gemini.respond([_block(_image_bytes())] * 2)

        _main(monkeypatch, "two cats")

        first, second = gemini.saved()
        assert second == first.replace(".png", "_2.png")

    def test_outputs_cannot_escape_the_output_tree(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        gemini.respond([_block(_image_bytes())] * 2)

        _main(monkeypatch, "x", "-o", "output/../../../evil.png")

        assert gemini.saved() == ["evil.png", "evil_2.png"]

    def test_topaz_runs_on_every_image(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts import generate_image as mod

        enhance = MagicMock(return_value=Path("enhanced.png"))
        monkeypatch.setattr(mod, "topaz_enhance_image", enhance)
        monkeypatch.setenv("TOPAZ_API_KEY", "fake-key")
        gemini.respond([_block(_image_bytes())] * 2)

        _main(monkeypatch, "x", "-o", "a.png", "--topaz")

        names = [call.kwargs["input_path"].name for call in enhance.call_args_list]
        assert names == ["a.png", "a_2.png"]

    def test_partial_result_is_saved_with_a_warning(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        gemini.respond([_block(_image_bytes())], status="incomplete")

        assert _main(monkeypatch, "x", "-o", "a.png") == 0

        assert gemini.saved() == ["a.png"]
        assert "status 'incomplete'" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("environment", "message"),
        [
            ({}, "needs TOPAZ_API_KEY"),
            ({"TOPAZ_API_KEY": "k"}, "sharpen must be between"),
        ],
    )
    def test_topaz_problems_surface_before_gemini_is_paid(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        environment: dict[str, str],
        message: str,
    ) -> None:
        monkeypatch.delenv("TOPAZ_API_KEY", raising=False)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        argv = ["--topaz-sharpen", "5"] if environment else []

        assert _main(monkeypatch, "x", "--topaz", *argv) == 1

        assert message in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestPaidImagesSurvive:
    """Requests are not stored, so an image that is not saved is gone for good."""

    @pytest.fixture
    def _chatty(self, gemini: _Gemini) -> None:
        gemini.respond(
            [{"type": "text", "text": "Done \u2728 \ud83d"}, _block(_image_bytes())],
            before=[
                {"type": "thought", "summary": [{"type": "text", "text": "hm \u2728"}]}
            ],
        )

    @pytest.mark.usefixtures("_chatty")
    def test_text_the_terminal_cannot_show(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = io.BytesIO()
        terminal = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)
        monkeypatch.setattr(sys, "stdout", terminal)

        assert _main(monkeypatch, "a cat", "-o", "cat.png", "--verbose") == 0

        assert gemini.saved() == ["cat.png"]
        assert b"Model response: Done ? ?" in raw.getvalue()

    @pytest.mark.usefixtures("_chatty")
    @pytest.mark.parametrize("argv", [["a cat"], ["--upscale", "in.png"]])
    def test_closed_pipe(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        """The reader of ``| head`` goes away once the request has been sent."""

        class Pipe(io.StringIO):
            def write(self, text: str) -> int:
                if gemini.create.called:
                    raise BrokenPipeError
                return len(text)

        monkeypatch.chdir(tmp_path)
        (tmp_path / "in.png").write_bytes(_image_bytes())
        monkeypatch.setattr(sys, "stdout", Pipe())

        assert _main(monkeypatch, *argv, "-o", "cat.png") == 1

        assert gemini.saved() == ["cat.png"]
        registry = (tmp_path / "examples/PROMPTS.md").read_text(encoding="utf-8")
        assert "### cat.png" in registry
        assert "report as a bug" not in capsys.readouterr().err

    def test_unusable_layer_is_reported_and_does_not_renumber_the_rest(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        good = _block(_image_bytes())
        gemini.respond([good, {**good, "data": "@@"}, good])

        assert _main(monkeypatch, "x", "--layers", "-o", "p.png") == 1

        assert gemini.saved() == ["p_layer0.png", "p_layer2.png"]
        err = capsys.readouterr().err
        assert "image 2 arrived without usable data" in err
        assert "Only 2 of 3 images arrived" in err

    def test_one_blocked_file_does_not_lose_the_others(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
        (gemini.output / "x.png").mkdir(parents=True)
        gemini.respond([_block(_image_bytes())] * 2)

        assert _main(monkeypatch, "x", "-o", "x.png") == 1

        assert gemini.saved() == ["x_2.png"]
        captured = capsys.readouterr()
        assert "x_2.png" in captured.out
        assert "Failed to write image" in captured.err
        assert list(tmp_path.glob("generate-image-*/image.png"))

    def test_api_errors_are_shown_even_when_images_arrived(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        errors = [{"code": "SAFETY", "message": "one layer was blocked"}]
        gemini.respond([_block(_image_bytes())], errors=errors)

        assert _main(monkeypatch, "x", "-o", "x.png") == 0

        assert "one layer was blocked" in capsys.readouterr().err

    def test_failed_registry_write_keeps_the_history(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from scripts import _outputs

        registry = tmp_path / "examples/PROMPTS.md"
        registry.write_text("precious history", encoding="utf-8")
        real_write = _outputs.atomic_write

        def full_disk(path: Path, data: bytes) -> None:
            if path.name == "PROMPTS.md":
                raise OSError("disk full")
            real_write(path, data)

        monkeypatch.setattr(_outputs, "atomic_write", full_disk)

        assert _main(monkeypatch, "x", "-o", "x.png") == 0

        assert registry.read_text(encoding="utf-8") == "precious history"

    def test_unreadable_registry_is_only_a_warning(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        registry = tmp_path / "examples/PROMPTS.md"
        registry.write_bytes(b"history \xff")

        assert _main(monkeypatch, "x", "-o", "x.png") == 0

        captured = capsys.readouterr()
        assert "PROMPTS.md update failed" in captured.err
        assert "x.png" in captured.out
        assert registry.read_bytes() == b"history \xff"

    @pytest.mark.usefixtures("photo")
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["--finalize", "photo.png"], "finals/photo_final.png"),
            (["redder", "--finalize", "photo.png"], "finals/photo_final.png"),
            (["a fox", "--story-parts", "2"], "story_part1.png"),
        ],
    )
    def test_made_up_name_taken_during_the_request(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        argv: list[str],
        expected: str,
    ) -> None:
        """Another run can finish while this one waits for Gemini."""
        monkeypatch.chdir(tmp_path)
        other = gemini.output / expected
        response = gemini.create.return_value

        def another_run_finishes(**_: object) -> object:
            if not other.exists():
                other.parent.mkdir(parents=True, exist_ok=True)
                other.write_text("the other run's image")
            return response

        gemini.create.side_effect = another_run_finishes

        assert _main(monkeypatch, *argv) == 0

        assert other.read_text() == "the other run's image"
        assert expected.replace(".png", "-2.png") in gemini.saved()


class TestApiKeyStaysPrivate:
    def test_crash_report_does_not_contain_the_key(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The message asks users to paste this traceback into a bug report."""
        from scripts import _gemini

        monkeypatch.setenv("GEMINI_API_KEY", "AIza-very-secret")
        monkeypatch.setattr(
            _gemini, "require_images", MagicMock(side_effect=RuntimeError("bug"))
        )

        assert _main(monkeypatch, "x") == 1

        err = capsys.readouterr().err
        assert "report as a bug" in err
        assert "in generate_images" in err
        assert "AIza-very-secret" not in err


class TestTransparency:
    def test_transparent_result_does_not_warn(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        gemini.respond([_block(_image_bytes(mode="RGBA"))])

        _main(monkeypatch, "an icon", "--background", "transparent")

        assert gemini.request["response_format"]["background"] == "transparent"
        assert "Warning" not in "".join(capsys.readouterr())

    def test_opaque_result_and_conflicting_prompt_warn(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _main(
            monkeypatch, "an icon on a white background", "--background", "transparent"
        )

        captured = capsys.readouterr()
        assert "mentions 'white background'" in captured.out
        assert "is fully opaque" in captured.err


class TestMask:
    @pytest.fixture
    def mask(self, tmp_path: Path) -> Path:
        path = tmp_path / "mask.png"
        Image.new("L", (1600, 900), 255).save(path)
        return path

    def test_base_then_mask_then_other_references(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        mask: Path,
    ) -> None:
        extra = photo.with_name("extra.png")
        extra.write_bytes(_image_bytes())

        code = _main(monkeypatch, "new sign", "-r", photo, "-r", extra, "--mask", mask)

        assert code == 0
        roles = [
            block.get("annotations", [{}])[0].get("reference_type")
            for block in gemini.request["input"]
        ]
        assert roles == ["base_image", "mask", None, None]
        assert gemini.request["input"][-1] == {"type": "text", "text": "new sign"}

    def test_output_size_follows_the_base_image(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        mask: Path,
    ) -> None:
        _main(monkeypatch, "x", "-r", photo, "--mask", mask)
        assert gemini.request["response_format"]["image_size"] == "2K"

        _main(monkeypatch, "x", "-r", photo, "--mask", mask, "--size", "4K")
        assert gemini.request["response_format"]["image_size"] == "4K"

    def test_mask_needs_a_model_that_supports_it(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        mask: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        argv = ("x", "-r", photo, "--mask", mask, "--model", "pro")
        assert _main(monkeypatch, *argv) == 1

        assert "--mask is not supported" in capsys.readouterr().err
        gemini.create.assert_not_called()

    def test_registry_lists_the_mask_file(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        mask: Path,
        tmp_path: Path,
    ) -> None:
        _main(monkeypatch, "x", "-r", photo, "--mask", mask, "-o", "m.png")

        registry = (tmp_path / "examples/PROMPTS.md").read_text(encoding="utf-8")
        assert "  - photo.png\n  - mask.png\n" in registry

    def test_mask_without_reference_fails_before_paying(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        mask: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert _main(monkeypatch, "x", "--mask", mask) == 1

        assert "add -r IMAGE" in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestLayers:
    def test_splits_a_reference_without_a_prompt(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        from scripts._gemini import DEFAULT_LAYER_PROMPT

        gemini.respond([_block(_image_bytes(mode=m)) for m in ("RGB", "RGBA", "RGBA")])

        assert _main(monkeypatch, "--layers", "-r", photo, "-o", "poster.png") == 0

        request = gemini.request
        assert request["input"][-1]["text"].startswith(DEFAULT_LAYER_PROMPT)
        assert request["generation_config"] == {"thinking_level": "high"}
        assert request["response_format"] == {
            "type": "image",
            "aspect_ratio": "16:9",
            "mime_type": "image/png",
        }
        assert gemini.saved() == [f"poster_layer{i}.png" for i in range(3)]

    def test_explicit_settings_win(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        _main(
            monkeypatch,
            *("sky, tower", "--layers", "-r", photo),
            *("--aspect", "1:1", "--thinking", "medium"),
        )

        assert gemini.request["generation_config"] == {"thinking_level": "medium"}
        assert gemini.request["response_format"]["aspect_ratio"] == "1:1"

    def test_layers_are_png_even_for_a_jpeg_name(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _main(monkeypatch, "x", "--layers", "-o", "x.jpg")

        assert gemini.request["response_format"]["mime_type"] == "image/png"

    def test_single_layer_warns(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _main(monkeypatch, "a poster", "--layers", "-o", "p.png")

        assert gemini.saved() == ["p_layer0.png"]
        assert "single layer" in capsys.readouterr().err

    def test_layers_alone_prints_help(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _main(monkeypatch, "--layers") == 1
        gemini.create.assert_not_called()


class TestSvg:
    def test_saves_vector_and_preview(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        gemini.respond(
            [_block(_image_bytes()), _block(_SVG, "image/svg+xml")],
        )

        assert _main(monkeypatch, "a badge", "--svg", "-o", "badge.svg") == 0

        assert gemini.request["response_format"] == {"type": "image"}
        assert gemini.saved() == ["badge.svg", "badge_preview.png"]
        assert (gemini.output / "badge.svg").read_bytes() == _SVG
        registry = (tmp_path / "examples/PROMPTS.md").read_text(encoding="utf-8")
        assert "| badge.svg |" in registry

    @pytest.mark.parametrize(
        ("flag", "hint"), [("--svg", "x_preview.png --size 2K"), ("--layers", None)]
    )
    def test_draft_hint_only_names_files_that_can_be_finalized(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        flag: str,
        hint: str | None,
    ) -> None:
        gemini.respond([_block(_SVG, "image/svg+xml"), _block(_image_bytes())])

        _main(monkeypatch, "x", flag, "--draft-mode", "-o", "x")

        out = capsys.readouterr().out
        if hint is None:
            assert "Draft complete!" not in out
        else:
            assert hint in out

    def test_missing_vector_still_saves_the_preview(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert _main(monkeypatch, "a badge", "--svg", "-o", "badge.svg") == 0

        assert gemini.saved() == ["badge_preview.png"]
        assert "no SVG" in capsys.readouterr().err

    def test_svg_cannot_be_used_as_a_reference(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = tmp_path / "badge.svg"
        source.write_bytes(_SVG)

        assert _main(monkeypatch, "make it red", "-r", source) == 1

        assert "only accepts raster images" in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestGrounding:
    def test_sources_and_required_suggestions_are_kept(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        note = {"type": "url_citation", "url": "https://a.example", "title": "Atlas"}
        gemini.respond(
            [
                {"type": "text", "text": "Based on a map.", "annotations": [note]},
                _block(_image_bytes()),
            ],
            before=[
                {
                    "type": "google_search_result",
                    "call_id": "c1",
                    "result": [{"search_suggestions": "<div>chips</div>"}],
                }
            ],
        )

        _main(monkeypatch, "a map", "--search", "--image-search", "-o", "map.png")

        assert gemini.request["tools"][0]["search_types"] == [
            "web_search",
            "image_search",
        ]
        assert "Atlas: https://a.example" in capsys.readouterr().out
        sidecar = gemini.output / "map.search.html"
        assert sidecar.read_text(encoding="utf-8") == "<div>chips</div>"


class TestStoredInteractions:
    def test_store_prints_how_to_continue(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _main(monkeypatch, "a logo", "--store")

        assert gemini.request["store"] is True
        assert "--continue v1_abc\n" in capsys.readouterr().out

        _main(monkeypatch, "a logo", "--store", "--model", "flash")

        assert "--continue v1_abc --model lite\n" in capsys.readouterr().out

    def test_continue_sends_the_previous_id_and_stores(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _main(monkeypatch, "make it blue", "--continue", "v1_before")

        assert gemini.request["previous_interaction_id"] == "v1_before"
        assert gemini.request["store"] is True

    def test_interaction_id_is_not_advertised_when_not_stored(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _main(monkeypatch, "a logo")

        assert "--continue" not in capsys.readouterr().out


class TestUpscale:
    def test_upscales_each_image_in_order(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        tmp_path: Path,
    ) -> None:
        other = tmp_path / "other.png"
        other.write_bytes(_image_bytes((100, 100)))
        gemini.respond([_block(_image_bytes((n, n))) for n in (8, 9)])

        assert _main(monkeypatch, "--upscale", photo, other, "--size", "4K") == 0

        assert [block["type"] for block in gemini.request["input"]] == ["image"] * 2
        assert gemini.request["generation_config"] == {
            "image_config": {"task": "upscale"}
        }
        assert gemini.request["response_format"] == {
            "type": "image",
            "image_size": "4K",
            "mime_type": "image/png",
        }
        assert gemini.saved() == ["other_4k.png", "photo_4k.png"]
        with Image.open(gemini.output / "photo_4k.png") as image:
            assert image.size == (8, 8)

    def test_defaults_to_2k_and_honors_output_name(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        gemini.respond([_block(_image_bytes(fmt="JPEG"), "image/jpeg")])

        _main(monkeypatch, "--upscale", photo, "-o", "big.jpg")

        assert gemini.request["response_format"]["image_size"] == "2K"
        assert gemini.request["response_format"]["mime_type"] == "image/jpeg"
        assert gemini.saved() == ["big.jpg"]

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            (None, ["a-2_2k.png", "a_2k.png"]),
            ("big.png", ["big_1.png", "big_2.png"]),
        ],
    )
    def test_same_named_inputs_do_not_overwrite_each_other(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        output: str | None,
        expected: list[str],
    ) -> None:
        sources = [tmp_path / "one/a.png", tmp_path / "two/a.png"]
        for source in sources:
            source.parent.mkdir()
            source.write_bytes(_image_bytes())
        gemini.respond([_block(_image_bytes())] * 2)

        _main(monkeypatch, "--upscale", *sources, *(["-o", output] if output else []))

        assert gemini.saved() == expected

    def test_made_up_names_never_replace_a_file(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An earlier paid result may itself be one of the inputs."""
        gemini.output.mkdir()
        sources = [gemini.output / name for name in ("gl.png", "gl_2k.png")]
        for source in sources:
            source.write_bytes(_image_bytes((5, 5), mode="RGBA"))
        monkeypatch.setattr("scripts._preflight.check_upscale_source", MagicMock())
        gemini.respond([_block(_image_bytes((n, n))) for n in (8, 9)])

        assert _main(monkeypatch, "--upscale", *sources) == 0

        assert gemini.saved() == [
            *("gl-2_2k.png", "gl.png", "gl_2k.png", "gl_2k_2k.png"),
        ]
        with Image.open(gemini.output / "gl_2k.png") as image:
            assert image.size == (5, 5)

    def test_missing_result_fails_and_is_not_named_after_a_source(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """With one of two missing there is no telling which one arrived."""
        assert _main(monkeypatch, "--upscale", photo, photo) == 1

        [name] = gemini.saved()
        assert name.startswith("generated_")
        assert "Only 1 of 2 images arrived" in capsys.readouterr().err

    def test_unusable_result_keeps_the_others_with_their_source(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        sources = [tmp_path / f"{name}.png" for name in "abc"]
        for source in sources:
            source.write_bytes(_image_bytes())
        good = _block(_image_bytes())
        gemini.respond([good, {**good, "data": "@@"}, good])

        assert _main(monkeypatch, "--upscale", *sources) == 1

        assert gemini.saved() == ["a_2k.png", "c_2k.png"]

    def test_warns_when_the_source_is_already_that_large(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        big = tmp_path / "big.png"
        big.write_bytes(_image_bytes((2048, 2048)))

        assert _main(monkeypatch, "--upscale", big) == 0

        assert "adds no pixels. Use --size 4K" in capsys.readouterr().err

    def test_status_and_tokens_are_reported(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        usage = {"total_input_tokens": 1120, "total_output_tokens": 1680}
        gemini.respond([_block(_image_bytes())], status="incomplete", usage=usage)

        _main(monkeypatch, "--upscale", photo, "--verbose")

        captured = capsys.readouterr()
        assert "Tokens: 1120 in, 1680 out" in captured.out
        assert "status 'incomplete'" in captured.err

    def test_unexpected_extra_output_is_saved(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        gemini.respond([_block(_image_bytes())] * 2)

        _main(monkeypatch, "--upscale", photo)

        assert len(gemini.saved()) == 2
        assert "may not line up" in capsys.readouterr().err

    def test_lost_transparency_warns(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        icon = tmp_path / "icon.png"
        icon.write_bytes(_image_bytes(mode="RGBA"))

        _main(monkeypatch, "--upscale", icon)

        err = capsys.readouterr().err
        assert "has transparency but" in err
        # --upscale rejects --topaz, so the advice has to be a command that works.
        assert "Try: --enhance " in err

    def test_invalid_source_fails_before_paying(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        assert _main(monkeypatch, "--upscale", photo, "missing.png") == 1
        assert _main(monkeypatch, "--upscale", photo, "--size", "8K") == 1
        assert _main(monkeypatch, "--upscale", photo, "--model", "pro") == 1

        gemini.create.assert_not_called()


class TestFinalize:
    def test_upscales_the_draft_and_warns_about_ignored_thinking(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        code = _main(
            monkeypatch, "--finalize", photo, "--size", "4K", "--thinking", "high"
        )

        assert code == 0
        assert gemini.request["generation_config"] == {
            "image_config": {"task": "upscale"}
        }
        assert gemini.saved() == ["finals/photo_final.png"]
        assert "no effect on a direct upscale" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "argv",
        [
            ["sharper labels"],
            ["--aspect", "1:1"],
            ["--model", "pro"],
            ["--size", "1K"],
        ],
    )
    def test_redraws_when_an_upscale_cannot_do_it(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        argv: list[str],
    ) -> None:
        assert _main(monkeypatch, *argv, "--finalize", photo) == 0

        assert [block["type"] for block in gemini.request["input"]] == ["image", "text"]

    def test_redraw_sends_every_setting(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        _main(
            monkeypatch,
            *("sharper labels", "--finalize", photo, "--size", "4K"),
            *("--aspect", "1:1", "--format", "jpeg", "--thinking", "high"),
        )

        assert gemini.request["response_format"] == {
            "type": "image",
            "aspect_ratio": "1:1",
            "image_size": "4K",
            "mime_type": "image/jpeg",
        }
        assert gemini.request["generation_config"] == {"thinking_level": "high"}

    @pytest.mark.parametrize(
        "argv",
        [
            ["--model", "lite"],
            ["--model", "flash"],
            ["--model", "lite", "--size", "4K"],
            ["a prompt", "--model", "lite", "--size", "4K"],
            ["--size", "512"],
        ],
    )
    def test_model_too_small_for_the_final_size_fails_before_paying(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        assert _main(monkeypatch, *argv, "--finalize", photo) == 1

        assert "cannot finalize at" in capsys.readouterr().err
        gemini.create.assert_not_called()

    def test_small_model_can_still_apply_a_change(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        argv = ("bluer sky", "--model", "lite", "--finalize", photo)
        assert _main(monkeypatch, *argv) == 0

        assert gemini.request["response_format"]["image_size"] == "1K"
        assert "Final (1K)" in capsys.readouterr().out

    def test_unnamed_finals_go_to_finals_and_do_not_replace_each_other(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        draft = gemini.output / "drafts/d.png"
        draft.parent.mkdir(parents=True)
        draft.write_bytes(_image_bytes())

        for _ in range(2):
            assert _main(monkeypatch, "--finalize", draft) == 0

        assert gemini.saved() == [
            *("drafts/d.png", "finals/d_final-2.png", "finals/d_final.png"),
        ]

    def test_redraw_can_ask_for_transparency(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        icon = tmp_path / "icon.png"
        icon.write_bytes(_image_bytes(mode="RGBA"))

        _main(monkeypatch, "redder needle", "--finalize", icon)

        assert "which a redraw can lose" in capsys.readouterr().err

        argv = ("redder needle", "--finalize", icon, "--background", "transparent")
        _main(monkeypatch, *argv)

        assert gemini.request["response_format"]["background"] == "transparent"
        assert "which a redraw can lose" not in capsys.readouterr().err

    def test_background_does_not_turn_an_upscale_into_a_redraw(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        argv = ("--finalize", photo, "--background", "transparent")
        assert _main(monkeypatch, *argv) == 1

        assert "applies only to a redraw" in capsys.readouterr().err
        gemini.create.assert_not_called()

    @pytest.mark.parametrize(
        ("name", "expected"), [("out.jpg", "jpeg"), ("out.png", "png"), (None, "png")]
    )
    def test_topaz_is_asked_for_the_typed_format(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        name: str | None,
        expected: str,
    ) -> None:
        from scripts import generate_image as mod

        enhance = MagicMock(return_value=Path("x.png"))
        monkeypatch.setattr(mod, "topaz_enhance_image", enhance)
        output = ["-o", name] if name else []

        assert _main(monkeypatch, "--enhance", photo, *output) == 0

        assert enhance.call_args.kwargs["output_format"] == expected
        gemini.create.assert_not_called()

    @pytest.mark.parametrize(
        ("output", "typed"), [([], False), (["-o", "a.png"], True)]
    )
    def test_topaz_result_replaces_only_a_typed_name(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        output: list[str],
        typed: bool,
    ) -> None:
        from scripts import generate_image as mod

        enhance = MagicMock(return_value=Path("x.png"))
        monkeypatch.setattr(mod, "topaz_enhance_image", enhance)
        monkeypatch.setenv("TOPAZ_API_KEY", "fake-key")

        assert _main(monkeypatch, "--finalize", photo, "--topaz", *output) == 0

        assert enhance.call_args.kwargs["replace_output"] is typed

    def test_redraw_keeps_the_draft_shape_unless_told_otherwise(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, photo: Path
    ) -> None:
        """It used to force 16:9, which cropped or stretched other drafts."""
        _main(monkeypatch, "sharper labels", "--finalize", photo)

        assert "aspect_ratio" not in gemini.request["response_format"]


class TestStory:
    def test_every_part_gets_the_premise_the_opening_and_the_previous_image(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        images = [_image_bytes((n, n)) for n in (8, 9, 10, 11)]
        responses: list[Any] = []
        for data in images:
            gemini.respond([_block(data)])
            responses.append(gemini.create.return_value)
        gemini.create.side_effect = responses

        code = _main(
            monkeypatch, "A fox finds a lantern", "--story-parts", "4", "-o", "fox"
        )

        assert code == 0
        inputs = [call.kwargs["input"] for call in gemini.create.call_args_list]
        assert all("A fox finds a lantern" in blocks[-1]["text"] for blocks in inputs)
        assert [blocks[:-1] for blocks in inputs] == [
            [],
            [_block(images[0])],
            [_block(images[0]), _block(images[1])],
            [_block(images[0]), _block(images[2])],
        ]

    def test_every_part_gets_the_settings(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = ("--model", "flash-2", "--size", "4K", "--aspect", "21:9")
        argv = ("a fox", "--story-parts", "2", *settings, "--thinking", "high")
        assert _main(monkeypatch, *argv) == 0

        assert gemini.create.call_count == 2
        for call in gemini.create.call_args_list:
            assert call.kwargs["model"] == "gemini-3.1-flash-image"
            assert call.kwargs["generation_config"] == {"thinking_level": "high"}
            assert call.kwargs["response_format"] == {
                "type": "image",
                "aspect_ratio": "21:9",
                "image_size": "4K",
            }

    def test_stops_paying_after_a_failed_part(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good = gemini.create.return_value
        gemini.create.side_effect = [good, RuntimeError("503"), good, good]

        assert _main(monkeypatch, "a fox", "--story-parts", "4") == 1

        assert gemini.create.call_count == 2

    def test_second_story_does_not_replace_the_first(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for _ in range(2):
            _main(monkeypatch, "a fox", "--story-parts", "2")

        assert gemini.saved() == [
            *("story-2_part1.png", "story-2_part2.png"),
            *("story_part1.png", "story_part2.png"),
        ]

    @pytest.mark.parametrize("parts", ["0", "1", "-1"])
    def test_too_few_parts_fail_before_paying(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch, parts: str
    ) -> None:
        assert _main(monkeypatch, "a fox", "--story-parts", parts) == 1

        gemini.create.assert_not_called()


# Every function that takes an output name and then pays for an image.
_OUTPUT_ENTRY_POINTS = [
    ("generate_images", ["x"], "output_path"),
    ("generate_image", ["x"], "output_path"),
    ("upscale_images", [[Path("in.png")]], "output_path"),
    ("topaz_enhance_image", [Path("in.png")], "output_path"),
    ("generate_story_sequence", ["x", 2], "output_prefix"),
]


class TestNamelessOutputPath:
    """Direct callers skip the CLI check, so each entry point repeats it."""

    @pytest.mark.parametrize("path", [".", "/", "..", "..png", "...png"])
    @pytest.mark.parametrize(("function", "args", "keyword"), _OUTPUT_ENTRY_POINTS)
    def test_fails_before_anything_is_billed(
        self,
        gemini: _Gemini,
        function: str,
        args: list[object],
        keyword: str,
        path: str,
    ) -> None:
        from scripts import generate_image as mod

        with pytest.raises(mod.ConfigError, match="has no file name"):
            getattr(mod, function)(*args, **{keyword: Path(path)})

        gemini.create.assert_not_called()


class TestColonInOutputPath:
    @pytest.mark.parametrize(("function", "args", "keyword"), _OUTPUT_ENTRY_POINTS)
    def test_windows_refuses_before_anything_is_billed(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        function: str,
        args: list[object],
        keyword: str,
    ) -> None:
        from scripts import generate_image as mod

        monkeypatch.setattr("scripts._outputs._IS_WINDOWS", True)

        with pytest.raises(mod.ConfigError, match="has ':' in a name"):
            getattr(mod, function)(*args, **{keyword: Path("output/9:16.png")})

        gemini.create.assert_not_called()

    def test_command_line_explains_the_refusal(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("scripts._outputs._IS_WINDOWS", True)

        assert _main(monkeypatch, "a prompt", "-o", "output/c:logo.png") == 1

        assert "which Windows does not allow" in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestTopazFlags:
    @pytest.mark.parametrize(
        "argv",
        [["--enhance", "photo.png"], ["--finalize", "photo.png", "--topaz"]],
    )
    @pytest.mark.usefixtures("photo")
    def test_typed_default_gemini_model_is_not_ignored(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)

        assert _main(monkeypatch, *argv, "--model", "nb3") == 1

        assert "cannot be combined with --model" in capsys.readouterr().err
        gemini.create.assert_not_called()

    def test_typed_default_model_still_needs_topaz(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert _main(monkeypatch, "x", "--topaz-model", "Standard V2") == 1

        assert "need --topaz or --enhance" in capsys.readouterr().err
        gemini.create.assert_not_called()

    def test_empty_model_is_rejected_before_anything_is_billed(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """An unset shell variable must not turn into a paid default job."""
        assert _main(monkeypatch, "x", "--topaz", "--topaz-model", "") == 1

        assert "Unknown Topaz model ''" in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestConflictingFlags:
    # A value for every option, by argparse name.
    _EXAMPLES: ClassVar[dict[str, list[str]]] = {
        "prompt": ["a prompt"],
        "references": ["-r", "r.png"],
        "aspect": ["--aspect", "1:1"],
        "size": ["--size", "4K"],
        "thinking": ["--thinking", "high"],
        "search": ["--search"],
        "image_search": ["--image-search"],
        "background": ["--background", "opaque"],
        "format": ["--format", "png"],
        "mask": ["--mask", "m.png"],
        "layers": ["--layers"],
        "svg": ["--svg"],
        "store": ["--store"],
        "continue_id": ["--continue", "v1_x"],
        "save_thoughts": ["--save-thoughts"],
        "draft_mode": ["--draft-mode"],
        "model": ["--model", "pro"],
        "topaz_model": ["--topaz-model", "CGI"],
        "topaz_sharpen": ["--topaz-sharpen", "0.5"],
        "topaz_denoise": ["--topaz-denoise", "0.5"],
        "topaz_face_enhance": ["--topaz-face-enhance"],
        "topaz_face_strength": ["--topaz-face-strength", "0.5"],
    }
    _MODES: ClassVar[dict[str, list[str]]] = {
        "--upscale": ["--upscale", "a.png"],
        "--enhance": ["--enhance", "a.png"],
        "--finalize": ["--finalize", "a.png"],
        "--finalize --topaz": ["--finalize", "a.png", "--topaz"],
        "--story-parts": ["--story-parts", "2"],
    }

    def _check(self, *argv: str) -> None:
        from scripts import generate_image as mod

        parser = mod._build_argument_parser()
        mod._reject_conflicting_flags(parser, parser.parse_args(argv))

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("option", _EXAMPLES)
    def test_each_mode_rejects_every_option_it_ignores(
        self, mode: str, option: str
    ) -> None:
        from scripts import generate_image as mod

        argv = [*self._EXAMPLES[option], *self._MODES[mode]]
        if option in mod._MODE_OPTIONS[mode]:
            if option.startswith("topaz_") and mode == "--story-parts":
                argv.append("--topaz")
            self._check(*argv)
        else:
            with pytest.raises(mod.ConfigError, match="cannot be combined with"):
                self._check(*argv)

    def test_every_option_has_an_example(self) -> None:
        """Fails when an option is added without deciding which modes honor it."""
        from scripts import generate_image as mod

        modes = {"upscale", "enhance", "finalize", "story_parts", "topaz"}
        options = set(vars(mod._build_argument_parser().parse_args([])))
        assert options == {*self._EXAMPLES, *modes, *mod._COMMON_OPTIONS}

    def test_modes_ignore_what_the_table_says_they_ignore(self) -> None:
        """The table is the only guard, so pin the options that change the bill."""
        from scripts.generate_image import _MODE_OPTIONS

        for mode, options in _MODE_OPTIONS.items():
            assert not options & {"references", "search", "image_search", "store"}
            assert ("prompt" in options) is (mode in ("--finalize", "--story-parts"))
            assert ("save_thoughts" in options) is (mode == "--finalize")

    def test_topaz_settings_need_topaz(self) -> None:
        from scripts import generate_image as mod

        with pytest.raises(mod.ConfigError, match="need --topaz or --enhance"):
            self._check("x", "--topaz-sharpen", "0.5")

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["x", "--upscale", "a.png"], "--upscale cannot be combined with a prompt"),
            (
                ["--upscale", "a.png", "--aspect", "1:1"],
                "--upscale cannot be combined with --aspect",
            ),
            (
                ["--upscale", "a.png", "--finalize", "b.png"],
                "--upscale cannot be combined with --finalize",
            ),
            (
                ["--upscale", "a.png", "--store"],
                "--upscale cannot be combined with --store",
            ),
            (
                ["x", "--story-parts", "2", "--svg"],
                "--story-parts cannot be combined with --svg",
            ),
            (
                ["--finalize", "a.png", "--mask", "m.png"],
                "--finalize cannot be combined with --mask",
            ),
            (
                ["--finalize", "a.png", "--topaz", "--format", "png"],
                "--finalize --topaz cannot be combined with --format",
            ),
            (
                ["--enhance", "a.png", "--background", "opaque"],
                "--enhance cannot be combined with --background",
            ),
            (["x", "--svg", "--topaz"], "--topaz cannot be combined with --svg"),
            (["x", "--layers", "--topaz"], "--topaz cannot be combined with --svg"),
            (["x", "-o", "."], "has no file name"),
        ],
    )
    def test_rejected_before_any_request(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        message: str,
    ) -> None:
        assert _main(monkeypatch, *argv) == 1

        assert message in capsys.readouterr().err
        gemini.create.assert_not_called()


class TestLargeInputs:
    def test_warns_above_the_lower_documented_limit(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        photo: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import generate_image as mod

        # The limit applies after base64, which adds a third.
        size = photo.stat().st_size
        monkeypatch.setattr(mod, "_INLINE_REQUEST_WARN_BYTES", int(size * 1.3))

        assert _main(monkeypatch, "x", "-r", photo) == 0
        assert "once encoded" in capsys.readouterr().err

        monkeypatch.setattr(mod, "_INLINE_REQUEST_WARN_BYTES", int(size * 1.4))

        assert _main(monkeypatch, "x", "-r", photo) == 0
        assert "once encoded" not in capsys.readouterr().err


class TestThoughtImages:
    @pytest.fixture(autouse=True)
    def _thinking(self, gemini: _Gemini) -> None:
        gemini.respond(
            [_block(_image_bytes())],
            before=[{"type": "thought", "summary": [_block(_image_bytes())]}],
        )

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["-o", "elsewhere/a.png"], ["a.png", "a_thought1.png"]),
            (
                ["-o", "elsewhere/a.png", "--draft-mode"],
                ["drafts/a.png", "drafts/a_thought1.png"],
            ),
        ],
    )
    def test_saved_next_to_the_image(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        expected: list[str],
    ) -> None:
        assert _main(monkeypatch, "x", "--save-thoughts", *argv) == 0

        assert gemini.request["generation_config"] == {"thinking_summaries": "auto"}
        assert gemini.saved() == expected

    def test_two_runs_do_not_mix_their_thought_images(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = ("x", "--save-thoughts", "-o", "a.png")
        _main(monkeypatch, *argv)
        thought = {"type": "thought", "summary": [_block(_image_bytes())]}
        gemini.respond([_block(_image_bytes())], before=[thought, thought])

        _main(monkeypatch, *argv)

        assert gemini.saved() == [
            *("a-2_thought1.png", "a-2_thought2.png", "a.png", "a_thought1.png"),
        ]

    def test_saved_before_anything_is_printed(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Pipe(io.StringIO):
            def write(self, text: str) -> int:
                if gemini.create.called:
                    raise BrokenPipeError
                return len(text)

        monkeypatch.setattr(sys, "stdout", Pipe())

        argv = ("x", "--save-thoughts", "--verbose", "-o", "a.png")
        assert _main(monkeypatch, *argv) == 1

        assert gemini.saved() == ["a.png", "a_thought1.png"]

    def test_unnamed_thoughts_share_the_name_of_their_image(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _main(monkeypatch, "x", "--save-thoughts")

        image, thought = gemini.saved()
        assert thought == image.replace(".png", "_thought1.png")

    def test_saved_even_when_no_image_came_back(
        self, gemini: _Gemini, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thought = {"type": "thought", "summary": [_block(_image_bytes())]}
        gemini.respond([{"type": "text", "text": "I cannot."}], before=[thought])

        assert _main(monkeypatch, "x", "--save-thoughts", "-o", "a.png") == 1

        assert gemini.saved() == ["a_thought1.png"]

    def test_unwritable_thought_image_is_only_a_warning(
        self,
        gemini: _Gemini,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import _outputs

        real_write = _outputs.write_new

        def fail_on_thoughts(
            directory: Path, stem: str, suffix: str, data: bytes
        ) -> Path:
            if "_thought" in suffix:
                raise OSError("disk full")
            return real_write(directory, stem, suffix, data)

        monkeypatch.setattr(_outputs, "write_new", fail_on_thoughts)
        monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

        assert _main(monkeypatch, "x", "-o", "a.png", "--save-thoughts") == 0

        assert gemini.saved() == ["a.png"]
        assert "a_thought1.png: disk full" in capsys.readouterr().err
