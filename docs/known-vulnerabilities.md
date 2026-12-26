# Known Vulnerabilities

Last reviewed: 2026-12-26

This file documents vulnerabilities identified by `uv run pip-audit` that
cannot be immediately resolved. Each entry must be reassessed within 60 days.
No entry may age past 60 days without reassessment (OpenSSF release gate).

## Open vulnerabilities

- **CVE-2026-137940** (Pillow 13.0.0, found 2026-12-25): `ImageMath` integer division
  or modulo by -1 crashes the process on a crafted 32-bit image. No fixed release
  exists yet; 13.0.0 is the latest. This project does not import `ImageMath`, so the
  affected code is never run.
  - **Exemption**, approved by the maintainer on 2026-12-26: the `pip-audit` steps in
    `.github/workflows/ci.yml` and `dependency-standards-validation.yml` pass
    `--ignore-vuln CVE-2026-137940`. It covers this advisory only. A plain
    `uv run pip-audit` still reports it, and so does the optional OSV-Scanner check.
  - **Remove it** as soon as a fixed Pillow release exists: raise the `pillow` floor in
    `pyproject.toml`, update `uv.lock`, and drop the flag. Reassess by 2027-02-23.
    Also reassess before any code starts to import `PIL.ImageMath`.

## Resolved vulnerabilities

- 2026-05-29: pinned idna >=3.15 (resolver selected 3.17) to clear
  CVE-2026-45409 (denial of service via crafted input to `idna.encode`).
  Transitive dependency via `httpx` and `requests` (the latter via
  `google-genai`). Surfaced by `uv run pip-audit`; pin
  (`idna>=3.15,<4.0.0`) and `uv.lock` regeneration applied in the
  dependency-source-of-truth change.
- 2026-05-15: bumped urllib3 2.6.3 -> 2.7.0 to clear CVE-2026-44431
  (cross-origin sensitive-header forwarding in proxied low-level
  redirects) and CVE-2026-44432 (decompression-bomb safeguards bypassed
  on parts of the streaming API). Transitive dependency via `requests`.
  Surfaced by the SBOM workflow during PR #17; pin
  (`urllib3>=2.7.0,<3.0.0`) and `uv.lock` regeneration applied in
  PR #24, commit `8a9d79c`.

## Review schedule

Next review due: 2027-02-23

To re-audit: `uv run pip-audit`
