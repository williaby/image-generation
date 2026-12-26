#!/usr/bin/env python3
"""
Generate, edit, and upscale images with Google Gemini's image models, with
optional Topaz Labs post-processing.

Models (``--model``; run --list-models for sizes and IDs):
- nb3      Nano Banana 3. Default. Up to 8K, transparency, layers, SVG, masks
- pro      Nano Banana Pro. Premium reasoning model
- lite     Nano Banana 2 Lite. Fastest, 1K only
- flash-2  Nano Banana 2. Superseded by nb3

Environment Variables:
    GEMINI_API_KEY: Required. A Google AI API key from a project with billing
                    enabled; these models have no free tier.
    TOPAZ_API_KEY:  Required for Topaz features. Get from developer.topazlabs.com.

Usage:
    # Text-to-image
    python generate_image.py "A futuristic city at sunset" -o city.png

    # Dense layouts and small text: more reasoning, more pixels
    python generate_image.py "A labelled network diagram" --thinking high --size 2K

    # Edit or restyle with reference images
    python generate_image.py "Make this building taller" -r reference.png

    # Edit only the white area of a mask
    python generate_image.py "Replace the sign text with OPEN" -r shop.png --mask m.png

    # Transparent PNG, separate layers, or editable SVG
    python generate_image.py "A brass compass icon" --background transparent
    python generate_image.py --layers -r poster.png
    python generate_image.py "A flat badge that reads EST. 1998" --svg

    # Upscale without redrawing
    python generate_image.py --upscale photo.png --size 4K

    # Draft cheaply, then finalize
    python generate_image.py "A technical blueprint" --draft-mode -o draft.png
    python generate_image.py --finalize output/drafts/draft.png --size 4K

    # Multi-part story
    python generate_image.py "A 3-part story about data governance" --story-parts 3 -o story

    # Topaz: enhance an existing image, or a fresh generation
    python generate_image.py --enhance photo.png --topaz-model "High Fidelity V2"
    python generate_image.py "A network diagram" --topaz --topaz-model "Text Refine"
"""

import argparse
import base64
import contextlib
import io
import logging
import os
import re
import secrets
import shlex
import stat
import sys
import time
import traceback
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

# Running this file directly (``uv run scripts/generate_image.py``) puts scripts/
# on sys.path instead of the repository root, so ``scripts`` is not importable.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import _config as _config_module
from scripts import _gemini, _outputs, _preflight
from scripts import _images as _images_module

# Hard cap on reference / enhancement input image size. 4K PNGs are ~10 MiB;
# 100 MiB is generous and protects against pathological local inputs that would
# otherwise be fully loaded into memory. Peak memory is roughly 2.33x the input
# size because both the raw bytes and the base64-encoded copy (~1.33x expansion)
# are held simultaneously before the API call.
MAX_INPUT_IMAGE_BYTES = 100 * 1024 * 1024

# Topaz Labs download host allowlist. SSRF guard for the image fetch step in
# topaz_enhance_image: Topaz returns a signed download URL; we restrict the
# host to a known allowlist before issuing the GET. Kept at module scope so
# the security boundary is visible at audit time, not buried mid-function.
TOPAZ_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {"api.topazlabs.com", "cdn.topazlabs.com"}
)

# ``google-genai`` is a hard dependency declared in pyproject.toml, but tests
# in CI environments sometimes install it lazily. The try/except preserves
# the legacy ``GENAI_AVAILABLE`` runtime flag (used by tests that simulate
# the "module missing" path) without forcing the runtime import to be
# conditional in the type checker's view.
genai: Any
try:
    from google import genai as _genai_runtime

    genai = _genai_runtime
    _genai_imported = True
except ImportError:
    genai = None
    _genai_imported = False

GENAI_AVAILABLE: bool = _genai_imported

# httpx is a hard dependency; this flag remains for tests that exercise the
# "library missing" guard path inside ``topaz_enhance_image``. Setting the
# flag to False at runtime via monkeypatch triggers the same code path that a
# missing import would.
HTTPX_AVAILABLE: bool = True

# Backwards-compatible alias retained so that downstream code or tests written
# against the legacy ``REQUESTS_AVAILABLE`` flag continue to work. ``requests``
# itself is no longer imported; ``httpx`` is the canonical HTTP client.
REQUESTS_AVAILABLE: bool = HTTPX_AVAILABLE


class _StderrLogger:
    """structlog logger that always writes to the current ``sys.stderr``.

    ``structlog.PrintLogger`` and ``WriteLogger`` capture their file handle at
    construction. Pytest's ``capsys`` replaces ``sys.stderr`` after import,
    which would leave a captured handle pointing at the original (unwatched)
    stream. Resolving the stream at call time is the simplest way to keep
    structured logging without breaking ``capsys`` based assertions.

    ``exception`` is implemented separately from ``msg`` so that calling
    ``log.exception(...)`` outside structlog's processor chain still emits a
    traceback. Inside structlog's processor chain, ConsoleRenderer renders
    ``exc_info`` into the message string before this method runs, so the
    ``traceback.print_exc()`` fallback below is a no-op in that path; it
    becomes load-bearing only when callers bypass structlog (uncommon but
    not impossible during teardown / monkeypatch scenarios).
    """

    def msg(self, message: str) -> None:
        # A closed or full stderr must not stop a run that is holding a paid
        # result it has not written yet.
        with contextlib.suppress(OSError):
            print(message, file=sys.stderr)

    def exception(self, message: str) -> None:
        with contextlib.suppress(OSError):
            print(message, file=sys.stderr)
            traceback.print_exc(file=sys.stderr)

    log = msg
    debug = msg
    info = msg
    warning = msg
    warn = msg
    error = msg
    err = msg
    critical = msg
    fatal = msg


class _StderrLoggerFactory:
    """Factory returning the shared :class:`_StderrLogger` instance."""

    _logger = _StderrLogger()

    def __call__(self, *args: object, **kwargs: object) -> _StderrLogger:
        return self._logger


def _configure_logging(verbose: bool = False) -> None:
    """Configure structlog for human-readable stderr output.

    Rendered with ``ConsoleRenderer`` (colors off so tests parsing
    ``capsys.readouterr().err`` see plain text). The stream is resolved at
    call time via :class:`_StderrLogger`, so test harnesses that redirect
    ``sys.stderr`` after import still observe log output.
    """
    # #CRITICAL: Tracebacks must not show local variables. When rich is installed
    #            (the dev tools pull it in), structlog's default formatter prints
    #            them, and the API key is a local in several functions here.
    # #VERIFY: tests/test_image_modes.py crashes main() and searches stderr for it.
    level = logging.DEBUG if verbose else logging.INFO
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.dev.ConsoleRenderer(
                colors=False, exception_formatter=structlog.dev.plain_traceback
            ),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=_StderrLoggerFactory(),
        cache_logger_on_first_use=False,
    )


# #CRITICAL: Module-import side effect. ``structlog.configure(...)`` mutates
# global processor state, so any test that imports this module observes the
# configured pipeline regardless of fixture isolation. The deferred-import
# pattern in tests/CLAUDE.md helps but does not eliminate this -- once a test
# body imports ``scripts.generate_image``, all subsequent ``structlog.get_logger``
# calls in the test process use this config.
# #VERIFY: tests/test_generate_image.py exercises the _configure_logging path
# at least once (currently via _StderrLogger capsys interaction); add a direct
# assertion that re-calling _configure_logging is idempotent.
# ``_run`` re-configures after parsing ``--verbose``.
_configure_logging(verbose=False)
log = structlog.get_logger(__name__)


# Repo-root .env path used by ``Settings``. Resolved at module import; the
# pydantic-settings loader reads the file lazily when ``Settings()`` is
# instantiated, not at import time.
_ENV_FILE = Path(__file__).parent.parent / ".env"


class Settings(BaseSettings):
    """Project settings loaded from environment variables and ``.env``.

    Environment variables always take precedence over values in the .env file.
    Both keys are optional at construction time so that tests, CLI subcommands
    that do not need either key (``--list-models``), and standalone Topaz
    enhancement (which needs only ``TOPAZ_API_KEY``) work without forcing the
    other variable to be present. The CLI entry-point still raises
    ``ConfigError`` via ``get_api_key()`` when the Gemini key is required but
    unset, preserving the historical exit-on-missing-key UX.
    """

    GEMINI_API_KEY: str | None = None
    TOPAZ_API_KEY: str | None = None

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )


def get_settings() -> Settings:
    """Return a fresh ``Settings`` instance.

    A fresh instance is returned on every call so that tests that mutate the
    process environment with ``monkeypatch.setenv`` / ``monkeypatch.delenv``
    observe their changes without having to invalidate a cache.

    A malformed or unreadable ``.env`` file raises ``ConfigError`` rather than
    propagating raw ``pydantic.ValidationError`` / ``OSError``, so the user
    sees a single typed error class instead of an "Unexpected error" blob.
    The legacy behavior (silently fall back to environment variables when the
    ``.env`` file is unreadable) is preserved for ``OSError`` to avoid breaking
    users who set keys via the process environment but happen to have an
    unreadable stub file.
    """
    # CRITICAL: _ENV_FILE must be patched at mod._ENV_FILE, not via SettingsConfigDict,
    # which freezes env_file at class-definition time and makes it un-monkeypatchable.
    # ASSUME: conftest.isolate_dotenv autouse fixture patches mod._ENV_FILE before any test call.
    # VERIFY: tests/conftest.py isolate_dotenv fixture; TestGetSettingsEnvFile in test_generate_image.py.
    try:
        # Resolve _ENV_FILE at call time (not at class-definition time, where
        # SettingsConfigDict would freeze it) so the module-level path stays a
        # live, monkeypatchable knob for tests and runtime reconfiguration.
        return Settings(_env_file=_ENV_FILE)  # type: ignore[call-arg]
    except OSError as exc:
        log.warning(
            f"Could not read .env file at {_ENV_FILE}: {exc}; "
            "falling back to process environment variables only."
        )
        return Settings(_env_file=None)  # type: ignore[call-arg]
    except UnicodeDecodeError as exc:
        # python-dotenv reads the .env stream as UTF-8 before pydantic ever
        # sees it; non-UTF-8 bytes raise here, outside ValidationError. Map
        # to ConfigError so the user sees a single typed error class.
        raise ConfigError(
            f"Cannot decode .env file at {_ENV_FILE} as UTF-8 "
            f"(byte {exc.start}: {exc.reason}). "
            "Re-save the file as UTF-8 or delete it to use process env "
            "variables only."
        ) from exc
    except ValidationError as exc:
        raise ConfigError(
            f"Invalid configuration in {_ENV_FILE}: {exc}. "
            "Check that the file is valid `KEY=value` lines and that values "
            "match the expected types in the Settings model."
        ) from exc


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


# Re-export contract for consumers and tests: these names in
# scripts.generate_image resolve to the same objects from scripts._config
# and scripts._images.
MAX_INPUT_IMAGE_BYTES = _config_module.MAX_INPUT_IMAGE_BYTES  # pyright: ignore[reportConstantRedefinition]
TOPAZ_DOWNLOAD_HOSTS = _config_module.TOPAZ_DOWNLOAD_HOSTS  # pyright: ignore[reportConstantRedefinition]
MODELS = _config_module.MODELS
DEFAULT_MODEL = _config_module.DEFAULT_MODEL
ASPECT_RATIOS = _config_module.ASPECT_RATIOS
IMAGE_SIZES = _config_module.IMAGE_SIZES
THINKING_LEVELS = _config_module.THINKING_LEVELS
MODEL_ALIASES = _config_module.MODEL_ALIASES
OUTPUT_FORMATS = _config_module.OUTPUT_FORMATS
BACKGROUNDS = _config_module.BACKGROUNDS
UPSCALE_SIZES = _config_module.UPSCALE_SIZES
TOPAZ_BASE_URL = _config_module.TOPAZ_BASE_URL
TOPAZ_MODELS = _config_module.TOPAZ_MODELS  # pyright: ignore[reportConstantRedefinition]
DEFAULT_TOPAZ_MODEL = _config_module.DEFAULT_TOPAZ_MODEL  # pyright: ignore[reportConstantRedefinition]
AppError = _config_module.AppError  # pyright: ignore[reportAssignmentType]
ConfigError = _config_module.ConfigError  # noqa: F811  # pyright: ignore[reportAssignmentType]
GeminiAPIError = _config_module.GeminiAPIError  # noqa: F811  # pyright: ignore[reportAssignmentType]
TopazAPIError = _config_module.TopazAPIError  # noqa: F811  # pyright: ignore[reportAssignmentType]
FileIOError = _config_module.FileIOError  # noqa: F811  # pyright: ignore[reportAssignmentType]


