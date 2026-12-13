# RedCell mark

<img src="redcell.svg" alt="RedCell mark: a three-by-three matrix of outlined cells with one solid red cell" width="96" height="96">

Nine cases, one of them red: the case that blocks a release. RedCell is that red cell. Red marks a
finding. It is not decoration.

## Files

| File | Use |
| --- | --- |
| `redcell.svg` | The master, on a 24-unit grid. Use it at 24 px and above. Edges are sharpest at multiples of 24 (48, 72, 96). |
| `redcell-16.svg` | A heavier version on a 16-unit grid. Use it at 16 px and 32 px, for example as a favicon. |
| `redcell.png` | 960 × 960 px with a transparent background, rendered from the master geometry. Use it only where SVG is not accepted. |

`scripts/build_brand.py` writes all three files from one geometry. Edit the script rather than the
files, then run it. `python scripts/build_brand.py --check` fails when a committed file differs, and
a test runs that check.

## Colours

| Name | Value | Role | Contrast |
| --- | --- | --- | --- |
| Neutral | `#8A8F98` | Outlined cells. The same value works on light and dark backgrounds. | 3.3:1 on white, 5.6:1 on `#14161A` |
| Signal red | `#E5383B` | The red cell, and red fills in product UI | 4.2:1 on white, 4.3:1 on `#14161A` |
| Text red | `#C4231B` | Red text on light backgrounds, such as "Blocks" in the HTML report | 5.8:1 on white |

The red and neutral cells differ in shape, solid against outlined, not only in colour. The mark
stays readable without colour, for example to colour-blind readers, under `NO_COLOR` and in plain CI
logs.

## Rules

- Keep exactly one red cell, in the middle of the right column. Do not fill, recolour, rotate or
  rearrange the other cells.
- Leave clear space of at least one cell on every side. Do not draw the mark smaller than 16 px.
- In product UI, use red only for results that block a release or for confirmed failures. Do not
  use it for buttons, headings or decoration.
- The CLI prints no banner. Where a text mark is useful, such as in documentation, use the forms
  below.

## Text forms

```text
□ □ □
□ □ ■
□ □ □
```

Inline: `■ RedCell`. Plain ASCII, when the terminal cannot show those characters:

```text
[ ] [ ] [ ]
[ ] [ ] [#]
[ ] [ ] [ ]
```

`□` and `■` count as double width in some East Asian terminal settings. The grid stays aligned
because every cell uses the same kind of character.
