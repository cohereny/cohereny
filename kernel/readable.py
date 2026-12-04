"""
kernel/readable.py

Readable copies of records — HTML, Markdown and PDF from one list of blocks
(CHY-287, CHY-289).

Why one place. The report of a run (contexts/orchestration/report.py) and the
export of the installation (kernel/export.py) both put a record on paper: a
cover page with its checks, tables, stored data, lines to sign. What they say
is each caller's; how a heading, a tick or a block of JSON looks in each form
is decided here, once, and so is how each form keeps text from becoming
something else:
  - HTML runs a script: every text is escaped; the API sends a page with a
    Content-Security-Policy that lets it load and run nothing as well.
  - Markdown renders embedded HTML and links: inline text has its markup
    characters escaped, and stored data goes into a fence longer than any run
    of backticks inside it, so it cannot close its own fence.
  - reportlab's paragraph markup knows `<img src=…>`, which reads a file from
    the server's disk into the PDF: every text is escaped before it becomes a
    paragraph, and stored data is set as preformatted text, which takes no
    markup.

The PDF embeds the DejaVu fonts in fonts/ (origin, checksums and licence next
to them), so that a model's arrow or Greek letter is printed rather than lost;
scripts DejaVu does not cover, such as CJK, appear as empty boxes.

The kernel uses nobody (ADR-030 zone 3): this module knows blocks, not runs.

Pure: no I/O apart from reading the fonts it embeds, once per process.

Called by:
  - contexts/orchestration/report.py   (the report of a run)
  - kernel/export.py                   (the cover of an export)
"""
from __future__ import annotations

import io
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from html import escape
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, Preformatted, SimpleDocTemplate, Spacer, TableStyle
from reportlab.platypus import PageBreak as RlPageBreak
from reportlab.platypus import Table as RlTable

FONTS = Path(__file__).resolve().parent / "fonts"

# ── blocks ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Mark:
    """A value with its verdict: `ok` (a green tick), `fail` (a red cross) or
    `none` (a grey dash — nothing to judge, or nothing wrong and nothing done)."""

    state: str
    text: str


#: A cell or a value: text, or text with its verdict.
Cell = str | Mark


@dataclass(frozen=True)
class Heading:
    level: int  # 1 the title, 2 a section, 3 a step, 4 a part of a step
    text: str


@dataclass(frozen=True)
class Para:
    text: str
    tone: str = ""  # "", "note", "ok" or "warn"


@dataclass(frozen=True)
class Facts:
    """Terms and their values. `mono` names the terms whose values are ids or checksums."""

    pairs: tuple[tuple[str, Cell], ...]
    mono: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Code:
    """Stored data as it is, in a fixed-width face: JSON, an error message."""

    text: str


@dataclass(frozen=True)
class Table:
    """Rows of cells. A cell may hold line breaks; `code` columns hold stored data."""

    head: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]
    code: frozenset[int] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Checks:
    """The verdicts of the cover page, one line each."""

    items: tuple[Mark, ...]


@dataclass(frozen=True)
class SignLines:
    """Empty lines to sign on, one per label."""

    labels: tuple[str, ...]


@dataclass(frozen=True)
class PageBreak:
    """Where the cover page ends and the appendix begins."""


Block = Heading | Para | Facts | Code | Table | Checks | SignLines | PageBreak


def plain(cell: Cell) -> str:
    """The text of a cell, without its verdict."""
    return cell.text if isinstance(cell, Mark) else cell


def when(value: datetime | None) -> str:
    """A time in UTC, to the second, with its zone named — or a dash."""
    if value is None:
        return "—"
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def as_json(value: Any) -> str:
    """Stored data as indented JSON, keys sorted, nothing escaped to ASCII."""
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=str)


def or_dash(value: Any) -> str:
    """The value as text, or a dash where there is none."""
    return "—" if value is None or value == "" else str(value)



# ── HTML ──────────────────────────────────────────────────────────────────────

#: The sign of each verdict, in every form but Markdown.
_SIGN = {"ok": "✓", "fail": "✗", "none": "\u2013"}  # en dash