def _load_api_key(env_var: str) -> str | None:
    """Load an API key from the environment or the repo-root .env file.

    Thin wrapper around :class:`Settings` retained for backwards compatibility
    with callers and tests that patch ``scripts.generate_image._load_api_key``.
    Only ``GEMINI_API_KEY`` and ``TOPAZ_API_KEY`` are recognised; other names
    return ``None``.
    """
    settings = get_settings()
    value = getattr(settings, env_var, None)
    return value or None


def get_api_key() -> str:
    """Get the Gemini API key from environment or .env.

    Raises ``ConfigError`` if the key is missing; ``main()`` catches this and
    exits with code 1 after printing the message to stderr. The RAD
    ``#CRITICAL`` tag in CLAUDE.md asserts this exit-on-missing-key behavior
    is preserved.
    """
    api_key = _load_api_key("GEMINI_API_KEY")
    if not api_key:
        raise ConfigError(
            "GEMINI_API_KEY environment variable not set.\n"
            "Set it with: export GEMINI_API_KEY='your-api-key'\n"
            "Or create a .env file in the repository root."
        )
    return api_key


def get_topaz_api_key() -> str | None:
    """Get the Topaz Labs API key from environment or .env file."""
    api_key = _load_api_key("TOPAZ_API_KEY")
    if not api_key:
        log.error("Error: TOPAZ_API_KEY not set.")
        log.error("Set it with: export TOPAZ_API_KEY='your-api-key'")
        log.error("Or add it to the .env file in the repository root.")
        log.error("Get a key at: https://developer.topazlabs.com")
    return api_key


def _validate_topaz_input_file(input_path: Path) -> None:
    """Validate the Topaz input file exists, is regular, and is within size limits."""
    # stat() also covers the "missing file" case via FileNotFoundError,
    # which is a subclass of OSError. The explicit exists() check was
    # redundant and made the FileNotFoundError branch unreachable.
    # Follow symlinks so a symlink-to-regular-file is still accepted, but
    # reject character devices (/dev/zero), FIFOs, and other non-regular
    # files where st_size is meaningless and would bypass the size cap.
    try:
        resolved_stat = input_path.resolve().stat()
    except FileNotFoundError as exc:
        raise FileIOError(f"Input image not found: {input_path}") from exc
    except OSError as exc:
        raise FileIOError(f"Cannot stat input image {input_path}: {exc}") from exc
    if not stat.S_ISREG(resolved_stat.st_mode):
        raise FileIOError(f"Input image {input_path} is not a regular file.")
    input_size = resolved_stat.st_size
    if input_size > MAX_INPUT_IMAGE_BYTES:
        raise FileIOError(
            f"Input image {input_path} is {input_size} bytes; "
            f"exceeds limit of {MAX_INPUT_IMAGE_BYTES} bytes."
        )


def _validate_topaz_params(
    model: str,
    output_format: str,
    sharpen: float | None,
    denoise: float | None,
    face_enhancement: bool,
    face_enhancement_strength: float | None,
) -> dict:
    """Validate Topaz model/format/strength arguments; return the model config."""
    model_config = TOPAZ_MODELS.get(model)
    if model_config is None:
        raise ConfigError(
            f"Unknown Topaz model '{model}'. Available: {', '.join(TOPAZ_MODELS)}"
        )

    valid_formats = ("png", "jpg", "jpeg", "webp")
    if output_format not in valid_formats:
        raise ConfigError(
            f"output_format must be one of {valid_formats}, got '{output_format}'"
        )

    def _check_strength(name: str, value: float | None) -> None:
        if value is not None and not (0.0 <= value <= 1.0):
            raise ConfigError(f"{name} must be between 0.0 and 1.0, got {value}")

    _check_strength("sharpen", sharpen)
    _check_strength("denoise", denoise)
    _check_strength("face_enhancement_strength", face_enhancement_strength)

    if face_enhancement_strength is not None and not face_enhancement:
        raise ConfigError(
            "--topaz-face-strength requires --topaz-face-enhance to be set."
        )
    return model_config


def _build_topaz_form_data(
    model: str,
    output_format: str,
    sharpen: float | None,
    denoise: float | None,
    face_enhancement: bool,
    face_enhancement_strength: float | None,
) -> dict:
    """Build the multipart form fields for a Topaz enhancement request."""
    data: dict = {"model": model, "output_format": output_format}
    if sharpen is not None:
        data["sharpen"] = sharpen
    if denoise is not None:
        data["denoise"] = denoise
    if face_enhancement:
        data["face_enhancement"] = "true"
        if face_enhancement_strength is not None:
            data["face_enhancement_strength"] = face_enhancement_strength
    return data


# Topaz request tuning. Defined ahead of the functions that use them (the submit /
# poll / download helpers below) so the whole retry-and-timeout envelope reads in
# one place.
_TOPAZ_POLL_ITERATIONS = 25
_TOPAZ_POLL_INITIAL_WAIT = 2.0
_TOPAZ_POLL_429_MULTIPLIER = 2.0
_TOPAZ_POLL_429_MAX_WAIT = 30.0
_TOPAZ_POLL_DEFAULT_MULTIPLIER = 1.5
_TOPAZ_POLL_DEFAULT_MAX_WAIT = 15.0

# Per-request HTTP timeouts (seconds). Submit uploads the source image so it gets
# a longer budget than the lightweight status/download-URL calls; the final image
# download is the largest transfer and gets the longest.
_TOPAZ_SUBMIT_TIMEOUT = 30
_TOPAZ_STATUS_TIMEOUT = 15
_TOPAZ_DOWNLOAD_URL_TIMEOUT = 15
_TOPAZ_IMAGE_DOWNLOAD_TIMEOUT = 120

# Max characters of an upstream response body to echo into an error/log message.
# Bounds log size while keeping enough of the payload to debug a bad response.
_LOG_BODY_TRUNCATION = 200


def _topaz_submit_job(
    endpoint_url: str,
    headers: dict,
    data: dict,
    input_path: Path,
    verbose: bool,
) -> str:
    """Submit the async Topaz job and return its process_id."""
    # Submit async job. Split into two try blocks:
    #   1. Network + file-read errors (httpx.HTTPError covers timeouts, HTTP
    #      status errors, transport failures; OSError covers input file read
    #      issues).
    #   2. JSON parse errors (ValueError from `resp.json()` on a 200 response
    #      with a non-JSON body, the c780c57 fix surface).
    # Splitting means `resp` is provably bound at the JSON-parse site (no
    # exception escaped the first block), removing the need for `assert resp
    # is not None` narrowing -- which bandit flags as B101 in production code.
    # Other exceptions (KeyboardInterrupt, MemoryError, programmer bugs)
    # propagate to main()'s outer handler.
    try:
        with open(input_path, "rb") as f:
            resp = httpx.post(
                endpoint_url,
                headers=headers,
                data=data,
                files={"image": f},
                timeout=_TOPAZ_SUBMIT_TIMEOUT,
            )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise TopazAPIError(f"Error submitting Topaz job (transport): {exc}") from exc
    except OSError as exc:
        raise FileIOError(f"Error reading Topaz input file: {exc}") from exc

    try:
        submit_payload = resp.json()
    except ValueError as exc:
        raise TopazAPIError(
            f"Topaz submit returned non-JSON body "
            f"(status={resp.status_code}): {exc}; "
            f"body[:{_LOG_BODY_TRUNCATION}]={resp.text[:_LOG_BODY_TRUNCATION]!r}"
        ) from exc

    if not isinstance(submit_payload, dict):
        # Defend against a top-level JSON value that is not a JSON object
        # (array, scalar, `null`); `.get(...)` would raise `AttributeError`
        # which is not in any catch clause above.
        raise TopazAPIError(
            f"Topaz submit response was not a JSON object "
            f"(got {type(submit_payload).__name__}): "
            f"body[:{_LOG_BODY_TRUNCATION}]={resp.text[:_LOG_BODY_TRUNCATION]!r}"
        )

    process_id = submit_payload.get("process_id")
    if not process_id:
        raise TopazAPIError(
            f"Topaz API returned unexpected response "
            f"(missing process_id, keys={sorted(submit_payload)[:10]}): "
            f"{resp.text[:_LOG_BODY_TRUNCATION]}"
        )
    if verbose:
        print(f"  Job submitted: {process_id}")
    return process_id


def _topaz_poll_job(process_id: str, headers: dict, verbose: bool) -> None:
    """Poll the Topaz job until it completes, fails, or the limit is reached."""
    # #ASSUME: job completes within 25 poll iterations. Happy-path wall time is
    # ~5 minutes (1.5x backoff capped at 15 s per iteration). Under sustained
    # HTTP 429 backoff the 2x backoff caps at 30 s per iteration, so the
    # worst-case wall time is ~12 minutes before the loop falls through to
    # the "did not complete" branch.
    # #VERIFY -- Confirm polling cap and the 30 s/15 s caps against Topaz
    # SLA docs before changing the iteration count or the backoff factors.
    # #EDGE: sustained 429 responses exhaust iterations and are reported as
    # "did not complete".
    # #VERIFY -- Test with mock that returns 429 indefinitely; confirm
    # timeout message emitted (no separate exception type today).
    wait = _TOPAZ_POLL_INITIAL_WAIT
    for _ in range(_TOPAZ_POLL_ITERATIONS):
        time.sleep(wait)
        try:
            status_resp = httpx.get(
                f"{TOPAZ_BASE_URL}/status/{process_id}",
                headers=headers,
                timeout=_TOPAZ_STATUS_TIMEOUT,
            )
            if status_resp.status_code == 429:
                wait = min(wait * _TOPAZ_POLL_429_MULTIPLIER, _TOPAZ_POLL_429_MAX_WAIT)
                continue
            status_resp.raise_for_status()
            status_payload = status_resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TopazAPIError(
                f"Error polling Topaz status for job {process_id}: {exc}"
            ) from exc
        if not isinstance(status_payload, dict):
            raise TopazAPIError(
                f"Topaz status response for job {process_id} was "
                f"not a JSON object (got {type(status_payload).__name__})"
            )
        status = status_payload.get("status", "")
        if verbose:
            print(f"  Status: {status}")
        if status == "Completed":
            break
        if status in ("Failed", "Error"):
            raise TopazAPIError(f"Topaz job {process_id} failed (status: {status})")
        wait = min(
            wait * _TOPAZ_POLL_DEFAULT_MULTIPLIER,
            _TOPAZ_POLL_DEFAULT_MAX_WAIT,
        )
    else:
        raise TopazAPIError(
            f"Topaz job {process_id} did not complete within the polling limit."
        )


def _poll_topaz_status(
    process_id: str, headers: dict[str, str], *, verbose: bool
) -> None:
    """Compatibility wrapper exposing the Topaz polling helper."""
    _topaz_poll_job(process_id, headers, verbose)


