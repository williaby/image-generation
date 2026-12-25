# scripts/ Folder Conventions

> Folder scope. Inherits from the project root `CLAUDE.md` and
> `~/.claude/CLAUDE.md`. Only what differs from those scopes is documented here.

## Directory contents

This directory contains the CLI entry point and its supporting modules:

- `generate_image.py` - the sole CLI surface for image generation and Topaz
  enhancement, plus the application-service functions (`generate_images`,
  `upscale_images`, `topaz_enhance_image`, settings/API-key loading) and their
  extracted helpers. It owns the network client, output files, and user messages.
- `_gemini.py` - builds Interactions API requests and parses responses. Pure: no
  network, no disk, no printing. Anything about the wire format goes here.
- `_preflight.py` - Pillow checks on image files: input rules that would otherwise
  come back as an HTTP 400, and whether a saved image is really transparent.
- `_outputs.py` - names and writes output files. It never prints, one failed write
  does not stop the next, and a file is replaced only when it has exactly the name
  the user typed. All image writes, Topaz included, use it. Images are paid for and
  cannot be fetched again, so save them before printing or raising anything.
- `_config.py` - pure configuration/data and the `AppError` hierarchy (model
  registries, validation constants, exception classes). No behavior, no I/O.
- `_images.py` - pure image-format helpers (`detect_image_format`,
  `get_extension_for_mime`).

`generate_image.py` re-imports the public names from `_config` and `_images`, so
both `from scripts.generate_image import ConfigError` and
`from scripts._config import ConfigError` resolve to the same objects, and the
test suite's `scripts.generate_image.*` patch targets keep working.

New files added here should be treated as production code and held to the same
standards. Logging is configured when `generate_image.py` is imported and again by
`_run` once the verbosity is known; tests rely on the autouse `configure_logging`
fixture in `tests/conftest.py`. Keep `plain_traceback` there: the richer formatter
prints local variables, which include API keys.

## Ruff per-file-ignore policy

`pyproject.toml` encodes a set of per-file suppressions for
`scripts/generate_image.py` that reflect pre-existing complexity and a
tracked cleanup backlog (GCA-001 follow-on). These suppressions are
**specific to that file**. Any new file added to `scripts/` starts with the
full rule set enabled. Add suppression entries deliberately, with a comment
explaining the reason and, where applicable, a tracking reference.

Key suppressions on `generate_image.py` and their rationale:

| Code | Reason |
| --- | --- |
| `T20` | `print()` is user-facing CLI output, not debug logging (see below) |
| `FBT` | Legacy boolean flag API; refactor tracked separately |
| `ANN` | Full type annotation deferred; tracked separately |
| `PLR` | Complexity refactor deferred; tracked separately |
| `D` | Docstring style cleanup tracked separately |
| `G004` | structlog renders f-strings eagerly; the form is idiomatic here |

## Print vs. structlog: when to use each

`T20` (flake8-print) is suppressed for this file because `print()` is the
correct tool for user-facing CLI output written to stdout. This is intentional
and should be preserved for any future code that writes informational output
directly to the user.

Use `structlog` only for error and warning paths that go to stderr. Do not
replace deliberate `print()` calls with `structlog.info()`.

## Error hierarchy

The `AppError` hierarchy defined in `_config.py` (and re-exported from
`generate_image.py`) is the single source of structured error signaling for
this CLI:

```text
AppError                  # base; main() catches this for clean stderr + exit 1
  ConfigError             # missing or malformed configuration (e.g. unset env var)
  GeminiAPIError          # Gemini API returned an error or unparseable response
  TopazAPIError           # Topaz Labs API returned an error or unparseable response
  FileIOError             # expected file read or write failed
```

New error paths must raise the appropriate subclass, not bare `Exception` or
`RuntimeError`. The `except Exception` block in `main()` is the safety net for
programmer bugs only; it is not a substitute for typed error signaling.

## Adding or changing a Gemini model

Models are data. Add or edit an entry in `MODELS` in `_config.py`; the argparse
choices, `--list-models`, and option validation all derive from it. When a key is
retired, add it to `MODEL_ALIASES` so existing commands keep working with a warning.

Unsupported tuning options (aspect, size, thinking, format) are dropped with a
warning. Unsupported `features` raise `ConfigError`, because dropping one would bill
the user for an image they did not ask for.

## HTTP client

The canonical HTTP client for this directory is `httpx` (sync). It is already
declared in `pyproject.toml` dependencies. Do not introduce `requests` or any
other HTTP library in new code under `scripts/`. If you need async HTTP, open a
discussion first; the current architecture is sync throughout.

## Settings loader

Environment configuration is loaded via `pydantic-settings`:

```python
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings): ...
```

Do not introduce manual `.env` parsing (`dotenv.load_dotenv`, `open(".env")`,
`os.environ` string splitting, etc.) in new code. The `Settings(BaseSettings)`
pattern handles `.env` loading, type coercion, and validation.

## Cross-references

- Full Python conventions (path-scoped): `~/.claude/.claude/rules/python.md`
- Project-wide RAD tagging and verification: project root `CLAUDE.md`
- Ruff and basedpyright configuration: `pyproject.toml`
