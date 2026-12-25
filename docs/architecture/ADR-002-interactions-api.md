# ADR 002: Gemini Interactions API Without Storage or Retries

- **Status**: Accepted
- **Date**: 2026-12-25
- **Deciders**: @williaby
- **Supersedes**: none
- **Superseded by**: none

## Context

Google shut down both preview image models this project used on 2026-06-25 and
released Nano Banana 3 in December 2026. The script called the older
`generateContent` method. Nano Banana 3 works with both that method and the newer
Interactions API, but Google calls `generateContent` legacy and recommends the
Interactions API for new development. Its Nano Banana 3 developer guide uses the
Interactions API throughout.

The Interactions API brings two defaults that matter to a paid command-line tool:

- It stores every request and its images on Google's servers, for 55 days on the paid
  tier.
- The Python SDK makes up to five attempts per call and counts its own timeout as a
  reason to retry. A request that timed out locally can still finish and be billed.

## Decision

1. All generation goes through `client.interactions.create`. The `generateContent`
   path is removed rather than kept beside it.
2. Requests set `store=false`. `--store` and `--continue` opt in per request.
3. SDK retries are disabled and the client timeout is ten minutes.
4. Request building and response parsing live in a pure module,
   `scripts/_gemini.py`. File checks live in `scripts/_preflight.py`, and file
   naming and writing in `scripts/_outputs.py`.

## Consequences

### Positive

- One code path covers every supported model.
- Prompts and images are not retained unless the user asks for it.
- A failed request is never sent again on its own. One command makes one call per
  image set or story part.
- The wire format can be tested without mocks.

### Negative

- `gemini-2.5-flash-image` is not available on the Interactions API. `--model flash`
  runs its successor, `gemini-3.1-flash-lite-image`, until the old model is shut down
  on 2027-03-15.
- Transient 429 and 5xx errors reach the user, who decides whether to run the command
  again.
- `--continue` only works on interactions created with `--store`.
- Because nothing is stored, a lost response cannot be fetched again. Images are
  written before anything is printed.
- The SDK still continues a very long response by itself, sending further requests
  that bill their input again. If one of those fails, the images that had already
  arrived are saved and the command exits with an error.
- The SDK marks `generation_config.image_config` as deprecated, but it is still the
  only documented way to select the upscale and SVG tasks. The dependency is capped
  below the next major version for that reason.

## Alternatives considered

- **Stay on `generateContent`** and add the new options there. This would also have
  worked, and `gemini-2.5-flash-image` would have stayed available until March 2027.
  Rejected because it means a second migration later, off a method Google already
  calls legacy, and multi-turn refinement would need the full history resent.
- **Keep SDK retries and send an idempotency key.** The API documentation does not
  describe one.
- **Keep storage on**, as Google does by default. Rejected because reference images
  may be private and most runs are never continued.

## References

- [Interactions API overview](https://aistudio.google.com/docs/interactions-overview)
- [Nano Banana 3 developer guide](https://aistudio.google.com/learn/nano-banana-3-developer-guide)
- [Gemini API deprecations](https://aistudio.google.com/docs/deprecations)
- [ADR 001](ADR-001-single-script-image-generation.md) for the single-script decision.