def _topaz_get_download_url(process_id: str, headers: dict) -> str:
    """Fetch and validate (HTTPS + host allowlist) the Topaz result download URL."""
    # Get download URL -- same split-try pattern used in _topaz_submit_job:
    # network errors first, then JSON parse errors with dl_resp provably bound.
    try:
        dl_resp = httpx.get(
            f"{TOPAZ_BASE_URL}/download/{process_id}",
            headers=headers,
            timeout=_TOPAZ_DOWNLOAD_URL_TIMEOUT,
        )
        dl_resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise TopazAPIError(
            f"Error getting Topaz download URL for job {process_id} (transport): {exc}"
        ) from exc

    try:
        dl_payload = dl_resp.json()
    except ValueError as exc:
        raise TopazAPIError(
            f"Topaz download URL response was non-JSON for job "
            f"{process_id} (status={dl_resp.status_code}): {exc}; "
            f"body[:{_LOG_BODY_TRUNCATION}]={dl_resp.text[:_LOG_BODY_TRUNCATION]!r}"
        ) from exc

    if not isinstance(dl_payload, dict):
        raise TopazAPIError(
            f"Topaz download URL response for job {process_id} was "
            f"not a JSON object (got {type(dl_payload).__name__}): "
            f"body[:{_LOG_BODY_TRUNCATION}]={dl_resp.text[:_LOG_BODY_TRUNCATION]!r}"
        )

    download_url = dl_payload.get("url")
    if not download_url:
        raise TopazAPIError(f"Topaz download response missing URL for job {process_id}")

    # #ASSUME: download_url is a valid HTTPS URL served from api.topazlabs.com or its CDN.
    # #VERIFY   -- Check Topaz CDN policy if infrastructure change announced.
    _parsed = urlparse(download_url)
    if _parsed.scheme != "https" or _parsed.hostname not in TOPAZ_DOWNLOAD_HOSTS:
        raise TopazAPIError(f"Topaz returned unexpected download URL: {download_url!r}")
    return download_url


def _topaz_download_image(download_url: str, process_id: str) -> bytes:
    """Download the enhanced image bytes from the validated Topaz URL."""
    # Download the enhanced image
    try:
        img_resp = httpx.get(
            download_url,
            timeout=_TOPAZ_IMAGE_DOWNLOAD_TIMEOUT,
            follow_redirects=False,
        )
        img_resp.raise_for_status()
        image_data = img_resp.content
    except httpx.HTTPError as exc:
        raise TopazAPIError(
            f"Error downloading Topaz result for job {process_id}: {exc}"
        ) from exc

    if not image_data:
        raise TopazAPIError(
            f"Topaz download returned empty response for job {process_id}"
        )
    return image_data


def _finalize_topaz_output(
    output_path: Path | None,
    input_path: Path,
    image_data: bytes,
    *,
    replace: bool = True,
) -> Path:
    """Write a Topaz result and return its path.

    A file is replaced only if the user typed exactly its name, the same rule as
    for Gemini output. The result is paid for, so a copy goes to a temporary
    directory when the requested location cannot be written.
    """
    ext = detect_image_format(image_data)
    if output_path is None:
        directory, stem = input_path.parent, f"{input_path.stem}_topaz"
        replace = False
    else:
        directory = output_path.parent
        stem, typed_ext = _outputs.split_extension(output_path.name)
        lowered = typed_ext.lower()
        if lowered == ext or (lowered == ".jpeg" and ext == ".jpg"):
            ext = typed_ext
        else:
            # Without a matching extension, this is not the name that was typed.
            replace = False
            if typed_ext:
                log.warning(
                    f"Warning: specified extension {lowered!r} does not match "
                    f"Topaz result {ext!r}; correcting."
                )

    path = directory / f"{stem}{ext}"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if replace:
            _outputs.atomic_write(path, image_data)
        else:
            free = _outputs.free_stem(directory, stem)
            path = _outputs.write_new(directory, free, ext, image_data)
    except OSError as exc:
        rescued = _outputs.rescue(image_data, ext)
        kept = f" Saved it to {rescued} instead." if rescued else ""
        raise FileIOError(
            f"Error writing Topaz output file {path}: {exc}.{kept}"
        ) from exc
    return path


def topaz_enhance_image(
    input_path: Path,
    output_path: Path | None = None,
    model: str = DEFAULT_TOPAZ_MODEL,
    output_format: str = "png",
    sharpen: float | None = None,
    denoise: float | None = None,
    face_enhancement: bool = False,
    face_enhancement_strength: float | None = None,
    verbose: bool = False,
    replace_output: bool = True,
) -> Path:
    """Enhance an image using the Topaz Labs API (async job with polling).

    Precision models (Gigapixel family): 24 MP per credit.
    Generative models (Wonder, Bloom): 2-4 MP per credit, significantly more expensive.

    Raises:
        ConfigError: invalid input arguments (unknown model, bad output
            format, strength out of range, face-strength without face flag).
        FileIOError: input file missing / not a regular file / over size cap,
            or output write failure.
        TopazAPIError: Topaz API transport, HTTP, JSON, or status failure;
            also covers SSRF allowlist rejection and missing httpx runtime.
    """
    if not HTTPX_AVAILABLE:
        raise TopazAPIError(
            "'httpx' package is required for Topaz enhancement. "
            "Install with: pip install httpx"
        )

    _require_file_name(output_path)
    api_key = get_topaz_api_key()
    if not api_key:
        raise ConfigError(
            "TOPAZ_API_KEY is not set. Set it via the environment or .env file."
        )
    _validate_topaz_input_file(input_path)
    model_config = _validate_topaz_params(
        model,
        output_format,
        sharpen,
        denoise,
        face_enhancement,
        face_enhancement_strength,
    )
    # #CRITICAL: API key sent as X-API-KEY header; never log headers containing this value.
    # #VERIFY   -- Audit log handler config before enabling debug logging.
    # #ASSUME: Topaz API at TOPAZ_BASE_URL accepts multipart/form-data for all model endpoints.
    # #VERIFY   -- Check developer.topazlabs.com changelog before upgrading httpx.
    # SSRF guard for the download step uses the module-level
    # `TOPAZ_DOWNLOAD_HOSTS` allowlist.
    headers = {"X-API-KEY": api_key}
    endpoint_url = f"{TOPAZ_BASE_URL}/{model_config['endpoint']}"

    if verbose:
        print(f"Topaz enhance: {input_path.name} [{model}]")

    data = _build_topaz_form_data(
        model,
        output_format,
        sharpen,
        denoise,
        face_enhancement,
        face_enhancement_strength,
    )
    process_id = _topaz_submit_job(endpoint_url, headers, data, input_path, verbose)
    _poll_topaz_status(process_id, headers, verbose=verbose)
    download_url = _topaz_get_download_url(process_id, headers)
    image_data = _topaz_download_image(download_url, process_id)
    output_path = _finalize_topaz_output(
        output_path, input_path, image_data, replace=replace_output
    )
    print(f"Topaz result saved to: {output_path}")
    return output_path


def list_topaz_models() -> None:
    """Print available Topaz enhancement models."""
    print("Available Topaz models:\n")
    print("  Precision upscaling (24 MP/credit):")
    for name, cfg in TOPAZ_MODELS.items():
        if cfg["endpoint"] == _config_module.TOPAZ_ENDPOINT_ENHANCE:
            print(f"    {name:<22}  {cfg['description']}")
    print("\n  Generative upscaling (2-4 MP/credit, more expensive):")
    for name, cfg in TOPAZ_MODELS.items():
        if cfg["endpoint"] == _config_module.TOPAZ_ENDPOINT_ENHANCE_GEN:
            print(f"    {name:<22}  {cfg['description']}")
    print()


# Image-format helpers live in scripts._images (pure, side-effect free). They are
# re-exported here so both ``scripts.generate_image.detect_image_format`` and
# ``scripts._images.detect_image_format`` resolve to the same object and the test
# suite's patch targets keep working.
detect_image_format = _images_module.detect_image_format
get_extension_for_mime = _images_module.get_extension_for_mime
get_mime_for_extension = _images_module.get_mime_for_extension
EXT_TO_MIME = _images_module.EXT_TO_MIME


def load_image_as_base64(image_path: Path) -> tuple[str, str]:
    """Load an image file and return base64 data and mime type.

    Detects actual image format from file contents (magic bytes),
    not from file extension, to avoid MIME type mismatches.

    Enforces MAX_INPUT_IMAGE_BYTES to bound peak memory use when a caller
    points at an unexpectedly large file. Rejects non-regular files (FIFOs,
    character devices like /dev/zero) where st_size is meaningless and
    would bypass the size cap. Missing files raise FileNotFoundError (from
    stat) and oversize / non-regular / unreadable files raise FileIOError;
    both are caught by the call site in generate_image().
    """
    raw_data, mime_type = load_image_bytes(image_path)
    data = base64.standard_b64encode(raw_data).decode("utf-8")
    return data, mime_type


def load_image_bytes(image_path: Path) -> tuple[bytes, str]:
    """Load an image file and return raw bytes plus detected MIME type.

    Raises :class:`FileIOError` (an :class:`AppError` subclass) when the path is
    not a regular file, exceeds ``MAX_INPUT_IMAGE_BYTES``, or cannot be read, so
    callers get the CLI's typed-error flow rather than a bare ``ValueError`` /
    ``OSError``. ``FileNotFoundError`` from ``stat`` propagates unchanged for the
    missing-file contract exercised by the test suite.
    """
    # #EDGE: a path swap or file growth between stat() and read() could bypass
    # the size / regular-file checks. Resolve once and stat+open the *same*
    # resolved path, bound the read to MAX_INPUT_IMAGE_BYTES + 1, then re-check
    # the length -- closing the TOCTOU window and keeping peak memory bounded.
    # #VERIFY: tests/test_security_hardening.py exercises the size-cap path.
    resolved_path = image_path.resolve()
    resolved_stat = resolved_path.stat()
    if not stat.S_ISREG(resolved_stat.st_mode):
        raise FileIOError(f"Reference image {image_path} is not a regular file.")
    size = resolved_stat.st_size
    if size > MAX_INPUT_IMAGE_BYTES:
        raise FileIOError(
            f"Reference image {image_path} is {size} bytes; "
            f"exceeds limit of {MAX_INPUT_IMAGE_BYTES} bytes."
        )
    try:
        with open(resolved_path, "rb") as f:
            raw_data = f.read(MAX_INPUT_IMAGE_BYTES + 1)
    except OSError as exc:
        raise FileIOError(f"Error reading reference image {image_path}: {exc}") from exc
    if len(raw_data) > MAX_INPUT_IMAGE_BYTES:
        raise FileIOError(
            f"Reference image {image_path} exceeds limit of "
            f"{MAX_INPUT_IMAGE_BYTES} bytes (grew after validation)."
        )

    # Detect actual format from magic bytes
    mime_type = _images_module.detect_input_mime(raw_data)
    if mime_type is None:
        raise FileIOError(
            f"{image_path} is not an image format Gemini accepts. "
            "Convert it to PNG or JPEG first."
        )
    detected_ext = detect_image_format(raw_data)

    # Warn if extension doesn't match actual format
    suffix = image_path.suffix.lower()
    if suffix != detected_ext and suffix in EXT_TO_MIME:
        print(
            f"Warning: File {image_path.name} has extension {suffix} but contains {detected_ext} data"
        )
        print(f"  Using detected MIME type: {mime_type}")

    return raw_data, mime_type


def _build_detailed_entry(
    image_path: Path,
    model_key: str,
    model_name: str,
    timestamp: str,
    prompt: str,
    params_str: str,
    rel_path: object,
    reference_images: list[Path] | None,
    is_draft: bool,
    is_final: bool,
    purpose: str | None,
) -> str:
    """Build the detailed PROMPTS.md entry block for one generated image."""
    detailed_entry = f"""
### {image_path.name}

- **Model**: {model_name} ({MODELS[model_key]["id"]})
- **Date Generated**: {timestamp}
"""

    if reference_images:
        detailed_entry += "- **Attachments**:\n"
        for ref in reference_images:
            detailed_entry += f"  - {ref.name}\n"

    # Render the prompt as an indented code block. The detailed entry sits
    # inside a Markdown list item ('- **Prompt**:'), whose content indent is
    # column 2. Per CommonMark, an indented code block within a list item
    # requires content-indent + 4 spaces = 6 spaces total. Using only 4 here
    # would render as paragraph continuation, leaving triple-backtick fences
    # in the prompt free to escape into rendered Markdown.
    lines = prompt.splitlines() if prompt else []
    indented_prompt = (
        "\n".join("      " + line for line in lines) if lines else "      "
    )
    detailed_entry += f"""- **Prompt**:

{indented_prompt}

- **Parameters**: {params_str}
"""

    if purpose:
        detailed_entry += f"- **Purpose**: {purpose}\n"

    # Only document final images location (drafts are temporary)
    if is_final:
        detailed_entry += f"- **Location**: `{rel_path}`\n"

    if is_draft:
        detailed_entry += (
            "- **Type**: Draft (temporary, will be removed after finalization)\n"
        )
    elif is_final:
        detailed_entry += "- **Type**: Final (production ready)\n"

    detailed_entry += "\n---\n"
    return detailed_entry


