# Lepus Agent — logo assets

Hand-reconstructed vector draft based on the approved upper-left mark in `concept-board.png`. This is not an exact vector export of the generated image. All SVG/PNG logo assets have transparent backgrounds. `light` means for light backgrounds, `dark` for dark backgrounds. The wordmark uses outlined glyphs (no font installation needed).

- `logo-{light,dark}.svg` — full grayscale master; PNG equivalents at 1024 × 1024.
- `logo-{light,dark}-mono.svg` — single-color simplified icon; PNG equivalents at 1024 × 1024.
- `wordmark-{light,dark}.svg` — horizontal lockup with text converted to paths; PNG equivalents at 1700 × 700.
- `icon-{light,dark}-32.png` — small icon.
- `terminal-braille*.txt`, `terminal-ascii.txt` — CLI/TUI text approximations; Braille requires a compatible monospaced font.
- `concept-original-crop.png`, `concept-board.png` — original generated reference images (raster).
- `preview.png` — rendered examples and size checks.

## GitHub README example

Copy the SVG files into `assets/branding/` in your repository, then use:

```html
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/wordmark-dark.svg">
    <img src="assets/branding/wordmark-light.svg" alt="Lepus Agent" width="360">
  </picture>
</p>
```

The small icon is a compromise: the graph is less legible at 16 px; prefer 32 px or larger. Terminal display and trademark uniqueness have not been independently tested.
