"""Request building and response parsing for the Gemini Interactions API.

This module is pure: it turns validated options into the keyword arguments for
``client.interactions.create`` and turns the returned interaction into plain
dataclasses. It performs no network or disk I/O and never prints, so the whole
wire contract can be tested without mocking the SDK. The caller in
``scripts.generate_image`` owns the client, the files, and the user messages.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from scripts._config import (
    MAX_REFERENCE_IMAGES,
    MODELS,
    UPSCALE_SIZES,
    ConfigError,
    GeminiAPIError,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from google.genai import interactions

    from scripts._config import ModelConfig

# Phrases Google documents as degrading alpha edges: the model paints them into
# the RGB pixels even when the transparent background is requested in config.
_ALPHA_CONFLICT_PHRASES = (
    "checkerboard",
    "white background",
    "black background",
    "solid background",
)

# Appended to every layer request. Without it the model tends to re-center or
# enlarge isolated subjects, and the layers no longer line up when stacked.
LAYER_REGISTRATION_SUFFIX = (
    "Return full-canvas, pixel-registered PNG layers in z-order. Layer 0 is the "
    "opaque background with the foreground subjects removed and filled in. Every "
    "later layer holds only its own subject on transparency. Keep every element "
    "at its exact canvas coordinates and scale: do not re-center, enlarge, or "
    "crop any layer."
)

# Used when ``--layers`` gets a source image but no prompt.
DEFAULT_LAYER_PROMPT = (
    "Decompose this image into 3 to 6 layers: the background, then one layer for "
    "each main foreground subject, prop, or block of text."
)


@dataclass(frozen=True, kw_only=True)
class GenerationOptions:
    """Everything about a generation request except its prompt and images."""

    aspect_ratio: str | None = None
    image_size: str | None = None
    thinking_level: str | None = None
    background: str | None = None
    output_format: str | None = None
    web_search: bool = False
    image_search: bool = False
    include_thoughts: bool = False
    layers: bool = False
    svg: bool = False
    mask: bool = False
    store: bool = False
    previous_interaction_id: str | None = None


@dataclass(frozen=True)
class OutputImage:
    """One decoded image returned by the model.

    ``position`` counts every image block in the response, including ones that
    held no usable data, so layer numbers and upscale sources stay aligned when
    an image is missing.
    """

    data: bytes
    mime_type: str | None
    position: int = 0


@dataclass(frozen=True)
class Thought:
    """One block of the model's thinking: reasoning text or an interim image."""

    text: str | None = None
    image: OutputImage | None = None


@dataclass
class ParsedInteraction:
    """The parts of an interaction that the CLI acts on."""

    interaction_id: str | None = None
    status: str | None = None
    images: list[OutputImage] = field(default_factory=list["OutputImage"])
    image_blocks: int = 0
    thoughts: list[Thought] = field(default_factory=list["Thought"])
    texts: list[str] = field(default_factory=list[str])
    signature: str | None = None
    sources: dict[str, str] = field(default_factory=dict[str, str])
    search_suggestions: list[str] = field(default_factory=list[str])
    errors: list[str] = field(default_factory=list[str])
    input_tokens: int | None = None
    output_tokens: int | None = None
    thought_tokens: int | None = None
    is_truncated: bool = False


# Control characters other than tab and newline. In a page title or a model reply
# they could move the cursor, clear the screen, or retitle the terminal.
_CONTROL_CHARACTERS = dict.fromkeys(
    [*(c for c in range(0x20) if chr(c) not in "\t\n"), *range(0x7F, 0xA0)]
)


def _clean(text: str) -> str:
    """Strip terminal control characters from text that came from the API."""
    return text.translate(_CONTROL_CHARACTERS)


def _models_with(feature: str) -> str:
    """Return the ``--model`` keys that support ``feature``, for error messages."""
    return ", ".join(key for key, cfg in MODELS.items() if feature in cfg["features"])


def require_feature(model: ModelConfig, feature: str, flag: str) -> None:
    """Raise ``ConfigError`` unless the model supports ``feature``."""
    if feature not in model["features"]:
        msg = (
            f"{flag} is not supported by {model['name']}. "
            f"Use --model {_models_with(feature)}."
        )
        raise ConfigError(msg)


def _check_features(model: ModelConfig, options: GenerationOptions) -> None:
    """Reject capabilities the model lacks.

    These raise instead of warning because dropping one silently would bill the
    user for an image that is not what they asked for.
    """
    if options.background:
        require_feature(model, "background", "--background")
    if options.layers:
        require_feature(model, "layers", "--layers")
    if options.svg:
        require_feature(model, "svg", "--svg")
    if options.mask:
        require_feature(model, "mask", "--mask")
    for wanted, search_type, flag in (
        (options.web_search, "web_search", "--search"),
        (options.image_search, "image_search", "--image-search"),
    ):
        if wanted and search_type not in model["search_types"]:
            keys = ", ".join(
                key for key, cfg in MODELS.items() if search_type in cfg["search_types"]
            )
            msg = f"{flag} is not supported by {model['name']}. Use --model {keys}."
            raise ConfigError(msg)