def document_image_prompt(
    image_path: Path,
    prompt: str,
    model_key: str,
    params: str,
    reference_images: list[Path] | None = None,
    is_draft: bool = False,
    is_final: bool = False,
    purpose: str | None = None,
) -> None:
    """
    Document image generation in PROMPTS.md registry.
    Matches existing format from web UI documentation. ``params`` is the
    flag string that was actually sent, for example ``--aspect 16:9 --size 2K``.
    """
    # Prompts file is in examples directory
    prompts_file = Path(__file__).parent.parent / "examples" / "PROMPTS.md"

    # Read existing content
    if prompts_file.exists():
        with open(prompts_file, encoding="utf-8") as f:
            content = f.read()
    else:
        content = """# AI-Generated Image Registry

This folder contains images generated by AI models. Each entry documents the model, prompt, and generation parameters.

## Image Registry

| Filename | Model | Date | Prompt | Parameters |
|----------|-------|------|--------|------------|

## Detailed Prompts

"""

    # Skip if already documented
    if f"### {image_path.name}" in content:
        return

    # Prepare data
    timestamp = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    model_name = MODELS[model_key]["name"]

    # Relative path from output root
    try:
        rel_path = image_path.relative_to(Path(__file__).parent.parent / "output")
    except ValueError:
        rel_path = image_path.name

    # Short description for table; escape '|' so a prompt containing a pipe
    # cannot break out of the Markdown table column structure, and strip
    # newlines that would terminate the row.
    raw_short = prompt[:50] + "..." if len(prompt) > 50 else prompt
    prompt_short = raw_short.replace("\\", "\\\\").replace("|", "\\|")
    prompt_short = re.sub(r"[\r\n]+", " ", prompt_short)

    # Add to registry table
    table_end = content.find("\n## Detailed Prompts")
    if table_end > 0:
        new_row = (
            f"| {rel_path} | {model_name} | {timestamp} | {prompt_short} | {params} |\n"
        )
        content = content[:table_end] + new_row + content[table_end:]

    detailed_entry = _build_detailed_entry(
        image_path=image_path,
        model_key=model_key,
        model_name=model_name,
        timestamp=timestamp,
        prompt=prompt,
        params_str=params,
        rel_path=rel_path,
        reference_images=reference_images,
        is_draft=is_draft,
        is_final=is_final,
        purpose=purpose,
    )

    # Append
    content += detailed_entry

    # A file name that is not valid UTF-8 must not abort the write.
    _outputs.atomic_write(
        prompts_file.resolve(), content.encode("utf-8", "backslashreplace")
    )

    if is_final:
        print("✓ Documented in PROMPTS.md")


# Long enough for 8K, SVG, and multi-layer requests; Google documents those as
# taking several minutes and asks for a client timeout of at least 300 seconds.
_GEMINI_TIMEOUT_MS = 600_000

# Google's docs give two different inline request limits (20 MB and 100 MB),
# counted after base64 encoding. Requests above the lower one are still sent,
# with a warning.
_INLINE_REQUEST_WARN_BYTES = 20 * 1000 * 1000


def resolve_model_key(model_key: str) -> str:
    """Return the registry key for a ``--model`` value, following retired aliases."""
    replacement = MODEL_ALIASES.get(model_key)
    if replacement:
        log.warning(
            f"Warning: --model {model_key} is retired; "
            f"using --model {replacement} ({MODELS[replacement]['name']}) instead."
        )
        return replacement
    if model_key not in MODELS:
        raise ConfigError(
            f"Unknown model '{model_key}'. Use --list-models to see options."
        )
    return model_key


def _create_gemini_client(api_key: str) -> Any:
    """Create the SDK client used for every Gemini call."""
    # #CRITICAL: api_key is passed directly to genai.Client; never log client
    #            objects or request headers in debug mode.
    # #VERIFY: Confirm GEMINI_API_KEY is not echoed in any log handler.
    # #CRITICAL: Retries stay off. By default the SDK makes up to five attempts
    #            and treats its own timeout as retryable, but a request that
    #            timed out here can still finish and be billed on the server, so
    #            each retry could pay for the same image again.
    # #VERIFY: tests/test_interactions_contract.py counts requests after a 503.
    return genai.Client(
        api_key=api_key,
        http_options={
            "api_version": "v1beta",
            "timeout": _GEMINI_TIMEOUT_MS,
            "retry_options": {"attempts": 1},
        },
    )


def _call_gemini(api_key: str, request: dict[str, Any]) -> _gemini.ParsedInteraction:
    """Send one interaction and parse it, mapping SDK failures to GeminiAPIError."""
    try:
        client = _create_gemini_client(api_key)
        return _gemini.parse_interaction(client.interactions.create(**request))
    except AppError:
        # Already a typed application error; propagate so ``main()`` produces
        # the canonical stderr message + nonzero exit.
        raise
    except Exception as e:
        # #EDGE: The SDK splits a very long response over several requests. If a
        #        later one fails, the output of the earlier ones is already billed
        #        and arrives attached to the exception.
        # #VERIFY: TestContinuation in tests/test_interactions_contract.py.
        partial = getattr(e, "partial_interaction", None)
        if partial is not None:
            parsed = _gemini.parse_interaction(partial)
            if parsed.images:
                parsed.errors.append(f"the response was cut short: {e.__cause__ or e}")
                parsed.is_truncated = True
                return parsed
        # Wrap any SDK-side or response-parsing failure as ``GeminiAPIError``
        # so the CLI presents a single, consistent error class. The original
        # exception is chained for debugging via ``__cause__``.
        msg = f"Error generating image: {e}"
        if "API_KEY" in str(e).upper().replace(" ", "_"):
            msg = f"{msg}\nCheck that your GEMINI_API_KEY is valid."
        if getattr(e, "status_code", None) in (403, 429):
            msg = (
                f"{msg}\nGemini image models have no free tier: check that billing "
                "is enabled for this key's project. If it is, you may have hit a "
                "rate limit; wait before trying again."
            )
        raise GeminiAPIError(msg) from e


def _load_image_block(
    image_path: Path, reference_type: str | None = None
) -> dict[str, Any]:
    """Load one image file as an API input block."""
    data, mime_type = load_image_bytes(image_path)
    if mime_type == "image/svg+xml":
        raise FileIOError(
            f"{image_path} is an SVG; Gemini only accepts raster images as input. "
            "Use the PNG preview saved next to it."
        )
    return _gemini.image_block(data, mime_type, reference_type)


def _warn_if_request_large(paths: list[Path]) -> None:
    """Warn when the input files may exceed the API's inline request limit."""
    encoded = sum(path.stat().st_size for path in paths) * 4 / 3
    if encoded > _INLINE_REQUEST_WARN_BYTES:
        log.warning(
            f"Warning: input images take up {encoded / 1_000_000:.0f} MB of the "
            "request once encoded. If Gemini rejects it as too large, use smaller "
            "or JPEG inputs."
        )


def _build_reference_blocks(
    reference_images: list[Path] | None, mask_image: Path | None
) -> list[dict[str, Any]] | None:
    """Build input blocks from reference images; None signals a load failure.

    With a mask, the first reference is the image being edited and the mask is
    sent right after it.
    """
    blocks: list[dict[str, Any]] = []
    sent: list[Path] = []
    for index, img_path in enumerate(reference_images or []):
        if not img_path.exists():
            # Going on without it would bill for a picture of something else.
            raise FileIOError(f"Reference image not found: {img_path}")

        is_mask_base = mask_image is not None and index == 0
        print(f"Including reference image: {img_path}")
        try:
            blocks.append(
                _load_image_block(img_path, "base_image" if is_mask_base else None)
            )
            sent.append(img_path)
            if mask_image is not None and is_mask_base:
                print(f"Including edit mask: {mask_image}")
                blocks.append(_load_image_block(mask_image, "mask"))
                sent.append(mask_image)
        except (FileIOError, OSError) as exc:
            # FileIOError covers the size cap / non-regular-file / read
            # failures raised by load_image_bytes; OSError remains as a
            # belt-and-suspenders catch for the resolve()/stat() call that
            # runs before load_image_bytes's own try block. A bad reference
            # image is non-fatal here: skip the whole request by signalling
            # None to generate_images, which stops cleanly.
            log.error(f"Error: cannot load reference image {img_path}: {exc}")
            return None
    _warn_if_request_large(sent)
    return blocks


def _default_output_format(
    options: _gemini.GenerationOptions, output_path: Path | None
) -> str:
    """Pick PNG unless the output name asks for JPEG and JPEG is usable.

    Nano Banana 3 returns JPEG for opaque images when no format is requested,
    which used to surface as ``.png`` files holding JPEG data.
    """
    wants_jpeg = output_path is not None and output_path.suffix.lower() in (
        ".jpg",
        ".jpeg",
    )
    if wants_jpeg and options.background != "transparent" and not options.layers:
        return "jpeg"
    return "png"


def _fill_option_defaults(
    options: _gemini.GenerationOptions,
    model_config: _config_module.ModelConfig,
    reference_images: list[Path] | None,
    mask_image: Path | None,
    output_path: Path | None,
) -> _gemini.GenerationOptions:
    """Fill the settings that Google recommends for each mode but the user left out."""
    changes: dict[str, Any] = {}
    if mask_image is not None:
        if not reference_images:
            raise ConfigError("--mask needs the image to edit: add -r IMAGE.")
        fitted_size = _preflight.check_mask(reference_images[0], mask_image)
        if options.image_size is None:
            changes["image_size"] = fitted_size
    if options.layers:
        if options.thinking_level is None:
            changes["thinking_level"] = "high"
        if options.aspect_ratio is None and reference_images:
            # Layers drift out of register when the output frame differs from
            # the source frame.
            changes["aspect_ratio"] = _preflight.nearest_aspect_ratio(
                reference_images[0], model_config["aspect_ratios"]
            )
    if (
        options.output_format is None
        and model_config["output_formats"]
        and not options.svg
    ):
        changes["output_format"] = _default_output_format(options, output_path)
    return replace(options, **changes)


def _print_options(options: _gemini.GenerationOptions) -> None:
    """Print the settings that will be sent."""
    if options.aspect_ratio:
        print(f"Aspect ratio: {options.aspect_ratio}")
    if options.image_size:
        print(f"Image size: {options.image_size}")
    if options.thinking_level:
        print(f"Thinking level: {options.thinking_level}")
    if options.background:
        print(f"Background: {options.background}")
    if options.web_search:
        print("Google Search grounding: enabled")
    if options.image_search:
        print("Google Image Search grounding: enabled")


def _prepare_options(
    requested: _gemini.GenerationOptions,
    prompt: str,
    model_config: _config_module.ModelConfig,
    reference_images: list[Path] | None,
    mask_image: Path | None,
    output_path: Path | None,
) -> _gemini.GenerationOptions:
    """Validate, default, and announce the settings for one generation."""
    options, warnings = _gemini.resolve_options(model_config, requested)
    for warning in warnings:
        print(warning)
    options = _fill_option_defaults(
        options, model_config, reference_images, mask_image, output_path
    )
    _print_options(options)
    if options.background == "transparent":
        for phrase in _gemini.transparency_prompt_conflicts(prompt):
            print(
                f"Warning: the prompt mentions '{phrase}', which tends to leave "
                "fringes on a transparent image. Describe only the subject."
            )
    return options


