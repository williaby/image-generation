"""Static configuration and the typed error hierarchy for the image CLI.

This module holds the pure *data* and *exception* layer for
``generate_image``: model registries, validation constants, and the
:class:`AppError` hierarchy. It deliberately contains no behavior, no I/O, and
no third-party imports beyond ``typing`` so it can be imported cheaply from
anywhere (and patched/inspected in tests) without side effects.

``scripts.generate_image`` re-imports every public name defined here, so both
``from scripts.generate_image import ConfigError`` and direct
``from scripts._config import ConfigError`` resolve to the same objects.
"""

from typing import TypedDict

# Hard cap on reference / enhancement input image size. 4K PNGs are ~10 MiB;
# 100 MiB is generous and protects against pathological local inputs that would
# otherwise be fully loaded into memory. Peak memory is roughly 2.33x the input
# size, because the raw bytes and their base64 copy exist at the same time while
# a request is built.
MAX_INPUT_IMAGE_BYTES = 100 * 1024 * 1024

# Topaz Labs download host allowlist. SSRF guard for the image fetch step in
# topaz_enhance_image: Topaz returns a signed download URL; we restrict the
# host to a known allowlist before issuing the GET. Kept at module scope so
# the security boundary is visible at audit time, not buried mid-function.
TOPAZ_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {"api.topazlabs.com", "cdn.topazlabs.com"}
)

# The full set of preset ratios. Pro accepts every ratio except the four
# ultra-wide / ultra-tall ones.
_EXTREME_ASPECT_RATIOS = frozenset({"1:4", "1:8", "4:1", "8:1"})
_ALL_ASPECT_RATIOS = [
    "1:1",
    "1:4",
    "1:8",
    "2:3",
    "3:2",
    "3:4",
    "4:1",
    "4:3",
    "4:5",
    "5:4",
    "8:1",
    "9:16",
    "16:9",
    "21:9",
]


class ModelConfig(TypedDict):
    """Capabilities of one Gemini image model.

    An empty list means the model does not accept that control at all.
    ``features`` names capabilities that change what a request *means* (for
    example ``"mask"``), so requesting one on a model without it is an error
    rather than a warning.
    """

    id: str
    name: str
    description: str
    aspect_ratios: list[str]
    image_sizes: list[str]
    thinking_levels: list[str]
    search_types: list[str]
    output_formats: list[str]
    features: frozenset[str]


# Model configurations, keyed by the ``--model`` value.
# ASSUME: every model here is served by the Gemini Interactions API.
# VERIFY: https://aistudio.google.com/docs/interactions-overview#supported-models-agents
# and the shutdown table at https://aistudio.google.com/docs/deprecations. The
# ``-preview`` image IDs this registry used to pin were shut down on 2026-06-25.
MODELS: dict[str, ModelConfig] = {
    "nb3": {
        "id": "gemini-nano-banana-3",
        "name": "Nano Banana 3",
        "description": (
            "Default. 1K/2K/4K/8K, 14 aspect ratios, transparent PNG, layers, "
            "SVG, mask editing, direct upscaling, web and image search grounding"
        ),
        "aspect_ratios": _ALL_ASPECT_RATIOS,
        "image_sizes": ["1K", "2K", "4K", "8K"],
        "thinking_levels": ["minimal", "medium", "high"],
        "search_types": ["web_search", "image_search"],
        "output_formats": ["png", "jpeg"],
        "features": frozenset({"background", "layers", "mask", "svg", "upscale"}),
    },
    "pro": {
        "id": "gemini-3-pro-image",
        "name": "Nano Banana Pro (Gemini 3 Pro Image)",
        "description": (
            "Premium reasoning model for complex layouts and brand work; "
            "about 2.7x the price of nb3 at 2K"
        ),
        "aspect_ratios": [
            r for r in _ALL_ASPECT_RATIOS if r not in _EXTREME_ASPECT_RATIOS
        ],
        "image_sizes": ["1K", "2K", "4K"],
        "thinking_levels": [],
        "search_types": ["web_search"],
        "output_formats": [],
        "features": frozenset(),
    },
    "lite": {
        "id": "gemini-3.1-flash-lite-image",
        "name": "Nano Banana 2 Lite (Gemini 3.1 Flash Lite Image)",
        "description": (
            "Fastest; 1K only, no search grounding. Same per-image price as nb3 at 1K"
        ),
        "aspect_ratios": _ALL_ASPECT_RATIOS,
        "image_sizes": ["1K"],
        "thinking_levels": ["minimal", "high"],
        "search_types": [],
        "output_formats": [],
        "features": frozenset(),
    },
    "flash-2": {
        "id": "gemini-3.1-flash-image",
        "name": "Nano Banana 2 (Gemini 3.1 Flash Image)",
        "description": (
            "Superseded by nb3 and deprecated by Google; kept for scripts that "
            "pin it. Only model with the 512 tier"
        ),
        "aspect_ratios": _ALL_ASPECT_RATIOS,
        "image_sizes": ["512", "1K", "2K", "4K"],
        "thinking_levels": ["minimal", "high"],
        "search_types": ["web_search", "image_search"],
        "output_formats": [],
        "features": frozenset(),
    },
}

