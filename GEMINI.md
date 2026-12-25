# Gemini Notes

This file is the project-level companion to [AGENTS.md](AGENTS.md) and
[CLAUDE.md](CLAUDE.md) for the Gemini family of tools.

## Scope

This repository uses Gemini in two distinct ways:

1. **As a runtime image-generation backend** via `scripts/generate_image.py`,
   which calls Nano Banana 3 and the other Gemini image models through the
   Interactions API of the `google-genai` SDK. See
   [ADR 002](docs/architecture/ADR-002-interactions-api.md) for why.
2. **As an optional reviewer model** when contributors use the Gemini CLI or
   the Gemini API for code review and analysis tasks. This is opt-in; no
   workflow depends on it.

## Configuration

Gemini API access requires `GEMINI_API_KEY` in the environment. The key's Google
Cloud project needs billing enabled, because the image models have no free tier. See
[.env.example](.env.example) for the expected variable. Never commit a real
`.env` file; secrets-management is enforced by the no-em-dash and detect-secrets
pre-commit hooks.

## Model selection for Gemini

The script exposes four Gemini image models. `nb3` became the default in 2026-12,
when Google released Nano Banana 3. The `-preview` IDs that this project pinned
before then were shut down on 2026-06-25.

| Task | Model (script key) | API model ID | Why |
| ---- | ------------------ | ------------ | --- |
| **Default image generation** | `nb3` | `gemini-nano-banana-3` | Up to 8K; the only model with transparency, masks, layers, SVG, and upscaling; half the price of Nano Banana 2 at 1K and 2K, 25% less at 4K |
| Second opinion on complex layouts | `pro` | `gemini-3-pro-image` | Premium reasoning model; about 2.7x the price of `nb3` at 2K |
| Fastest drafts | `lite` | `gemini-3.1-flash-lite-image` | 1K only; same per-image price as `nb3` at 1K |
| Scripts that pin Nano Banana 2 | `flash-2` | `gemini-3.1-flash-image` | Deprecated by Google in 2026-10; no shutdown date yet |
| Reviewing PR diffs (opt-in) | n/a | `gemini-3.1-pro-preview` | Long-context reasoning; not image-generation |

`--model flash` still works but runs `lite` with a warning. It used to select
`gemini-2.5-flash-image`, which the Interactions API does not serve and Google shuts
down on 2027-03-15.

This project has not compared `nb3` and `pro` on its own network diagrams. For
text-heavy diagrams, start with `--thinking high --size 2K` on `nb3` and try
`--model pro` if labels are still wrong.

## Operational notes

- Image generations write to `output/` (gitignored, except `.gitkeep`).
- Rate limits and quotas are enforced by the API; the script does not implement
  retry/backoff, so contributors should treat transient 429 responses as a
  signal to slow down rather than retry blindly. The SDK's own retries are
  switched off, because retrying a timed-out request can pay for the same image
  twice.
- Requests are sent with `store=false` unless you pass `--store` or `--continue`.
- Requests can run for several minutes at 8K, with `--layers`, or with `--svg`. The
  client waits up to ten minutes.
- Google publishes shutdown dates for its models. Check
  [the shutdown table](https://aistudio.google.com/docs/deprecations) now and then,
  and whenever a model stops working, then update `MODELS` in `scripts/_config.py`.
  The mocked tests cannot tell you that a model is gone.
- Topaz Labs is invoked optionally for post-processing via the `--enhance`
  flag; see
  [Topaz Enhancement](docs/IMAGE_GENERATION_GUIDE.md#topaz-enhancement).