def _describe_options(options: _gemini.GenerationOptions) -> str:
    """Render options as CLI flags for the PROMPTS.md registry."""
    parts = [
        f"{flag} {value}"
        for flag, value in (
            ("--aspect", options.aspect_ratio),
            ("--size", options.image_size),
            ("--thinking", options.thinking_level),
            ("--background", options.background),
            # PNG is what the script asks for by itself, so it is not worth noting.
            ("--format", "jpeg" if options.output_format == "jpeg" else None),
        )
        if value
    ]
    parts.extend(
        flag
        for flag, enabled in (
            ("--mask", options.mask),
            ("--layers", options.layers),
            ("--svg", options.svg),
            ("--search", options.web_search),
            ("--image-search", options.image_search),
            # The ID is left out because the registry is committed to git.
            ("--continue", options.previous_interaction_id is not None),
            ("--store", options.store and options.previous_interaction_id is None),
        )
        if enabled
    )
    return " ".join(parts) or "model defaults"


def _save_thought_images(
    parsed: _gemini.ParsedInteraction,
    writer: _outputs.OutputWriter,
    base: Path | None,
) -> _outputs.OutputWriter:
    """Save the model's interim images under one name, without printing."""
    interim = _outputs.OutputWriter(writer.root, writer.is_draft)
    images = [
        (thought.image, f"_thought{count}")
        for count, thought in enumerate(parsed.thoughts, 1)
        if thought.image is not None
    ]
    if images:
        # Saved together so that they share one name and runs cannot mix.
        interim.save(images, base)
    return interim


def _show_thoughts(
    parsed: _gemini.ParsedInteraction,
    interim: _outputs.OutputWriter | None,
    *,
    verbose: bool,
) -> None:
    """Print the model's reasoning and where any interim images went."""
    if verbose:
        for count, thought in enumerate(parsed.thoughts, 1):
            print(f"\n[Thought {count}]")
            if thought.text is not None:
                print(f"Reasoning: {thought.text}")
            else:
                print("(interim image; --save-thoughts keeps it)")
    if interim is not None:
        for path in interim.paths:
            print(f"Thought image saved to: {path}")
        for failure in interim.failures:
            log.warning(f"Warning: {failure}")
    if parsed.thoughts:
        print(f"\nProcessed {len(parsed.thoughts)} thought step(s)")


def _document_generated_prompt(
    output_path: Path,
    prompt: str,
    model_key: str,
    params: str,
    reference_images: list[Path] | None,
    is_draft: bool,
) -> None:
    """Record the generation in PROMPTS.md, tolerating a registry write failure."""
    is_final_image = (
        "final" in output_path.stem.lower() or output_path.parent.name == "finals"
    )
    try:
        document_image_prompt(
            image_path=output_path,
            prompt=prompt,
            model_key=model_key,
            params=params,
            reference_images=reference_images,
            is_draft=is_draft,
            is_final=is_final_image,
        )
    except (OSError, UnicodeError) as exc:
        log.warning(
            f"Warning: image saved to {output_path} but PROMPTS.md update failed: {exc}"
        )


def _number_after_first(
    images: list[_gemini.OutputImage], label: str = ""
) -> list[tuple[_gemini.OutputImage, str]]:
    """Label images ``label``, ``label_2``, ``label_3``, and so on.

    The first keeps the plain name so ``-o city.png`` always creates city.png,
    even when the model returns more images than were asked for.
    """
    return [
        (image, label if position == 1 else f"{label}_{position}")
        for position, image in enumerate(images, 1)
    ]


def _label_outputs(
    images: list[_gemini.OutputImage], options: _gemini.GenerationOptions
) -> list[tuple[_gemini.OutputImage, str]]:
    """Pair each returned image with the file-name suffix that tells it apart.

    The first pair is the primary output: the SVG itself in SVG mode, otherwise
    the first image the model returned.
    """
    if options.svg:
        vectors = [i for i in images if detect_image_format(i.data) == ".svg"]
        previews = [i for i in images if detect_image_format(i.data) != ".svg"]
        return [
            *_number_after_first(vectors),
            *_number_after_first(previews, "_preview"),
        ]
    if options.layers:
        return [(image, f"_layer{image.position}") for image in images]
    return _number_after_first(images)


def _report_save(
    parsed: _gemini.ParsedInteraction, writer: _outputs.OutputWriter, description: str
) -> None:
    """Print where the images went and anything that was off about the response."""
    for note in writer.notes:
        print(note)
    for path in writer.paths:
        print(f"{description} saved to: {path}")
    if parsed.status != "completed":
        log.warning(
            f"Warning: Gemini ended with status '{parsed.status}'; "
            "the saved output may be partial."
        )
    if parsed.errors:
        log.warning(f"Warning: Gemini reported: {'; '.join(parsed.errors)}")


def _raise_for_lost_images(
    parsed: _gemini.ParsedInteraction,
    writer: _outputs.OutputWriter,
    expected: int = 1,
) -> None:
    """Fail the run, after everything else is saved, if any image was lost."""
    if writer.failures:
        raise FileIOError("\n".join(writer.failures))
    wanted = max(expected, parsed.image_blocks)
    if len(parsed.images) < wanted:
        raise GeminiAPIError(
            f"Only {len(parsed.images)} of {wanted} images arrived; the ones listed "
            "above are saved."
        )
    if parsed.is_truncated:
        raise GeminiAPIError(
            "The response was cut short, so there may have been more to it. What "
            "did arrive is saved above."
        )


def _print_token_usage(parsed: _gemini.ParsedInteraction) -> None:
    """Print token counts; thinking tokens are billed on top of the output."""
    if parsed.output_tokens is None:
        return
    usage = f"Tokens: {parsed.input_tokens} in, {parsed.output_tokens} out"
    if parsed.thought_tokens:
        usage += f", {parsed.thought_tokens} thinking"
    print(usage)


def _write_sidecar(path: Path, data: bytes, description: str) -> None:
    """Write a diagnostic file next to an image; a failure is only a warning.

    The image itself is already saved, so a sidecar problem must not turn a
    successful run into an error.
    """
    try:
        _outputs.atomic_write(path, data)
        print(f"{description} saved to: {path}")
    except OSError as exc:
        log.warning(f"Could not write {description.lower()} to {path}: {exc}")


def _warn_about_outputs(
    options: _gemini.GenerationOptions, writer: _outputs.OutputWriter
) -> None:
    """Warn when the saved images are not what the options asked for."""
    if options.svg and all(path.suffix != ".svg" for path in writer.paths):
        log.warning("Warning: Gemini returned a preview image but no SVG.")
    if options.layers and len(writer.paths) == 1:
        log.warning(
            "Warning: Gemini returned a single layer. Name each layer you want "
            "in the prompt and try again."
        )
    if options.background == "transparent":
        for path in writer.paths:
            if _preflight.file_has_transparency(path) is False:
                log.warning(
                    f"Warning: a transparent background was requested but {path} is "
                    "fully opaque."
                )


def _report_result(
    parsed: _gemini.ParsedInteraction,
    options: _gemini.GenerationOptions,
    primary: Path,
    model_key: str,
    verbose: bool,
) -> None:
    """Print citations, the interaction ID, and verbose diagnostics."""
    if parsed.sources:
        print("\nSources:")
        for url, title in parsed.sources.items():
            print(f"  - {title}: {url}")
    if parsed.search_suggestions:
        # Google requires these suggestions to be displayed with images grounded
        # by image search, so they have to outlive this process.
        _write_sidecar(
            primary.with_suffix(".search.html"),
            "\n".join(parsed.search_suggestions).encode("utf-8", "replace"),
            "Search suggestions",
        )
    if options.store and parsed.interaction_id:
        # Google advises against switching models inside one conversation.
        model = "" if model_key == DEFAULT_MODEL else f" --model {model_key}"
        print(f"\nInteraction ID: {parsed.interaction_id}")
        print(f"  Refine it with: --continue {parsed.interaction_id}{model}")
    if verbose:
        _print_token_usage(parsed)
        if parsed.signature:
            _write_sidecar(
                primary.with_suffix(".signature.bin"),
                parsed.signature.encode("utf-8", "replace"),
                "Thought signature",
            )


def generate_images(
    prompt: str,
    model_key: str = DEFAULT_MODEL,
    reference_images: list[Path] | None = None,
    output_path: Path | None = None,
    aspect_ratio: str | None = None,
    image_size: str | None = None,
    use_search: bool = False,
    save_thoughts: bool = False,
    verbose: bool = False,
    is_draft: bool = False,
    document_prompt: bool = True,
    thinking_level: str | None = None,
    *,
    use_image_search: bool = False,
    background: str | None = None,
    output_format: str | None = None,
    mask_image: Path | None = None,
    layers: bool = False,
    svg: bool = False,
    store: bool = False,
    previous_interaction_id: str | None = None,
    replace_output: bool = True,
) -> list[Path]:
    """
    Generate or edit images with Gemini and save everything it returns.

    Args:
        prompt: Text description of the image to generate
        model_key: Model to use (a key of MODELS, or a retired alias)
        reference_images: Optional list of reference images for editing/style
        output_path: Optional output file path
        aspect_ratio: Aspect ratio (model-dependent; see MODELS[key]['aspect_ratios'])
        image_size: Image size (model-dependent; see MODELS[key]['image_sizes'])
        use_search: Ground the image in Google web search
        save_thoughts: Save intermediate thought images
        verbose: Show thinking, token usage, and thought signatures
        is_draft: File the result under output/drafts/
        document_prompt: Record the prompt in examples/PROMPTS.md
        thinking_level: Reasoning effort (see MODELS[key]['thinking_levels'])
        use_image_search: Ground the image in Google image search
        background: 'auto', 'transparent', or 'opaque'
        output_format: 'png' or 'jpeg' (default: from output_path, else png)
        mask_image: Black and white PNG limiting edits to its white area; the
            first reference image is the one edited
        layers: Return separate full-canvas layers
        svg: Return an editable layered SVG plus a raster preview
        store: Keep the interaction on Google's servers so it can be continued
        previous_interaction_id: Interaction to continue (implies store)
        replace_output: Whether the user typed output_path. False means the name
            was made up, so an existing file is never replaced

    Returns:
        Paths of the saved images, primary image first. Empty when a reference
        image could not be loaded.

    Raises:
        AppError: If the request fails, or if any returned image was unusable or
            could not be saved. The other images are saved before this is raised.
    """
    _require_file_name(output_path)
    api_key = get_api_key()
    model_key = resolve_model_key(model_key)
    model_config = MODELS[model_key]

    print(f"Using model: {model_config['name']}")
    print(f"Prompt: {prompt[:100]}{'...' if len(prompt) > 100 else ''}")

    options = _prepare_options(
        _gemini.GenerationOptions(
            aspect_ratio=aspect_ratio,
            image_size=image_size,
            thinking_level=thinking_level,
            background=background,
            output_format=output_format,
            web_search=use_search,
            image_search=use_image_search,
            include_thoughts=save_thoughts or verbose,
            layers=layers,
            svg=svg,
            mask=mask_image is not None,
            store=store,
            previous_interaction_id=previous_interaction_id,
        ),
        prompt,
        model_config,
        reference_images,
        mask_image,
        output_path,
    )

    image_blocks = _build_reference_blocks(reference_images, mask_image)
    if image_blocks is None:
        return []
    request = _gemini.build_generation_request(
        model_config, prompt, image_blocks, options
    )

    print("Generating image...")
    parsed = _call_gemini(api_key, request)

    # #CRITICAL: These images are billed and, with store=false, cannot be fetched
    #            again. Nothing may print or raise until they are on disk: a closed
    #            pipe or a terminal that cannot show an emoji would lose them.
    # #VERIFY: TestPaidImagesSurvive in tests/test_image_modes.py.
    writer = _outputs.OutputWriter(Path(__file__).parent.parent, is_draft)
    writer.save(
        _label_outputs(parsed.images, options), output_path, replace=replace_output
    )
    paths = writer.paths
    interim = None
    if save_thoughts:
        base = output_path or (paths[0] if paths else None)
        interim = _save_thought_images(parsed, writer, base)
    if paths and document_prompt:
        _document_generated_prompt(
            paths[0],
            prompt,
            model_key,
            _describe_options(options),
            [*(reference_images or []), *([mask_image] if mask_image else [])],
            is_draft,
        )

    _show_thoughts(parsed, interim, verbose=verbose)
    _gemini.require_images(parsed)
    for text in parsed.texts:
        print(f"\nModel response: {text}")
    _report_save(parsed, writer, "Final image")
    if paths:
        _warn_about_outputs(options, writer)
        _report_result(parsed, options, paths[0], model_key, verbose)
    _raise_for_lost_images(parsed, writer)
    return paths


