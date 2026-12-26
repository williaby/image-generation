"""Tests for scripts/_gemini.py: request building and response parsing.

The module is pure, so nothing here is mocked. Requests are also validated
against the SDK's own parameter types, and responses are built as real SDK
objects, which keeps both sides honest about the wire format.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


def _options(**kwargs: Any) -> Any:
    from scripts._gemini import GenerationOptions

    return GenerationOptions(**kwargs)


def _build(model_key: str = "nb3", images: int = 0, **kwargs: Any) -> dict[str, Any]:
    """Resolve options and build a request, the way the CLI does."""
    from scripts import _gemini
    from scripts._config import MODELS

    options, _ = _gemini.resolve_options(MODELS[model_key], _options(**kwargs))
    blocks = [_gemini.image_block(_PNG, "image/png") for _ in range(images)]
    return _gemini.build_generation_request(MODELS[model_key], "a cat", blocks, options)


def _interaction(steps: list[dict[str, Any]], **fields: Any) -> Any:
    from google.genai import interactions

    return interactions.Interaction.model_validate(
        {"id": "v1_x", "status": "completed", "steps": steps, **fields}
    )


def _image(data: bytes = _PNG, mime_type: str = "image/png") -> dict[str, Any]:
    encoded = base64.standard_b64encode(data).decode("ascii")
    return {"type": "image", "mime_type": mime_type, "data": encoded}


class TestResolveOptions:
    @pytest.mark.parametrize(
        ("model_key", "kwargs", "flag"),
        [
            ("pro", {"background": "transparent"}, "--background"),
            ("pro", {"layers": True}, "--layers"),
            ("lite", {"svg": True}, "--svg"),
            ("flash-2", {"mask": True}, "--mask"),
            ("lite", {"web_search": True}, "--search"),
            ("pro", {"image_search": True}, "--image-search"),
        ],
    )
    def test_unsupported_capability_raises_and_names_a_model(
        self, model_key: str, kwargs: dict[str, Any], flag: str
    ) -> None:
        from scripts import _gemini
        from scripts._config import MODELS, ConfigError

        with pytest.raises(ConfigError) as exc_info:
            _gemini.resolve_options(MODELS[model_key], _options(**kwargs))

        assert str(exc_info.value).startswith(f"{flag} is not supported by")
        assert "--model nb3" in str(exc_info.value)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"svg": True, "layers": True},
            {"svg": True, "mask": True},
            {"svg": True, "web_search": True},
            {"svg": True, "image_search": True},
            {"svg": True, "previous_interaction_id": "v1_x"},
            {"svg": True, "background": "auto"},
            {"svg": True, "output_format": "png"},
            {"layers": True, "mask": True},
            {"layers": True, "background": "transparent"},
            {"layers": True, "background": "opaque"},
            {"layers": True, "output_format": "jpeg"},
            {"background": "transparent", "output_format": "jpeg"},
        ],
    )
    def test_conflicting_options_raise(self, kwargs: dict[str, Any]) -> None:
        from scripts import _gemini
        from scripts._config import MODELS, ConfigError

        with pytest.raises(ConfigError):
            _gemini.resolve_options(MODELS["nb3"], _options(**kwargs))

    def test_layers_allow_explicit_auto_background(self) -> None:
        assert _build(layers=True, background="auto")["response_format"] == {
            "type": "image",
            "background": "auto",
        }

    def test_unsupported_tuning_is_dropped_with_one_warning_each(self) -> None:
        from scripts import _gemini
        from scripts._config import MODELS

        options, warnings = _gemini.resolve_options(
            MODELS["pro"],
            _options(
                aspect_ratio="8:1",
                image_size="8K",
                thinking_level="high",
                output_format="png",
            ),
        )

        assert options == _options()
        assert len(warnings) == 4

    def test_supported_options_pass_through_without_warnings(self) -> None:
        from scripts import _gemini
        from scripts._config import MODELS

        requested = _options(
            aspect_ratio="8:1",
            image_size="8K",
            thinking_level="medium",
            background="transparent",
            output_format="png",
        )

        assert _gemini.resolve_options(MODELS["nb3"], requested) == (requested, [])

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_blank_interaction_id_raises(self, blank: str) -> None:
        """An unset shell variable would otherwise start a new, stored image."""
        from scripts._config import MODELS, ConfigError
        from scripts._gemini import GenerationOptions, resolve_options

        with pytest.raises(ConfigError, match="needs an interaction ID"):
            resolve_options(
                MODELS["nb3"], GenerationOptions(previous_interaction_id=blank)
            )

    @pytest.mark.parametrize(
        ("asked", "sent"), [("8K", "2K"), ("4K", "2K"), ("2K", "2K"), (None, None)]
    )
    def test_svg_size_stops_at_2k(self, asked: str | None, sent: str | None) -> None:
        from scripts._config import MODELS
        from scripts._gemini import GenerationOptions, resolve_options

        options, warnings = resolve_options(
            MODELS["nb3"], GenerationOptions(svg=True, image_size=asked)
        )

        assert options.image_size == sent
        assert bool(warnings) is (asked != sent)

    def test_continuing_implies_storing(self) -> None:
        request = _build(previous_interaction_id="v1_before")

        assert request["store"] is True
        assert request["previous_interaction_id"] == "v1_before"


class TestBuildGenerationRequest:
    def test_minimal_request(self) -> None:
        assert _build() == {
            "model": "gemini-nano-banana-3",
            "input": [{"type": "text", "text": "a cat"}],
            "store": False,
            "response_format": {"type": "image"},
        }

    def test_full_request(self) -> None:
        request = _build(
            images=1,
            aspect_ratio="16:9",
            image_size="4K",
            thinking_level="high",
            background="opaque",
            output_format="jpeg",
            include_thoughts=True,
        )

        assert [block["type"] for block in request["input"]] == ["image", "text"]
        assert request["response_format"] == {
            "type": "image",
            "aspect_ratio": "16:9",
            "image_size": "4K",
            "background": "opaque",
            "mime_type": "image/jpeg",
        }
        assert request["generation_config"] == {
            "thinking_level": "high",
            "thinking_summaries": "auto",
        }

    def test_grounding_also_requests_text_for_citations(self) -> None:
        request = _build(web_search=True, image_search=True, image_size="2K")

        assert request["tools"] == [
            {"type": "google_search", "search_types": ["web_search", "image_search"]}
        ]
        assert request["response_format"] == [
            {"type": "text"},
            {"type": "image", "image_size": "2K"},
        ]

    def test_layers_append_registration_instructions(self) -> None:
        from scripts._gemini import LAYER_REGISTRATION_SUFFIX

        text = _build(layers=True)["input"][-1]["text"]

        assert text == f"a cat\n\n{LAYER_REGISTRATION_SUFFIX}"

    def test_svg_selects_the_vector_task(self) -> None:
        request = _build(svg=True)

        assert request["generation_config"] == {
            "image_config": {"task": "svg_layering"}
        }

    def test_more_than_fourteen_images_raise(self) -> None:
        from scripts._config import ConfigError

        assert len(_build(images=14)["input"]) == 15
        with pytest.raises(ConfigError, match="at most 14"):
            _build(images=15)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"images": 2, "aspect_ratio": "21:9", "image_size": "8K"},
            {"web_search": True, "image_search": True, "include_thoughts": True},
            {"svg": True, "thinking_level": "high"},
            {"layers": True, "output_format": "png"},
        ],
    )
    def test_requests_satisfy_the_sdk_schema(self, kwargs: dict[str, Any]) -> None:
        """The SDK's own model accepts the request without dropping a field."""
        from google.genai import interactions

        request = _build(**kwargs)
        parsed = interactions.CreateModelInteraction.model_validate(request)
        dumped = parsed.model_dump(mode="json", by_alias=True, exclude_none=True)

        assert dumped["response_format"] == request["response_format"]
        assert dumped.get("generation_config") == request.get("generation_config")
        assert dumped.get("tools") == request.get("tools")
        assert dumped["store"] is False


