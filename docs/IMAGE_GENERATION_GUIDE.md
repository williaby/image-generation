# Gemini Image Generation Best Practices Guide

> **Purpose**: Generate high-quality, consistent images for documentation and presentations
> **Default model**: Nano Banana 3 (`gemini-nano-banana-3`)
> **Last Updated**: 2026-12-25

## Overview

**Nano Banana 3** (`nb3`) is the default model. It replaced Nano Banana 2, whose
preview ID Google shut down in June 2026. Compared with Nano Banana 2 it costs
about half as much at 1K and 2K and a quarter less at 4K, adds 8K output, and can
return transparent PNGs, separate layers, and editable SVG. It can also edit inside
a mask and upscale an image directly, without redrawing it.

### When to pick which model

| Use case | Model | Notes |
|----------|-------|-------|
| Almost everything | `nb3` | The only model with transparency, masks, layers, SVG, and upscaling |
| Dense diagrams and small text | `nb3 --thinking high --size 2K` | Try this before `pro` |
| Second opinion on a complex layout | `pro` | About 2.7x the price of `nb3` at 2K |
| Fastest drafts | `lite` | 1K only; same per-image price as `nb3` at 1K |
| Existing scripts that pin it | `flash-2` | Twice the price of `nb3` at 1K and 2K, a third more at 4K |

`--model flash` (Gemini 2.5 Flash Image) is retired. It still works as a name but
runs `lite` and prints a warning.

### What an image costs

| Size | `nb3` | `pro` | `flash-2` |
|------|-------|-------|-----------|
| 1K | $0.034 | $0.134 | $0.067 |
| 2K | $0.050 | $0.134 | $0.101 |
| 4K | $0.113 | $0.24 | $0.151 |
| 8K | $0.340 | n/a | n/a |

These are Google's standard paid rates for image output, checked in December
2026. Input and thinking tokens add a little more. Layers and stories bill for
every image they return. Search grounding is billed on top, per search query, and
one image can use several: 5,000 queries a month are free (shared by all Gemini 3
and newer models), then $14 per 1,000.

## Quick Start

```bash
# Install dependencies
uv sync --all-extras

# Set API key (its Google Cloud project needs billing enabled)
export GEMINI_API_KEY='your-api-key'

# Generate a network diagram
uv run scripts/generate_image.py \
  "Professional network architecture diagram showing a homelab with firewall, switch, and VLANs" \
  --thinking high \
  --aspect 16:9 \
  --size 2K \
  -o network_diagram.png
```

## Nano Banana 3 Features

### Transparent images

```bash
uv run scripts/generate_image.py \
  "A brass compass icon, soft studio lighting" \
  --background transparent \
  -o compass.png
```

- Describe only the subject. Phrases such as "white background", "solid
  background", or "checkerboard" get painted into the image or leave fringes.
  The script warns when it finds one.
- For glass, smoke, or soft shadows, say so in terms of alpha: "a crystal goblet,
  semi-transparent in the alpha channel".
- Empty areas can hold trace alpha values of 1 to 5. When you crop or slice the
  result, treat alpha below 16 as empty.
- To edit a transparent PNG and keep its transparency, pass it with `-r` and add
  `--background transparent` again.
- To cut an object out of a photo, name it: `"Extract only the red bicycle, keeping
  its exact shape and position" -r street.png --background transparent`.

### Masked edits

A mask protects everything outside the area you want to change. Without one, any
edit may alter the whole image.

```bash
uv run scripts/generate_image.py \
  "Replace the sign text with OPEN, matching the hand-painted lettering" \
  -r shop.png --mask sign_mask.png \
  -o shop_open.png
```

- White marks the editable area; black is preserved.
- The mask must be a PNG with exactly the same pixel dimensions as the first
  `-r` image. That image must be opaque, at least 512x512 in area, and no larger
  than about 2K (4608 patches of 32x32 pixels, for example 2400x1792). Shrink a
  bigger photo and its mask first, then `--upscale` the result.