def _check_conflicts(options: GenerationOptions) -> None:
    """Reject flag combinations the API answers with HTTP 400 or misinterprets."""
    previous_id = options.previous_interaction_id
    conflicts: list[tuple[bool, str]] = [
        (
            previous_id is not None and not previous_id.strip(),
            "--continue needs an interaction ID, but it is empty.",
        ),
        (
            options.svg and options.layers,
            "--svg already returns layers; drop --layers.",
        ),
        (
            options.svg and options.mask,
            "--svg cannot be combined with --mask.",
        ),
        (
            options.svg and (options.web_search or options.image_search),
            "--svg does not support search grounding.",
        ),
        (
            options.svg and previous_id is not None,
            "--svg is single-turn and cannot be combined with --continue.",
        ),
        (
            options.svg
            and (options.background is not None or options.output_format is not None),
            "--svg sets its own output format; drop --background and --format.",
        ),
        (
            options.layers and options.mask,
            "--layers cannot be combined with --mask.",
        ),
        (
            options.layers and options.background in ("transparent", "opaque"),
            (
                "--layers needs an opaque background layer and transparent "
                "foreground layers, so --background must be left unset."
            ),
        ),
        (
            options.layers and options.output_format == "jpeg",
            "--layers needs PNG output because JPEG has no alpha channel.",
        ),
        (
            options.background == "transparent" and options.output_format == "jpeg",
            (
                "--background transparent needs PNG output because JPEG has no "
                "alpha channel."
            ),
        ),
    ]
    for present, message in conflicts:
        if present:
            raise ConfigError(message)


def resolve_options(
    model: ModelConfig, options: GenerationOptions
) -> tuple[GenerationOptions, list[str]]:
    """Validate options against the model and drop the ones it cannot honor.

    Tuning controls (aspect, size, thinking, format) that the model does not
    accept are dropped and reported as warnings. Anything that changes the
    meaning of the request raises instead.

    Args:
        model: Capabilities of the selected model.
        options: What the caller asked for.

    Returns:
        The options to send, and the warnings to show the user.

    Raises:
        ConfigError: If a requested capability is unsupported or conflicts with
            another one.

    """
    _check_features(model, options)
    _check_conflicts(options)

    warnings: list[str] = []
    aspect_ratio = options.aspect_ratio
    if aspect_ratio and aspect_ratio not in model["aspect_ratios"]:
        warnings.append(
            f"Warning: Aspect ratio '{aspect_ratio}' not supported by "
            f"{model['name']}. Valid for this model: {model['aspect_ratios']}"
        )
        aspect_ratio = None

    image_size = options.image_size
    if image_size and image_size not in model["image_sizes"]:
        warnings.append(
            f"Warning: Image size '{image_size}' not supported by "
            f"{model['name']}. Valid for this model: {model['image_sizes']}"
        )
        image_size = None
    if options.svg and image_size in ("4K", "8K"):
        warnings.append(
            f"Warning: images inside an SVG stop at 2K; using 2K instead of {image_size}."
        )
        image_size = "2K"

    thinking_level = options.thinking_level
    if thinking_level and not model["thinking_levels"]:
        warnings.append(
            f"Warning: --thinking has no effect on {model['name']}; "
            "its thinking level is fixed."
        )
        thinking_level = None
    elif thinking_level and thinking_level not in model["thinking_levels"]:
        warnings.append(
            f"Warning: Invalid thinking level '{thinking_level}' for "
            f"{model['name']}. Valid: {model['thinking_levels']}"
        )
        thinking_level = None

    output_format = options.output_format
    if output_format and output_format not in model["output_formats"]:
        warnings.append(
            f"Warning: --format has no effect on {model['name']}; "
            "the model chooses the format."
        )
        output_format = None

    resolved = replace(
        options,
        aspect_ratio=aspect_ratio,
        image_size=image_size,
        thinking_level=thinking_level,
        output_format=output_format,
        # A continued interaction must itself be stored or the chain ends here.
        store=options.store or options.previous_interaction_id is not None,
    )
    return resolved, warnings


def transparency_prompt_conflicts(prompt: str) -> list[str]:
    """Return the phrases in ``prompt`` that degrade transparent output."""
    lowered = prompt.lower()
    return [phrase for phrase in _ALPHA_CONFLICT_PHRASES if phrase in lowered]