def generate_image(*args: Any, **kwargs: Any) -> Path | None:
    """Generate one image and return its path; see :func:`generate_images`.

    Returns ``None`` when a reference image could not be loaded.
    """
    paths = generate_images(*args, **kwargs)
    return paths[0] if paths else None


def _save_upscaled(
    parsed: _gemini.ParsedInteraction,
    sources: list[Path],
    image_size: str,
    output_path: Path | None,
    writer: _outputs.OutputWriter,
    *,
    replace: bool,
) -> None:
    """Save upscaled images, named after ``output_path`` or their sources."""
    if parsed.image_blocks < len(sources) or (output_path and len(sources) == 1):
        # With something missing there is no telling which source is which.
        writer.save(_number_after_first(parsed.images), output_path, replace=replace)
    elif output_path is not None:
        labelled = [(image, f"_{image.position + 1}") for image in parsed.images]
        writer.save(labelled, output_path)
    else:
        for image in parsed.images:
            if image.position < len(sources):
                name = Path(f"{sources[image.position].stem}.png")
                writer.save([(image, f"_{image_size.lower()}")], name)
            else:
                writer.save([(image, "")], None)


def upscale_images(
    image_paths: list[Path],
    image_size: str = "2K",
    model_key: str = DEFAULT_MODEL,
    output_path: Path | None = None,
    output_format: str | None = None,
    document_prompt: bool = True,
    verbose: bool = False,
    replace_output: bool = True,
) -> list[Path]:
    """Upscale existing images with Gemini, keeping their composition.

    This is a dedicated API task, not a prompt: composition and aspect ratio stay
    fixed, unlike asking a model to redraw the image larger. The model can still
    add fine detail, so small text is worth checking afterwards.

    Args:
        image_paths: 1 to 14 images to upscale
        image_size: Target tier ('2K', '4K', or '8K')
        model_key: Model to use; it must support the "upscale" feature
        output_path: Optional output path; numbered when there are several images
        output_format: 'png' or 'jpeg' (default: from output_path, else png)
        document_prompt: Record the result in examples/PROMPTS.md
        verbose: Show token usage
        replace_output: Whether the user typed output_path; see generate_images

    Returns:
        Paths of the upscaled images, in input order.

    Raises:
        AppError: If the request fails, or if fewer images came back or could be
            saved than were sent. The others are saved before this is raised.
    """
    _require_file_name(output_path)
    api_key = get_api_key()
    model_key = resolve_model_key(model_key)
    model_config = MODELS[model_key]
    _gemini.require_feature(model_config, "upscale", "--upscale")

    for path in image_paths:
        _preflight.check_upscale_source(path, image_size)
        if warning := _preflight.upscale_size_warning(path, image_size):
            log.warning(warning)
    resolved_format = output_format or _default_output_format(
        _gemini.GenerationOptions(), output_path
    )
    request = _gemini.build_upscale_request(
        model_config,
        [_load_image_block(path) for path in image_paths],
        image_size,
        resolved_format,
    )
    _warn_if_request_large(image_paths)

    print(f"Using model: {model_config['name']}")
    print(f"Upscaling {len(image_paths)} image(s) to {image_size}...")
    # Read before saving: an output may replace its own source.
    was_transparent = [_preflight.file_has_transparency(path) for path in image_paths]
    parsed = _call_gemini(api_key, request)
    # As in generate_images, nothing may print until the paid images are on disk.
    writer = _outputs.OutputWriter(Path(__file__).parent.parent)
    _save_upscaled(
        parsed, image_paths, image_size, output_path, writer, replace=replace_output
    )

    is_aligned = parsed.image_blocks >= len(image_paths)
    params = f"--upscale --size {image_size}"
    if resolved_format == "jpeg":
        params += " --format jpeg"
    faded: list[str] = []
    for image, path in writer.saved:
        sources = (
            image_paths[image.position : image.position + 1]
            if is_aligned
            else image_paths
        )
        if (
            is_aligned
            and sources
            and was_transparent[image.position]
            and _preflight.file_has_transparency(path) is False
        ):
            faded.append(str(sources[0]))
        if document_prompt:
            names = ", ".join(source.name for source in sources) or "an unknown source"
            _document_generated_prompt(
                path,
                f"(direct upscale of {names}, no prompt)",
                model_key,
                params,
                sources,
                is_draft=False,
            )

    _gemini.require_images(parsed)
    _report_save(parsed, writer, "Upscaled image")
    if len(parsed.images) != len(image_paths):
        log.warning(
            f"Warning: sent {len(image_paths)} image(s) but Gemini returned "
            f"{len(parsed.images)}; outputs may not line up with inputs."
        )
    for source in faded:
        log.warning(
            f"Warning: {source} has transparency but the upscaled image does "
            f"not. Try: --enhance {shlex.quote(source)} "
            "--topaz-model 'Transparency Upscale'"
        )
    if verbose:
        _print_token_usage(parsed)
    _raise_for_lost_images(parsed, writer, expected=len(image_paths))
    return writer.paths


def generate_story_sequence(
    base_prompt: str,
    num_parts: int,
    model_key: str = DEFAULT_MODEL,
    output_prefix: Path | None = None,
    aspect_ratio: str | None = None,
    image_size: str | None = None,
    verbose: bool = False,
    thinking_level: str | None = None,
) -> list[Path]:
    """
    Generate a multi-part story sequence with visual continuity.

    Every part repeats the base story and is given the opening image plus the
    previous image. Chaining only the previous image lets characters and style
    drift a little further from the opening with each part.

    Args:
        base_prompt: Base story description
        num_parts: Number of story parts to generate
        model_key: Model to use
        output_prefix: Prefix for output files (e.g., "story" -> story_part1.png, story_part2.png)
        aspect_ratio: Aspect ratio for all images
        image_size: Image size for all images
        verbose: Show detailed process
        thinking_level: Reasoning effort applied to every part

    Returns:
        List of paths to generated images
    """
    if num_parts < 1:
        raise ConfigError("Number of story parts must be at least 1.")

    if output_prefix is None:
        timestamp = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
        token = secrets.token_hex(16)
        output_prefix = Path(f"story_{timestamp}_{token}")

    _require_file_name(output_prefix)
    get_api_key()  # Validate API key exists
    model_key = resolve_model_key(model_key)

    # Settle the names once, so that a second story neither overwrites the first
    # nor mixes its parts with it.
    prefix = _outputs.reanchor(
        output_prefix.with_name(_outputs.split_extension(output_prefix.name)[0]),
        Path(__file__).parent.parent,
    )
    labels = [f"_part{number}" for number in range(1, num_parts + 1)]
    story_name = _outputs.free_stem(prefix.parent, prefix.name, labels)

    generated_images = []

    print(f"Generating {num_parts}-part story sequence...")
    print(f"Base prompt: {base_prompt}\n")

    for part_num in range(1, num_parts + 1):
        print(f"\n{'=' * 60}")
        print(f"PART {part_num}/{num_parts}")
        print(f"{'=' * 60}")

        # Build prompt for this part
        if part_num == 1:
            scene = (
                f"This is part 1 of {num_parts}. Create the opening scene that "
                "establishes the context and visual style for the entire sequence."
            )
        else:
            continuity = (
                "The reference image shows the previous scene."
                if part_num == 2
                else "The first reference image shows the opening scene and the "
                "second shows the previous scene."
            )
            goal = (
                "Create the final scene, which resolves the narrative."
                if part_num == num_parts
                else "Advance the narrative to its next moment."
            )
            scene = (
                f"This is part {part_num} of {num_parts}. {continuity} {goal} Keep "
                "the same characters, setting, and visual style."
            )
        prompt = f"{base_prompt}\n\n{scene}"

        # Build output path
        output_path = prefix.with_name(f"{story_name}_part{part_num}.png")

        # Build reference images list
        reference_images = (
            list(dict.fromkeys([generated_images[0], generated_images[-1]]))
            if generated_images
            else None
        )

        print(f"Prompt: {prompt[:100]}...")

        # Generate this part. ``generate_image`` raises typed AppError
        # subclasses (GeminiAPIError, FileIOError, ConfigError) on failure
        # rather than returning None. Catch the API and file errors here so
        # the story sequence can stop cleanly and still emit the partial
        # completion summary below; let ConfigError propagate because a
        # configuration failure is fatal for the whole sequence.
        try:
            result = generate_image(
                prompt=prompt,
                model_key=model_key,
                reference_images=reference_images,
                output_path=output_path,
                aspect_ratio=aspect_ratio,
                image_size=image_size,
                use_search=False,
                save_thoughts=False,
                verbose=verbose,
                thinking_level=thinking_level,
                replace_output=False,
            )
        except (GeminiAPIError, FileIOError) as exc:
            log.error(f"Failed to generate part {part_num}: {exc}")
            break

        if result:
            generated_images.append(result)
            print(f"Part {part_num} complete: {result}")
        else:
            # Defensive: generate_image() should now always raise on failure,
            # but ``None`` could still appear from a non-error empty-response
            # path. Stop the sequence rather than recurse on a missing image.
            log.error(f"Part {part_num} produced no image; stopping sequence.")
            break

    print(f"\n{'=' * 60}")
    print(
        f"Story sequence complete: {len(generated_images)}/{num_parts} parts generated"
    )
    print(f"{'=' * 60}\n")

    for i, path in enumerate(generated_images, 1):
        print(f"  Part {i}: {path}")

    return generated_images


def list_models():
    """Print available models."""
    print("Available models:\n")
    for key, config in MODELS.items():
        print(f"  {key}:")
        print(f"    Name: {config['name']}")
        print(f"    ID: {config['id']}")
        print(f"    Description: {config['description']}")
        print(f"    Sizes: {', '.join(config['image_sizes'])}")
        thinking = ", ".join(config["thinking_levels"]) or "fixed by the model"
        print(f"    Thinking: {thinking}")
        print()
    for alias, target in MODEL_ALIASES.items():
        print(f"  {alias}: retired, now runs {target}")