# Retired ``--model`` values and the key that now serves them. ``flash`` was
# gemini-2.5-flash-image, which the Interactions API does not serve and which
# shuts down on 2027-03-15; Google names Flash Lite Image as its replacement.
MODEL_ALIASES: dict[str, str] = {"flash": "lite"}

DEFAULT_MODEL = "nb3"

# Unions of valid values across all models (used for argparse choices). Derived
# from MODELS so a future model edit cannot silently desync the CLI from the
# actual capabilities. Per-model validation happens in ``_gemini``.
# dict.fromkeys preserves first-seen order while deduplicating.
ASPECT_RATIOS = list(
    dict.fromkeys(r for m in MODELS.values() for r in m["aspect_ratios"])
)
IMAGE_SIZES = list(dict.fromkeys(s for m in MODELS.values() for s in m["image_sizes"]))
THINKING_LEVELS = list(
    dict.fromkeys(level for m in MODELS.values() for level in m["thinking_levels"])
)
OUTPUT_FORMATS = list(
    dict.fromkeys(f for m in MODELS.values() for f in m["output_formats"])
)
BACKGROUNDS = ["auto", "transparent", "opaque"]

# Targets accepted by the direct-upscale task, and the most images that one
# request (upscale or reference-guided generation) may carry.
UPSCALE_SIZES = ["2K", "4K", "8K"]
MAX_REFERENCE_IMAGES = 14

# Topaz Labs API base URL
TOPAZ_BASE_URL = "https://api.topazlabs.com/image/v1"

# Topaz endpoint paths, named once so the registry below shares a single literal.
TOPAZ_ENDPOINT_ENHANCE = "enhance/async"
TOPAZ_ENDPOINT_ENHANCE_GEN = "enhance-gen/async"

# Topaz model registry: "enhance" -> /enhance/async; "enhance-gen" -> /enhance-gen/async
# Generative models (Wonder, Bloom) cost ~6-12x more credits than precision models.
TOPAZ_MODELS = {
    # Gigapixel precision upscaling (24 MP per credit)
    "Standard V2": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Precision upscaling, best for most images",
    },
    "High Fidelity V2": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Highest quality, preserves fine detail",
    },
    "Low Resolution V2": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Optimized for very low-resolution sources",
    },
    "CGI": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Optimized for CGI and rendered imagery",
    },
    "Text Refine": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Preserves and sharpens text in diagrams",
    },
    "Detail Faces": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Enhances facial clarity",
    },
    "Recover Faces": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Restores damaged or degraded faces",
    },
    "Transparency Upscale": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE,
        "description": "Upscales images with alpha transparency",
    },
    # Generative upscaling (4 MP per credit; significantly more expensive)
    "Wonder": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Generative upscaling, adds intelligent detail",
    },
    "Wonder 2": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Improved generative upscaling",
    },
    "Standard Max": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Maximum quality generative upscaling",
    },
    "Recover 3": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Advanced recovery with generation",
    },
    "Redefine": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Creative reinterpretation with upscaling",
    },
    "Bloom": {
        "endpoint": TOPAZ_ENDPOINT_ENHANCE_GEN,
        "description": "Creative upscaling for AI-generated art",
    },
}

DEFAULT_TOPAZ_MODEL = "Standard V2"


# ---------------------------------------------------------------------------
# Typed exception hierarchy
# ---------------------------------------------------------------------------


class AppError(Exception):
    """Base for all expected, user-visible failures in this CLI.

    ``main()`` catches ``AppError`` and produces a clean stderr message + an
    exit code of 1, instead of a Python traceback. Any subclass implies the
    failure is part of normal operation (missing config, upstream API error,
    bad file I/O); programmer bugs should raise ordinary exceptions and
    surface as tracebacks via the outermost ``except Exception`` safety net.
    """


class ConfigError(AppError):
    """Configuration is missing or malformed (e.g. unset GEMINI_API_KEY)."""


class GeminiAPIError(AppError):
    """The Gemini API returned an error or unparseable response."""


class TopazAPIError(AppError):
    """The Topaz Labs API returned an error or unparseable response."""


class FileIOError(AppError):
    """An expected file write or read failed (e.g. output directory unwritable)."""
