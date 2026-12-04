# Fonts of the run report's PDF

The PDF forms of a run's report (CHY-287) and of the export cover (CHY-289), set by `kernel/readable.py`, embed
these fonts, so that what a model wrote — an arrow, a Greek letter, a Cyrillic name —
is printed rather than lost. The PDF standard fonts cover Latin-1 only.

| File | Used for |
|---|---|
| `DejaVuSans.ttf` | text |
| `DejaVuSans-Bold.ttf` | headings, terms |
| `DejaVuSansMono.ttf` | stored data: JSON, checksums, ids |

DejaVu does not cover CJK scripts; such characters appear as empty boxes in the PDF.
The JSON and Markdown forms carry them unchanged.

## Origin

DejaVu Fonts 2.37, the release archive `dejavu-fonts-ttf-2.37.tar.bz2` from
<https://github.com/dejavu-fonts/dejavu-fonts/releases/tag/version_2_37>, taken on
2026-12-04 unchanged.

| File | SHA-256 |
|---|---|
| `dejavu-fonts-ttf-2.37.tar.bz2` (archive, as downloaded) | `fa9ca4d13871dd122f61258a80d01751d603b4d3ee14095d65453b4e846e17d7` |
| `DejaVuSans.ttf` | `7da195a74c55bef988d0d48f9508bd5d849425c1770dba5d7bfc6ce9ed848954` |
| `DejaVuSans-Bold.ttf` | `e6476c1b80502924294eed40894c5b18e06c181444ca953e5334262df9c27724` |
| `DejaVuSansMono.ttf` | `b4a6c3e4faab8773f4ff761d56451646409f29abedd68f05d38c2df667d3c582` |

## Licence

`LICENSE-DejaVu`, the licence file of the release: the Bitstream Vera Fonts licence
and the Arev Fonts licence, with the DejaVu changes in the public domain. Both allow
the fonts to be redistributed and embedded with software, as long as the fonts are
not sold on their own and the copyright notices travel with them.
