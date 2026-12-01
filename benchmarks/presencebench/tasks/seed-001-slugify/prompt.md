Write one Python 3 module that defines `slugify(text: str) -> str`.

Rules:
- Remove accents from letters (for example `é` becomes `e`); drop any other character outside ASCII.
- Lowercase everything.
- Keep ASCII letters and digits. Every run of other characters becomes a single `-`.
- No `-` at the start or end. An input with no letters or digits gives `""`.

Use only the standard library. Reply with the module source only.