_STYLE = """
:root { color-scheme: light; --ink: #1c2526; --muted: #55625f; --rule: #c9d1cf;
  --warn: #8a1c12; --ok: #1f5c3a; }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 60rem; padding: 1.5rem; color: var(--ink);
  background: #fff; font: 11pt/1.45 Georgia, "Times New Roman", serif; }
h1, h2, h3, h4 { font-family: Helvetica, Arial, sans-serif; line-height: 1.2; }
h1 { font-size: 18pt; margin: 0 0 .25rem; }
h2 { font-size: 13pt; margin: 1.6rem 0 .5rem; border-bottom: 1px solid var(--rule);
  padding-bottom: .2rem; }
h3 { font-size: 11pt; margin: 1.1rem 0 .4rem; border-top: 1px solid var(--rule);
  padding-top: .4rem; }
h4 { font-size: 10pt; margin: .7rem 0 .3rem; }
.tone-note { color: var(--muted); }
.tone-ok { border-left: 4px solid var(--ok); padding-left: .6rem; }
.tone-warn { border-left: 4px solid var(--warn); padding-left: .6rem; color: var(--warn); }
.mark { font-weight: bold; font-family: Helvetica, Arial, sans-serif; }
.mark-ok { color: var(--ok); }
.mark-fail { color: var(--warn); }
.mark-none { color: var(--muted); }
ul.checks { list-style: none; padding: 0; margin: .4rem 0; }
ul.checks li { margin: .2rem 0; }
dl { display: grid; grid-template-columns: 13rem 1fr; gap: .15rem 1rem; margin: .4rem 0; }
dt { color: var(--muted); }
dd { margin: 0; overflow-wrap: anywhere; }
code, pre, .mono { font-family: "Courier New", monospace; font-size: 9pt; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; background: #f6f7f6;
  border: 1px solid var(--rule); padding: .5rem; margin: .3rem 0; }
table { border-collapse: collapse; width: 100%; font-size: 9.5pt; }
th, td { text-align: left; vertical-align: top; border-bottom: 1px solid var(--rule);
  padding: .25rem .4rem; overflow-wrap: anywhere; }
thead { display: table-header-group; }
.sign { display: grid; grid-template-columns: 10rem 1fr; gap: .8rem; margin-top: 1.4rem; }
.sign span { border-bottom: 1px solid var(--ink); }
.page-break { border-top: 3px double var(--rule); margin: 2.5rem 0 1rem; }
@page { size: A4; margin: 16mm 14mm; }
@media print { body { padding: 0; max-width: none; } h3 { break-after: avoid; }
  .page-break { break-before: page; border: 0; margin: 0; } }
"""


def _h(text: str) -> str:
    """Text for HTML: escaped for text and attribute values, line breaks kept."""
    return escape(text, quote=True).replace("\n", "<br>")


def _html_cell(cell: Cell) -> str:
    if isinstance(cell, Mark):
        return (f"<span class='mark mark-{cell.state}'>{_SIGN[cell.state]}</span> "
                f"{_h(cell.text)}")
    return _h(cell)


def _html_table(block: Table) -> str:
    head = "".join(f"<th>{_h(cell)}</th>" for cell in block.head)
    body = "".join(
        "<tr>" + "".join(
            f"<td><pre>{escape(plain(cell), quote=True)}</pre></td>" if i in block.code
            else f"<td>{_html_cell(cell)}</td>" for i, cell in enumerate(row)) + "</tr>"
        for row in block.rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _html_para(block: Para) -> str:
    tone = f" class='tone-{block.tone}'" if block.tone else ""
    return f"<p{tone}>{_h(block.text)}</p>"


def _html_facts(block: Facts) -> str:
    return "<dl>" + "".join(
        f"<dt>{_h(term)}</dt><dd{' class=mono' if term in block.mono else ''}>"
        f"{_html_cell(value)}</dd>" for term, value in block.pairs) + "</dl>"


#: How each kind of block reads as HTML.
_HTML = {
    Heading: lambda block: f"<h{block.level}>{_h(block.text)}</h{block.level}>",
    Para: _html_para,
    Facts: _html_facts,
    Code: lambda block: f"<pre>{escape(block.text, quote=True)}</pre>",
    Table: _html_table,
    Checks: lambda block: "<ul class='checks'>" + "".join(
        f"<li>{_html_cell(item)}</li>" for item in block.items) + "</ul>",
    SignLines: lambda block: "".join(f"<div class='sign'><b>{_h(label)}</b><span></span></div>"
                                     for label in block.labels),
    PageBreak: lambda _block: "<div class='page-break'></div>",
}


def html(title: str, blocks: Sequence[Block]) -> str:
    """The blocks as one page to read and print, with nothing to load or run."""
    body = "".join(_HTML[type(block)](block) for block in blocks)
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<title>{_h(title)}</title><style>{_STYLE}</style>"
            f"</head><body>{body}</body></html>")


