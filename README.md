# Image Generation Tools

A collection of scripts and agents for generating images using Google's Gemini API, with Claude-based validation for technical diagrams.

## Overview

This repository contains:

- **`scripts/generate_image.py`** - Command-line tool that generates, edits, and upscales images with Nano Banana 3 and Google's other Gemini image models
- **`docs/IMAGE_GENERATION_GUIDE.md`** - Best practices guide for prompt engineering and workflows
- **`agents/diagram-specialist.md`** - Claude agent configuration for validating AI-generated technical diagrams

## Features

### Gemini Image Generation Script

The `generate_image.py` script supports four Gemini models:

| `--model` | Model | Sizes | Price per image (1K / 2K / 4K / 8K) | Use it for |
|-----------|-------|-------|-------------------------------------|------------|
| `nb3` (default) | Nano Banana 3 | 1K, 2K, 4K, 8K | $0.034 / $0.050 / $0.113 / $0.340 | Almost everything |
| `pro` | Nano Banana Pro (Gemini 3 Pro Image) | 1K, 2K, 4K | $0.134 / $0.134 / $0.24 / - | A second opinion on complex layouts |
| `lite` | Nano Banana 2 Lite | 1K | $0.034 / - / - / - | The fastest drafts |
| `flash-2` | Nano Banana 2 | 512, 1K, 2K, 4K | $0.067 / $0.101 / $0.151 / - | Existing scripts only; `nb3` is cheaper |

