# Artwork

All artwork in this directory is original, drawn as SVG for this project, and
released under the same MIT license as the code. No Funcom logo, screenshot,
game asset or stock image is used. The tower, fortress and emblem are abstract
geometric shapes, not a depiction of any in-game location.

| File | Use |
| --- | --- |
| `hero.svg` | README banner (1600×600) |
| `social-preview.svg` / `.png` | GitHub social preview (1280×640) |
| `emblem.svg` | Square project mark (512×512) |
| `icon-*.svg` | Feature icons in the README (96×96) |
| `architecture.svg` | Container flow diagram (1200×380) |

The wordmarks are converted from the system **DIN Condensed Bold** typeface to
outlines so they render identically on every platform. The text is not a font
dependency; no webfont is loaded and no external resource is referenced. Body
labels use a system sans/monospace stack.

Palette: blackened iron `#08090B`, iron `#12151A`, bronze `#C98A3C`, bronze light
`#E8B76B`, sand `#E7DCC7`. The artwork carries its own dark background, so it is
legible on both GitHub light and dark themes.

The PNG is rendered from the SVG locally at 2× and downsampled to exactly
1280×640 (LANCZOS). Regenerate it whenever the SVG changes.

## v1.2 additions

| File | Purpose |
| --- | --- |
| `icon-offsite.svg` | Offsite backup card in the README feature grid |
| `icon-metrics.svg` | Metrics/observability card in the README feature grid |

Both are original line artwork in the existing palette, MIT, with no game art or
third-party marks. They exist only where the README has a feature to explain.