# ── Markdown ──────────────────────────────────────────────────────────────────

#: Characters that make Markdown out of text: emphasis, code, links, images,
#: raw HTML, entities, tables, strike-through. Escaped with a backslash, which
#: CommonMark allows before any ASCII punctuation.
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>&|~!#])")

#: The sign of each verdict in Markdown, which has no colour of its own.
_MD_SIGN = {"ok": "✅", "fail": "❌", "none": "\u2796"}  # heavy minus


def _md(text: str) -> str:
    """Inline text for Markdown: markup characters escaped, one line."""
    return _MD_SPECIAL.sub(r"\\\1", " / ".join(line for line in text.splitlines()) or text)


def _md_cell(cell: Cell) -> str:
    return f"{_MD_SIGN[cell.state]} {_md(cell.text)}" if isinstance(cell, Mark) else _md(cell)


def _fence(text: str) -> str:
    """`text` in a code fence longer than any run of backticks inside it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _md_table(block: Table) -> str:
    if block.code:
        # Stored data does not fit a table cell: one item per row, data fenced.
        items = []
        for row in block.rows:
            summary = " · ".join(_md_cell(cell) for i, cell in enumerate(row)
                                 if i not in block.code)
            fenced = "\n\n".join(_fence(plain(row[i])) for i in sorted(block.code))
            items.append(f"{summary}\n\n{fenced}")
        return "\n\n".join(items)
    head = "| " + " | ".join(_md(cell) for cell in block.head) + " |"
    rule = "|" + "---|" * len(block.head)
    rows = ["| " + " | ".join(_md_cell(cell) or " " for cell in row) + " |"
            for row in block.rows]
    return "\n".join([head, rule, *rows])


def _md_para(block: Para) -> str:
    mark = {"warn": "**", "note": "_"}.get(block.tone, "")
    return f"{mark}{_md(block.text)}{mark}"


#: How each kind of block reads as Markdown.
_MARKDOWN = {
    Heading: lambda block: f"{'#' * block.level} {_md(block.text)}",
    Para: _md_para,
    Facts: lambda block: "\n".join(f"- **{_md(term)}:** {_md_cell(value)}"
                                   for term, value in block.pairs),
    Code: lambda block: _fence(block.text),
    Table: _md_table,
    Checks: lambda block: "\n".join(f"- {_md_cell(item)}" for item in block.items),
    SignLines: lambda block: "\n\n".join(f"**{_md(label)}:** ______________________________"
                                         for label in block.labels),
    # A blank line before it, which the join gives: a thematic break, not a heading.
    PageBreak: lambda _block: "---",
}


def markdown(blocks: Sequence[Block]) -> str:
    """The blocks as Markdown text: for a review in a repository or a ticket."""
    return "\n\n".join(_MARKDOWN[type(block)](block) for block in blocks) + "\n"


# ── PDF ───────────────────────────────────────────────────────────────────────

#: The colours of the verdicts and of muted text, as in the page.
_PDF_COLOURS = {"ok": "#1f5c3a", "fail": "#8a1c12", "none": "#55625f"}


@cache
def _pdf_styles() -> dict[str, Any]:
    """The fonts registered once per process, and the styles built on them."""
    for name, file in (("DejaVuSans", "DejaVuSans.ttf"), ("DejaVuSans-Bold", "DejaVuSans-Bold.ttf"),
                       ("DejaVuSansMono", "DejaVuSansMono.ttf")):
        pdfmetrics.registerFont(TTFont(name, str(FONTS / file)))
    pdfmetrics.registerFontFamily("DejaVuSans", normal="DejaVuSans", bold="DejaVuSans-Bold",
                                  italic="DejaVuSans", boldItalic="DejaVuSans-Bold")
    body = ParagraphStyle("body", fontName="DejaVuSans", fontSize=9, leading=12)
    return {
        "body": body,
        "cell": ParagraphStyle("cell", parent=body, fontSize=8.5, leading=11),
        "head": ParagraphStyle("head", parent=body, fontName="DejaVuSans-Bold", fontSize=8.5,
                               leading=11),
        "note": ParagraphStyle("note", parent=body, textColor=colors.HexColor("#55625f")),
        "ok": ParagraphStyle("ok", parent=body, textColor=colors.HexColor("#1f5c3a")),
        "warn": ParagraphStyle("warn", parent=body, textColor=colors.HexColor("#8a1c12"),
                               fontName="DejaVuSans-Bold"),
        "check": ParagraphStyle("check", parent=body, fontSize=10, leading=15),
        "mono": ParagraphStyle("mono", parent=body, fontName="DejaVuSansMono", fontSize=8),
        "code": ParagraphStyle("code", fontName="DejaVuSansMono", fontSize=7.5, leading=9.5,
                               backColor=colors.HexColor("#f6f7f6"), borderPadding=3,
                               spaceBefore=3, spaceAfter=5),
        1: ParagraphStyle("h1", parent=body, fontName="DejaVuSans-Bold", fontSize=16,
                          leading=20, spaceAfter=4),
        2: ParagraphStyle("h2", parent=body, fontName="DejaVuSans-Bold", fontSize=12,
                          leading=15, spaceBefore=12, spaceAfter=4),
        3: ParagraphStyle("h3", parent=body, fontName="DejaVuSans-Bold", fontSize=10,
                          leading=13, spaceBefore=9, spaceAfter=3),
        4: ParagraphStyle("h4", parent=body, fontName="DejaVuSans-Bold", fontSize=9,
                          leading=12, spaceBefore=5, spaceAfter=2),
    }


def _p(text: str) -> str:
    """Text for a reportlab paragraph: its markup escaped, line breaks kept.

    reportlab reads `<img src=…>`, `<a href=…>` and `<font>` in a paragraph;
    escaped, they are printed instead of followed.
    """
    return escape(text, quote=False).replace("\n", "<br/>")


def _p_cell(cell: Cell) -> str:
    """A cell for a reportlab paragraph: the sign in its colour is ours, the text escaped."""
    if isinstance(cell, Mark):
        return (f"<font name='DejaVuSans-Bold' color='{_PDF_COLOURS[cell.state]}'>"
                f"{_SIGN[cell.state]}</font> {_p(cell.text)}")
    return _p(cell)


#: Characters per line of preformatted text before it wraps: what fits the
#: width of an A4 page in the code style.
_CODE_COLUMNS = 108

#: The width the frame leaves for a table on A4 with the margins of render_pdf.
_TABLE_WIDTH = 182 * mm


def _width(cell: Cell) -> int:
    """Characters a cell takes, its sign and the space after it included."""
    return len(plain(cell)) + (2 if isinstance(cell, Mark) else 0)


def _column_widths(block: Table) -> list[float]:
    """Widths in proportion to what each column holds, within bounds, filling the page."""
    # At least the heading and a little more: a heading that wraps in its own
    # column ("Ro ws") reads worse than a slightly narrower text column.
    weights = [min(max(len(head) + 1, *(_width(row[i]) for row in block.rows), 6), 40)
               for i, head in enumerate(block.head)]
    return [_TABLE_WIDTH * weight / sum(weights) for weight in weights]


def _pdf_table(block: Table, styles: dict[str, Any]) -> list[Any]:
    if block.code:
        # Stored data can be longer than a page, and is set as preformatted
        # text, which splits; each row is a short line with its data below.
        out: list[Any] = []
        for row in block.rows:
            cells = [f"<b>{_p(head)}:</b> {_p_cell(cell)}" for i, (head, cell)
                     in enumerate(zip(block.head, row, strict=True))
                     if i not in block.code and plain(cell)]
            out.append(Paragraph(" · ".join(cells), styles["body"]))
            for i in sorted(block.code):
                out.append(Preformatted(plain(row[i]), styles["code"],
                                        maxLineLength=_CODE_COLUMNS, newLineChars=""))
            out.append(Spacer(1, 3))
        return out
    rows = [[Paragraph(_p(head), styles["head"]) for head in block.head],
            *([Paragraph(_p_cell(cell), styles["cell"]) for cell in row] for row in block.rows)]
    # splitInRow: a reason can be longer than a page, and its row must run on.
    table = RlTable(rows, colWidths=_column_widths(block), hAlign="LEFT", repeatRows=1,
                    splitInRow=1)
    table.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), "DejaVuSans"),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef1f0")),
                               ("LINEBELOW", (0, 0), (-1, -1), 0.4,
                                colors.HexColor("#c9d1cf"))]))
    return [table, Spacer(1, 4)]


def _pdf_facts(block: Facts, styles: dict[str, Any]) -> list[Any]:
    rows = [[Paragraph(_p(term), styles["note"]),
             Paragraph(_p_cell(value), styles["mono" if term in block.mono else "body"])]
            for term, value in block.pairs]
    # splitInRow: a value can be longer than a page — a step's name, who
    # started it — and its row must then run on rather than stop the PDF.
    table = RlTable(rows, colWidths=[38 * mm, None], hAlign="LEFT", splitInRow=1)
    table.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), "DejaVuSans"),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0),
                               ("TOPPADDING", (0, 0), (-1, -1), 1),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    return [table]


def _pdf_sign_lines(block: SignLines, styles: dict[str, Any]) -> list[Any]:
    rows = [[Paragraph(f"<b>{_p(label)}</b>", styles["body"]), Paragraph("", styles["body"])]
            for label in block.labels]
    table = RlTable(rows, colWidths=[30 * mm, 120 * mm], rowHeights=[11 * mm] * len(rows),
                    hAlign="LEFT")
    # FONTNAME: a table selects Helvetica before it draws, even with nothing to
    # draw in it, and the PDF would carry a font it does not embed.
    table.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), "DejaVuSans"),
                               ("LINEBELOW", (1, 0), (1, -1), 0.6, colors.black),
                               ("VALIGN", (0, 0), (-1, -1), "BOTTOM")]))
    return [table, Spacer(1, 6 * mm)]


#: How each kind of block is set in the PDF. Preformatted takes no markup at
#: all and splits across pages, which is why stored data goes there.
_PDF = {
    Heading: lambda block, styles: [Paragraph(_p(block.text), styles[block.level])],
    Para: lambda block, styles: [Paragraph(_p(block.text), styles[block.tone or "body"])],
    Code: lambda block, styles: [Preformatted(block.text, styles["code"],
                                              maxLineLength=_CODE_COLUMNS, newLineChars="")],
    Facts: _pdf_facts,
    Table: _pdf_table,
    Checks: lambda block, styles: [Paragraph(_p_cell(item), styles["check"])
                                   for item in block.items],
    SignLines: _pdf_sign_lines,
    PageBreak: lambda _block, _styles: [RlPageBreak()],
}


def pdf(blocks: Sequence[Block], *, title: str, subject: str, footer: str) -> bytes:
    """The blocks as an A4 PDF with its fonts embedded, the same bytes for the same blocks.

    `invariant`: no creation time or random id in the file, so the PDF of one
    record is one file; when it was made belongs into the blocks. `footer` is
    printed on every page beside the page number.
    """
    styles = _pdf_styles()

    def _footer(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont("DejaVuSans", 7)
        canvas.setFillColor(colors.HexColor("#55625f"))
        canvas.drawString(14 * mm, 9 * mm, footer)
        canvas.drawRightString(A4[0] - 14 * mm, 9 * mm, f"Page {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=14 * mm, bottomMargin=16 * mm, title=title,
                            author="Cohereny", creator="Cohereny", subject=subject,
                            invariant=1, initialFontName="DejaVuSans")
    story = [flowable for block in blocks for flowable in _PDF[type(block)](block, styles)]
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return out.getvalue()