Prices are Google's standard paid rates for image output, checked in December
2026. Input and thinking tokens cost a little extra. Current rates are on
[Google's pricing page](https://aistudio.google.com/docs/pricing).

What you can do with the default model:

- **Transparent PNGs**: `--background transparent` returns a real alpha channel
- **Masked edits**: `--mask` changes only the white area of a mask and preserves the rest
- **Layers**: `--layers` splits an image into full-canvas PNG layers, or generates them from a prompt
- **Editable SVG**: `--svg` returns layered vector artwork with live text, plus a PNG or JPEG preview
- **Direct upscaling**: `--upscale` enlarges images to 2K, 4K, or 8K, keeping their composition
- **Search grounding**: `--search` and `--image-search` ground an image in real sources
- **Reference images**: up to 14 images for editing, style, and consistent characters
- **Thinking control**: `--thinking minimal|medium|high` trades speed for quality
- **Multi-turn refinement**: `--store` and `--continue` (off by default, see [SECURITY.md](SECURITY.md))
- **Draft, then finalize**: iterate cheaply with `--draft-mode`, then upscale the winner with `--finalize`
- **Stories**: `--story-parts N` generates a consistent sequence

### Claude Diagram Specialist Agent

A specialized Claude agent for:

- Creating technical network diagrams (L1-L4 hierarchy)
- Validating AI-generated images against PlantUML source
- Ensuring text accuracy and visual consistency
- Detecting file format issues that cause session crashes

## Quick Start

### Installation

```bash
# Clone the repository
git clone https://github.com/williaby/image-generation.git
cd image-generation

# Install uv if not already present: https://docs.astral.sh/uv/
# Sync all runtime and dev dependencies (declared in pyproject.toml) into a
# managed virtual environment.
uv sync --all-extras
```

### Set API Key

Gemini image models have no free tier, so the key must belong to a Google Cloud
project with billing enabled.

```bash
export GEMINI_API_KEY='your-api-key'
```

Or create a `.env` file in the repository root:

```env
GEMINI_API_KEY=your-api-key
```

### Generate an Image

```bash
# Basic generation
uv run scripts/generate_image.py "A futuristic city at sunset"

# Dense layouts and small text: more thinking, more pixels
uv run scripts/generate_image.py \
  "Professional network architecture diagram" \
  --thinking high \
  --aspect 16:9 \
  --size 2K \
  -o diagram.png

# Transparent icon
uv run scripts/generate_image.py \
  "A brass compass icon, soft studio lighting" \
  --background transparent \
  -o compass.png

# Change only the masked area of a photo
uv run scripts/generate_image.py \
  "Replace the sign text with OPEN" \
  -r shop.png --mask sign_mask.png \
  -o shop_open.png

# Enlarge an image without redrawing it (takes no prompt)
uv run scripts/generate_image.py --upscale photo.png --size 4K
```

### Draft-Then-Finalize Workflow

```bash
# Step 1: Generate a 1K draft
uv run scripts/generate_image.py \
  "Network diagram showing VLAN segmentation" \
  --draft-mode \
  -o network_draft.png

# Step 2: Iterate on draft
uv run scripts/generate_image.py \
  "Make the firewall larger and add security icons" \
  -r output/drafts/network_draft.png \
  --draft-mode \
  -o network_draft_v2.png

# Step 3: Upscale the draft you picked (check small text in the result)
uv run scripts/generate_image.py \
  --finalize output/drafts/network_draft_v2.png \
  --size 4K \
  -o network_final.png
```

Drafting saves money when you expect several tries. For a 4K final it pays off
from the second try; for a 2K final, from the fourth.

## Command Reference

```bash
uv run scripts/generate_image.py --help

# Models and output
-m, --model nb3          # nb3 (default), pro, lite, flash-2
--aspect 16:9            # Aspect ratio (14 options; pro has 10)
--size 2K                # 512 (flash-2), 1K, 2K, 4K, 8K (nb3); default depends on the mode
--thinking high          # nb3: minimal, medium, high. lite, flash-2: minimal, high
--background transparent # auto, transparent, opaque (nb3)
--format jpeg            # png or jpeg (nb3); default follows the -o extension
-o output.png            # Output file name, saved under output/ (see below)

# Editing and special outputs (nb3)
-r image.png             # Reference image (repeat for up to 14)
--mask mask.png          # Edit only the white area of the first -r image (up to 2K)
--layers                 # Separate full-canvas PNG layers
--svg                    # Editable SVG plus a preview image
--upscale IMAGE...       # Enlarge 1 to 14 images; no prompt

# Grounding
--search                 # Google web search (nb3, pro, flash-2)
--image-search           # Google image search (nb3, flash-2)

# Workflows
--draft-mode             # Generate at the model's smallest size
--finalize draft.png     # Upscale a draft with nb3; a prompt, --aspect, --size 1K, or
                         # a model that cannot upscale redraws it instead
--story-parts N          # Generate an N-part sequence
--store                  # Let Google keep the request so it can be continued
--continue ID            # Refine a stored result

# Diagnostics
--verbose, -v            # Show thinking and token usage
--save-thoughts          # Save intermediate thought images
--list-models            # Show available models
```

## Project Structure

```text
image-generation/
├── README.md                           # This file
├── scripts/
│   ├── generate_image.py               # The command-line tool
│   ├── _gemini.py                      # Gemini request building and response parsing
│   ├── _outputs.py                     # File naming and writing
│   ├── _preflight.py                   # Image checks before and after a paid call
│   ├── _config.py                      # Model registry and error types
│   └── _images.py                      # Image format detection
├── docs/
│   └── IMAGE_GENERATION_GUIDE.md       # Best practices and examples
├── agents/
│   └── diagram-specialist.md           # Claude agent for validation
├── output/                             # Generated images (gitignored)
│   ├── drafts/                         # Draft images
│   └── finals/                         # Final images
├── examples/                           # Example prompts and outputs
│   └── PROMPTS.md                      # Registry of generation prompts
├── pyproject.toml                      # Project metadata and dependencies
└── .gitignore
```

## Resolution Guidelines

| Use Case | Resolution | Aspect Ratio |
|----------|------------|--------------|
| Draft/iteration | 1K | 16:9 |
| Documentation | 2K | 16:9 |
| Large prints/posters | 4K or 8K | 16:9 |
| Square icons/badges | 2K | 1:1 |
| Vertical infographics | 2K | 9:16 |

### Output Dimensions (nb3)

| Aspect ratio | 1K | 2K | 4K | 8K |
|--------------|----|----|----|----|
| 1:1 | 1024 x 1024 | 2048 x 2048 | 4096 x 4096 | 8192 x 8192 |
| 16:9 | 1344 x 756 | 2720 x 1530 | 5440 x 3060 | 10880 x 6120 |
| 9:16 | 756 x 1344 | 1530 x 2720 | 3060 x 5440 | 6120 x 10880 |

## Prompt Engineering Tips

### Core Principle: Brief Like a Human Artist

**DON'T**: Use keyword spam ("4k, trending on artstation, masterpiece")

**DO**: Write natural creative briefs ("Create a technical network diagram showing...")

### Recommended Prompt Structure

```text
[Action Verb] + [Subject] + [Composition/Layout] + [Style] + [Technical Specs] + [Constraints]
```

### Example Prompt

```text
Create a professional network architecture diagram for a homelab.
Show an OPNsense firewall at the top connected to a MikroTik switch.
The switch connects to 7 color-coded VLANs arranged in a clean grid.
Use a modern flat design with subtle gradients.
Include icons for firewall, switch, server, and WiFi access points.
Use a professional color scheme with blue for trusted, orange for IoT, red for isolated.
```

## Claude Agent Integration

The `agents/diagram-specialist.md` can be used with Claude Code for:

1. **Creating Diagrams**: Generate PlantUML source and Gemini visuals
2. **Validating Images**: Ensure AI-generated images match source diagrams
3. **Format Checking**: Detect JPEG/PNG mismatches that cause issues

### Usage with Claude Code

```text
/diagram create l1 "Homelab external connections with Cloudflare and VPN"
/diagram validate l1-context-gemini.jpg
/diagram check
```

A file is only replaced when it has exactly the name you typed. With `--enhance` and
`--finalize --topaz`, `-o` is used as typed, relative to the current directory,
instead of being saved under `output/`. The
[guide](docs/IMAGE_GENERATION_GUIDE.md#what-gets-overwritten) lists the naming rules.

## Common Issues

### File Extension Mismatch (CRITICAL)

**Problem**: Gemini may return JPEG data when you expect PNG. This can crash tools that read files by extension.

**Solution**: With `nb3` the script asks for the format that matches your `-o` name (PNG by default). For every model it also detects the real format from the file's first bytes and corrects the extension.

**Manual Check**:

```bash
file output/*.png  # Verify format matches extension
```

### Text is Blurry or Misspelled

- Use `--size 2K --thinking high`
- Explicitly request "clear, legible text"
- Spell out critical text exactly in prompt

### Inconsistent Style Across Images

- Generate first image with detailed style specs
- Use that image as reference for subsequent images
- Maintain consistent aspect ratio and resolution

## API Reference

**API reference**: This project is a command-line tool; it exposes no programmatic API. The CLI flags are documented in the `--help` output and in [docs/IMAGE_GENERATION_GUIDE.md](docs/IMAGE_GENERATION_GUIDE.md). (N/A for OpenSSF Best Practices Badge criterion `basics_documentation_interface`.)

## License

MIT License - See [LICENSE](LICENSE) for details.

## Credits

Originally developed for homelab infrastructure documentation at [homelab-infra](https://github.com/ByronWilliamsCPA/homelab-infra).
