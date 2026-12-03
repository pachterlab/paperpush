#!/usr/bin/env python3
"""Regenerate the supported-venue listings from the venue databases.

Two artifacts are kept in sync with the database:

* the detailed "Supported venues" table in ``venues.md`` (with each venue's
  rank and conference deadlines, from OpenAlex and the conference feeds;
  ``--check`` ignores those two columns, which change without any edit here), between

      <!-- BEGIN SUPPORTED VENUES -->
      <!-- END SUPPORTED VENUES -->

* the "Supported venues" tables in ``README.md``, one per
  ``venue_type`` (preprint servers / journals / conferences), between

      <!-- BEGIN SUPPORTED VENUES -->
      <!-- END SUPPORTED VENUES -->

* the same per-type tables, as reStructuredText, in the Sphinx page
  ``docs/venues.rst``, between

      .. BEGIN SUPPORTED VENUES
      .. END SUPPORTED VENUES

In every file the surrounding prose is left untouched. Run it after editing
``paperpush/venues.json`` (the master list), ``submission_forms.json``, or
which venues ``manuscript_requirements.json`` covers:

    python scripts/gen_readme_venues.py        # rewrite the files in place
    python scripts/gen_readme_venues.py --check # exit 1 if any is out of date

The ``--check`` form is suitable for CI or a pre-commit hook.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

# Import the package directly from the repo without requiring an install.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
# Generate from the checkout's own venue data, never the published copy.
os.environ["PAPERPUSH_VENUE_DATA"] = "bundled"

from paperpush.database import list_venues  # noqa: E402
from tests.submit_walkthrough_status import STATUS_PATH  # noqa: E402
from tests.submit_walkthrough_status import load_status

README_PATH = REPO_ROOT / "README.md"
VENUES_PATH = REPO_ROOT / "venues.md"
DOCS_VENUES_PATH = REPO_ROOT / "docs" / "venues.rst"
BEGIN_RST = ".. BEGIN SUPPORTED VENUES"
END_RST = ".. END SUPPORTED VENUES"
BEGIN = "<!-- BEGIN SUPPORTED VENUES -->"
END = "<!-- END SUPPORTED VENUES -->"
BEGIN_VENUES = "<!-- BEGIN SUPPORTED VENUES -->"
END_VENUES = "<!-- END SUPPORTED VENUES -->"

# Ordered venue_type groups for the README summary. Each tuple is
# (venue_type value in venues.json, human-facing heading). A group with no
# venues still renders (as "none yet") so the set of supported kinds is always
# visible.
VENUE_GROUPS = [
    ("preprint", "Preprint servers"),
    ("journal", "Journals"),
    ("conference", "Conferences"),
    ("data_repository", "Data repositories"),
]

# Singular label for each venue_type, for the Type column.
TYPE_LABELS = {"preprint": "Preprint", "journal": "Journal", "conference": "Conference", "data_repository": "Data repository"}

# Submission platform (the manuscript-submission system the runner drives) each
# venue uses, keyed by slug. This is README presentation kept out of
# ``venues.json``: it describes the third-party portal (Editorial Manager,
# ScholarOne, ...) the venue happens to run on, which is independent of the
# database inheritance. The
# names match the platforms identified in each runner's module docstring (e.g.
# ``paperpush/venues/editorialmanager/cell.py`` -> Editorial Manager,
# ``science/science.py`` -> the
# AAAS Contributor Tracking System). Lookup falls back to the inherited base
# slug, then to a dash, so an unmapped venue still renders sensibly.
PLATFORMS = {
    "aaai_2027": "OpenReview",
    "iclr_2027": "OpenReview",
    "discrete_mathematics": "Editorial Manager",
    "arxiv": "arXiv (native)",
    "biorxiv": "openRxiv",
    "caltechdata": "InvenioRDM",
    "medrxiv": "openRxiv",
    "bioinformatics": "ScholarOne Manuscripts",
    "nature": "eJournalPress",
    "nature_biotech": "eJournalPress",
    "nature_communications": "eJournalPress",
    "nature_methods": "eJournalPress",
    "nature_machine_intelligence": "eJournalPress",
    "nature_biomedical_engineering": "eJournalPress",
    "cell": "Editorial Manager",
    "cell_systems": "Editorial Manager",
    "cell_genomics": "Editorial Manager",
    "combinatorica": "EditFlow",
    "plos_compbio": "Editorial Manager",
    "genome_biology": "Springer Nature Snapp",
    "scientific_reports": "Springer Nature Snapp",
    "science": "AAAS Contributor Tracking System",
    "science_advances": "AAAS Contributor Tracking System",
    "science_immunology": "AAAS Contributor Tracking System",
    "science_robotics": "AAAS Contributor Tracking System",
    "science_signaling": "AAAS Contributor Tracking System",
    "science_translational_medicine": "AAAS Contributor Tracking System",
}

# Submit-walkthrough verification status is no longer hand-maintained here.
# It is recorded automatically by the ``test_submit_walkthrough`` case in
# ``tests/test_submit.py`` into
# ``tests/submit_walkthrough_status.json`` (keyed by slug -> ISO date of the
# last successful live-portal run) and loaded below. Re-running the walkthrough
# test for a venue refreshes its date; this generator simply reflects it.
WALKTHROUGH = load_status(STATUS_PATH)


def walkthrough_cell(slug: str, supports_submit: bool = True) -> str:
    """Render the submit-walkthrough status cell as plain text.

    The cell text is the last successful run date (``✅ YYYY-MM-DD``) when the
    walkthrough test has recorded one for this slug, ``➖`` when the venue has
    no submit script (so there is nothing to walk through), or ``❌`` otherwise.
    """
    date = WALKTHROUGH.get(slug)
    if date:
        return f"✅ {date}"
    return "❌" if supports_submit else "➖"


def _cell(text: str) -> str:
    """Escape a value for safe inclusion in a Markdown table cell."""
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def platform_of(venue) -> str:
    """Return the submission-platform label for a venue.

    Lookup prefers the venue's own slug, then the slug it inherits from
    (``inherits``), and falls back to a dash for any venue not yet mapped in
    ``PLATFORMS``.
    """
    return PLATFORMS.get(venue.slug) or PLATFORMS.get(venue.inherits) or "—"


def _linked_name(venue) -> str:
    """Render a venue's display name as a Markdown link to its public site.

    Prefers the public homepage (``site_url``), falling back to the submission
    portal (``submission_url``); an unlinked name is returned when neither is set.
    """
    link = venue.site_url or venue.submission_url
    name = _cell(venue.name)
    return f"[{name}]({link})" if link else name


# The venues.md columns that come from live feeds (OpenAlex metrics, the
# conference feeds): --check ignores them, since they change without any edit
# to the venue databases.
TABLE_HEADER = ["Slug", "Venue", "Keywords", "Venue type", "Rank", "Next deadline", "Validate", "Submit", "Submission platform", "Description", "Submit walkthrough"]
LIVE_COLUMNS = ("Rank", "Next deadline")
LIVE_NOTE = "_Rank and Next deadline as of "


def _row_cells(line: str) -> list[str]:
    """The cells of one Markdown table row (escaped ``\\|`` stays inside its cell)."""
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]


def _existing_live_cells(path: Path) -> dict[str, dict[str, str]]:
    """slug -> {live column -> cell} from the venues.md table as it stands."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    header, out = None, {}
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = _row_cells(line)
        if header is None:
            header = cells
        elif "Slug" in header and len(cells) == len(header) and cells[0].startswith("`"):
            row = dict(zip(header, cells))
            out[row["Slug"].strip("`")] = {c: row.get(c, "") for c in LIVE_COLUMNS}
    return out


