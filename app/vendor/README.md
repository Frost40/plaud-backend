Pinned third-party scripts served by app/server.py at /vendor/ so the dashboard works offline.

- markdown-it 14.1.0 (MIT) - https://cdn.jsdelivr.net/npm/markdown-it@14.1.0/dist/markdown-it.min.js
- markdown-it-mark 4.0.0 (MIT) - https://cdn.jsdelivr.net/npm/markdown-it-mark@4.0.0/dist/markdown-it-mark.min.js
- katex 0.19.1 (MIT) - https://cdn.jsdelivr.net/npm/katex@0.19.1/dist/katex.min.js (used for MathML output only, so no CSS or fonts)
- stix-two-math 5.3.1 (OFL-1.1) - https://cdn.jsdelivr.net/npm/@fontsource/stix-two-math@5.3.1/files/stix-two-math-latin-400-normal.woff2
- mermaid 11.4.1 (MIT) - https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js

To upgrade: download the new pinned file over the old one, then run node tests/note_render_check.mjs.