- Any further `-r` images are ordinary references, for example a logo to place.
- The script checks the mask before sending anything and picks 1K or 2K output to
  suit the source.

### Layers

```bash
# Split an existing image
uv run scripts/generate_image.py \
  "(1) the clean background with all subjects and text removed, (2) the gate, (3) the cat, (4) the title lettering" \
  --layers -r poster.png --size 2K \
  -o poster.png
```

This saves `poster_layer0.png` (the opaque background), `poster_layer1.png`, and
so on, all at full canvas size. Stack them in order to rebuild the picture.

- Name every layer you want. With `-r` and no prompt, the script asks for 3 to 6
  layers and lets the model choose them.
- The script adds the instruction to keep each element at its exact position, uses
  `high` thinking, and matches the aspect ratio of the source. Your own flags win.
- Expect several minutes for complex splits.

### Editable SVG

```bash
uv run scripts/generate_image.py \
  "A flat vector badge with a mountain and the text EST. 1998" \
  --svg -o badge.svg
```

This saves `badge.svg` and `badge_preview.png` (or `.jpg`). Raster parts inside an
SVG reach 2K at most, and Google documents 2K as the default, so a larger `--size`
is lowered to 2K. Use it for logos, badges, and posters whose text or colors will
change later. Search grounding,
`--continue`, `--mask`, and `--layers` do not work with it. Treat the SVG as
untrusted before you publish it; see [SECURITY.md](../SECURITY.md).

### Direct upscaling

```bash
uv run scripts/generate_image.py --upscale photo.png --size 4K
uv run scripts/generate_image.py --upscale a.png b.png c.png --size 2K
```

- This is a dedicated task, not a prompt. Composition, pose, and aspect ratio stay
  fixed, which is why it takes no prompt and no `--aspect`. The model does add fine
  detail, and Google does not promise that small text survives unchanged, so reread
  labels afterwards.
- 8K needs a 2K source. To go from 1K to 8K, upscale to 2K first.
- Small sources grow by at most 4x, so a 512x512 image upscaled with `--size 4K`
  comes back at 2048x2048 and is billed as 2K.