def _build_argument_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Generate, edit, and upscale images with Google Gemini (Nano Banana 3 by default)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single image generation
  %(prog)s "A serene mountain landscape at dawn"
  %(prog)s "A data governance diagram" -o governance.png

  # Draft-then-finalize workflow (cost-effective iteration)
  %(prog)s "A technical blueprint" --draft-mode -o draft.png
  %(prog)s "Adjust colors" -r output/drafts/draft.png --draft-mode -o draft_v2.png
  %(prog)s --finalize output/drafts/draft_v2.png --size 2K -o final.png

  # Image editing with reference
  %(prog)s "Make the building taller" -r blueprint.png
  %(prog)s "Refine this architectural drawing" -r img1.png -r img2.png

  # Upscale without redrawing (no prompt)
  %(prog)s --upscale photo.png --size 4K

  # Production assets (nb3)
  %(prog)s "A brass compass icon, studio lighting" --background transparent -o icon.png
  %(prog)s "Replace the sign text with OPEN" -r shop.png --mask sign_mask.png
  %(prog)s --layers -r poster.png -o poster.png
  %(prog)s "A flat vector badge that reads EST. 1998" --svg -o badge.svg

  # Advanced options
  %(prog)s "A landscape" --aspect 16:9 --size 4K
  %(prog)s "Current weather in Tokyo" --search
  %(prog)s "Complex blueprint design" --thinking high --save-thoughts --verbose

  # Multi-turn refinement (stores the conversation on Google's servers)
  %(prog)s "A cafe logo" --store
  %(prog)s "Make the cup blue" --continue INTERACTION_ID

  # Multi-part story generation (automatic continuity)
  %(prog)s "A 3-part journey through data governance" --story-parts 3 -o journey
  %(prog)s "Evolution of a data platform" --story-parts 4 --aspect 16:9 --size 2K -o evolution
        """,
    )

    parser.add_argument(
        "prompt",
        nargs="?",
        help="Text prompt describing the image to generate",
    )

    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Output file path (default: generated_TIMESTAMP.png)",
    )

    parser.add_argument(
        "-m",
        "--model",
        choices=[*MODELS, *MODEL_ALIASES],
        help=f"Model to use (default: {DEFAULT_MODEL}); see --list-models",
    )

    parser.add_argument(
        "-r",
        "--reference",
        type=Path,
        action="append",
        dest="references",
        help="Reference image for editing or style (repeat for up to 14)",
    )

    parser.add_argument(
        "--aspect",
        choices=ASPECT_RATIOS,
        help=(
            "Aspect ratio (default: chosen from the prompt or input image). "
            "pro does not support 1:4, 1:8, 4:1, or 8:1."
        ),
    )

    parser.add_argument(
        "--size",
        choices=IMAGE_SIZES,
        help=(
            "Image size. nb3: 1K, 2K, 4K, 8K. pro: 1K, 2K, 4K. lite: 1K. "
            "flash-2: 512, 1K, 2K, 4K. Default: 1K, but 2K for --upscale and "
            "--finalize, and 1K or 2K for --mask to suit the image. Google "
            "documents 2K as the default for --svg"
        ),
    )

    parser.add_argument(
        "--thinking",
        choices=THINKING_LEVELS,
        help=(
            "Reasoning effort: higher is slower and better for dense layouts and "
            "text. nb3: minimal, medium (its default), high. lite and flash-2: "
            "minimal, high. pro: fixed."
        ),
    )

    parser.add_argument(
        "--search",
        action="store_true",
        help="Ground the image in Google web search (nb3, pro, flash-2)",
    )

    parser.add_argument(
        "--image-search",
        action="store_true",
        help="Ground the image in Google image search (nb3, flash-2)",
    )

    parser.add_argument(
        "--background",
        choices=BACKGROUNDS,
        help="Background handling (nb3). 'transparent' returns a PNG with real alpha",
    )

    parser.add_argument(
        "--format",
        choices=OUTPUT_FORMATS,
        help="Output format (nb3). Default: taken from the -o extension, else png",
    )

    parser.add_argument(
        "--mask",
        type=Path,
        metavar="MASK_PNG",
        help=(
            "Limit an edit to the white area of a black and white PNG that has the "
            "same dimensions as the first -r image, up to 2K (nb3)"
        ),
    )

    parser.add_argument(
        "--layers",
        action="store_true",
        help=(
            "Return separate full-canvas PNG layers (nb3). With -r and no prompt, "
            "splits that image into layers"
        ),
    )

    parser.add_argument(
        "--svg",
        action="store_true",
        help="Return an editable layered SVG plus a raster preview (nb3)",
    )

    parser.add_argument(
        "--upscale",
        type=Path,
        nargs="+",
        metavar="IMAGE",
        help=(
            "Upscale 1 to 14 images to --size 2K (default), 4K, or 8K, keeping "
            "their composition (nb3). Takes no prompt"
        ),
    )

    parser.add_argument(
        "--store",
        action="store_true",
        help=(
            "Let Google keep this request and its images so --continue can refine "
            "it later. Off by default; see SECURITY.md for retention"
        ),
    )

    parser.add_argument(
        "--continue",
        dest="continue_id",
        metavar="INTERACTION_ID",
        help="Refine an earlier --store result (implies --store; use the same model)",
    )

    parser.add_argument(
        "--save-thoughts",
        action="store_true",
        help="Save intermediate thought images",
    )

    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show the thinking process and token usage, and save thought signatures",
    )

    parser.add_argument(
        "--story-parts",
        type=int,
        metavar="N",
        help="Generate a multi-part story with N parts (each part sees the opening and previous images)",
    )

    parser.add_argument(
        "--draft-mode",
        action="store_true",
        help="Generate at the model's smallest size for lower-cost iteration; finish with --finalize",
    )

    parser.add_argument(
        "--finalize",
        type=Path,
        metavar="DRAFT_IMAGE",
        help=(
            "Upscale a draft with nb3 (2K by default, or use --size). A prompt, "
            "--aspect, --size 1K, or a model that cannot upscale (pro, flash-2) redraws "
            "it instead"
        ),
    )

    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List available Gemini models and exit",
    )

    parser.add_argument(
        "--list-topaz-models",
        action="store_true",
        help="List available Topaz enhancement models and exit",
    )

    # --- Topaz post-processing ---
    topaz_group = parser.add_argument_group(
        "Topaz Labs post-processing (requires TOPAZ_API_KEY)"
    )

    topaz_group.add_argument(
        "--enhance",
        type=Path,
        metavar="IMAGE",
        help="Enhance an existing image with Topaz (standalone mode, no generation)",
    )

    topaz_group.add_argument(
        "--topaz",
        action="store_true",
        help="Pipe generated (or finalized) image through Topaz after generation",
    )

    topaz_group.add_argument(
        "--topaz-model",
        default=None,
        metavar="MODEL",
        help=f"Topaz model to use (default: {DEFAULT_TOPAZ_MODEL}). See --list-topaz-models.",
    )

    topaz_group.add_argument(
        "--topaz-sharpen",
        type=float,
        metavar="STRENGTH",
        help="Sharpening strength 0.0-1.0 applied during Topaz enhancement",
    )

    topaz_group.add_argument(
        "--topaz-denoise",
        type=float,
        metavar="STRENGTH",
        help="Denoising strength 0.0-1.0 applied during Topaz enhancement",
    )

    topaz_group.add_argument(
        "--topaz-face-enhance",
        action="store_true",
        help="Enable Topaz face enhancement during post-processing",
    )

    topaz_group.add_argument(
        "--topaz-face-strength",
        type=float,
        metavar="STRENGTH",
        help="Face enhancement strength 0.0-1.0 (used with --topaz-face-enhance)",
    )

    return parser


def _handle_list_flags(args: argparse.Namespace) -> bool:
    """Handle --list-models / --list-topaz-models. Return True if handled."""
    if args.list_models:
        list_models()
        return True
    if args.list_topaz_models:
        list_topaz_models()
        return True
    return False


def _print_genai_missing() -> None:
    """Print install guidance when the google-genai package is unavailable."""
    print("Error: google-genai package not installed.")
    print()
    print("To install, create a virtual environment:")
    print("  python3 -m venv .venv")
    print("  source .venv/bin/activate")
    print("  pip install google-genai")
    print()
    print("Or use uv:")
    print("  uv venv && source .venv/bin/activate && uv pip install google-genai")


def _topaz_from_args(
    args: argparse.Namespace,
    input_path: Path,
    output_path: Path | None = None,
    *,
    replace_output: bool = True,
) -> Path:
    """Call topaz_enhance_image with the shared --topaz-* options read from args."""
    wants_jpeg = output_path and output_path.suffix.lower() in (".jpg", ".jpeg")
    return topaz_enhance_image(
        input_path=input_path,
        output_path=output_path,
        model=args.topaz_model,
        output_format="jpeg" if wants_jpeg else "png",
        sharpen=args.topaz_sharpen,
        denoise=args.topaz_denoise,
        face_enhancement=args.topaz_face_enhance,
        face_enhancement_strength=args.topaz_face_strength,
        verbose=args.verbose,
        replace_output=replace_output,
    )


def _handle_enhance(args: argparse.Namespace) -> None:
    """Standalone Topaz enhancement mode (--enhance); exits the process."""
    _topaz_from_args(args, args.enhance, args.output)
    sys.exit(0)


def _resolve_finalize_output(args: argparse.Namespace) -> Path:
    """Return the output path for finalize mode, defaulting to output/finals/."""
    if args.output:
        return args.output
    finals = Path(__file__).parent.parent / "output/finals"
    stem = _outputs.free_stem(finals, f"{args.finalize.stem}_final")
    return finals / f"{stem}.png"


def _finalize_via_topaz(args: argparse.Namespace, output_path: Path) -> None:
    """Finalize a draft through Topaz (--finalize --topaz); exits the process."""
    print(f"Finalizing draft image via Topaz: {args.finalize}")
    print(f"Topaz model: {args.topaz_model}")
    result = _topaz_from_args(
        args, args.finalize, output_path, replace_output=args.output is not None
    )

    print(f"\n{'=' * 60}")
    print("Topaz finalization complete!")
    print(f"Draft: {args.finalize}")
    print(f"Final: {result}")
    print(f"{'=' * 60}")

    sys.exit(0)


def _can_upscale_directly(args: argparse.Namespace, final_size: str) -> bool:
    """Return True when a draft can be finalized without redrawing it.

    A prompt or an aspect ratio asks for a different picture, which the direct
    upscale task cannot produce.
    """
    return (
        "upscale" in MODELS[args.model]["features"]
        and final_size in UPSCALE_SIZES
        and not args.prompt
        and not args.aspect
    )


def _resolve_final_size(args: argparse.Namespace) -> str:
    """Pick the size of a finalized image, or explain why there is none.

    A model that is too small for the job would redraw the draft at draft size,
    and bill for it. That is only useful when the user asked for a change.
    """
    model = MODELS[args.model]
    sizes = model["image_sizes"]
    wanted = args.size or "2K"
    if wanted in sizes:
        return wanted
    if args.size is None and (args.prompt or args.aspect):
        return sizes[-1]
    raise ConfigError(
        f"{model['name']} cannot finalize at {wanted}. Use --model {DEFAULT_MODEL}, "
        f"or --size {sizes[-1]} to redraw the draft at that size."
    )


def _finalize_via_gemini(args: argparse.Namespace, output_path: Path) -> None:
    """Finalize a draft with Gemini at higher resolution; exits the process."""
    final_size = _resolve_final_size(args)
    print(f"Finalizing draft image: {args.finalize}")

    result: Path | None
    if _can_upscale_directly(args, final_size):
        if args.background:
            raise ConfigError(
                "--background applies only to a redraw. Add a prompt to redraw the "
                "draft, or leave it out to upscale."
            )
        print(f"Upscaling to {final_size} without redrawing")
        if args.thinking or args.save_thoughts:
            log.warning(
                "Warning: --thinking and --save-thoughts have no effect on a direct "
                "upscale. Add a prompt to redraw the draft instead."
            )
        result = upscale_images(
            [args.finalize],
            image_size=final_size,
            model_key=args.model,
            output_path=output_path,
            output_format=args.format,
            verbose=args.verbose,
            replace_output=args.output is not None,
        )[0]
    else:
        print(f"Redrawing at {final_size} with the draft as reference")
        if not args.background and _preflight.file_has_transparency(args.finalize):
            log.warning(
                "Warning: the draft has transparency, which a redraw can lose. Add "
                "--background transparent to ask for it."
            )
        result = generate_image(
            prompt=args.prompt
            or "Recreate this image at higher resolution with the same composition, "
            "style, and details",
            model_key=args.model,
            reference_images=[args.finalize],
            output_path=output_path,
            aspect_ratio=args.aspect,
            image_size=final_size,
            use_search=False,
            save_thoughts=args.save_thoughts,
            verbose=args.verbose,
            thinking_level=args.thinking,
            output_format=args.format,
            background=args.background,
            replace_output=args.output is not None,
        )

    if result:
        print(f"\n{'=' * 60}")
        print("Finalization complete!")
        print(f"Draft: {args.finalize}")
        print(f"Final ({final_size}): {result}")
        print(f"{'=' * 60}")

    sys.exit(0 if result else 1)


def _handle_upscale(args: argparse.Namespace) -> None:
    """Direct upscale mode (--upscale); exits the process."""
    upscale_images(
        args.upscale,
        image_size=args.size or "2K",
        model_key=args.model,
        output_path=args.output,
        output_format=args.format,
        verbose=args.verbose,
    )
    sys.exit(0)


def _handle_finalize(args: argparse.Namespace) -> None:
    """Finalize mode (--finalize): upscale a draft to final resolution."""
    if not args.finalize.exists():
        print(f"Error: Draft image not found: {args.finalize}")
        sys.exit(1)

    output_path = _resolve_finalize_output(args)

    if args.topaz:
        _finalize_via_topaz(args, output_path)

    _finalize_via_gemini(args, output_path)


def _enhance_story_results(args: argparse.Namespace, results: list) -> list:
    """Apply Topaz to each story image, recovering per image; return new paths."""
    print(f"\nApplying Topaz enhancement to {len(results)} image(s)...")
    enhanced = []
    # Catch per-image so a single failure does not abort the batch.
    # ConfigError propagates because misconfiguration applies to
    # every image in the batch -- recovering would just produce
    # N identical errors.
    for path in results:
        try:
            enhanced.append(_topaz_from_args(args, path))
        except (TopazAPIError, FileIOError) as exc:
            log.error(f"Topaz enhancement failed for {path}: {exc}")
    return enhanced


def _handle_story(args: argparse.Namespace) -> None:
    """Story sequence mode (--story-parts); exits the process."""
    if args.story_parts < 2:
        print("Error: Story must have at least 2 parts")
        sys.exit(1)

    output_prefix = args.output or Path("story")

    results = generate_story_sequence(
        base_prompt=args.prompt,
        num_parts=args.story_parts,
        model_key=args.model,
        output_prefix=output_prefix,
        aspect_ratio=args.aspect,
        image_size=args.size,
        verbose=args.verbose,
        thinking_level=args.thinking,
    )

    if args.topaz and results:
        results = _enhance_story_results(args, results)

    sys.exit(0 if len(results) == args.story_parts else 1)


def _resolve_effective_size(args: argparse.Namespace) -> str | None:
    """Pick the image size, applying draft-mode defaults read from MODELS."""
    if not (args.draft_mode and args.size is None):
        return args.size

    # Draft mode picks the smallest tier the active model supports so
    # iteration is fast and cheap. Sizes are listed smallest first in MODELS.
    # A user-specified --size always wins above.
    return MODELS[args.model]["image_sizes"][0]


def _print_draft_banner(effective_size: str | None) -> None:
    """Print the draft-mode banner before a single-image draft generation."""
    print(f"Draft mode: Generating at {effective_size} resolution for fast iteration")
    print("Drafts are stored in output/drafts/")
    print("Use --finalize <draft_image.png> to upscale to final resolution\n")


def _handle_single(args: argparse.Namespace) -> None:
    """Single image mode (the default); exits the process."""
    effective_size = _resolve_effective_size(args)

    if args.draft_mode:
        _print_draft_banner(effective_size)

    results = generate_images(
        prompt=args.prompt or _gemini.DEFAULT_LAYER_PROMPT,
        model_key=args.model,
        reference_images=args.references,
        output_path=args.output,
        aspect_ratio=args.aspect,
        image_size=effective_size,
        use_search=args.search,
        save_thoughts=args.save_thoughts,
        verbose=args.verbose,
        is_draft=args.draft_mode,
        document_prompt=True,
        thinking_level=args.thinking,
        use_image_search=args.image_search,
        background=args.background,
        output_format=args.format,
        mask_image=args.mask,
        layers=args.layers,
        svg=args.svg,
        store=args.store,
        previous_interaction_id=args.continue_id,
    )

    if args.topaz:
        # Typed AppError propagates to main(); the Gemini originals are already
        # on disk by then. An empty list (unreadable reference) skips Topaz.
        results = [_topaz_from_args(args, path) for path in results]

    # Layers would have to be finalized one by one, and only the raster preview of
    # an SVG can be.
    rasters = [path for path in results if path.suffix != ".svg"]
    if rasters and args.draft_mode and not args.layers:
        print(f"\n{'=' * 60}")
        print("Draft complete! To finalize at higher resolution:")
        print(f"  uv run scripts/generate_image.py --finalize {rasters[0]} --size 2K")
        print(f"  # Or with Topaz: --finalize {rasters[0]} --topaz")
        print(f"{'=' * 60}")

    sys.exit(0 if results else 1)


def _reject_nul_byte_in_path_args(args: argparse.Namespace) -> None:
    """Reject NUL bytes in path-typed CLI arguments at the entry boundary.

    Defense in depth only. This does not resolve or constrain paths, so it never
    changes which file a valid path refers to; it surfaces an embedded NUL as a
    typed :class:`ConfigError` (rather than a raw ``ValueError`` deep in an
    ``open()`` call). The broader Snyk Code path-traversal findings on these
    sinks are accepted under this project's threat model (see SECURITY.md): a
    local single-user CLI has no trust boundary to cross.
    """
    # EDGE: Path("x\x00y") no longer raises ValueError at construction on Python 3.12+;
    # str(path) catches NUL bytes on all platforms without relying on Path construction
    # behavior. VERIFY: TestRejectNulByteInPathArgs in tests/test_security_hardening.py.
    candidates: list[Path] = [
        p
        for p in (args.output, args.finalize, args.enhance, args.mask)
        if p is not None
    ]
    candidates.extend(args.references or ())
    candidates.extend(args.upscale or ())
    for path in candidates:
        if "\x00" in str(path):
            raise ConfigError(f"Invalid path (contains NUL byte): {path!r}")


# The options each mode acts on, by argparse name. Anything else the user sets is
# an error, so a new option is rejected here until someone decides which modes
# honor it. Single-image mode is not listed because it honors every option.
_TOPAZ_OPTIONS = frozenset(
    {
        "topaz_model",
        "topaz_sharpen",
        "topaz_denoise",
        "topaz_face_enhance",
        "topaz_face_strength",
    }
)
_COMMON_OPTIONS = frozenset({"output", "verbose", "list_models", "list_topaz_models"})
_REQUEST_OPTIONS = _COMMON_OPTIONS | {"prompt", "model", "aspect", "size", "thinking"}
_MODE_OPTIONS: dict[str, frozenset[str]] = {
    "--upscale": _COMMON_OPTIONS | {"upscale", "model", "size", "format"},
    "--enhance": _COMMON_OPTIONS | _TOPAZ_OPTIONS | {"enhance", "topaz"},
    "--finalize": _REQUEST_OPTIONS
    | {"finalize", "format", "save_thoughts", "background"},
    "--finalize --topaz": _COMMON_OPTIONS | _TOPAZ_OPTIONS | {"finalize", "topaz"},
    "--story-parts": _REQUEST_OPTIONS | _TOPAZ_OPTIONS | {"story_parts", "topaz"},
}
_OPTION_NAMES = {"prompt": "a prompt", "references": "-r", "continue_id": "--continue"}


def _selected_mode(args: argparse.Namespace) -> str | None:
    """Return the mode the flags select, or None for a single generation."""
    if args.upscale is not None:
        return "--upscale"
    if args.enhance is not None:
        return "--enhance"
    if args.finalize is not None:
        return "--finalize --topaz" if args.topaz else "--finalize"
    return "--story-parts" if args.story_parts is not None else None


def _require_file_name(output_path: Path | None) -> None:
    """Refuse an unusable output name before a paid request, not after it."""
    if output_path is None:
        return
    # "..png" has a name, but nothing is left of it once the extension is split off.
    if _outputs.split_extension(output_path.name)[0] in ("", ".", ".."):
        raise ConfigError(f"Output path {output_path} has no file name.")
    if _outputs.has_forbidden_colon(output_path):
        raise ConfigError(
            f"Output path {output_path} has ':' in a name, which Windows does not allow."
        )


def _reject_conflicting_flags(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Reject flags that the selected mode would otherwise ignore.

    A flag that is silently dropped still produces, and bills for, an image
    that is not what was asked for.
    """
    given = [
        dest for dest, value in vars(args).items() if value != parser.get_default(dest)
    ]
    mode = _selected_mode(args)
    if mode is not None:
        for dest in given:
            if dest not in _MODE_OPTIONS[mode]:
                name = _OPTION_NAMES.get(dest, f"--{dest.replace('_', '-')}")
                raise ConfigError(f"{mode} cannot be combined with {name}.")
    if args.topaz and (args.svg or args.layers):
        raise ConfigError("--topaz cannot be combined with --svg or --layers.")
    if not args.topaz and args.enhance is None and _TOPAZ_OPTIONS.intersection(given):
        raise ConfigError("The --topaz-* options need --topaz or --enhance.")
    _require_file_name(args.output)