def _live_cells(venues) -> tuple[dict[str, dict[str, str]], bool]:
    """slug -> {"Rank", "Next deadline"} cells, and whether every conference feed answered."""
    from paperpush import venue_metrics
    from paperpush.cli import _venue_deadline_cell, _venue_rank_cell
    from paperpush.conferences import load_catalog

    catalog = load_catalog()
    for feed, error in catalog.errors.items():
        print(f"note: conference data from {feed} is unavailable ({error}); keeping venues.md's cells", file=sys.stderr)
    out = {}
    for v in venues:
        info = catalog.find(v.name, v.full_name, acronym=v.name) if v.venue_type == "conference" else None
        out[v.slug] = {
            "Rank": _venue_rank_cell(venue_metrics.mean_citedness_2yr(v.slug), info).replace("\n", "<br>"),
            "Next deadline": _venue_deadline_cell(info).replace("\n", "<br>"),
        }
    return out, not catalog.errors


def build_table(*, live: bool = True) -> str:
    """Render the supported-venues Markdown table from the database.

    ``live`` fetches the Rank and Next deadline cells (cached for a day); a
    conference cell the feeds could not supply keeps its value in venues.md.
    Without it, those cells are left blank (``--check`` ignores them anyway).
    """
    venues = list_venues()
    cells: dict[str, dict[str, str]] = {}
    complete = True
    if live:
        cells, complete = _live_cells(venues)
    existing = _existing_live_cells(VENUES_PATH) if live and not complete else {}
    lines = [
        f"_{len(venues)} supported venue" + ("s" if len(venues) != 1 else "") + " (auto-generated from `paperpush/venues.json`)._",
        "",
        f"{LIVE_NOTE}{date.today().isoformat() if live else '-'}. Rank: OpenAlex's 2-year mean citedness (an open counterpart of the Journal Impact Factor, not comparable across fields), "
        "and for conferences the CORE and CCF ranks, the latest acceptance rate (ccfddl), and size (conference-agent). "
        "Deadlines are from conference-agent and ccfddl (~ marks last cycle's dates moved forward a year); check the conference's site. "
        "`paperpush venues --columns slug,rank,deadline` shows the current values._",
        "",
        "| " + " | ".join(TABLE_HEADER) + " |",
        "| " + " | ".join("---" for _ in TABLE_HEADER) + " |",
    ]
    for j in venues:
        validate, submit = ("yes" if j.supports_validate else "no"), ("yes" if j.supports_submit else "no")
        platform = platform_of(j) if j.has_form else "-"
        live_row = dict(cells.get(j.slug, {}))
        for column in LIVE_COLUMNS:
            if not live_row.get(column) and j.venue_type == "conference":
                live_row[column] = existing.get(j.slug, {}).get(column, "")
        lines.append(
            f"| `{j.slug}` | {_linked_name(j)} | {_cell(', '.join(j.keywords))} | {_cell(TYPE_LABELS.get(j.venue_type, j.venue_type.capitalize()))} | "
            f"{live_row.get('Rank', '')} | {live_row.get('Next deadline', '')} | {validate} | {submit} | {_cell(platform)} | {_cell(j.description)} | "
            f"{walkthrough_cell(j.slug, j.supports_submit)} |"
        )
    return "\n".join(lines)