class TestImageBlock:
    def test_plain_reference_has_no_annotations(self) -> None:
        from scripts._gemini import image_block

        assert image_block(_PNG, "image/png") == _image()

    @pytest.mark.parametrize("role", ["base_image", "mask"])
    def test_mask_roles_are_annotated(self, role: str) -> None:
        from scripts._gemini import image_block

        assert image_block(_PNG, "image/png", role)["annotations"] == [
            {"type": "image_metadata", "reference_type": role}
        ]


class TestBuildUpscaleRequest:
    def test_request_has_no_prompt_or_aspect_ratio(self) -> None:
        from scripts import _gemini
        from scripts._config import MODELS

        block = _gemini.image_block(_PNG, "image/png")
        request = _gemini.build_upscale_request(MODELS["nb3"], [block], "4K", "png")

        assert request == {
            "model": "gemini-nano-banana-3",
            "input": [block],
            "store": False,
            "generation_config": {"image_config": {"task": "upscale"}},
            "response_format": {
                "type": "image",
                "image_size": "4K",
                "mime_type": "image/png",
            },
        }

    @pytest.mark.parametrize(
        ("model_key", "count", "size", "message"),
        [
            ("pro", 1, "4K", "--upscale is not supported by"),
            ("nb3", 1, "1K", "Cannot upscale to 1K"),
            ("nb3", 0, "2K", "1 to 14 images"),
            ("nb3", 15, "2K", "1 to 14 images"),
        ],
    )
    def test_invalid_upscales_raise(
        self, model_key: str, count: int, size: str, message: str
    ) -> None:
        from scripts import _gemini
        from scripts._config import MODELS, ConfigError

        blocks = [_gemini.image_block(_PNG, "image/png")] * count
        with pytest.raises(ConfigError, match=message):
            _gemini.build_upscale_request(MODELS[model_key], blocks, size, None)