def image_block(
    data: bytes, mime_type: str, reference_type: str | None = None
) -> dict[str, Any]:
    """Build an inline image input block.

    Args:
        data: Raw image bytes.
        mime_type: MIME type of ``data``.
        reference_type: ``"base_image"`` or ``"mask"`` for hard-mask editing;
            ``None`` for an ordinary reference image.

    Returns:
        A content block for the ``input`` list.

    """
    block: dict[str, Any] = {
        "type": "image",
        "mime_type": mime_type,
        "data": base64.standard_b64encode(data).decode("ascii"),
    }
    if reference_type:
        block["annotations"] = [
            {"type": "image_metadata", "reference_type": reference_type}
        ]
    return block


def _build_tools(options: GenerationOptions) -> list[dict[str, Any]]:
    """Build the search-grounding tool list; empty when grounding is off."""
    search_types: list[str] = []
    if options.web_search:
        search_types.append("web_search")
    if options.image_search:
        search_types.append("image_search")
    if not search_types:
        return []
    return [{"type": "google_search", "search_types": search_types}]


def _build_image_format(options: GenerationOptions) -> dict[str, Any]:
    """Build the image entry of ``response_format``."""
    image_format: dict[str, Any] = {"type": "image"}
    if options.aspect_ratio:
        image_format["aspect_ratio"] = options.aspect_ratio
    if options.image_size:
        image_format["image_size"] = options.image_size
    if options.background:
        image_format["background"] = options.background
    if options.output_format:
        image_format["mime_type"] = f"image/{options.output_format}"
    return image_format


def _build_generation_config(options: GenerationOptions) -> dict[str, Any]:
    """Build ``generation_config``; empty when the model defaults apply."""
    # ASSUME: the SDK marks ``image_config`` as deprecated, but it is still the only
    # documented way to select the upscale and SVG tasks. Google's Interactions
    # guide says to keep using it because no replacement field exists.
    # VERIFY: tests/test_interactions_contract.py checks that it reaches the wire;
    # recheck the docs before raising the google-genai upper bound.
    generation_config: dict[str, Any] = {}
    if options.thinking_level:
        generation_config["thinking_level"] = options.thinking_level
    if options.include_thoughts:
        generation_config["thinking_summaries"] = "auto"
    if options.svg:
        generation_config["image_config"] = {"task": "svg_layering"}
    return generation_config


def build_generation_request(
    model: ModelConfig,
    prompt: str,
    image_blocks: Sequence[dict[str, Any]],
    options: GenerationOptions,
) -> dict[str, Any]:
    """Build the ``interactions.create`` arguments for a generation or edit.

    Args:
        model: Capabilities of the selected model.
        prompt: The user's prompt.
        image_blocks: Input images from :func:`image_block`, in order.
        options: Options already passed through :func:`resolve_options`.

    Returns:
        Keyword arguments for ``client.interactions.create``.

    Raises:
        ConfigError: If more images are supplied than the API accepts.

    """
    if len(image_blocks) > MAX_REFERENCE_IMAGES:
        msg = (
            f"{len(image_blocks)} input images supplied; the API accepts at most "
            f"{MAX_REFERENCE_IMAGES}."
        )
        raise ConfigError(msg)

    text = f"{prompt}\n\n{LAYER_REGISTRATION_SUFFIX}" if options.layers else prompt
    request: dict[str, Any] = {
        "model": model["id"],
        "input": [*image_blocks, {"type": "text", "text": text}],
        "store": options.store,
    }

    image_format = _build_image_format(options)
    tools = _build_tools(options)
    if tools:
        request["tools"] = tools
        # Citations are annotations on a text block, so grounded requests have to
        # ask for text too. Image-only is the default because it stops the model
        # from answering with prose alone.
        request["response_format"] = [{"type": "text"}, image_format]
    else:
        request["response_format"] = image_format

    generation_config = _build_generation_config(options)
    if generation_config:
        request["generation_config"] = generation_config
    if options.previous_interaction_id:
        request["previous_interaction_id"] = options.previous_interaction_id
    return request