def _without_live_columns(text: str) -> str:
    """``text`` with the live-feed table cells and the as-of note blanked, for ``--check``."""
    out, live_idx = [], None
    for line in text.splitlines():
        if line.startswith(LIVE_NOTE):
            line = LIVE_NOTE
        elif line.startswith("|"):
            cells = _row_cells(line)
            if cells and cells[0] == "Slug":
                live_idx = {i for i, c in enumerate(cells) if c in LIVE_COLUMNS}
            elif live_idx and not set(cells) <= {"---"}:
                line = "| " + " | ".join("" if i in live_idx else c for i, c in enumerate(cells)) + " |"
        out.append(line)
    return "\n".join(out)


def build_venue_groups() -> str:
    """Render the README "Supported venues" summary, grouped by ``venue_type``.

    Each configured group (see :data:`VENUE_GROUPS`) becomes a heading plus a
    Markdown table with the venue (linked), its slug, a check for validate +
    basic .sub support (every listed venue), and a check for submit + full .sub
    support (venues with a submit runner, i.e. ``paperpush venues --submit``).
    Venues keep the database's display order; an empty group renders as
    "none yet" so every supported kind of venue stays visible.
    """
    venues = list_venues()
    by_type: dict[str, list] = {}
    for j in venues:
        by_type.setdefault(j.venue_type, []).append(j)

    sections = []
    for venue_type, heading in VENUE_GROUPS:
        members = by_type.get(venue_type, [])
        lines = [f"**{heading}**", ""]
        if not members:
            lines.append("_none yet_")
        else:
            lines += [
                "| Venue | Slug | Validate + basic .sub | Submit + full .sub |",
                "| --- | --- | :---: | :---: |",
            ]
            for j in members:
                validate = "✅" if j.supports_validate else ""
                submit = "✅" if j.supports_submit else ""
                lines.append(f"| {_linked_name(j)} | `{j.slug}` | {validate} | {submit} |")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def build_venue_groups_rst() -> str:
    """Render the Sphinx "Supported venues" table (``docs/venues.rst``).

    One table with the same columns as ``paperpush venues`` (Slug, Venue,
    Keywords, Type, Link, Validate, Submit), in the database's display order,
    so the docs list matches the CLI without being edited by hand.
    """
    labels = TYPE_LABELS
    order = {venue_type: i for i, (venue_type, _) in enumerate(VENUE_GROUPS)}
    venues = sorted(list_venues(), key=lambda v: order.get(v.venue_type, len(order)))
    lines = [
        f"*{len(venues)} supported venue" + ("s" if len(venues) != 1 else "") + ".*",
        "",
        ".. list-table::",
        "   :header-rows: 1",
        "   :widths: 18 22 30 10 20 8 8",
        "",
        "   * - Slug",
        "     - Venue",
        "     - Keywords",
        "     - Type",
        "     - Link",
        "     - Validate",
        "     - Submit",
    ]
    for j in venues:
        link = j.site_url or j.submission_url
        lines += [
            f"   * - ``{j.slug}``",
            f"     - {j.name}",
            f"     - {', '.join(j.keywords)}".rstrip(),
            f"     - {labels.get(j.venue_type, j.venue_type.capitalize())}",
            f"     - {link}".rstrip() if link else "     -",
            f"     - {'✅' if j.supports_validate else ''}".rstrip(),
            f"     - {'✅' if j.supports_submit else ''}".rstrip(),
        ]
    return "\n".join(lines)


