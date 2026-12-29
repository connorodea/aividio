# Fonts

Drop your preferred TTF/OTF files in this directory. The font resolver
(`faceless/fonts.py`) looks here first, then falls back to common system fonts.

Suggested (free, commercial-use OK):

- **Inter** — https://rsms.me/inter/ — download `Inter-Regular.ttf`,
  `Inter-Bold.ttf`, `Inter-Black.ttf` and drop them here.
- **Playfair Display** — for the `renaissance` style.
- **Bebas Neue** — for `dark` / `cinematic` headlines.

Naming convention the resolver looks for:

```
Inter-Regular.ttf | Inter-Regular.otf
Inter-Bold.ttf    | Inter-Bold.otf | Inter-SemiBold.ttf
Inter-Black.ttf   | Inter-Black.otf | Inter-ExtraBold.ttf
```

If no fonts are found here, the resolver tries common system paths
(macOS Helvetica, Linux DejaVu, Windows Arial) and finally falls back to
PIL's built-in bitmap font.