class TestTransparencyPromptConflicts:
    def test_reports_each_documented_phrase(self) -> None:
        from scripts._gemini import transparency_prompt_conflicts

        for phrase in (
            "checkerboard",
            "white background",
            "black background",
            "solid background",
        ):
            assert transparency_prompt_conflicts(f"A cat, {phrase.title()}") == [phrase]
        assert transparency_prompt_conflicts("A cat, studio light") == []


class TestParseInteraction:
    def test_keeps_every_image_across_steps(self) -> None:
        """The SDK's output_image shortcut would return only the last one."""
        from scripts._gemini import parse_interaction

        payloads = [_PNG + bytes([i]) for i in range(3)]
        parsed = parse_interaction(
            _interaction(
                [
                    {
                        "type": "model_output",
                        "content": [_image(payloads[0]), _image(payloads[1])],
                    },
                    {"type": "model_output", "content": [_image(payloads[2])]},
                ]
            )
        )

        assert [image.data for image in parsed.images] == payloads

    def test_collects_thoughts_text_sources_and_usage(self) -> None:
        from scripts._gemini import OutputImage, Thought, parse_interaction

        citation = {"type": "url_citation", "url": "https://a.example", "title": "A"}
        untitled = {"type": "url_citation", "url": "https://b.example"}
        parsed = parse_interaction(
            _interaction(
                [
                    {
                        "type": "thought",
                        "summary": [{"type": "text", "text": "hmm"}, _image()],
                        "signature": "c2ln",
                    },
                    {
                        "type": "google_search_result",
                        "call_id": "c1",
                        "result": [{"search_suggestions": "<div>chips</div>"}, {}],
                    },
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": "Done",
                                "annotations": [citation, untitled],
                            },
                            _image(),
                        ],
                    },
                ],
                usage={
                    "total_input_tokens": 7,
                    "total_output_tokens": 1120,
                    "total_thought_tokens": 90,
                },
            )
        )

        assert parsed.interaction_id == "v1_x"
        assert parsed.thoughts == [
            Thought(text="hmm"),
            Thought(image=OutputImage(_PNG, "image/png")),
        ]
        assert parsed.signature == "c2ln"
        assert parsed.texts == ["Done"]
        assert parsed.sources == {
            "https://a.example": "A",
            "https://b.example": "https://b.example",
        }
        assert parsed.search_suggestions == ["<div>chips</div>"]
        assert (parsed.input_tokens, parsed.output_tokens) == (7, 1120)
        assert parsed.thought_tokens == 90

    def test_interim_thought_images_are_not_outputs(self) -> None:
        from scripts._gemini import parse_interaction

        parsed = parse_interaction(
            _interaction([{"type": "thought", "summary": [_image()]}])
        )

        assert parsed.images == []

    @pytest.mark.parametrize("data", ["not base64!", "iVBO Rw0K", ""])
    def test_unusable_image_keeps_the_others_in_position(self, data: str) -> None:
        """Dropping it silently would renumber the layers after it."""
        from scripts._gemini import parse_interaction

        bad = {"type": "image", "mime_type": "image/png", "data": data}
        thought = {"type": "thought", "summary": [bad]}
        output = {"type": "model_output", "content": [_image(), bad, _image()]}
        parsed = parse_interaction(_interaction([thought, output]))

        assert [image.position for image in parsed.images] == [0, 2]
        assert parsed.image_blocks == 3
        assert parsed.errors == ["image 2 arrived without usable data"]

    def test_control_characters_are_stripped_from_text(self) -> None:
        """Page titles are third-party text and get printed to a terminal."""
        from scripts._gemini import parse_interaction

        nasty = "a\x1b]0;t\x07b\x9b2J\tc\nd\r"
        note = {"type": "url_citation", "url": "https://a.example/\x1b", "title": nasty}
        text = {"type": "text", "text": nasty, "annotations": [note]}
        error = {"code": 3, "message": nasty}
        parsed = parse_interaction(
            _interaction(
                [
                    {"type": "thought", "summary": [{"type": "text", "text": nasty}]},
                    {"type": "model_output", "content": [text], "error": error},
                ],
                errors=[{"code": "X", "message": nasty}],
            )
        )

        clean = "a]0;tb2J\tc\nd"
        assert parsed.thoughts[0].text == clean
        assert parsed.texts == [clean]
        assert parsed.errors == [clean, clean]
        assert parsed.sources == {"https://a.example/": clean}

    @pytest.mark.parametrize(
        ("status", "expected"),
        [("completed", False), ("incomplete", False), ("requires_continuation", True)],
    )
    def test_unfinished_continuation_counts_as_truncated(
        self, status: str, expected: bool
    ) -> None:
        from scripts._gemini import parse_interaction

        parsed = parse_interaction(_interaction([], status=status))

        assert parsed.is_truncated is expected


class TestRequireImages:
    def test_message_carries_status_errors_and_text(self) -> None:
        from scripts._config import GeminiAPIError
        from scripts._gemini import parse_interaction, require_images

        parsed = parse_interaction(
            _interaction(
                [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "I cannot draw that."}],
                        "error": {"code": 3, "message": "blocked"},
                    },
                    {
                        "type": "model_output",
                        "content": [{"type": "image", "uri": "https://x.example/i"}],
                    },
                ],
                status="incomplete",
                errors=[{"code": "SAFETY", "message": ""}],
            )
        )

        with pytest.raises(GeminiAPIError) as exc_info:
            require_images(parsed)

        message = str(exc_info.value)
        for expected in (
            "status=incomplete",
            "SAFETY",
            "blocked",
            "without usable data",
            "I cannot draw that.",
        ):
            assert expected in message