- [Topaz](#topaz-enhancement) remains available for denoising, sharpening, and faces.

### Search grounding

`--search` grounds an image in web pages, and `--image-search` in web images. They
can be combined. The script prints the sources and saves Google's search
suggestions as `<image>.search.html`. If you publish an image made with
`--image-search`, Google requires you to display those suggestions with it.
Grounding does not use web images of real people.

### Multi-turn refinement

```bash
uv run scripts/generate_image.py "A cafe logo with a coffee cup" --store
uv run scripts/generate_image.py "Keep everything the same, but make the cup blue" \
  --continue INTERACTION_ID
```

`--continue` gives the model the whole earlier exchange, not only its picture. Use
the same `--model` for the whole chain. It needs `--store`, which lets Google keep
the prompt and images for up to 55 days. Passing the last image with `-r` stores
nothing and is enough for most edits.

### Thinking level

| Level | Use it for |
|-------|------------|
| `minimal` | Quick drafts and simple subjects |
| `medium` | The `nb3` default |
| `high` | Dense layouts, small text, many objects, and layers |

## Prompt Engineering

### Core Principle: Brief Like a Human Artist

**DON'T**: Use keyword spam ("4k, trending on artstation, masterpiece, ultra detailed")
**DO**: Write natural creative briefs ("Create a technical network diagram showing...")

### Recommended Prompt Structure

```text
[Action Verb] + [Subject] + [Composition/Layout] + [Style] + [Technical Specs] + [Constraints]
```

### Google's Recommendations

- **Be specific.** Not "fantasy armor" but "ornate elven plate armor, etched with
  silver leaf patterns".
- **Say what the image is for.** "A logo for a high-end, minimalist skincare brand"
  works better than "a logo".
- **Describe what you want, not what you don't.** Write "an empty, deserted
  street", not "no cars".
- **Build complex scenes in steps.** First the background, then the foreground,
  then the detail.
- **Use camera language.** "Wide-angle shot", "macro shot", "low-angle perspective".
- **Settle the wording first.** When an image contains text, write the exact text
  before you ask for the image, then quote it in the prompt.
- **Refine in small steps.** "Keep everything the same, but make the lighting
  warmer."

**Example for Network Diagram**:

```text
Create a professional network architecture diagram for a homelab.
Show an OPNsense firewall at the top connected to a MikroTik switch.
The switch connects to 7 color-coded VLANs arranged in a clean grid.
Use a modern flat design with subtle gradients.
Include icons for firewall, switch, server, and WiFi access points.
Use a professional color scheme with blue for trusted, orange for IoT, red for isolated.
```

## Network Diagram Best Practices

### Essential Elements for Network Diagrams

1. **Layout Type**: Specify "hierarchical," "radial," "grid," or "flow-based"
2. **Drawing Style**: "technical diagram," "flat design," "blueprint," "whiteboard sketch"
3. **Icon Style**: "simple icons," "detailed icons," "geometric shapes"
4. **Color Coding**: Explicitly define what colors mean (security zones, VLANs, etc.)
5. **Labels**: "clean labels," "minimal text," "detailed annotations"
6. **Legend**: "include legend," "color key in corner"

### Example: Homelab Network Diagram

```bash
uv run scripts/generate_image.py \
  "Create a professional network architecture diagram for Byron's homelab.

   Layout: Hierarchical with Internet at top, firewall below, then switch, then VLANs.

   Components:
   - Cloud icon for Internet (top)
   - OPNsense firewall box with security badge
   - MikroTik switch in center
   - 7 VLAN segments below, color-coded:
     * Blue: LAN (Infrastructure) - servers, APs
     * Indigo: VLAN 10 (Control) - management
     * Green: VLAN 20 (Secure) - workstations
     * Purple: VLAN 30 (Home) - entertainment
     * Red: VLAN 40 (Guest) - isolated
     * Orange: VLAN 50 (IoT) - smart devices
     * Pink: VLAN 60 (Cameras) - no internet

   Style: Modern flat design with clean lines, subtle shadows, rounded rectangles.
   Include small icons for each device type.
   Add a color-coded legend in the bottom right." \
  --thinking high \
  --aspect 16:9 \
  --size 2K \
  -o homelab_architecture.png
```

## Draft-Then-Finalize Workflow

Use this when you expect to try several versions. A draft plus an upscale costs
more than generating one final image directly, so drafting saves money from the
second try for a 4K final, and from the fourth for a 2K final.

### Step 1: Generate a 1K Draft

```bash
uv run scripts/generate_image.py \
  "Network diagram showing VLAN segmentation" \
  --draft-mode \
  -o network_draft.png
```

### Step 2: Iterate on Draft

```bash
uv run scripts/generate_image.py \
  "Make the firewall larger and add security icons" \
  -r output/drafts/network_draft.png \
  --draft-mode \
  -o network_draft_v2.png
```

### Step 3: Finalize the Draft You Picked

```bash
uv run scripts/generate_image.py \
  --finalize output/drafts/network_draft_v2.png \
  --size 4K \
  -o network_final.png
```

With `nb3` this upscales the draft itself instead of drawing a new picture, so the
composition you approved stays. Check small text in the result. Adding a prompt or
`--aspect` redraws the image with the draft as a reference, and details may change.
So does another model; one that cannot reach the requested size stops with an error
unless you also asked for a change. Without `-o` the final goes to `output/finals/`.
A redraw can lose transparency, so add `--background transparent` when the draft has
it. A direct upscale does not take that flag.

## Topaz Enhancement

Topaz Labs is a separate paid service that needs `TOPAZ_API_KEY`.

```bash
# Enhance a file you already have
uv run scripts/generate_image.py --enhance output/photo.png --topaz-model "CGI"

# Generate, then enhance the result
uv run scripts/generate_image.py "A product shot of a ceramic mug" --topaz

uv run scripts/generate_image.py --list-topaz-models
```

`--topaz-sharpen`, `--topaz-denoise`, `--topaz-face-enhance`, and
`--topaz-face-strength` tune the result. The script checks the key and these
settings before it pays Gemini for the image.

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

`nb3` supports 1:1, 1:4, 1:8, 2:3, 3:2, 3:4, 4:1, 4:3, 4:5, 5:4, 8:1, 9:16, 16:9,
and 21:9. `pro` supports all of those except 1:4, 1:8, 4:1, and 8:1. Without
`--aspect` the model follows the prompt or the input image. Without `--size` you get
1K, even when you edit a larger image, with these exceptions: `--upscale` and
`--finalize` use 2K, `--mask` picks 1K or 2K to suit the source, and `--svg` is
left to Google's documented default of 2K.

## Multi-Part Sequences

Generate consistent visual sequences:

```bash
uv run scripts/generate_image.py \
  "A 4-part visual evolution of network security: from basic to enterprise" \
  --story-parts 4 \
  --aspect 16:9 \
  --size 2K \
  -o security_evolution
```

Output:

- `security_evolution_part1.png` - Opening scene
- `security_evolution_part2.png` - Development
- `security_evolution_part3.png` - Development
- `security_evolution_part4.png` - Final state

Every part receives your full description, the opening image, and the previous
image, which keeps characters and style from drifting. A second story with the same
name is saved as `security_evolution-2_part1.png` and so on.

## Using Reference Images

### Style Transfer

```bash
uv run scripts/generate_image.py \
  "Create a VLAN segmentation diagram in the exact same visual style" \
  -r existing_diagram.png \
  -o new_diagram.png
```

### Iterative Refinement (80% Rule)

When an image is 80% correct, use targeted edits:

```bash
uv run scripts/generate_image.py \
  "Change the color scheme to navy blue and add a title: 'HOMELAB NETWORK'" \
  -r diagram_v1.png \
  --size 2K \
  -o diagram_v2.png
```

If only one area should change, add a [mask](#masked-edits).

## Common Pitfalls and Solutions

### Issue: Text is Blurry or Misspelled

- Use `--size 2K --thinking high`
- Explicitly request "clear, legible text"
- Spell out critical text exactly

### Issue: Inconsistent Style Across Images

- Generate first image with detailed style specs
- Use that image as reference for all subsequent images
- Maintain consistent aspect ratio and resolution

### Issue: Diagram Looks Cluttered

- Request "clean, organized layout with clear visual separation"
- Break complex diagrams into multiple simpler ones
- Specify information hierarchy

### Issue: File Extension Mismatch (CRITICAL)

**Problem**: Gemini may return JPEG data when you expect PNG. If the file is saved with `.png` extension but contains JPEG data, tools that read the file by extension (including Claude Code) will fail with MIME type mismatch errors. This can crash Claude Code sessions.

**Solution** (Implemented in generate_image.py):

- With `nb3`, the script requests the format that matches your `-o` name, or PNG
  when there is none
- For every model, the script detects the actual image format from magic bytes
- Automatically corrects file extension to match actual format
- Warns when API MIME type doesn't match detected format

**If you encounter a mismatch with existing files**:

```bash
# Check actual file format
file output/*.png

# If it shows "JPEG image data" for a .png file, rename it:
mv image.png image.jpg

# Update any references in PROMPTS.md
```

**Prevention**:

- Always use the updated `generate_image.py` which auto-detects format
- If using Gemini API directly, check magic bytes before saving

## Directory Structure

Generated images are automatically organized:

```text
output/
├── drafts/             # Draft images (temporary)
│   └── draft_*.png
├── finals/             # Final images (production)
│   └── *_final.png
├── *_layer0.png ...    # --layers output, background first
├── *_preview.png       # Raster preview of an --svg result
├── *.search.html       # Search suggestions for grounded images
└── *.signature.bin     # Thought signature, saved with --verbose

examples/
└── PROMPTS.md          # Registry of all images with prompts
```

### What gets overwritten

A file is replaced only when it ends up with exactly the name you typed with `-o`,
extension included. Every other name is chosen so that nothing existing is touched:

- Without an extension, `-o logo` saves `logo.png`, or `logo-2.png` if the name
  `logo` is in use.
- If the image is really a JPEG and you typed `hero.png`, it is saved as
  `hero.jpg`, or `hero-2.jpg` if that name is in use.
- Gemini output is saved under `output/`. A bare name such as `logo.png` stays your
  name there. If a folder you typed is dropped (`-o client/logo.png`), an existing
  `output/logo.png` is kept and the new file is `logo-2.png`.
- Extra images are saved as `name_2.png`, `name_3.png`, and so on. Layers,
  previews, and thought images use `_layer0`, `_preview`, and `_thought1`. If one
  of those exists, all of that run's numbered files move to `name-2_...`.
- `--upscale` without `-o` writes `photo_4k.png`, then `photo-2_4k.png`.
- `--enhance` and `--finalize --topaz` use `-o` as typed, relative to the current
  directory, so `-o photo.png` can replace your source.

Images are written before anything is printed about them. If one cannot be written,
the others are still saved, a copy of the failed one goes to a temporary folder
whose path is shown, and the command exits with an error. If a long response
cannot be continued to the end, the images that arrived are saved and the command
exits with an error.
A missing `-r` file stops the run before anything is sent.

## Command Reference

```bash
# Full help
uv run scripts/generate_image.py --help

# Models and output
-m, --model nb3          # nb3 (default), pro, lite, flash-2
--aspect 16:9            # Aspect ratio (14 options; pro has 10)
--size 2K                # 512 (flash-2 only), 1K, 2K, 4K, 8K (nb3 only)
--thinking high          # nb3: minimal, medium, high. lite, flash-2: minimal, high
--background transparent # auto, transparent, opaque (nb3)
--format jpeg            # png or jpeg (nb3); default follows the -o extension
-o output.png            # Output file name, saved under output/ (see below)

# Editing and special outputs (nb3)
-r image.png             # Reference image (repeat for up to 14)
--mask mask.png          # Edit only the white area of the first -r image
--layers                 # Separate full-canvas PNG layers
--svg                    # Editable SVG plus a preview image
--upscale IMAGE...       # Enlarge 1 to 14 images; no prompt

# Grounding
--search                 # Google web search (nb3, pro, flash-2)
--image-search           # Google image search (nb3, flash-2)

# Workflows
--draft-mode             # Generate at the model's smallest size
--finalize draft.png     # Upscale a draft with nb3; a prompt, --aspect, --size 1K, or
                         # pro or flash-2 redraws it instead
--story-parts N          # Generate an N-part sequence
--store                  # Let Google keep the request so it can be continued
--continue ID            # Refine a stored result

# Diagnostics
--verbose, -v            # Show thinking and token usage
--save-thoughts          # Save intermediate thought images
--list-models            # Show available models
```

## Integration with PlantUML

For technical documentation, use **both** approaches:

1. **PlantUML** for version-controlled source of truth
2. **Gemini** for polished visuals for presentations/documentation

Example workflow:

```bash
# 1. Create PlantUML diagram for technical reference
# (stored in your docs repository)

# 2. Generate polished visual using PlantUML as reference
uv run scripts/generate_image.py \
  "Create a professional, polished version of this network diagram" \
  -r path/to/plantuml-output.png \
  --thinking high \
  --size 2K \
  -o network_visual.png
```

## Sources

- [Nano Banana 3 developer guide](https://aistudio.google.com/learn/nano-banana-3-developer-guide)
- [Gemini image generation](https://aistudio.google.com/docs/image-generation)
- [Gemini API pricing](https://aistudio.google.com/docs/pricing)
- [Gemini model shutdown dates](https://aistudio.google.com/docs/deprecations)

---

*Based on the Investment Data Operations Gemini image generation system.*