def build_upscale_request(
    model: ModelConfig,
    image_blocks: Sequence[dict[str, Any]],
    image_size: str,
    output_format: str | None,
) -> dict[str, Any]:
    """Build the ``interactions.create`` arguments for a direct upscale.

    The API rejects a prompt or an aspect ratio on this task, so neither can be
    passed here.

    Args:
        model: Capabilities of the selected model.
        image_blocks: The images to upscale, from :func:`image_block`.
        image_size: Target tier, one of ``UPSCALE_SIZES``.
        output_format: ``"png"``, ``"jpeg"``, or ``None`` for the API default.

    Returns:
        Keyword arguments for ``client.interactions.create``.

    Raises:
        ConfigError: If the model, target size, or image count is unsupported.

    """
    require_feature(model, "upscale", "--upscale")
    if image_size not in UPSCALE_SIZES:
        msg = f"Cannot upscale to {image_size}. Valid sizes: {', '.join(UPSCALE_SIZES)}"
        raise ConfigError(msg)
    if not 1 <= len(image_blocks) <= MAX_REFERENCE_IMAGES:
        msg = (
            f"Upscaling takes 1 to {MAX_REFERENCE_IMAGES} images per request, "
            f"got {len(image_blocks)}."
        )
        raise ConfigError(msg)

    image_format: dict[str, Any] = {"type": "image", "image_size": image_size}
    if output_format:
        image_format["mime_type"] = f"image/{output_format}"
    return {
        "model": model["id"],
        "input": list(image_blocks),
        "store": False,
        "generation_config": {"image_config": {"task": "upscale"}},
        "response_format": image_format,
    }


def _decode_image(
    block: interactions.ImageContent, position: int = 0
) -> OutputImage | None:
    """Decode an image content block; ``None`` when it holds no usable data.

    This does not raise, because the other images in the response are still good.
    """
    if not block.data:
        return None
    try:
        data = base64.b64decode(block.data, validate=True)
    except (binascii.Error, ValueError):
        return None
    return OutputImage(data=data, mime_type=block.mime_type, position=position)


def _parse_thought(step: interactions.ThoughtStep, parsed: ParsedInteraction) -> None:
    """Collect reasoning text, interim images, and the signature of a thought."""
    for block in step.summary or []:
        if block.type == "text":
            parsed.thoughts.append(Thought(text=_clean(block.text)))
        elif block.type == "image":
            parsed.thoughts.append(Thought(image=_decode_image(block)))
    if step.signature:
        parsed.signature = step.signature


def _parse_model_output(
    step: interactions.ModelOutputStep, parsed: ParsedInteraction
) -> None:
    """Collect images, text, citations, and errors of a model-output step."""
    if step.error is not None:
        message = step.error.message or f"code {step.error.code}"
        parsed.errors.append(_clean(message))
    for block in step.content or []:
        if block.type == "image":
            image = _decode_image(block, parsed.image_blocks)
            parsed.image_blocks += 1
            if image is not None:
                parsed.images.append(image)
            else:
                parsed.errors.append(
                    f"image {parsed.image_blocks} arrived without usable data"
                )
        elif block.type == "text":
            if block.text:
                parsed.texts.append(_clean(block.text))
            for note in block.annotations or []:
                if note.type == "url_citation" and note.url:
                    parsed.sources[_clean(note.url)] = _clean(note.title or note.url)


def parse_interaction(interaction: interactions.Interaction) -> ParsedInteraction:
    """Extract images, thoughts, text, and citations from an interaction.

    Every image in every model-output step is kept. The SDK's ``output_image``
    shortcut returns only the last one, which would discard paid output from
    layer, SVG, and multi-object requests.

    Args:
        interaction: The object returned by ``client.interactions.create``.

    Returns:
        The parsed content, in the order the model produced it. An image that
        cannot be decoded is reported in ``errors``.

    """
    parsed = ParsedInteraction(
        interaction_id=interaction.id or None, status=interaction.status
    )
    for error in interaction.errors or []:
        message = error.message or error.code or "unspecified error"
        parsed.errors.append(_clean(message))
    if interaction.usage is not None:
        parsed.input_tokens = interaction.usage.total_input_tokens
        parsed.output_tokens = interaction.usage.total_output_tokens
        parsed.thought_tokens = interaction.usage.total_thought_tokens

    for step in interaction.steps or []:
        if step.type == "thought":
            _parse_thought(step, parsed)
        elif step.type == "model_output":
            _parse_model_output(step, parsed)
        elif step.type == "google_search_result":
            parsed.search_suggestions.extend(
                result.search_suggestions
                for result in step.result or []
                if result.search_suggestions
            )
    parsed.is_truncated = parsed.status == "requires_continuation"
    return parsed


def require_images(parsed: ParsedInteraction) -> None:
    """Raise a descriptive ``GeminiAPIError`` when no image came back."""
    if parsed.images:
        return
    details = [f"status={parsed.status}"]
    if parsed.errors:
        details.append(f"errors={'; '.join(parsed.errors)}")
    if parsed.texts:
        details.append(f"model said: {' '.join(parsed.texts)}")
    msg = (
        "Gemini returned no image data "
        f"(often a safety-filter refusal): {', '.join(details)}"
    )
    raise GeminiAPIError(msg)