def _apply_model_defaults(args: argparse.Namespace) -> None:
    """Fill in the model names the user did not give.

    Called after the flags are checked, so that a typed default still counts as
    typed. An empty Topaz model is left alone, so that it is still rejected.
    """
    if args.topaz_model is None:
        args.topaz_model = DEFAULT_TOPAZ_MODEL
    if args.model is None:
        args.model = DEFAULT_MODEL


def _check_topaz_ready(args: argparse.Namespace) -> None:
    """Fail on Topaz problems before Gemini is paid for the image to enhance."""
    _validate_topaz_params(
        args.topaz_model,
        "png",
        args.topaz_sharpen,
        args.topaz_denoise,
        args.topaz_face_enhance,
        args.topaz_face_strength,
    )
    if not get_topaz_api_key():
        raise ConfigError("--topaz needs TOPAZ_API_KEY. Nothing was generated.")


def _has_work(args: argparse.Namespace) -> bool:
    """Return True when the arguments describe something to do."""
    splits_reference = args.layers and args.references
    return bool(
        args.prompt or args.finalize or args.enhance or args.upscale or splits_reference
    )


def _run() -> None:
    """CLI body. Raises ``AppError`` for expected failures and ``SystemExit``
    for terminal cases; :func:`main` is the user-facing entry point that
    translates ``AppError`` to a clean stderr message + exit code 1.
    """
    parser = _build_argument_parser()
    args = parser.parse_args()
    _reject_nul_byte_in_path_args(args)

    # Reconfigure structlog now that we know the verbosity flag.
    _configure_logging(verbose=bool(args.verbose))

    if _handle_list_flags(args):
        return

    if not _has_work(args):
        parser.print_help()
        sys.exit(1)
    _reject_conflicting_flags(parser, args)
    _apply_model_defaults(args)

    # --- Standalone Topaz enhancement mode ---
    if args.enhance:
        _handle_enhance(args)

    # Check for google-genai package
    if not GENAI_AVAILABLE:
        _print_genai_missing()
        sys.exit(1)

    args.model = resolve_model_key(args.model)
    if args.topaz:
        _check_topaz_ready(args)

    if args.upscale:
        _handle_upscale(args)

    if args.finalize:
        _handle_finalize(args)

    if args.story_parts is not None:
        _handle_story(args)

    _handle_single(args)


def main() -> None:
    """User-facing CLI entry point.

    Catches :class:`AppError` (configuration, Gemini, Topaz, file I/O) and
    surfaces a clean stderr message plus exit code 1, instead of a Python
    traceback. The outermost ``except Exception`` is the safety net for
    truly unexpected bugs: it still prints + exits, but with a different
    prefix so users can distinguish "expected failure" from "this is a
    bug, please report it".
    """
    # Model text can hold characters the terminal's encoding lacks. Show a
    # placeholder rather than crash.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    try:
        _run()
    except BrokenPipeError:
        # The reader, for example ``| head``, closed the pipe. Images are saved
        # before anything is printed about them. Python flushes stdout again on
        # exit, which would fail the same way, so point it somewhere harmless.
        with contextlib.suppress(OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
    except AppError as exc:
        log.error(f"Error: {exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        log.error("Interrupted.")
        sys.exit(130)
    except Exception:
        # ``log.exception`` is the idiomatic preserve-traceback path: it
        # captures ``sys.exc_info()`` automatically and either renders the
        # traceback via structlog's ConsoleRenderer (the configured path) or
        # via the ``_StderrLogger.exception`` fallback that calls
        # ``traceback.print_exc``. Users need the full traceback so the "this
        # is a bug, please report it" instruction is actionable.
        log.exception(
            "Unexpected error (please report as a bug, include the traceback below)"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
