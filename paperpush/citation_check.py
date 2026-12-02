"""Check that figures and tables are cited, in order, and that their legends fit the rules.

Every venue numbers figures and tables in the order the text first cites them,
and expects each one to be cited. This module reads the manuscript text (a
PDF's, or a LaTeX source compiled to one; a Word file's paragraphs) and finds:

* **citations** -- "Fig. 2", "Figures 3-5", "Table 1", "Supplementary Fig. 4",
  "Fig. S2", "Extended Data Fig. 1", and so on, in six series (main,
  supplementary, and Extended Data figures and tables);
* **captions** -- a line that *starts* with "Figure 2." / "Fig. 2 |" / "Table
  1:", which defines that item rather than citing it.

For each series it reports an item first cited before a lower-numbered one, an
item with a caption (or an attached figure file) that the text never cites,
and a citation of an item that does not exist. Within each main figure it
reports a panel first cited before a lower-lettered one ("Fig. 2c" before
"Fig. 2b"), in every series ("Supplementary Fig. 3c", "Extended Data Fig. 1b",
"Table 2b" too), and a panel a main figure's legend names ("(a)", "a,
Overview.", a LaTeX subfigure) that the text never cites, when the text
cites that figure's panels one by one. A LaTeX source that cannot be
compiled is read through its ``\\label``/``\\ref`` pairs instead: the order of
the ``figure``/``table`` environments numbers the items, and the ``\\ref``
calls outside them are the citations.

The legends are checked against ``figures.legend_max_words`` and
``figures.legends_location`` (at the end of the manuscript, after the
references, or with each figure).

``citations.supplementary_attachments`` reports a likely error when the manuscript
references supplementary material, the submission lists no supplementary uploads,
and the manuscript does not carry the supplement itself (captioned supplementary
items in the same file). A reviewer missing the supplement is serious, but the
material may be hosted elsewhere, so it is not a certain error.

``citations.cross_references`` looks for cross-references that point at
nothing, in the manuscript and the supplementary files:

* in **LaTeX source**, a ``\\ref`` (``\\eqref``, ``\\cref``, ``\\autoref``,
  ...) whose key no ``\\label`` defines;
* in the **text** of a PDF (or the PDF compiled from LaTeX), the ``??`` LaTeX
  prints for such a reference, and the ``[?]`` it prints for an undefined
  citation;
* in a **Word** file (or a PDF exported from one), "Error! Reference source not
  found." and the other messages Word prints for a broken field.

A citation key missing from the ``.bib`` is ``bibliography.uncited``'s to
report, so in LaTeX only ``??`` is looked for in the compiled text.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path

from . import document
from .database import Venue
from .requirements import get_requirements, resolve
from .validate import LIKELY_ERROR, SUGGESTION, WARNING, Checks, Issue, NotApplicable, Outcome, Unchecked

logger = logging.getLogger(__name__)

CITATIONS = "Citations"

# (series id, readable name, check title)
SERIES = [
    ("figure", "Figure", "Main figures cited in order"),
    ("table", "Table", "Main tables cited in order"),
    ("supp_figure", "Supplementary Figure", "Supplementary figures cited in order"),
    ("supp_table", "Supplementary Table", "Supplementary tables cited in order"),
    ("ed_figure", "Extended Data Fig.", "Extended Data figures cited in order"),
    ("ed_table", "Extended Data Table", "Extended Data tables cited in order"),
]
_NAMES = {key: name for key, name, _ in SERIES}
# ``citations.<series>_cited``: every captioned item is cited, and every cited item exists.
CITED_TITLES = {
    "figure": "Every main figure cited and present",
    "table": "Every main table cited and present",
    "supp_figure": "Every supplementary figure cited and present",
    "supp_table": "Every supplementary table cited and present",
    "ed_figure": "Every Extended Data figure cited and present",
    "ed_table": "Every Extended Data table cited and present",
}
PANEL_TITLE = "Figure and table panels cited in order"

# An item, with the panels that can follow its letter ("1a-c", "1a, b and d").
_ITEM = r"(?:S?\d{1,3}[a-zA-Z](?:\s*(?:,|and\b|&|[\u2013-])\s*[a-zA-Z](?![\w]))*|S?\d{1,3})"
_MENTION = re.compile(
    r"(?P<prefix>\b(?:Supplementary|Supplemental|Suppl\.?|Supp\.?|Extended\s+Data|Appendix)\s+(?:Information\s+)?)?" r"\b(?P<word>Fig(?:ure)?s?\.?|T ?ables?|Tabs?\.)\s*" rf"(?P<list>{_ITEM}(?:\s*(?:,|;|and|&|[\u2013-]|to)\s*{_ITEM}(?![\w]))*)",
    re.IGNORECASE,
)
# A caption: at the start of a line, the item number then '.', ':', '|', two
# spaces, the end of the line ("Table 1" over its title), or a capitalized word
# (Springer's "Fig. 1 Overview of the method").
_CAPTION_TAIL = re.compile(r"\s*(?:[.:|\u2014-]|\s{2,}|$)|[ \t]*\r?\n|[ \t]+(?:[A-Z][a-z]|A\s+(?!and\b)[a-z])")
# "Figure 1, 15 patients": a count after the item, not a second item.
_LIST_THEN_COUNT = re.compile(r"(.*\S)\s*,\s*\d{1,3}", re.DOTALL)
_LOWERCASE_NEXT = re.compile(r"\s+(?!and\b|or\b)[a-z]")
# The end of a line that a sentence runs on from: the line after it cannot open a caption.
_RUNS_INTO = re.compile(r"(?<![\w-])(?:in|into|see|of|from|to|and|or|as|with|by|on|at|for|the|a|an|than|between|via|under|per|cf\.)[ \t]*$")
# "Table 2 in 12 patients": the digits count something, not a reference.
_COUNT_NOT_REFERENCE = re.compile(r"\s*(?:of|in|from)\s+\d+\s+[a-z]")


@dataclass(frozen=True)
class Mention:
    series: str
    number: int
    pos: int
    caption: bool
    text: str
    # After the reference list's heading, in a PDF whose captions sit on both sides of it (an appendix).
    appendix: bool = False


def _series(prefix: str, word: str, item: str) -> str | None:
    table = word.lower().replace(" ", "").startswith("tab")  # "T able 1": kerned apart in a PDF
    prefix = (prefix or "").lower()
    if "extended" in prefix:
        return "ed_table" if table else "ed_figure"
    if "appendix" in prefix:
        # "Appendix Fig. 8": in a continuously numbered paper, Figure 8 in the appendix. It
        # counts as citing that item, but not for the order (see order_problems).
        return "appendix_table" if table else "appendix_figure"
    if prefix or item.upper().startswith("S"):
        return "supp_table" if table else "supp_figure"
    return "table" if table else "figure"


def _expand(spec: str) -> list[str]:
    """'1, 3-5 and S2' -> ['1', '3', '4', '5', 'S2'] (panel letters dropped)."""
    items: list[str] = []
    parts = re.split(r"\s*(?:,|;|and|&)\s*", spec)
    for part in parts:
        bounds = re.split(r"\s*(?:[\u2013-]|to)\s*", part)
        if len(bounds) == 2:
            a, b = (re.match(r"(S?)(\d+)", x, re.IGNORECASE) for x in bounds)
            if a and b and int(b.group(2)) >= int(a.group(2)) and int(b.group(2)) - int(a.group(2)) <= 30:
                items += [f"{a.group(1)}{n}" for n in range(int(a.group(2)), int(b.group(2)) + 1)]
                continue
        for x in bounds:
            m = re.match(r"(S?)(\d+)", x, re.IGNORECASE)
            if m:
                items.append(m.group(1) + m.group(2))
    return items


def _short_line_limit(text: str) -> float:
    """Below this length a line stops short of the full measure (a two-column page's is short)."""
    lengths = sorted(len(line) for line in text.split("\n") if len(line) > 20)
    return min(50, 0.75 * lengths[len(lengths) // 2]) if lengths else 50


def _repeated_lines(text: str) -> set[str]:
    """Lines printed three or more times word for word: a PDF's running heads."""
    from collections import Counter

    counts = Counter(line.strip() for line in text.split("\n") if len(line.strip()) > 10)
    return {line for line, n in counts.items() if n >= 3}


def mentions(text: str) -> list[Mention]:
    """Every figure/table citation and caption in ``text``, in order.

    Citations inside the reference list -- from its heading to the first
    caption after it, where collected legends usually start -- are left out.
    """
    out: list[Mention] = []
    short_line = None
    running_heads: set[str] | None = None
    for m in _MENTION.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        at_line_start = not text[line_start : m.start()].strip(" \t(")
        listing = m.group("list")
        count = _LIST_THEN_COUNT.fullmatch(listing)
        if count and not m.group("word").rstrip(".").lower().endswith("s") and _LOWERCASE_NEXT.match(text, m.end()):
            listing = count.group(1)
        single = len(_expand(listing)) == 1
        caption = False
        if at_line_start and single:
            before = text[:line_start].rstrip()
            previous = before[before.rfind("\n") + 1 :]
            # The line before a caption ends a paragraph: in punctuation, a page
            # number, or short of the full measure. A citation wrapped onto a new
            # line ("as shown in / Fig. 1.") follows a full, unpunctuated line.
            if short_line is None:
                short_line = _short_line_limit(text)
            # A blank line also ends a paragraph, however the line above it ends (a long title, say).
            blank_above = text[len(before) : line_start].count("\n") >= 2
            caption = bool(_CAPTION_TAIL.match(text, m.end())) and (not before or blank_above or before[-1] in ".!?:)]\"'" or before[-1].isdigit() or len(previous) < short_line)
            # A caption at the top of a page follows the running head, a line the PDF repeats on every page.
            if not caption and _CAPTION_TAIL.match(text, m.end()) and len(previous.strip()) > 10:
                if running_heads is None:
                    running_heads = _repeated_lines(text)
                caption = previous.strip() in running_heads
            # A line ending in a preposition or conjunction runs on into this one, however short it is
            # (a wrapfigure narrows the text): "illustrated in Figure 1 and" / "Figure 2. For all b > 0"
            # (ICLR BeMtzSH1d7), "summarized in" / "Fig. 3. The barplots" (JV1eUVA6W7). Only the strong
            # caption signs below (a colon, or a full stop with no space) outweigh it.
            if caption and _RUNS_INTO.search(previous):
                caption = False
            # "Table 1:Deep-prefill robustness ...": a colon right after the number opens a caption,
            # whatever the line above is (often text drawn inside the figure).
            caption = caption or (text[m.end(): m.end() + 1] == ":" and not re.search(r"\b(?:in|see|of|from|to|and)\s*$", before))
            # "Table 1.Main results ...": a full stop and a capital with no space between is a caption's
            # label (prose would have a space), whatever line the other column left above it.
            caption = caption or bool(re.match(r"\.[A-Z][a-z]", text[m.end(): m.end() + 3]))
        if not caption and _OTHER_AFTER.match(text, m.end()) and not _COUNT_NOT_REFERENCE.match(text, m.end()):
            continue  # another paper's figure: "Fig. 3 of ref. 12"
        for item in _expand(listing):
            series = _series(m.group("prefix") or "", m.group("word"), item)
            if series is not None and not (caption and series.startswith("appendix_")):
                out.append(Mention(series, int(re.sub(r"\D", "", item)), m.start(), caption, m.group(0)))
    out = _label_captions(text, out)
    span = _reference_span(text, out)
    if span:
        out = [x for x in out if x.caption or not span[0] <= x.pos < span[1]]
        # Figures captioned both before and after the references: the later ones are an appendix.
        for series in {x.series for x in out}:
            sides = {x.pos > span[0] for x in out if x.series == series and x.caption}
            if sides == {True, False}:
                out = [replace(x, appendix=x.pos > span[0]) if x.series == series else x for x in out]
    return out


def _label_captions(text: str, found: list[Mention]) -> list[Mention]:
    """Take "Fig. 2. Test accuracy ..." opening a line as the caption of a figure that has none.

    A figure's own lettering (a legend's "Model annealing Cross-entropy SGDR") can sit on the
    line above its caption and read as a sentence running on. Only for an item no other line
    captions: in prose a sentence can end at "in Fig. 2." and the next one start.
    """
    captioned = {(x.series, x.number) for x in found if x.caption}
    out = []
    for x in found:
        if not x.caption and (x.series, x.number) not in captioned and x.series in ("figure", "table"):
            line_start = text.rfind("\n", 0, x.pos) + 1
            if not text[line_start: x.pos].strip() and re.match(r"\.[ \t]+[A-Z][a-z]", text[x.pos + len(x.text): x.pos + len(x.text) + 4]) and not re.search(r"\b(?:in|see|of|from|to|and|as|with|by)\s*$", text[:line_start].rstrip()):
                x = replace(x, caption=True)
                captioned.add((x.series, x.number))
        out.append(x)
    return out


def _reference_span(text: str, found: list[Mention]) -> tuple[int, int] | None:
    """Where the reference list runs: from its heading to the first caption after it."""
    from .manuscript import reference_list_span

    span = reference_list_span(text)
    if not span:
        return None
    return span[0], next((x.pos for x in found if x.caption and span[0] < x.pos < span[1]), span[1])


# --- panels ---------------------------------------------------------------------------

# "Fig." / "Figure" / "Table" (with any Supplementary / Extended Data prefix) and a number.
_PANEL_START = re.compile(
    r"(?P<prefix>\b(?:Supplementary|Supplemental|Suppl\.?|Supp\.?|Extended\s+Data|Appendix)\s+(?:Information\s+)?)?" r"\b(?P<word>Fig(?:ure)?s?\.?|Tables?|Tabs?\.)[~\u00a0]?\s*(?=S?\d)",
    re.IGNORECASE,
)
_DASH = r"\s*[\u2013\u2014-]\s*"
# "2", "2a", "2a-c", "2a-2c", "S2b", "3(b)", "3(a-c)"
_PANEL_ITEM = re.compile(rf"(S?)(\d{{1,3}})(?:([a-zA-Z])(?:{_DASH}(?:\1\2)?([a-zA-Z]))?|\(([a-zA-Z])(?:{_DASH}([a-zA-Z]))?\))?(?![\w])")
# A bare letter (or range) continuing the previous item: the ", b" of "Fig. 2a, b".
_PANEL_LETTER = re.compile(rf"([a-zA-Z])(?:{_DASH}([a-zA-Z]))?(?![\w])")
# ... or in parentheses, as the item wrote its first one: the "(b)" of "Fig. 1(a) and (b)" (ICLR g2l9bg9DWx).
_PANEL_PAREN_LETTER = re.compile(rf"\(([a-zA-Z])(?:{_DASH}([a-zA-Z]))?\)(?![\w(])")
_PANEL_SEP = re.compile(r"\s*(,\s*(?:and\b|&)|,|;|and\b|&)\s*")
_CELL_WORD = re.compile(r"\s+(?:cells?|lymphocytes?)\b", re.IGNORECASE)
# Whose figure: "Fig. 3b of ref. 12", "Fig. 2a in Smith et al.", "(ref. 4, Fig. 1c)".
_OTHER_AFTER = re.compile(r"\s*(?:of|in|from)\s+(?:refs?\b|\[|\(\d|\d|[A-Z][\w'-]+(?:\s+and\s+[A-Z][\w'-]+)?\s+(?:et\s+al|\(\d{4}|\d{4})|the\s+(?:original|cited|previous)|their\b|ours?\s+previous)")
# A narrative citation closed by its year and a comma ("Inspired by Liu et al. (2020), Figure 2(a) displays",
# ICLR zCwTMRtASZ) ends a clause: the figure after it is the paper's own.
_OTHER_BEFORE = re.compile(r"(?:\brefs?\.?\s*\d+[\w\s,\u2013-]*|et\s+al\.?(?:\s*\d{4}[a-z]?|\s*\(\d{4}[a-z]?\)(?!\s*,)|\s*\(\d{4}[a-z]?)?|\[\d+[\d,\s\u2013-]*\])\s*[,;:]?\s*(?:see\s+)?$", re.IGNORECASE)
# How a panel is written in a message, per series.
PANEL_NAMES = {"figure": "Fig. ", "table": "Table ", "supp_figure": "Supplementary Fig. ", "supp_table": "Supplementary Table ", "ed_figure": "Extended Data Fig. ", "ed_table": "Extended Data Table "}


@dataclass(frozen=True)
class PanelCite:
    series: str  # one of the SERIES ids
    number: int
    letter: str  # as written ("a" or "A")
    pos: int

    @property
    def figure(self) -> int:  # the number, for main-figure callers
        return self.number


def _letters(first: str, last: str | None) -> list[str]:
    if last and first.lower() < last.lower() and first.isupper() == last.isupper():
        return [chr(c) for c in range(ord(first), ord(last) + 1)]
    return [first] + ([last] if last else [])


def _roman_subpanels(text: str, word: str, number: str) -> bool:
    """Whether the text cites the item's panels with roman numerals: "Fig. 5(ii)", "Fig. 5(b)(iii)"."""
    head = re.escape(word[:3])
    return bool(re.search(rf"\b{head}\w*\.?[~\u00a0]?\s*{re.escape(number)}\s*(?:\([a-zA-Z]\)\s*)?\((?:ii|iii|iv|vi)\)", text, re.IGNORECASE))


def panel_mentions(text: str, series: str | None = None) -> list[PanelCite]:
    """Every citation of a panel ("Fig. 2a", "Supplementary Fig. 3b", "Table 1c") in ``text``, in order.

    "See Figs. 2a-c and 3b, d" -> 2a, 2b, 2c, 3b, 3d. Other papers' figures
    ("Fig. 3b of ref. 12") and the reference list are left out. ``series``
    keeps one series only ("figure" for main figures).
    """
    out: list[PanelCite] = []
    for start in _PANEL_START.finditer(text):
        before = text[max(0, start.start() - 40) : start.start()]
        if _OTHER_BEFORE.search(before):
            continue
        prefix, word = start.group("prefix") or "", start.group("word")
        found: list[PanelCite] = []
        pos, current, lettered, parenthesized, sep = start.end(), None, False, False, None
        while True:
            item = _PANEL_ITEM.match(text, pos)
            if item:
                kind = _series(prefix, word, item.group(1) + item.group(2))
                if kind and kind.startswith("appendix_"):
                    kind = None  # panel order is checked within the main series only
                first, last = (item.group(3), item.group(4)) if item.group(3) else (item.group(5), item.group(6))
                if first and not last and item.group(5) and first.lower() in "ivx" and _roman_subpanels(text, word, item.group(1) + item.group(2)):
                    first = None  # "Fig. 5(i)" beside "Fig. 5(ii)": a roman sub-panel, not panel i (ICLR NqtYz3A8tQ)
                current, lettered, parenthesized = (kind, int(item.group(2))), bool(first), bool(item.group(5))
                if kind and first:
                    found += [PanelCite(kind, current[1], c, item.start()) for c in _letters(first, last)]
                pos = item.end()
            elif current is not None and current[0] and lettered and parenthesized and (letter := _PANEL_PAREN_LETTER.match(text, pos)):
                # "Fig. 1(a) and (b)": a letter in parentheses is a panel, after "and" too; panels still run forward.
                if found and (letter.group(1).isupper() != found[-1].letter.isupper() or letter.group(1).lower() <= found[-1].letter.lower()):
                    break
                found += [PanelCite(current[0], current[1], c, letter.start()) for c in _letters(letter.group(1), letter.group(2))]
                pos = letter.end()
            elif current is not None and current[0] and lettered and (letter := _PANEL_LETTER.match(text, pos)):
                # After "and", a bare letter must close the list ("Fig. 2a and b)") or be the
                # next panel ("Fig. 2a and b show"), so "Fig. 2a and a control" is not read as one.
                next_panel = found and ord(letter.group(1).lower()) == ord(found[-1].letter.lower()) + 1 and not _CELL_WORD.match(text, letter.end())
                if sep.group(1).endswith(("and", "&")) and not next_panel and not re.match(r"\s*(?:[),;.\]]|$)", text[letter.end() :]):
                    break
                # Panels run forward in one case: the "a" of "Fig. 2c, a rise" and the "B" of "Fig. 1b, B cells" are words.
                if found and (letter.group(1).isupper() != found[-1].letter.isupper() or letter.group(1).lower() <= found[-1].letter.lower()):
                    break
                found += [PanelCite(current[0], current[1], c, letter.start()) for c in _letters(letter.group(1), letter.group(2))]
                pos = letter.end()
            else:
                break
            sep = _PANEL_SEP.match(text, pos)
            if not sep:
                break
            pos = sep.end()
        if found and not _OTHER_AFTER.match(text, pos if not sep else sep.start()):
            out += found
    span = _reference_span(text, mentions(text))
    if span:
        out = [c for c in out if not span[0] <= c.pos < span[1]]
    if series:
        out = [c for c in out if c.series == series]
    return out


def panel_order_problems(cites: list[PanelCite]) -> tuple[list[str], str]:
    """Panels of a figure or table first cited before a lower-lettered panel of the same item."""
    first: dict[tuple[str, int], dict[str, int]] = {}
    for c in cites:
        first.setdefault((c.series, c.number), {}).setdefault(c.letter.lower(), c.pos)
    order = {key: i for i, (key, _, _) in enumerate(SERIES)}
    problems: list[str] = []
    for series, number in sorted(first, key=lambda k: (order[k[0]], k[1])):
        letters = first[(series, number)]
        name = PANEL_NAMES[series] + str(number)
        seen: set[str] = set()
        for letter in sorted(letters, key=letters.get):
            earlier = [x for x in letters if x < letter and x not in seen]
            if earlier:
                problems.append(f"{name}{letter} is first cited before {name}{min(earlier)}; panels are usually lettered in the order the text first cites them (citing an earlier panel again later is fine)")
                break
            seen.add(letter)
    detail = f"panels of {len(first)} figure(s)/table(s) first cited in order" if first and not problems else ""
    return problems, detail


# --- LaTeX labels ---------------------------------------------------------------------

_ENV = re.compile(r"\\begin\s*\{\s*(figure|table|SCfigure|wrapfigure|sidewaysfigure|sidewaystable)\*?\s*\}(.*?)\\end\s*\{\s*\1\*?\s*\}", re.DOTALL)
_LABEL = re.compile(r"\\label\s*\{([^}]*)\}")
_REF = re.compile(r"\\(?:ref|cref|Cref|autoref|subref|figref|tabref|vref)\*?\s*\{([^}]*)\}")
_SUPP_SWITCH = re.compile(r"\\renewcommand\s*\{?\s*\\the(figure|table)\s*\}?\s*\{\s*S|\\beginsupplement\b|\\appendix\b")


def _tex_envs(source: str) -> list[tuple[re.Match, str, int]]:
    """``(environment match, series, number)`` for each figure and table environment."""
    switches = [(m.start(), m.group(1)) for m in _SUPP_SWITCH.finditer(source)]
    counters: dict[str, int] = {}
    out = []
    for env in _ENV.finditer(source):
        kind = "table" if "table" in env.group(1) else "figure"
        supp = any(pos < env.start() and (what is None or what == kind) for pos, what in switches)
        series = ("supp_" if supp else "") + kind
        counters[series] = counters.get(series, 0) + 1
        out.append((env, series, counters[series]))
    return out


def tex_mentions(source: str) -> list[Mention]:
    """Citations and definitions from a LaTeX source's labels and references."""
    labels: dict[str, tuple[str, int]] = {}
    spans: list[tuple[int, int]] = []
    out: list[Mention] = []
    for env, series, number in _tex_envs(source):
        spans.append((env.start(), env.end()))
        for label in _LABEL.findall(env.group(2)):
            labels[label.strip()] = (series, number)
        out.append(Mention(series, number, env.start(), True, env.group(1)))
    for ref in _REF.finditer(source):
        if any(a <= ref.start() < b for a, b in spans):
            continue
        for label in ref.group(1).split(","):
            target = labels.get(label.strip())
            if target:
                out.append(Mention(target[0], target[1], ref.start(), False, ref.group(0)))
    return sorted(out, key=lambda m: m.pos)


# --- order ------------------------------------------------------------------------------


def _first_citations(found: list[Mention], series: str, defined_extra: set[int] | None = None):
    """Where each item of one series is first cited, and which items are captioned or attached."""
    first: dict[int, int] = {}
    first_in_appendix: dict[int, int] = {}
    defined: set[int] = set(defined_extra or ())
    appendix: set[int] = set()  # items captioned in an appendix after the references
    also_cited: set[int] = set()  # "Appendix Fig. 8"
    for m in found:
        if m.series == "appendix_" + series:
            also_cited.add(m.number)
            continue
        if m.series != series:
            continue
        if m.caption:
            defined.add(m.number)
            if m.appendix:
                appendix.add(m.number)
        else:
            first.setdefault(m.number, m.pos)
            if m.appendix:
                first_in_appendix.setdefault(m.number, m.pos)
    return first, first_in_appendix, defined, appendix, also_cited


def sequence_problems(found: list[Mention], series: str, defined_extra: set[int] | None = None) -> tuple[list[str], str]:
    """An item of one series first cited before a lower-numbered one, as a sentence (``citations.<series>``)."""
    name = _NAMES[series]
    first, first_in_appendix, _defined, appendix, _also = _first_citations(found, series, defined_extra)
    problems: list[str] = []
    cited_order = sorted(first, key=first.get)
    # The main text may point ahead to an appendix figure ("see Figure 27") without misnumbering
    # anything: main-text items are ordered by their first citation, appendix items by their first
    # citation within the appendix.
    # An item never cited is reported by coverage_problems, not as also out of order ("Figure 2 is cited before Figure 1").
    main_known = set(first) - appendix
    for order, known in (([n for n in cited_order if n not in appendix], main_known), (sorted((n for n in first_in_appendix if n in appendix), key=first_in_appendix.get), appendix & set(first_in_appendix))):
        seen: set[int] = set()
        for number in order:
            earlier = [n for n in known if n < number and n not in seen]
            if earlier:
                problems.append(f"{name} {number} is cited before {name} {min(earlier)}; number {name.lower()}s in the order the text first cites them")
                break
            seen.add(number)
        if problems:
            break
    detail = f"{len(first)} cited in order ({', '.join(map(str, cited_order[:12]))}{', ...' if len(cited_order) > 12 else ''})" if first and not problems else ""
    return problems, detail


def coverage_problems(found: list[Mention], series: str, defined_extra: set[int] | None = None) -> tuple[list[str], str]:
    """Items of one series never cited, and citations of items that do not exist (``citations.<series>_cited``)."""
    name = _NAMES[series]
    first, _fa, defined, _appendix, also_cited = _first_citations(found, series, defined_extra)
    problems: list[str] = []
    if defined:
        uncited = sorted(defined - set(first) - also_cited)
        if uncited:
            problems.append(f"{name} {', '.join(map(str, uncited))} {'is' if len(uncited) == 1 else 'are'} never cited in the text")
        missing = sorted(n for n in first if n not in defined)
        if missing:
            problems.append(f"the text cites {name} {', '.join(map(str, missing))}, but no such {name.lower()} was found (captions or files: {', '.join(map(str, sorted(defined)))})")
    detail = f"all {len(defined)} cited, and every cited {name.lower()} exists" if defined and not problems else ""
    return problems, detail


def order_problems(found: list[Mention], series: str, defined_extra: set[int] | None = None) -> tuple[list[str], str]:
    """Out-of-order, uncited, and undefined items of one series, as sentences (both checks together)."""
    order, detail = sequence_problems(found, series, defined_extra)
    coverage, _ = coverage_problems(found, series, defined_extra)
    return order + coverage, detail if not coverage else ""


def _attached_count(venue: Venue, values: dict[str, str], role: str) -> int:
    from .requirements_check import _fields_for, _paths

    return sum(len(_paths(f, values)) for f in _fields_for(venue, role))


def _attached_captions(venue: Venue, values: dict[str, str]) -> list[Mention]:
    """Captions in attached figure and table documents: one ``figures.docx`` can hold every figure."""
    from .requirements_check import _existing, _fields_for, _paths

    out: list[Mention] = []
    for role in ("figures", "tables"):
        for f in _fields_for(venue, role):
            for path in _existing(_paths(f, values)):
                text = document.get(path).text if path.suffix.lower() in (".pdf", ".docx") else None
                out += [m for m in mentions(text or "") if m.caption and m.series in ("figure", "table")]
    return out


def _combines_items(venue: Venue, values: dict[str, str], role: str, highest_cited: int) -> bool:
    """Whether fewer documents are attached than the text has items, so a file holds several of them."""
    from .requirements_check import _existing, _fields_for, _paths

    paths = [p for f in _fields_for(venue, role) for p in _existing(_paths(f, values))]
    return len(paths) < highest_cited and any(p.suffix.lower() in (".pdf", ".docx", ".pptx") for p in paths)


def _supplement_captions(venue: Venue, values: dict[str, str]) -> list[Mention]:
    """Captions found in the supplementary files (to know which supplementary items exist)."""
    from .requirements_check import _existing, _fields_for, _paths

    out: list[Mention] = []
    for f in _fields_for(venue, "supplementary"):
        for path in _existing(_paths(f, values)):
            if path.suffix.lower() not in (".pdf", ".docx", ".tex"):
                continue
            text = document.get(path).text
            if not text:
                continue
            for m in mentions(text):
                if not m.caption:
                    continue
                # In the supplement, "Figure 3." captions supplementary figure 3.
                series = m.series if m.series.startswith(("supp_", "ed_")) else "supp_" + m.series
                out.append(Mention(series, m.number, m.pos, True, m.text))
    return out


def _manuscript_mentions(venue: Venue, values: dict[str, str]) -> tuple[list[Mention], str]:
    from .requirements_check import manuscript_files

    files = manuscript_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript file to read")
    field, path = files[0]
    doc = document.get(path)
    if doc.is_tex and doc.pdf is None:
        if doc.tex_source is None:
            raise Unchecked(f"could not read the LaTeX source of {path.name}")
        return tex_mentions(doc.tex_source), field.id
    text = doc.text
    if text is None:
        raise Unchecked(f"could not read {path.name} as text")
    return mentions(text), field.id


# --- cross-references -------------------------------------------------------------------

CROSS_REF_TITLE = "Cross-references resolve (no \u201c??\u201d)"
# Commands whose argument is one label key, or a comma-separated list of them.
_XREF = re.compile(r"\\(?:ref|eqref|pageref|autoref|nameref|cref|Cref|cpageref|Cpageref|labelcref|vref|Vref|vpageref|subref|zref|crefrange|Crefrange)\*?\s*(?:\[[^\]]*\]\s*)?\{([^{}]*)\}(?:\s*\{([^{}]*)\})?")
# \hyperref[key]{text}
_HYPERREF = re.compile(r"\\hyperref\s*\[([^\]]*)\]")
# \label{key}, \label[type]{key} (cleveref), \zlabel{key}, and label=key in a
# listings/minted/algorithm option list.
_XLABEL = re.compile(r"\\z?label\s*(?:\[[^\]]*\]\s*)?\{([^{}]*)\}|\blabel\s*=\s*\{?([^,{}\]\s]+)")
_RANGE_CMDS = ("crefrange", "Crefrange")
# A file the source pulls in; a lone .tex cannot be checked without it.
_TEX_INCLUDE = re.compile(r"\\(?:input|include|subfile|import|subimport)\s*(?:\{[^{}]*\}\s*)?\{([^{}]+)\}")
# Placeholders printed for a reference that did not resolve.
_QUERY_REF = re.compile(r"(?<![\w?!])\?\?(?![\w?])")
_QUERY_CITE = re.compile(r"\[\?(?:\s*[,;]\s*\?)*\]")
_WORD_FIELD_ERRORS = re.compile(r"Error!\s+(?:Reference\s+source\s+not\s+found|Bookmark\s+not\s+defined|No\s+text\s+of\s+specified\s+style\s+in\s+document|Unknown\s+switch\s+argument)\.?", re.IGNORECASE)
MAX_XREF_EXAMPLES = 5


# Labels a package defines itself, so \\pageref{LastPage} resolves with no \\label.
_PACKAGE_LABELS = {"lastpage": ("LastPage", "LastPages"), "zref-lastpage": ("LastPage",), "pageslts": ("LastPage", "VeryLastPage", "LastPages")}


def tex_undefined_refs(source: str) -> list[str] | None:
    """Keys referenced in ``source`` that no label defines, in order of first use.

    Keys built inside macro definitions (``\\ref{fig:#1}``) are skipped, and so
    is any key a parameterised label (``\\label{fig:#1}``) could produce. With
    ``\\externaldocument`` (the xr package) labels can live in another file, so
    nothing is reported: None.
    """
    if re.search(r"\\(?:externaldocument|externalcitedocument)\b", source):
        return None
    labels: set[str] = {label for package, defined in _PACKAGE_LABELS.items() if re.search(r"\\usepackage\s*(?:\[[^\]]*\])?\s*\{[^}]*\b" + package + r"\b", source) for label in defined}
    macro_prefixes: list[str] = []
    for m in _XLABEL.finditer(source):
        key = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if "#" in key:
            macro_prefixes.append(key.split("#", 1)[0])
        elif key:
            labels.add(key)
    used: list[str] = []
    for m in _XREF.finditer(source):
        keys = m.group(1).split(",")
        if m.group(2) is not None and any(m.group(0).lstrip("\\").startswith(c) for c in _RANGE_CMDS):
            keys.append(m.group(2))
        used.extend(keys)
    for m in _HYPERREF.finditer(source):
        used.append(m.group(1))
    undefined: list[str] = []
    for key in (k.strip() for k in used):
        if not key or "#" in key or "\\" in key or key in labels or key in undefined:
            continue
        if any(key.startswith(prefix) for prefix in macro_prefixes):
            continue
        undefined.append(key)
    return undefined


def _snippet(text: str, start: int, end: int, width: int = 35) -> str:
    before = text[max(0, start - width) : start].split("\n")[-1]
    if start - width > 0 and " " in before:
        before = before.split(" ", 1)[1]  # drop the word cut in half
    after = text[end : end + width].split("\n")[0]
    if end + width < len(text) and " " in after.strip():
        after = after.rsplit(" ", 1)[0]
    before, after = before.lstrip(), after.rstrip()
    return f"\u201c{before}{text[start:end]}{after}\u201d"


def placeholder_problems(pages: list[str], *, citations: bool, word: bool) -> list[str]:
    """The unresolved-reference placeholders in a document's text, as sentences.

    ``pages`` is the text page by page (one item for a file without pages).
    ``citations`` also looks for ``[?]``; ``word`` for Word's field errors.
    """
    return [text for text, _ in _placeholder_findings(pages, citations=citations, word=word)]


def _placeholder_findings(pages: list[str], *, citations: bool, word: bool) -> list[tuple[str, tuple[str, ...]]]:
    """:func:`placeholder_problems`, each with the examples it quotes."""
    kinds = [(_QUERY_REF, "\u201c??\u201d (a reference to a label that is not defined)")]
    if citations:
        kinds.append((_QUERY_CITE, "\u201c[?]\u201d (a citation with no reference-list entry)"))
    if word:
        kinds.append((_WORD_FIELD_ERRORS, "a broken Word cross-reference field (\u201cError! ...\u201d)"))
    problems: list[tuple[str, tuple[str, ...]]] = []
    for pattern, what in kinds:
        hits = [(n, page, m) for n, page in enumerate(pages, start=1) for m in pattern.finditer(page)]
        if not hits:
            continue
        shown = []
        for n, page, m in hits[:MAX_XREF_EXAMPLES]:
            where = f"page {n}: " if len(pages) > 1 else ""
            shown.append(where + _snippet(page, m.start(), m.end()))
        more = f", and {len(hits) - MAX_XREF_EXAMPLES} more" if len(hits) > MAX_XREF_EXAMPLES else ""
        problems.append((f"{len(hits)} \u00d7 {what}: {'; '.join(shown)}{more}", tuple(shown)))
    return problems


def _xref_files(venue: Venue, values: dict[str, str]) -> list[tuple[str, Path]]:
    from .requirements_check import _existing, _fields_for, _paths, manuscript_files

    files = [(f.id, p) for f, p in manuscript_files(venue, values)]
    for f in _fields_for(venue, "supplementary"):
        files += [(f.id, p) for p in _existing(_paths(f, values))]
    readable = (".pdf", ".docx", ".txt", ".md", ".markdown") + document.TEX_SUFFIXES
    seen: set[Path] = set()
    out = []
    for field_id, path in files:
        if path.suffix.lower() in readable and path not in seen:
            seen.add(path)
            out.append((field_id, path))
    return out


def _cross_reference_check(venue: Venue, values: dict[str, str]) -> Outcome:
    files = _xref_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript or supplementary file to read")
    issues: list[Issue] = []
    read: list[str] = []
    for field_id, path in files:
        doc = document.get(path)
        problems: list[tuple[str, tuple[str, ...]]] = []
        source_checked = False
        if doc.is_tex and doc.tex_source is not None:
            lone_tex_with_includes = doc.suffix == ".tex" and _TEX_INCLUDE.search(doc.tex_source)
            undefined = None if lone_tex_with_includes else tex_undefined_refs(doc.tex_source)
            if undefined is not None:
                source_checked = True
                if undefined:
                    listed = undefined[:MAX_XREF_EXAMPLES * 2]
                    shown = ", ".join(listed) + (f", and {len(undefined) - MAX_XREF_EXAMPLES * 2} more" if len(undefined) > MAX_XREF_EXAMPLES * 2 else "")
                    problems.append((f"{len(undefined)} reference(s) to a label that no \\label defines, which print as \u201c??\u201d: {shown}", tuple(listed)))
        pages = doc.page_texts
        if pages is None and (doc.is_docx or doc.is_markdown or doc.suffix == ".txt"):
            pages = [doc.text] if doc.text is not None else None
        if pages is not None and not (source_checked and problems):
            # A compiled LaTeX source's own \cite keys are bibliography.uncited's.
            problems += _placeholder_findings(pages, citations=not doc.is_tex, word=not doc.is_tex)
        if pages is None and not source_checked:
            continue
        read.append(path.name)
        issues += [Issue(WARNING, field_id, f"{path.name}: {p}", items=items) for p, items in problems]
    if not read:
        raise Unchecked("could not read the text of " + ", ".join(p.name for _, p in files))
    return Outcome(issues, "" if issues else f"read {', '.join(read)}")


_SUPPLEMENT_REFERENCE = re.compile(
    r"\b(?:supplementary|supplemental|supporting)\s+(?:information|materials?|data|files?|methods?|results|appendi(?:x|ces)|text|notes?|videos?|movies?|datasets?|protocols?)\b(?:\s+S?\d{1,3}\b)?"
    r"|\bS\d{1,3}\s+(?:fig(?:ure)?s?\.?|tables?|files?|texts?|videos?|movies?|datasets?)\b"
    r"|\b(?:supplements?|additional\s+files?)\s+\d+\b"
    r"|\b(?:see|in)\s+(?:the\s+)?(?:online\s+)?supplement\b(?:\s+\d+\b)?",
    re.IGNORECASE,
)
# Nouns that name a separate file: "Supplementary Data 1", "supplementary videos".
_SUPPLEMENT_FILE_NOUN = re.compile(r"\b(?:data|files?|videos?|movies?|datasets?|protocols?)\b", re.IGNORECASE)
# Nouns that ordinary prose uses adjectivally: "Videos provide supplementary information
# about characters" (ICLR d3ABURcHk3), "we further provide supplementary results" (OswqOlTYR2).
_SUPPLEMENT_VAGUE_NOUN = re.compile(r"\b(?:information|results|methods?|text|notes?)\s*$", re.IGNORECASE)
_SUPPLEMENT_POINTER = re.compile(r"\b(?:see|in|into|within|from)\s+(?:(?:the|our|an?)\s+)?(?:online\s+)?$", re.IGNORECASE)
# A separate attachment named in the mention's own sentence: "As supplementary material, we
# provide a zip folder" (ICLR ta8BKRa1bl), "supplementary material containing all source code".
_SUPPLEMENT_ATTACHMENT_CUE = re.compile(r"\b(?:zip|tar|archive|code|codebase|source|scripts?|notebooks?|videos?|movies?|animations?|checkpoints?|repository)\b", re.IGNORECASE)
_APPENDIX_CUE = re.compile(r"(?i:\bappendi(?:x|ces)\b)|\b(?:Section|Sec\.|§)\s*[A-Z](?:\.\d+)*\b")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\[])|\n\s*\n")
_APPENDIX_HEADING = re.compile(r"(?im)^[ \t]*(?:appendi(?:x|ces)|supplementary\s+(?:materials?|information)|technical\s+appendi(?:x|ces))\b[^\n.]{0,80}$")
# A heading that opens a supplement carried in the manuscript file itself, at its end:
# "Supplementary Information", "Supporting Information", "Supplementary Notes", "Appendix A".
_SUPPLEMENT_SECTION_HEADING = re.compile(
    r"(?im)^[ \t]*(?:[A-Z0-9]{1,2}\.?[ \t]+)?(?:appendi(?:x|ces)|technical\s+appendi(?:x|ces)"
    r"|(?:supplementary|supplemental|supporting)\s+(?:materials?|information|notes?|methods|text|figures|tables|appendi(?:x|ces)))\b[^\n.]{0,80}$"
)
_LETTERED_HEADING = re.compile(r"(?m)^[ \t]*([AB])(?:\.1)?[ \t]+[A-Z][^\n.]{2,70}$")
_MAIN_TEXT_HEADING = re.compile(r"(?im)^[ \t]*(?:\d{1,2}\.?[ \t]+)?(?:introduction|results(?:\s+and\s+discussion)?|discussion|conclusions?)[ \t]*$")
# A supplement section must hold real content, not only a list of the separate files'
# legends ("Supplementary Information. Supplementary Figures 1-5 and Tables 1-3.").
_OWN_SUPPLEMENT_MIN_WORDS = 150


def _has_own_appendix(text: str) -> bool:
    """Whether the document carries its own appendix or supplementary section.

    Read after the reference list when there is one, where an ICLR-style PDF
    puts lettered appendices ("A Related Work", "B Notations"; avgMb57IP5).
    Otherwise (or also) a supplement section at the end of the file counts,
    see :func:`_own_supplement_section`.
    """
    from .manuscript import reference_list_span

    span = reference_list_span(text)
    back = text if span is None else text[span[1]:]
    if _APPENDIX_HEADING.search(back):
        return True
    if span is not None and {m.group(1) for m in _LETTERED_HEADING.finditer(back)} == {"A", "B"}:
        return True
    return _own_supplement_section(text) is not None


def _own_supplement_section(text: str) -> str | None:
    """The supplement or appendix the manuscript file carries at its end, or None.

    Looks for a heading such as "Supplementary Information" or "Appendix"
    past the first fifth of the text (with the reference list cut out, since
    the supplement often comes before or after it) with no main-text heading
    (Introduction, Results, Discussion, Conclusions) after it, followed by at
    least ``_OWN_SUPPLEMENT_MIN_WORDS`` words. Returns the text from that
    heading to the end of the file.
    """
    from .manuscript import without_reference_list

    body = without_reference_list(text)
    for heading in _SUPPLEMENT_SECTION_HEADING.finditer(body):
        if heading.start() < len(body) // 5:
            continue
        section = body[heading.start():]
        if _MAIN_TEXT_HEADING.search(section):
            continue
        return section if len(section.split()) >= _OWN_SUPPLEMENT_MIN_WORDS else None
    return None


_LABEL_NUMBER = re.compile(r"S?(\d{1,3})")


def _defined_in_section(reference: str, section: str) -> bool:
    """Whether a numbered supplementary item is defined in the file's own supplement.

    "Supplementary Note 2" is defined when a line of the supplement starts with
    it (its heading); "S1 Text" or "Supplement 1" likewise. Items that name a
    separate file (Supplementary Data 1, Supplementary Video 2, Additional
    file 1) are never taken as defined: a PDF cannot carry them.
    """
    if _SUPPLEMENT_FILE_NOUN.search(reference) or re.search(r"(?i)\badditional\s+files?\b", reference):
        return False
    words = reference.split()
    number = _LABEL_NUMBER.search(reference)
    if number is None:
        return False
    pattern = r"\s+".join(re.escape(w) for w in words)
    return re.search(r"(?im)^[ \t]*" + pattern + r"\b", section) is not None


def _is_heading_line(text: str, start: int, end: int) -> bool:
    """The match sits on a heading such as "Technical Appendices and Supplementary Material" (ICLR Pa6ak2B9jJ)."""
    lo = text.rfind("\n", 0, start) + 1
    hi = text.find("\n", end)
    line = text[lo: len(text) if hi < 0 else hi].strip()
    words = [w for w in re.findall(r"[A-Za-z]+", line) if len(w) > 3]
    return len(line.split()) <= 10 and not line.endswith((".", ",", ";", ":")) and all(w[0].isupper() for w in words)


def _sentence_and_neighbors(text: str, start: int) -> tuple[str, str]:
    """The sentence holding ``start``, and the sentences just before and after it."""
    lo, hi = max(0, start - 1500), min(len(text), start + 1500)
    cuts = [lo] + [m.end() for m in _SENTENCE_BREAK.finditer(text, lo, hi)] + [hi]
    i = max(k for k in range(len(cuts) - 1) if cuts[k] <= start)
    own = text[cuts[i]: cuts[i + 1]]
    neighbors = text[cuts[max(i - 1, 0)]: cuts[i]] + " " + text[cuts[i + 1]: cuts[min(i + 2, len(cuts) - 1)]]
    return own, neighbors


def _vague_supplement_reference(text: str, match: re.Match[str], own_appendix: bool) -> bool:
    """Whether a "supplementary ..." phrase most likely means the document's own appendix or plain prose.

    Numbered items (Supplementary Data 1, Supplement 2, S1 Fig) and file nouns
    (supplementary videos) are never vague: on a journal or bioRxiv submission
    they name an upload that must be there.
    """
    phrase = match.group()
    if _is_heading_line(text, match.start(), match.end()):
        return True
    own, neighbors = _sentence_and_neighbors(text, match.start())
    own = own.replace(phrase, " ")  # "Supplementary Appendix" is itself the reference, not a pointer to an appendix
    if _APPENDIX_CUE.search(own):  # "supplementary information ... in Appendix B" (UQZ0Y0dbP9)
        return False if re.search(r"\d\s*$", phrase) else True
    if re.search(r"\d\s*$", phrase) or _SUPPLEMENT_FILE_NOUN.search(phrase):
        return False
    # Checked before the attachment cues: in "Videos provide supplementary information
    # about characters" (d3ABURcHk3) the video is the subject, not an attachment.
    vague = _SUPPLEMENT_VAGUE_NOUN.search(phrase)
    titled = all(w[0].isupper() for w in phrase.split())  # "Supplementary Information", a journal section name
    if vague and not titled and not _SUPPLEMENT_POINTER.search(text[max(0, match.start() - 40): match.start()]):
        return True
    if _SUPPLEMENT_ATTACHMENT_CUE.search(own):
        return False
    if _APPENDIX_CUE.search(neighbors):  # "training curves are shown in Appendix K and L. ... in the supplementary materials" (OWkkFaq1IZ)
        return True
    # A generic "supplementary material(s)" in a document with its own appendix
    # is that appendix (avgMb57IP5).
    return own_appendix


def _supplementary_attachment_check(venue: Venue, values: dict[str, str]) -> Outcome:
    """A supplement mentioned in the manuscript needs an upload in the form.

    Do not infer one file per numbered item: a single supplement can contain
    all the supplementary figures, tables, and text. Missing paths already
    named in the form are reported by the upload check.
    """
    from .manuscript import without_reference_list
    from .requirements_check import manuscript_files

    if _attached_count(venue, values, "supplementary"):
        return Outcome([], "supplementary files listed")
    files = manuscript_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript file to read")
    issues: list[Issue] = []
    for field, path in files:
        text = document.get(path).text
        if text is None:
            raise Unchecked(f"could not read {path.name} as text")
        own_appendix = _has_own_appendix(text)
        section = _own_supplement_section(text)
        text = without_reference_list(text)
        found = mentions(text)
        # Supplementary items captioned in the manuscript itself: the supplement is in this file.
        if any(m.caption and m.series.startswith(("supp_", "ed_")) for m in found):
            continue
        references = [m.text for m in found if not m.caption and m.series.startswith(("supp_", "ed_"))]
        # Unnumbered phrases that point at the document's own appendix, or are plain
        # prose, made most ICLR camera-ready flags false alarms; leave them out.
        references += [m.group() for m in _SUPPLEMENT_REFERENCE.finditer(text) if not _vague_supplement_reference(text, m, own_appendix)]
        # A numbered item whose heading is in the supplement at the end of this file
        # ("Supplementary Note 2" in the text, "Supplementary Note 2: Derivation" at the end).
        if section is not None:
            references = [ref for ref in references if not _defined_in_section(" ".join(ref.split()), section)]
        examples = list(dict.fromkeys(" ".join(ref.split()) for ref in references))[:5]
        if examples:
            quoted = ", ".join(f"“{ref}”" for ref in examples)
            issues.append(Issue(LIKELY_ERROR, field.id, f"{path.name}: manuscript references supplementary material ({quoted}), but no supplementary files are attached; add the referenced supplement to the submission's supplementary-file field (ignore this if it is hosted elsewhere and linked)"))
    if not issues:
        raise NotApplicable("no supplementary material referenced in the manuscript")
    return Outcome(issues)


def run_checks(checks: Checks, venue: Venue, values: dict[str, str]) -> None:
    from .report import NOT_APPLICABLE, UNCHECKED

    checks.run("citations.cross_references", CROSS_REF_TITLE, CITATIONS, _cross_reference_check, venue, values)
    checks.run("citations.supplementary_attachments", "Referenced supplementary material is attached", CITATIONS, _supplementary_attachment_check, venue, values)
    checks.run("citations.duplicate_captions", "No two figures or tables share a caption or a number", CITATIONS, _duplicate_caption_check, venue, values)
    checks.run("citations.missing_captions", "Every figure and table has a caption", CITATIONS, _missing_caption_check, venue, values)
    try:
        found, field_id = _manuscript_mentions(venue, values)
    except (NotApplicable, Unchecked) as exc:
        status = NOT_APPLICABLE if isinstance(exc, NotApplicable) else UNCHECKED
        for key, _name, title in SERIES[:4]:
            checks.record(f"citations.{key}", title, CITATIONS, status, detail=str(exc))
            checks.record(f"citations.{key}_cited", CITED_TITLES[key], CITATIONS, status, detail=str(exc))
        checks.record("citations.panels", PANEL_TITLE, CITATIONS, status, detail=str(exc))
        _legend_checks(checks, venue, values, None, "")
        return
    found = found + _supplement_captions(venue, values) + _attached_captions(venue, values)
    attached = {"figure": _attached_count(venue, values, "figures"), "table": _attached_count(venue, values, "tables")}
    order_required = _citation_order_required(venue, values)
    all_cited_required = _all_cited_required(venue, values)
    for key, name, title in SERIES:
        present = any(m.series == key for m in found)
        if not present and key.startswith("ed_"):
            continue  # Extended Data is a Nature-family convention; silent elsewhere
        if not present and not attached.get(key):
            checks.record(f"citations.{key}", title, CITATIONS, NOT_APPLICABLE, detail=f"no {name.lower()}s cited or captioned")
            checks.record(f"citations.{key}_cited", CITED_TITLES[key], CITATIONS, NOT_APPLICABLE, detail=f"no {name.lower()}s cited or captioned")
            continue
        extra = set(range(1, attached[key] + 1)) if attached.get(key) and not any(m.series == key and m.caption for m in found) else None
        # A combined file with no captions says nothing about which numbers exist.
        if extra and _combines_items(venue, values, "figures" if key == "figure" else "tables", max((m.number for m in found if m.series == key), default=0)):
            extra = None
        checks.run(f"citations.{key}", title, CITATIONS, _order_check, found, key, extra, field_id, order_required.get(key.rpartition("_")[2], False))
        checks.run(f"citations.{key}_cited", CITED_TITLES[key], CITATIONS, _cited_check, found, key, extra, field_id, all_cited_required.get(key, False))
    checks.run("citations.panels", PANEL_TITLE, CITATIONS, _panel_check, venue, values, field_id)
    _legend_checks(checks, venue, values, found, field_id)


def _citation_order_required(venue: Venue, values: dict[str, str]) -> dict[str, bool]:
    """Whether the venue's guidelines require figures / tables numbered in citation order.

    Biomedical journals usually do; ML and CS venues (ICLR, NeurIPS, ACL) do not
    say so, and their papers routinely cite a teaser figure late or an appendix
    figure early. Without the rule, an out-of-order item is only a suggestion.
    """
    base = get_requirements(venue.slug)
    if base is None:
        return {"figure": False, "table": False}
    reqs = resolve(base, values)
    return {"figure": bool(reqs.figures.citation_order), "table": bool(reqs.tables.citation_order)}


def _all_cited_required(venue: Venue, values: dict[str, str]) -> dict[str, bool]:
    """Per series, whether the venue's guidelines require every item to be cited in the text.

    Cell Press and Nature-family journals say so ("All figures must be cited in
    the main text"); ML and CS venues (ICLR, NeurIPS, ACL) do not, and their
    papers often leave an appendix figure uncited. Without the rule, a
    never-cited item is only a suggestion.
    """
    base = get_requirements(venue.slug)
    if base is None:
        return {}
    reqs = resolve(base, values)
    fig, tab, sup = bool(reqs.figures.all_cited), bool(reqs.tables.all_cited), bool(reqs.supplementary.all_cited)
    return {"figure": fig, "table": tab, "ed_figure": fig, "ed_table": tab, "supp_figure": sup, "supp_table": sup}


def _order_check(found: list[Mention], series: str, extra: set[int] | None, field_id: str, required: bool = True) -> Outcome:
    problems, detail = sequence_problems(found, series, extra)
    if problems and not required:
        problems = [f"{p} (the venue's guidelines do not require citation order)" for p in problems]
    return Outcome([Issue(WARNING if required else SUGGESTION, field_id, p) for p in problems], detail)


def _cited_check(found: list[Mention], series: str, extra: set[int] | None, field_id: str, required: bool = True) -> Outcome:
    """A citation of an item that does not exist is always a warning (a broken reference);
    an item never cited is a warning only where the venue requires every item cited."""
    problems, detail = coverage_problems(found, series, extra)
    issues = []
    for p in problems:
        if "never cited" in p and not required:
            issues.append(Issue(SUGGESTION, field_id, f"{p} (the venue's guidelines do not require every item to be cited)"))
        else:
            issues.append(Issue(WARNING, field_id, p))
    return Outcome(issues, detail)


def _panel_check(venue: Venue, values: dict[str, str], field_id: str) -> Outcome:
    from .requirements_check import manuscript_files

    path = manuscript_files(venue, values)[0][1]
    doc = document.get(path)
    text = doc.text
    if text is None:
        raise Unchecked(f"could not read {path.name} as text")
    cites = panel_mentions(text)
    if doc.is_tex and doc.pdf is None and doc.tex_source is not None:
        cites = sorted(cites + tex_panel_mentions(doc.tex_source), key=lambda c: c.pos)
        named = tex_caption_panels(doc.tex_source)
    else:
        named = {number: caption_panels(legend) for number, _, legend in legends(text)}
    if not cites:
        raise NotApplicable("the text cites no figure or table panels (e.g. Fig. 2a, Supplementary Fig. 3b)")
    problems, detail = panel_order_problems(cites)
    problems += uncited_panel_problems(cites, named)
    return Outcome([Issue(WARNING, field_id, p) for p in problems], detail if not problems else "")


# --- panels a caption names -----------------------------------------------------------------

# "(a)", "(A)"; and at the start of the caption or a sentence, "a," "a |" "a:" "a)" "**a**" ("a, Overview. b, Detail.").
_CAPTION_PANEL = re.compile(r"\(([a-hA-H])\)|(?:^|[.;]\s+|\s)\*\*\(?([a-hA-H])\)?\*\*|(?:^|[.;]\s+|:\s+)\(?([a-hA-H])(?:,|\s\||:|\))\s")
_TEX_CAPTION_PANEL = re.compile(r"\\textbf\s*\{\s*\(?([a-hA-H])\)?\s*\}")
_TEX_SUBFIGURE = re.compile(r"\\begin\s*\{subfigure\}|\\subfloat\b|\\subfigure\b|\\subcaptionbox\b")


def _panel_run(letters: set[str]) -> list[str]:
    """The letters a, b, c, ... present without a gap, from a; fewer than two means no panels."""
    lower = {c.lower() for c in letters}
    run: list[str] = []
    while chr(ord("a") + len(run)) in lower:
        run.append(chr(ord("a") + len(run)))
    return run if len(run) >= 2 else []


def caption_panels(legend: str) -> list[str]:
    """The panel letters a figure legend names, in order: "(a) ... (b) ..." or "a, Overview. b, Detail." -> ['a', 'b']."""
    # A panel cited by number, "Figure 5(a)" or "10(c)", names another figure's panel (or this one's,
    # from body text the legend ran into, ICLR ukiRIdgoIF), not a panel this legend labels.
    legend = re.sub(r"\b(?:Fig(?:ure)?s?\.?|Tables?)\s*S?\d{1,3}\s?\([a-hA-H]\)|(?<=\d)\([a-hA-H]\)", " ", legend)
    letters = {next(g for g in m.groups() if g) for m in _CAPTION_PANEL.finditer(legend)}
    return _panel_run(letters)


def tex_caption_panels(source: str) -> dict[int, list[str]]:
    """Main figure number -> its panel letters, from each figure's caption and subfigures."""
    out: dict[int, list[str]] = {}
    number = 0
    for env in _ENV.finditer(source):
        if "table" in env.group(1):
            continue
        number += 1
        body = env.group(2)
        letters = {m.group(1) for m in _TEX_CAPTION_PANEL.finditer(body)}
        caption = re.search(r"\\caption\s*(?:\[[^\]]*\])?\s*\{(.*)", body, re.DOTALL)
        if caption:
            letters |= {next(g for g in m.groups() if g) for m in _CAPTION_PANEL.finditer(caption.group(1))}
        subfigures = len(_TEX_SUBFIGURE.findall(body))
        letters |= {chr(ord("a") + i) for i in range(subfigures)}
        run = _panel_run(letters)
        if run:
            out[number] = run
    return out


def tex_panel_mentions(source: str) -> list[PanelCite]:
    """Panels cited through labels in LaTeX: ``\\ref{fig:x}b``, ``\\ref{fig:x}(b-c)``, or a ``\\ref`` to a subfigure's label."""
    labels: dict[str, int] = {}
    sub_labels: dict[str, tuple[int, str]] = {}
    spans: list[tuple[int, int]] = []
    number = 0
    for env in _ENV.finditer(source):
        spans.append((env.start(), env.end()))
        if "table" in env.group(1):
            continue
        number += 1
        body = env.group(2)
        subs = [m.start() for m in _TEX_SUBFIGURE.finditer(body)]
        found = list(_LABEL.finditer(body))
        # The figure's own label follows its main \\caption (not a \\subcaption); failing that, it is the last one.
        captions = [m.end() for m in re.finditer(r"(?<!sub)\\caption\b", body)]
        own = next((m for m in found if captions and m.start() > captions[-1]), found[-1] if found else None)
        for label in found:
            before = [x for x in subs if x < label.start()]
            if label is own or not before:
                labels[label.group(1).strip()] = number
            else:
                sub_labels[label.group(1).strip()] = (number, chr(ord("a") + len(before) - 1))
    out: list[PanelCite] = []
    ref = re.compile(r"\\(?:ref|cref|Cref|autoref|subref)\*?\s*\{([^}]*)\}(?:\(?([a-hA-H])(?:" + _DASH + r"([a-hA-H]))?\)?(?![A-Za-z]))?")
    for m in ref.finditer(source):
        if any(a <= m.start() < b for a, b in spans):
            continue
        for key in (k.strip() for k in m.group(1).split(",")):
            if key in sub_labels:
                n, letter = sub_labels[key]
                out.append(PanelCite("figure", n, letter, m.start()))
            elif key in labels and m.group(2):
                out += [PanelCite("figure", labels[key], c, m.start()) for c in _letters(m.group(2), m.group(3))]
    return out


def uncited_panel_problems(cites: list[PanelCite], named: dict[int, list[str]]) -> list[str]:
    """Panels a main figure's legend names but the text never cites.

    Only figures whose panels the text cites one by one are compared: a figure
    cited only as a whole ("Fig. 2") has no uncited panels.
    """
    cited: dict[int, set[str]] = {}
    for c in cites:
        if c.series == "figure":
            cited.setdefault(c.number, set()).add(c.letter.lower())
    problems = []
    for number in sorted(cited):
        missing = [c for c in named.get(number, []) if c not in cited[number]]
        if missing:
            problems.append(f"Fig. {number} has panel{'s' if len(missing) > 1 else ''} {', '.join(missing)} in its legend that the text never cites (cited: {', '.join(sorted(cited[number]))})")
    return problems


# --- legends -------------------------------------------------------------------------------


def legends(text: str, *, paragraphs: bool = False) -> list[tuple[int, int, str]]:
    """``(figure number, position, legend text)`` for each main-figure caption in ``text``.

    ``paragraphs``: each line of ``text`` is a whole paragraph (a Word file), so a legend ends with its line.
    """
    return [(m.number, start, body) for m, start, body in _caption_blocks(text, paragraphs=paragraphs) if m.series == "figure"]


def _caption_blocks(text: str, *, paragraphs: bool = False) -> list[tuple[Mention, int, str]]:
    """``(caption's mention, position, caption text)`` for each figure and table caption in ``text``."""
    out = []
    lines = text.split("\n")
    lengths = sorted(len(l) for l in lines if len(l) > 20)
    typical = lengths[len(lengths) // 2] if lengths else 80
    offsets = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    starts = {m.pos: m for m in mentions(text) if m.caption}
    running_heads: set[str] | None = None
    for i, line in enumerate(lines):
        start = offsets[i]
        mention = next((m for p, m in starts.items() if start <= p < start + len(line) + 1), None)
        if mention is None:
            continue
        body = [line]
        # In paragraphs mode only a bare "Figure 1." label continues onto the next line.
        for following in (lines[i + 1 : i + 2] if len(line.split()) <= 3 else []) if paragraphs else lines[i + 1 : i + 60]:
            if not following.strip() or _MENTION.match(following.strip()) and _CAPTION_TAIL.match(following.strip(), _MENTION.match(following.strip()).end()):
                break
            if not paragraphs:
                # A caption never runs over a page: a page number and the running head after it end it
                # (a line number of a review copy, with no running head after it, does not). Nor does a
                # sentence that ended go on with a lowercase word: that is the body text the float interrupted
                # ("... teacher CNN." / "truth value matrix of ...", ICLR ukiRIdgoIF, whose Figure 4 legend
                # otherwise took in the next page's Figure 5 panel labels). A panel label ("b, Detail"), a
                # statistic ("p < 0.05"), or "siRNA" opening the line is the legend going on.
                if re.fullmatch(r"\s*\d{1,3}\s*", following):
                    if running_heads is None:
                        running_heads = _repeated_lines(text)
                    if (lines[i + len(body) + 1] if i + len(body) + 1 < len(lines) else "").strip() in running_heads:
                        break
                if re.search(r"(?<![\w.])(?!(?:etc|resp|approx|cf|vs|al|e\.g|i\.e)\.)[A-Za-z]{3,}[.!?][\"')\u201d]?[ \t]*$", body[-1]) and re.match(r"\s*[a-z]{2,}(?![\w-])", following):
                    break
            body.append(following)
            if following.rstrip().endswith(".") and len(following) < 0.6 * typical:
                break  # a short last line: the paragraph ends here
        out.append((mention, start, " ".join(s.strip() for s in body)))
    return out


def tex_legends(source: str) -> list[tuple[int, int, str]]:
    out = []
    number = 0
    for env in _ENV.finditer(source):
        if "table" in env.group(1):
            continue
        number += 1
        caption = re.search(r"\\caption\s*(?:\[[^\]]*\])?\s*\{", env.group(2))
        if not caption:
            continue
        depth, i, body = 1, caption.end(), env.group(2)
        while i < len(body) and depth:
            depth += {"{": 1, "}": -1}.get(body[i], 0)
            i += 1
        from .manuscript import _tex_to_text

        out.append((number, env.start(), _tex_to_text(body[caption.end() : i - 1])))
    return out


# --- captions present and distinct ----------------------------------------------------------


@dataclass(frozen=True)
class Caption:
    series: str
    number: int
    text: str


# A caption with fewer words than this ("Table 2. Results") may be the same as another by chance.
_MIN_CAPTION_WORDS = 4
_DOCUMENT_SUFFIXES = (".pdf", ".docx", ".tex", ".zip", ".md", ".markdown", ".txt")
_FILE_NUMBER = re.compile(r"(?:fig(?:ure)?|tab(?:le)?|tbl)[\W_]*(\d{1,3})", re.IGNORECASE)
_NO_OWN_CAPTION = (".xlsx", ".xls", ".csv", ".tsv")  # a spreadsheet carries its title in the file


_SI_PARAGRAPH = re.compile(r"\\paragraph\*?\s*\{\s*S\d+\s+(?:Fig|Figure|Table)\b[^}]*\}")


def _tex_float_captions(source: str) -> list[tuple[str, int, str | None, str]]:
    """``(series, number, caption text or None, what identifies the float)`` for each figure and table environment."""
    from .manuscript import _tex_to_text

    out: list[tuple[str, int, str | None, str]] = []
    previous_end = 0
    for env, series, number in _tex_envs(source):
        body = env.group(2)
        before, previous_end = source[previous_end : env.start()], env.end()
        found = list(re.finditer(r"\\caption\*?\s*(?:\[[^\]]*\])?\s*\{", body))
        caption = None
        # PLOS-style supporting information: the legend is the "\paragraph*{S1 Fig.}"
        # block just before the float, which has no \caption of its own.
        lead_in = None if found else next(reversed(list(_SI_PARAGRAPH.finditer(before[-4000:]))), None)
        if found:  # the last \\caption is the float's own; earlier ones belong to its subfigures
            depth, i = 1, found[-1].end()
            while i < len(body) and depth:
                depth += {"{": 1, "}": -1}.get(body[i], 0)
                i += 1
            caption = _tex_to_text(body[found[-1].end() : i - 1])
        elif re.search(r"\\\w*caption\w*\b|\\\w*legend\b", body):
            caption = ""  # a package's or the author's own caption macro: there is a caption, its text unread
        elif lead_in:
            caption = _tex_to_text(before[-4000:][lead_in.end() :])
        label = _LABEL.search(body)
        graphic = re.search(r"\\includegraphics\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}", body)
        out.append((series, number, caption, (label.group(1) if label else Path(graphic.group(1)).name if graphic else f"number {number}")))
    return out


def _file_captions(path: Path) -> list[Caption] | None:
    """The captions in one file, or None if it cannot be read."""
    doc = document.get(path)
    out: list[Caption] = []
    floats: set[str] = set()
    if doc.is_tex and doc.tex_source is not None:
        for series, number, caption, _ in _tex_float_captions(doc.tex_source):
            floats.add(series)
            if caption is not None:
                out.append(Caption(series, number, caption))
    text = doc.text
    if text is None:
        return out if floats else None
    # A compiled LaTeX file's floats print as captions too; they are counted once, from the source.
    out += [Caption(m.series, m.number, body) for m, _, body in _caption_blocks(text) if m.series not in floats]
    return out


def _caption_words(text: str) -> list[str]:
    """A caption's words without its "Figure 2." label."""
    text = text.strip()
    label = _MENTION.match(text)
    return re.findall(r"[a-z0-9]+", (text[label.end() :] if label else text).lower())


_CONTINUED = {"continued", "cont", "contd"}


def _without_continuations(versions: list[list[str]]) -> list[list[str]]:
    """A table's caption repeated on the next page with "(Continued)" after it (ICLR PtPYZYfa0h) is the same item, not a second one.

    A version is dropped when it says "continued" near its start and opens with the same words as another version.
    """
    def continues(v: list[str], other: list[str]) -> bool:
        k = min(6, len(v), len(other))
        return k >= 3 and v[:k] == other[:k]

    kept = [v for i, v in enumerate(versions) if not (_CONTINUED & set(v[:40]) and any(continues(v, o) for j, o in enumerate(versions) if j != i and not _CONTINUED & set(o[:40])))]
    return kept or versions[:1]


def duplicate_caption_problems(found: list[Caption]) -> list[str]:
    """Numbers two captions share, and caption texts two numbers share, as sentences."""
    numbered: dict[tuple[str, int], list[list[str]]] = {}
    worded: dict[tuple[str, ...], list[tuple[str, int]]] = {}
    for caption in found:
        words = _caption_words(caption.text)
        if {"continued", "cont", "contd"} & set(words[:3]):
            continue  # a table running onto another page repeats its label
        if not words:
            continue  # a bare "Figure S1" line above the figure, its caption below
        item = (caption.series, caption.number)
        numbered.setdefault(item, []).append(words)
        if len(words) >= _MIN_CAPTION_WORDS and item not in worded.get(tuple(words), []):
            worded.setdefault(tuple(words), []).append(item)
    problems = []
    for (series, number), versions in numbered.items():
        versions = _without_continuations(versions)
        if len(versions) > 1:
            name = f"{_NAMES[series]} {number}"
            same = all(v == versions[0] for v in versions)
            problems.append(f"the caption of {name} appears {len(versions)} times; keep one" if same else f"{len(versions)} different captions are numbered {name}; give each item its own number")
    for words, items in worded.items():
        if len(items) > 1:
            names = " and ".join(f"{_NAMES[s]} {n}" for s, n in items)
            problems.append(f"{names} have the same caption (\u201c{' '.join(words[:8])}...\u201d); each needs its own")
    return problems


def _document_files(venue: Venue, values: dict[str, str], roles: tuple[str, ...]) -> list[tuple[str, Path]]:
    from .requirements_check import _existing, _fields_for, _paths

    out = [(f.id, p) for role in roles for f in _fields_for(venue, role) for p in _existing(_paths(f, values)) if p.suffix.lower() in _DOCUMENT_SUFFIXES]
    return list(dict.fromkeys(out))


def _duplicate_caption_check(venue: Venue, values: dict[str, str]) -> Outcome:
    files = _document_files(venue, values, ("manuscript", "figures", "tables", "supplementary"))
    if not files:
        raise NotApplicable("no manuscript file to read")
    issues: list[Issue] = []
    total = 0
    read = 0
    for field_id, path in files:
        found = _file_captions(path)
        if found is None:
            continue
        read += 1
        total += len(found)
        issues += [Issue(WARNING, field_id, f"{path.name}: {p}") for p in duplicate_caption_problems(found)]
    if not read:
        raise Unchecked("could not read the text of " + ", ".join(p.name for _, p in files))
    if not total:
        raise NotApplicable("found no figure or table captions")
    return Outcome(issues, "" if issues else f"{total} caption(s), each with its own number and text")


def _missing_caption_check(venue: Venue, values: dict[str, str]) -> Outcome:
    from .requirements_check import _existing, _fields_for, _paths

    found, field_id = _manuscript_mentions(venue, values)
    issues: list[Issue] = []
    captioned: dict[str, set[int]] = {"figure": set(), "table": set()}
    no_caption: dict[str, set[int]] = {"figure": set(), "table": set()}
    for _, path in _document_files(venue, values, ("manuscript", "figures", "tables")):
        doc = document.get(path)
        if doc.is_tex and doc.tex_source is not None:
            for env, series, number in _tex_envs(doc.tex_source):
                body = env.group(2)
                caps = list(re.finditer(r"\\caption\*?\s*(?:\[[^\]]*\])?\s*\{\s*(?:\\label\s*\{[^}]*\}\s*)*\}", body))
                if caps and not re.search(r"\\caption\*?\s*(?:\[[^\]]*\])?\s*\{\s*(?:\\label\s*\{[^}]*\}\s*)*[^\s}]", body):
                    kind = "table" if series.endswith("table") else "figure"
                    label = _LABEL.search(body)
                    no_caption.setdefault(series, set()).add(number)
                    issues.append(Issue(WARNING, field_id, f"{path.name}: the {kind} '{label.group(1) if label else number}' has an empty \\caption (it prints its number with no text)"))
            for series, number, caption, name in _tex_float_captions(doc.tex_source):
                if caption is None:
                    kind = "table" if series.endswith("table") else "figure"
                    no_caption.setdefault(series, set()).add(number)
                    issues.append(Issue(WARNING, field_id, f"{path.name}: the {kind} environment '{name}' has no \\caption"))
        for caption in _file_captions(path) or []:
            captioned.setdefault(caption.series, set()).add(caption.number)
    cited = {key: {m.number for m in found if m.series == key and not m.caption} for key in captioned}
    seen = sum(map(len, captioned.values())) + len(issues)
    for key, role, word in (("figure", "figures", "figure"), ("table", "tables", "table")):
        attached = [p for f in _fields_for(venue, role) for p in _existing(_paths(f, values)) if p.suffix.lower() not in _NO_OWN_CAPTION]
        named = {int(m.group(1)) for m in (_FILE_NUMBER.search(p.stem) for p in attached) if m}
        seen += len(attached) + len(cited.get(key, ()))
        expected = named - captioned[key]
        if not captioned[key]:
            expected |= cited.get(key, set())
        expected -= no_caption.get(key, set())
        if expected:
            numbers = ", ".join(map(str, sorted(expected)))
            issues.append(Issue(WARNING, field_id, f"{_NAMES[key]} {numbers}: no caption found; a caption is a line of its own such as '{_NAMES[key]} 1. What it shows'"))
        elif attached and not captioned[key] and not no_caption.get(key):
            issues.append(Issue(WARNING, field_id, f"{len(attached)} {word} file(s) attached, but no {word} captions found; a caption is a line of its own such as '{_NAMES[key]} 1. What it shows'"))
    if not seen:
        raise NotApplicable("no figures or tables cited or attached")
    return Outcome(issues, "" if issues else f"captions found for {len(captioned['figure'])} figure(s) and {len(captioned['table'])} table(s)")


def _legend_checks(checks: Checks, venue: Venue, values: dict[str, str], found, field_id: str) -> None:
    from .report import NOT_APPLICABLE

    base = get_requirements(venue.slug)
    rules = resolve(base, values).figures if base is not None else None
    if rules is None or (not rules.legend_max_words and not rules.legends_location and not rules.caption_label):
        checks.record("figures.legends", LEGENDS_TITLE, "Figures", NOT_APPLICABLE, detail="the guidelines set no legend length, label, or location")
        return
    checks.run("figures.legends", LEGENDS_TITLE, "Figures", _legend_check, venue, values, rules)


LEGENDS_TITLE = "Figure legends within the length limit, labeled, and placed where the guidelines ask"
# The label a figure caption starts with ("Figure 1.", "Fig. 2", "FIG 3").
_CAPTION_LABEL = re.compile(r"\s*(Fig(?:ure)?\.?)\s*S?\d", re.IGNORECASE)
_TEX_FIGURENAME = re.compile(r"\\renewcommand\s*\{?\s*\\figurename\s*\}?\s*\{([^}]*)\}|figurename\s*=\s*\{?([^,}\]]+)")


def caption_label_problems(labels: list[tuple[int, str]], wanted: str, where: str) -> list[str]:
    """Captions whose label ("Figure", "Fig.") is not the one the guidelines ask for."""
    want = wanted.strip()
    wrong = [(n, label) for n, label in labels if label.lower() != want.lower()]
    if not wrong:
        return []
    ask = f"the author guidelines label figures '{want} 1', '{want} 2', ..."
    if len(wrong) == 1:
        return [f"the caption of Figure {wrong[0][0]} in {where} starts '{wrong[0][1]} {wrong[0][0]}'; {ask}"]
    numbers = ", ".join(str(n) for n, _ in wrong[:5]) + (", ..." if len(wrong) > 5 else "")
    return [f"{len(wrong)} figure captions in {where} (Figures {numbers}) start '{wrong[0][1]} {wrong[0][0]}' or similar; {ask}"]


def _legend_check(venue: Venue, values: dict[str, str], rules) -> Outcome:
    from .manuscript import _REFERENCE_HEADING
    from .requirements_check import manuscript_files

    files = manuscript_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript file to read")
    field, path = files[0]
    doc = document.get(path)
    issues: list[Issue] = []
    if doc.is_tex and doc.pdf is None:
        source = doc.tex_source or ""
        found = tex_legends(source)
        refs = re.search(r"\\bibliography\b|\\begin\s*\{\s*thebibliography|\\printbibliography", source)
        refs_pos = refs.start() if refs else None
        at_end = "endfloat" in source
    else:
        text = doc.text
        if text is None:
            raise Unchecked(f"could not read {path.name} as text")
        found = legends(text, paragraphs=doc.is_docx)
        refs = _REFERENCE_HEADING.search(text)
        refs_pos = refs.start() if refs else None
        at_end = None
    if not found:
        # Figures combined in their own document carry their legends with them.
        for _, other in _document_files(venue, values, ("figures",)):
            combined = document.get(other)
            found += legends(combined.text or "", paragraphs=combined.is_docx)
        if not found:
            raise Unchecked(f"found no figure legends ('Figure 1. ...') in {path.name}")
        refs_pos, location_known = None, False
    else:
        location_known = True
    if rules.legend_max_words:
        long = [(n, len(t.split())) for n, _, t in found if len(t.split()) > rules.legend_max_words]
        for number, words in long:
            issues.append(Issue(WARNING, field.id, f"the legend of Figure {number} is about {words} words; the author guidelines allow {rules.legend_max_words}"))
    location = rules.legends_location if location_known else None
    if location in ("end_of_manuscript", "after_references"):
        if at_end:
            pass
        elif refs_pos is None:
            issues.append(Issue(WARNING, field.id, f"could not find the reference list in {path.name}, so the legends' position was not checked", unchecked=True))
        else:
            early = [n for n, pos, _ in found if pos < refs_pos]
            if early:
                where = "after the references" if location == "after_references" else "at the end of the manuscript"
                issues.append(Issue(WARNING, field.id, f"the legend of Figure {early[0]} comes before the references in {path.name}; the author guidelines put figure legends {where}"))
    elif location == "with_figure" and refs_pos is not None and all(pos > refs_pos for _, pos, _ in found) and not (doc.is_tex and doc.pdf is None):
        issues.append(Issue(WARNING, field.id, f"all figure legends in {path.name} are collected after the references; the author guidelines put each legend with its figure"))
    if rules.caption_label and location_known:
        if doc.is_tex and doc.pdf is None:
            named = _TEX_FIGURENAME.search(doc.tex_source or "")
            label = ((named.group(1) or named.group(2)) if named else "Figure").strip()
            labels = [(n, label) for n, _, _ in found]
        else:
            labels = [(n, m.group(1)) for n, _, t in found if (m := _CAPTION_LABEL.match(t))]
        issues += [Issue(WARNING, field.id, p) for p in caption_label_problems(labels, rules.caption_label, path.name)]
    longest = max(len(t.split()) for _, _, t in found)
    return Outcome(issues, f"{len(found)} legend(s), longest about {longest} words")