def _replace_section(text: str, begin: str, end: str, body: str, where: str) -> str:
    """Return ``text`` with the content between ``begin``/``end`` replaced by ``body``."""
    if begin not in text or end not in text:
        raise SystemExit(f"Markers not found in {where}. Add a section bounded by\n" f"  {begin}\n  {end}")
    pre, rest = text.split(begin, 1)
    _, post = rest.split(end, 1)
    return f"{pre}{begin}\n{body}\n{end}{post}"


def _sync(path: Path, begin: str, end: str, body: str, *, check: bool, normalize=None) -> bool:
    """Rewrite (or, in ``check`` mode, verify) one file's generated section.

    Returns True when the file is already up to date, False when it is (or would
    be) changed. ``normalize`` maps both sides before ``check`` compares them.
    """
    current = path.read_text(encoding="utf-8")
    updated = _replace_section(current, begin, end, body, path.name)
    if current == updated or (check and normalize and normalize(current) == normalize(updated)):
        return True
    if check:
        print(
            f"{path.name} is out of date. Run: python scripts/gen_readme_venues.py",
            file=sys.stderr,
        )
    else:
        path.write_text(updated, encoding="utf-8")
        print(f"Updated {path.name}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero if any file is out of date instead of rewriting it",
    )
    args = parser.parse_args()

    # Evaluate both so --check reports every stale file, not just the first.
    # --check stays offline: the live columns are compared blanked out.
    venues_ok = _sync(VENUES_PATH, BEGIN, END, build_table(live=not args.check), check=args.check, normalize=_without_live_columns)
    readme_ok = _sync(README_PATH, BEGIN_VENUES, END_VENUES, build_venue_groups(), check=args.check)
    docs_ok = _sync(DOCS_VENUES_PATH, BEGIN_RST, END_RST, "\n" + build_venue_groups_rst() + "\n", check=args.check)

    if args.check:
        return 0 if venues_ok and readme_ok and docs_ok else 1
    if venues_ok and readme_ok and docs_ok:
        print("All venue listings already up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
