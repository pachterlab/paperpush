"""Command-line interface for paperpush.

Implemented so far:

    paperpush venues            list supported venues
    paperpush venues --validate list only the venues paperpush can validate against
    paperpush venues --submit   list only the venues paperpush can submit to
    paperpush venues -k KW -t TYPE
                                      filter by subject keywords and venue type
    paperpush pick-venue <keywords|manuscript>
                                      find journals for a manuscript (any journal, from
                                      OpenAlex; --paperpush-supported-only for the
                                      supported venues; --venue-name to search by name)
    paperpush find-reviewers <subfile|manuscript>
                                      suggest reviewers from OpenAlex, screening out
                                      co-authors and colleagues (--write fills the .sub)
    paperpush subfile <venue>   create a <venue>.sub.txt template
    paperpush options <venue>.<field>
                                      list the allowed values for a field
    paperpush autofill -p <dir|file> [<dir|file> ...] <subfile>
                                      fill a .sub from a manuscript directory
    paperpush validate <subfile>  run the pre-submission checks on a .sub
    paperpush validate --manuscript FILE [--venue VENUE] ...
                                      check files without a .sub (general checks
                                      only when no venue is named; --publisher or
                                      --issn for a journal paperpush does not list)
    paperpush publishers          list the publishers whose house rules back
                                      their venues' own
    paperpush requirements <venue>  show what the venue's author guidelines require of the manuscript
                                      (scans referenced files for secrets, GPS
                                      metadata, LaTeX comments, broken links, and
                                      references whose DOI points at a different
                                      work, by default; --disable-CHECK to opt
                                      out of any check)
    paperpush login <venue>     store credentials for a venue
    paperpush login --list        list the venues you are logged in to
    paperpush login --orcid <j>   store an ORCID iD/password for a journal that
                                      offers "Sign in with ORCID"
    paperpush submit <subfile>    open bioRxiv and run the submission
    paperpush add-venue --template [<slug>]  write a venue file to fill in
    paperpush add-venue <file>    add a venue from a filled venue file
    paperpush update-venues       fetch the latest published venue data now
    paperpush install-skills      install the agent skills (Claude Code, Codex)
    paperpush --agent-guide       print the guide for AI agents (AGENTS.md)

``submit`` drives the bioRxiv wizard, typing in the field values read from the
.sub file and stopping before the final submit. The first run signs in (reusing
stored credentials where possible) and saves the browser session, so later runs
start already authenticated.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import logging
import os
import shlex
import sys
import textwrap
from pathlib import Path

from pydantic import ConfigDict, validate_call

from . import __url__, __version__, credentials, venue_data
from ._logging import configure_logging
from .database import GENERAL_SLUG, Venue, general_venue, get_venue, list_venues, unknown_venue_message
from .subfile import default_filename, find_subfile, is_subfile_name, partial_form_note, subfile_stem, with_subfile_suffix, write_template
from .venues.common import DEFAULT_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

# argparse.Namespace is not a pydantic type, so allow it through validation.
_validate = validate_call(config=ConfigDict(arbitrary_types_allowed=True))


# Ordered venue_type groups for `paperpush venues`, mirroring the README's "Supported
# venues" section. Each tuple is (venue_type value, human-facing heading); a
# group with no venues still prints ("none yet") so every supported kind stays
# visible.
_VENUE_GROUPS = [
    ("preprint", "Preprint servers"),
    ("journal", "Journals"),
    ("conference", "Conferences"),
    ("data_repository", "Data repositories"),
]

_VENUES_URL = "https://github.com/pachterlab/paperpush/blob/main/venues.md"

# Agent-facing docs shipped inside the package (see package-data in
# pyproject.toml). Mirrored from the repo root by scripts/sync_agent_docs.py so
# a pip install -- which gets no AGENTS.md -- can still read the contract.
_DOCS_DIR = Path(__file__).with_name("_docs")
_AGENT_GUIDE_PATH = _DOCS_DIR / "agents.md"
_AGENT_GUIDE_URL = "https://github.com/pachterlab/paperpush/blob/main/AGENTS.md"


@_validate
def _print_agent_guide() -> int:
    """Print the agent-facing guide (the packaged copy of AGENTS.md).

    Exists so an AI agent driving a pip-installed paperpush can read the
    submission contract without network access: `--help` points here, and this
    reads the copy that shipped with the installed version rather than whatever
    the GitHub HEAD happens to say.
    """
    try:
        print(_AGENT_GUIDE_PATH.read_text(encoding="utf-8"), end="")
    except OSError as exc:
        print(f"error: could not read the packaged agent guide: {exc}", file=sys.stderr)
        print(f"Read it online instead: {_AGENT_GUIDE_URL}", file=sys.stderr)
        return 1
    return 0


_VALIDATE_ONLY = "paperpush can check a manuscript against its author guidelines ('paperpush validate') but cannot submit to it, so there is nothing to log in to."
_GENERAL_NO_SUBMIT = (
    "a general .sub is not tied to any venue, so there is no portal to log in to or submit to. "
    "Once you choose a venue, create its .sub ('paperpush subfile VENUE') and copy the values across "
    "(or run /paperpush-transfer in an AI agent)."
)


def _validate_only_message(venue: Venue) -> str:
    """Why ``login``/``submit`` refuse a venue without a portal runner."""
    return _GENERAL_NO_SUBMIT if venue.is_general else f"{venue.slug} is validate-only: {_VALIDATE_ONLY}"


_TYPE_LABELS = {"preprint": "Preprint", "journal": "Journal", "conference": "Conference", "data_repository": "Data repository"}
_CHECK = "\u2713"


def _parse_keywords(text: str) -> list[str]:
    """Split a ``--keywords`` value into known keywords, or raise ValueError naming the bad ones."""
    from difflib import get_close_matches

    from .database import VENUE_KEYWORDS

    wanted = [k.strip().lower() for k in text.split(",") if k.strip()]
    if not wanted:
        raise ValueError("--keywords needs at least one keyword")
    problems = []
    for k in wanted:
        if k not in VENUE_KEYWORDS:
            close = get_close_matches(k, VENUE_KEYWORDS, n=1)
            problems.append(f"unknown keyword {k!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
    if problems:
        raise ValueError("; ".join(problems) + ". Known keywords: " + ", ".join(VENUE_KEYWORDS))
    return wanted


# Columns of the `paperpush venues` table, in display order: the names --columns and
# --hide-columns take.
_VENUE_COLUMNS = ("slug", "venue", "keywords", "type", "rank", "deadline", "link", "validate", "submit")
# Shown when --columns is not given: rank and deadline (from the conference
# feeds and OpenAlex) are opt-in, and listed in full in venues.md.
_VENUE_DEFAULT_COLUMNS = tuple(c for c in _VENUE_COLUMNS if c not in ("rank", "deadline"))


def _parse_columns(text: str, flag: str, allowed: tuple[str, ...] = _VENUE_COLUMNS) -> list[str]:
    """Split a ``--columns``/``--hide-columns`` value into known column names, or raise ValueError."""
    from difflib import get_close_matches

    wanted = [c.strip().lower() for c in text.split(",") if c.strip()]
    if not wanted:
        raise ValueError(f"{flag} needs at least one column")
    problems = []
    for c in wanted:
        if c not in allowed:
            close = get_close_matches(c, allowed, n=1)
            problems.append(f"unknown column {c!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
    if problems:
        raise ValueError("; ".join(problems) + ". Columns: " + ", ".join(allowed))
    return list(dict.fromkeys(wanted))


def _select_columns(columns: list[str] | None, hidden: list[str] | None, default: tuple[str, ...] = _VENUE_DEFAULT_COLUMNS) -> list[str]:
    """The columns to show: ``columns`` in the order given (else ``default``), minus ``hidden``."""
    shown = [c for c in (columns or default) if c not in set(hidden or ())]
    if not shown:
        raise ValueError("no columns left to show")
    return shown


@_validate
def _fmt_citedness(value: float | None) -> str:
    return f"{value:.1f}" if value is not None else ""


# The `paperpush venues` columns that shrink (wrapping or folding) when the terminal is narrow.
_VENUE_FLEX_COLUMNS = ("slug", "venue", "keywords", "link")


def _fit_widths(headers: list[str], rows: list[list[str]], flex: list[bool], available: int, floor: int = 6) -> list[int | None]:
    """Column widths that fit ``available`` characters, or all None when the table fits as is.

    rich shrinks an over-wide table by cutting every column evenly, and a column
    that cannot wrap (a type, a check mark) then springs back and pushes the table
    past the edge. This keeps those columns whole instead: the ``flex`` columns
    give up width, widest first, down to ``floor``; the others shrink only to
    their longest word (a header may wrap) and only once the flex ones are spent.
    """
    natural = [max([len(h)] + [len(line) for r in rows for line in r[i].splitlines()]) for i, h in enumerate(headers)]
    if sum(natural) <= available:
        return [None] * len(headers)
    longest_word = [max([len(w) for h in [headers[i]] for w in h.split()] + [len(w) for r in rows for w in r[i].split()], default=1) for i in range(len(headers))]
    widths = list(natural)
    minimum = [min(natural[i], max(floor, len(headers[i]))) if flex[i] else min(natural[i], max(longest_word[i], 1)) for i in range(len(headers))]
    # Fixed columns (no word breaks allowed) keep their longest word; their header can wrap.
    for group in ([i for i in range(len(widths)) if flex[i]], [i for i in range(len(widths)) if not flex[i]]):
        while sum(widths) > available:
            shrinkable = [i for i in group if widths[i] > minimum[i]]
            if not shrinkable:
                break
            widest = max(shrinkable, key=lambda i: widths[i])
            widths[widest] -= 1
    return widths


def _venue_deadline_cell(info) -> str:
    """A conference's next deadlines, one per line (``abstract DATE`` / ``paper DATE``)."""
    if info is None:
        return ""
    text = info.deadlines_text()
    estimated = text.startswith("~")
    if estimated:
        text = text.removeprefix("~").removesuffix(" (est.)")
    return "\n".join(("~" if estimated else "") + part for part in text.split(", ") if part)


def _venue_rank_cell(citedness: float | None, info) -> str:
    """Everything known about a venue's standing, one item per line.

    OpenAlex's 2-year citedness for any venue; for a conference, also its CORE
    and CCF ranks, latest acceptance rate (ccfddl), and size (conference-agent).
    """
    lines = []
    if citedness is not None:
        lines.append(f"citedness {_fmt_citedness(citedness)}")
    if info is not None:
        if info.core_rank:
            lines.append(f"CORE {info.core_rank}")
        if info.ccf_rank:
            lines.append(f"CCF {info.ccf_rank}")
        if info.acceptance_rate:
            lines.append(f"accept rate {info.acceptance_rate}")
        if info.size:
            lines.append(f"size {info.size}")
    return "\n".join(lines)


def _print_venues(
    validate: bool = False,
    submit: bool = False,
    keywords: list[str] | None = None,
    types: list[str] | None = None,
    columns: list[str] | None = None,
) -> int:
    from rich.console import Console
    from rich.table import Table

    from . import venue_metrics

    venues = list_venues()
    if not venues:
        print("No venues are configured.")
        return 0
    # Filters combine with AND; --keywords matches a venue carrying any of them.
    if validate:
        venues = [v for v in venues if v.supports_validate]
    if submit:
        venues = [v for v in venues if v.supports_submit]
    if keywords:
        venues = [v for v in venues if set(keywords) & set(v.keywords)]
    if types:
        venues = [v for v in venues if v.venue_type in types]
    if not venues:
        print("No venues match the given filters.")
        return 0

    # Group by venue_type in _VENUE_GROUPS order (unknown types last), then by name.
    order = {venue_type: i for i, (venue_type, _) in enumerate(_VENUE_GROUPS)}
    venues = sorted(venues, key=lambda v: (order.get(v.venue_type, len(order)), v.name.lower()))

    # Conference data (conference-agent, CORE, ccfddl; cached for a day): only
    # when the list has conferences, since it is blank for everything else.
    conferences = [v for v in venues if v.venue_type == "conference"]
    shown = [c for c in (columns or _VENUE_DEFAULT_COLUMNS) if c != "deadline" or conferences]
    conference_info: dict[str, object] = {}
    if conferences and {"deadline", "rank"} & set(shown):
        from .conferences import load_catalog

        catalog = load_catalog()
        for feed, error in catalog.errors.items():
            print(f"note: conference data from {feed} is unavailable ({error}).", file=sys.stderr)
        conference_info = {v.slug: catalog.find(v.name, v.full_name, acronym=v.name) for v in conferences}

    # name -> (header, rich column options, cell value for a venue)
    specs = {
        # Nothing truncates: when the terminal is narrow every text column wraps
        # (long words folded) rather than pushing columns off the table.
        "slug": ("Slug", dict(style="cyan", overflow="fold", min_width=6), lambda v: v.slug),
        "venue": ("Venue", dict(overflow="fold", min_width=6), lambda v: v.name),
        "keywords": ("Keywords", dict(overflow="fold", ratio=1, min_width=6), lambda v: ", ".join(v.keywords)),
        "type": ("Type", dict(no_wrap=True), lambda v: _TYPE_LABELS.get(v.venue_type, v.venue_type.capitalize())),
        # OpenAlex 2-year mean citedness (see paperpush/venue_metrics.py) for any
        # venue OpenAlex matched; CORE, CCF, acceptance rate, and size for conferences.
        "rank": ("Rank", dict(min_width=9), lambda v: _venue_rank_cell(venue_metrics.mean_citedness_2yr(v.slug), conference_info.get(v.slug))),
        "deadline": ("Next deadline", dict(min_width=10), lambda v: _venue_deadline_cell(conference_info.get(v.slug))),
        "link": ("Link", dict(style="dim", overflow="fold", ratio=1, min_width=6), lambda v: v.site_url or v.submission_url),
        "validate": ("Validate", dict(justify="center", style="green", no_wrap=True), lambda v: _CHECK if v.supports_validate else ""),
        "submit": ("Submit", dict(justify="center", style="green", no_wrap=True), lambda v: _CHECK if v.supports_submit else ""),
    }
    # Rank (blank for preprint servers and unmatched venues) and deadlines drop
    # out when no listed venue has one, leaving the room to the other columns.
    shown = [c for c in shown if c not in ("rank", "deadline") or any(specs[c][2](v) for v in venues)]
    console = Console()
    if not console.is_terminal:
        # Piped or captured: one row per line rather than squeezing to 80 columns.
        console = Console(width=max(console.width, 250))
    cells = [[specs[name][2](venue) for name in shown] for venue in venues]
    gap = 1 if console.width < 100 else 2  # one space between columns when narrow
    widths = _fit_widths([specs[n][0] for n in shown], cells, [n in _VENUE_FLEX_COLUMNS for n in shown], console.width - gap * (len(shown) - 1))
    table = Table(box=None, header_style="bold", pad_edge=False, collapse_padding=gap == 1)
    for name, width in zip(shown, widths):
        header, options, _ = specs[name]
        table.add_column(header, **(options | ({"width": width} if width else {})))
    for row in cells:
        table.add_row(*row)
    console.print(table)
    if "rank" in shown:
        console.print(
            "\nRank: citedness is OpenAlex's 2-year mean citations per work, an open counterpart of the Journal Impact Factor "
            "(not the Clarivate figure), not comparable across fields. For conferences: CORE rank (A*, A, B, C), CCF rank "
            "(China Computer Federation: A, B, C), the latest acceptance rate from ccfddl, and size from conference-agent.",
            highlight=False,
            soft_wrap=True,
        )
    if "deadline" in shown:
        console.print("\nNext deadline: from conference-agent and ccfddl; ~ marks last cycle's dates moved forward a year. Check the conference's site.", highlight=False, soft_wrap=True)
    if conferences:
        console.print("\nSee more information on major conferences at https://conferenceagent.vercel.app", highlight=False, soft_wrap=True)
    console.print(f"\nFor ranks, deadlines, and more details, see {_VENUES_URL} (or add rank,deadline to --columns)", highlight=False, soft_wrap=True)
    console.print(f"Venue data: {venue_data.active_source().describe()} (refresh with 'paperpush update-venues')", highlight=False, soft_wrap=True)
    console.print(
        "'paperpush validate --manuscript FILE' runs general-purpose checks on any manuscript, whether or not its venue is listed; "
        "'paperpush subfile general' writes a .sub with the files and metadata every venue asks for, for when you have not chosen a venue yet.",
        highlight=False,
        soft_wrap=True,
    )
    return 0


@_validate
def _cmd_venues(args: argparse.Namespace) -> int:
    try:
        keywords = _parse_keywords(args.keywords) if args.keywords is not None else None
        columns = _select_columns(
            _parse_columns(args.columns, "--columns") if args.columns is not None else None,
            _parse_columns(args.hide_columns, "--hide-columns") if args.hide_columns is not None else None,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return _print_venues(validate=args.validate, submit=args.submit, keywords=keywords, types=args.types, columns=columns)


@_validate
def _cmd_recovery_report(args: argparse.Namespace) -> int:
    """Draft a GitHub issue from a submission run's recovery log.

    When a step of ``submit`` failed and was fixed in the browser, the run
    logged what failed and what worked. This turns that log into a redacted
    report (typed values, paths, e-mails, .sub values, and URL query strings
    removed) and a prefilled ``issues/new`` link. Nothing is sent: the author
    reads the draft and files it if they are happy to share it.
    """
    from .venues import recovery_report

    directory = Path(args.directory).expanduser() if args.directory else recovery_report.latest_run_with_recoveries()
    if directory is None:
        print(f"No submission run with recoveries found under {recovery_report.runs_root()}.", file=sys.stderr)
        print("Pass the run's recovery directory (printed by 'paperpush submit') explicitly.", file=sys.stderr)
        return 1
    sub_values = None
    if args.subfile:
        from .subfile import load

        try:
            sub_values = load(args.subfile).values
        except OSError as exc:
            print(f"error: cannot read {args.subfile}: {exc}", file=sys.stderr)
            return 1
    try:
        report = recovery_report.build_report(directory, sub_values=sub_values)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
        return 0
    print(f"# {report.title}\n")
    print(report.body)
    print("-" * 72)
    print("This draft has NOT been sent anywhere. Read it, remove anything you do not want to share,")
    print("then file it (you need a GitHub account):")
    print(f"\n  {report.url}\n")
    if report.truncated:
        print(f"The link carries a shortened body; paste the full report from {report.saved_to}.")
    elif report.saved_to:
        print(f"The report is also saved at {report.saved_to}.")
    if report.screenshots:
        print(f"Screenshots ({len(report.screenshots)}) are in {directory}. They show your manuscript, so attach one only if you are happy to.")
    if args.open:
        import webbrowser

        webbrowser.open(report.url)
    return 0


def _cmd_install_skills(args: argparse.Namespace) -> int:
    """Install, list, or remove the agent skills that ship with paperpush."""
    from . import skills as skills_mod

    shipped = skills_mod.available()
    if not shipped:
        print("error: this installation has no packaged skills; get them from " "https://github.com/pachterlab/paperpush/tree/main/skills", file=sys.stderr)
        return 1
    try:
        chosen = skills_mod.select(shipped, args.names, include_contributor=args.all or args.uninstall or args.list)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    directory = skills_mod.target_dir(args.agent, project=args.project, dest=args.dest)

    if args.list:
        for skill in chosen:
            state = "installed" if (directory / skill.name / "SKILL.md").is_file() else "not installed"
            kind = " (contributor; needs a source checkout)" if skill.contributor else ""
            print(f"{skill.name}{kind} [{state}]")
            if skill.description:
                print(textwrap.fill(skill.description, width=88, initial_indent="    ", subsequent_indent="    ", break_on_hyphens=False))
        print(f"\nSkills directory: {directory}")
        return 0

    if args.uninstall:
        results = skills_mod.uninstall(chosen, directory)
        for skill, outcome in results:
            if outcome == "removed":
                print(f"removed {skill.name}")
            elif outcome == "kept":
                print(f"kept {skill.name}: {directory / skill.name} was not installed by this command")
        if not any(o == "removed" for _, o in results):
            print(f"No paperpush skills to remove in {directory}.")
        return 0

    try:
        results = skills_mod.install(chosen, directory, overwrite=args.overwrite)
    except skills_mod.SkillsDirError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for skill, outcome in results:
        if outcome == "skipped":
            print(f"skipped {skill.name}: {directory / skill.name} already exists and was not installed by this command (--overwrite replaces it)")
        else:
            print(f"{outcome} {skill.name}")
    print(f"Skills directory: {directory}")
    if not args.all and not args.names:
        left_out = [s.name for s in shipped if s.contributor]
        if left_out:
            print(f"Contributor skills not installed ({', '.join(left_out)}); add --all if you work on paperpush itself.")
    if any(o in ("installed", "updated") for _, o in results):
        print("Start a new agent session to load them.")
    return 1 if any(o == "skipped" for _, o in results) else 0


def _cmd_update_venues(args: argparse.Namespace) -> int:
    """Fetch the published venue data now, or clear the cached copy.

    The data is otherwise refreshed on its own at most once a day; this is for
    picking up a fix right away, and for seeing which copy is in use.
    """
    from .database import reload

    if args.clear:
        venue_data.clear_cache()
        print(f"Removed the cached venue data; using the data {venue_data.bundled_source().describe()}.")
        return 0

    if not venue_data.uses_published():
        print("note: published venue data is not used here (PAPERPUSH_VENUE_DATA is set); fetching it into the cache anyway.", file=sys.stderr)
    try:
        result = venue_data.refresh(force=True)
    except Exception as exc:
        print(f"error: could not fetch the venue data from {venue_data.data_url()}: {exc}", file=sys.stderr)
        return 1
    reload()
    print(result.message if result.status != "incompatible" else f"warning: {result.message}")
    source = venue_data.active_source()
    print(f"In use: {source.describe()}")
    if source.kind != "bundled":
        print(f"Files: {source.root}")
    return 0


@_validate
def _cmd_add_venue(args: argparse.Namespace) -> int:
    """Write a venue file to fill in (``--template``), or merge a filled one into the databases."""
    from . import venuefile

    if args.template:
        slug = (args.file or "").strip()
        if slug.endswith(".txt"):
            print(f"error: with --template, give the new venue's slug (e.g. 'my_journal'), not a file name; use -o {slug} to name the file", file=sys.stderr)
            return 2
        if slug and not venuefile.SLUG_RE.match(slug):
            print(f"error: {slug!r} is not a valid slug: use lowercase letters, digits and underscores", file=sys.stderr)
            return 2
        out = args.output or f"{slug or args.from_slug or 'venue'}.txt"
        try:
            text = venuefile.template(slug, from_slug=args.from_slug, filename=Path(out).name if out != "-" else "VENUE.txt")
        except KeyError:
            print(f"error: {unknown_venue_message(args.from_slug)}", file=sys.stderr)
            print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
            return 2
        if out == "-":
            sys.stdout.write(text)
            return 0
        path = Path(out)
        if path.exists() and not args.overwrite:
            print(f"error: {path} already exists (use --overwrite to replace it)", file=sys.stderr)
            return 1
        path.write_text(text, encoding="utf-8")
        what = f"{args.from_slug}'s current entries" if args.from_slug else "the fields most portals share"
        print(f"Wrote {path}, starting from {what}.")
        print("Fill it in from the venue's submission portal and author guidelines (by hand, or ask an AI agent),")
        print(f"then run:  paperpush add-venue {path}" + (" --overwrite" if args.from_slug and (not slug or slug == args.from_slug) else ""))
        return 0

    if not args.file:
        print("error: give a venue file to add, or --template to write one", file=sys.stderr)
        return 2
    path = Path(args.file)
    try:
        doc = venuefile.load(path)
    except OSError as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        return 1
    except venuefile.VenueFileError as exc:
        print(f"error: {path} cannot be read:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  {path.name}: {problem}", file=sys.stderr)
        return 1

    # Absolute, so the PAPERPUSH_VENUE_DATA hint below works from any directory.
    data_dir = Path(args.data_dir).expanduser().absolute() if args.data_dir else None
    result = venuefile.check(doc, force=args.overwrite, data_dir=data_dir)
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if result.errors:
        print(f"error: {path} does not describe a venue paperpush can load:", file=sys.stderr)
        for error in result.errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(json.dumps(venuefile.doc_to_json(doc), indent=2, ensure_ascii=False))
        print(f"\n(dry run) {path} is valid; nothing written.", file=sys.stderr)
        return 0

    try:
        merged = venuefile.merge(doc, data_dir=data_dir, force=args.overwrite)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    where = venuefile.database_paths(data_dir)["venues"].parent
    for name in merged.written:
        print(f"Added {doc.slug} to {where / name}")
    for name in merged.replaced:
        print(f"Replaced {doc.slug} in {where / name}")
    for name in merged.kept:
        print(f"Kept {doc.slug}'s existing entry in {where / name} (the file leaves that part out)")

    print("\nNext:")
    print(f"  paperpush subfile {doc.slug}          # the .sub for the new venue")
    if doc.requirements is not None:
        print(f"  paperpush requirements {doc.slug}     # the guideline rules as validate reads them")
    if data_dir:
        print(f"  Use it with PAPERPUSH_VENUE_DATA={data_dir} (otherwise paperpush reads its own copy).")
    elif venue_data._in_source_checkout():
        print("  python scripts/gen_subfile_templates.py && python tests/sample_subfiles.py && python scripts/gen_readme_venues.py")
        if doc.form is not None and doc.requirements is not None:
            print(f"  python scripts/check_venue_consistency.py {doc.slug}")
        if doc.form is not None:
            print(f"  To submit: add a runner at paperpush/venues/<portal>/{doc.slug}.py (see CONTRIBUTING.md)")
        if venue_data.uses_published():
            print("  Set PAPERPUSH_VENUE_DATA=bundled while you work on it, so the published venue data does not override your entries.")
    else:
        print(f"  The entries are in the installed package ({where}); upgrading paperpush replaces them.")
        print(f"  To share the venue, open a pull request or issue with {path.name} at {__url__}")
        if venue_data.active_source().kind == "remote":
            print("  The published venue data in use does not have this venue yet: set PAPERPUSH_VENUE_DATA=bundled to use your entries.")
    return 0


@_validate
def _open_web(sub_path: Path, *, manuscript_dirs=(), action: str | None = None, colorblind: bool = False) -> int:
    """Open ``sub_path`` in the paperpush web page on this machine (``--web``) and serve it until Ctrl-C."""
    try:
        from .web.app import serve_local
    except ImportError:
        print("error: --web needs the web extra: pip install 'paperpush[web]'", file=sys.stderr)
        return 1
    return serve_local(Path(sub_path), manuscript_dirs=tuple(manuscript_dirs), action=action, **({"colorblind": True} if colorblind else {}))


# How long a preview server started by 'subfile'/'autofill' waits for a request
# before stopping by itself (an open page pings it every minute).
_PREVIEW_IDLE_SECONDS = 30 * 60


def _stdout_is_terminal() -> bool:
    return sys.stdout.isatty()


def _print_web_link(sub_path: Path, *, manuscript_dirs=(), blank_line: bool = False) -> None:
    """Print a localhost link that shows ``sub_path`` in the web page, served in the background.

    Starts ``paperpush web FILE`` as a detached process that stops once
    nobody has used the page for a while, so the command itself still returns
    at once. Skipped quietly when stdout is not a terminal (scripts, tests, the
    MCP server), when the web extra is not installed, or when
    ``PAPERPUSH_NO_WEB_LINK`` is set.
    """
    import importlib.util

    if os.environ.get("PAPERPUSH_NO_WEB_LINK") or not _stdout_is_terminal():
        return
    if blank_line:
        print()
    if importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("uvicorn") is None:
        print("  (pip install 'paperpush[web]' to get a link that shows it in your browser)")
        return
    import secrets
    import socket
    import subprocess  # nosec B404

    from .subfile import parse

    try:
        venue = parse(sub_path.read_text(encoding="utf-8")).venue or GENERAL_SLUG
    except (OSError, UnicodeDecodeError):
        return
    host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        port = sock.getsockname()[1]
    token = secrets.token_urlsafe(24)
    cmd = [sys.executable, "-m", "paperpush", "web", str(sub_path.resolve()), "--no-browser", "--port", str(port), "--idle-timeout", str(_PREVIEW_IDLE_SECONDS)]
    for d in manuscript_dirs:
        cmd += ["-p", str(Path(d).resolve())]
    try:
        subprocess.Popen(  # nosec B603
            cmd,
            env={**os.environ, "PAPERPUSH_WEB_TOKEN": token},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        logger.warning("could not start the preview server: %s", exc)
        return
    from .web.app import local_url

    url = local_url(host, port, token, venue)
    print(f"  View and edit it in your browser: {url}")
    print(f"  (served from this computer; edits save to {sub_path}; stops after {_PREVIEW_IDLE_SECONDS // 60} min unused)")


def _cmd_web(args: argparse.Namespace) -> int:
    """``paperpush web [FILE.sub.txt]``: serve the web page on this machine, optionally with a .sub open in it.

    Runs the page locally rather than pointing at the hosted site, so it opens
    at once (no cold start) and the .sub's files never leave this computer.
    """
    try:
        from .web.app import serve_app, serve_local
    except ImportError:
        print("error: 'paperpush web' needs the web extra: pip install 'paperpush[web]'", file=sys.stderr)
        return 1
    open_browser = not args.no_browser
    if not args.subfile:
        if args.paths:
            print("error: --path needs a .sub file to go with it", file=sys.stderr)
            return 2
        return serve_app(port=args.port, open_browser=open_browser)
    path = Path(args.subfile)
    if not path.is_file():
        print(f"error: {path} does not exist (create it with 'paperpush subfile VENUE --web')", file=sys.stderr)
        return 1
    from .subfile import parse

    try:
        venue = parse(path.read_text(encoding="utf-8")).venue
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        return 1
    if not venue:
        if not is_subfile_name(path):
            print(f"error: {path} has no '@venue:' line and is not named like a .sub file", file=sys.stderr)
            return 1
        venue = GENERAL_SLUG
    given = [Path(p).expanduser() for p in args.paths or ()]
    missing = [p for p in given if not p.exists()]
    if missing:
        print(f"error: no such file or directory: {', '.join(map(str, missing))}", file=sys.stderr)
        return 1
    # A file stands for the directory holding it: the pickers list directories.
    dirs = tuple(dict.fromkeys(p if p.is_dir() else p.parent for p in given))
    return serve_local(
        path,
        manuscript_dirs=dirs,
        port=args.port,
        open_browser=open_browser,
        token=os.environ.get("PAPERPUSH_WEB_TOKEN") or None,
        idle_timeout=args.idle_timeout,
    )


# Columns of the `paperpush pick-venue` table, in display order: the names its
# --columns and --hide-columns take. A column left empty by every row is hidden.
_PICK_COLUMNS = ("rank", "venue", "type", "keywords", "fit", "works", "citedness", "h_index", "core", "ccf", "deadline", "format", "limit", "archival", "size", "access", "paperpush", "link", "reason")


def _print_pick_table(rows, columns: list[str] | None = None) -> None:
    """The pick-venue shortlist as a table (``rows``: :class:`~paperpush.venue_select.VenueRow`)."""
    from rich.console import Console
    from rich.table import Table

    def yes_no(value: str) -> str:
        return {"yes": "yes", "no": "no"}.get(value, "")

    specs = {
        "rank": ("#", dict(justify="right", no_wrap=True, style="dim"), lambda i, r: str(i)),
        "venue": ("Venue", dict(min_width=18, ratio=2), lambda i, r: r.name + (f"\n[dim]{r.publisher}[/dim]" if r.publisher and r.venue_type != "conference" else "")),
        "type": ("Type", dict(no_wrap=True), lambda i, r: _TYPE_LABELS.get(r.venue_type, r.venue_type.capitalize())),
        "keywords": ("Keywords", dict(ratio=1, min_width=8), lambda i, r: ", ".join(r.keywords[:3])),
        "fit": ("Fit", dict(justify="right", no_wrap=True), lambda i, r: "" if r.score is None else f"{r.score}" + ("*" if r.basis == "subject" else "")),
        "works": ("Similar", dict(justify="right", no_wrap=True), lambda i, r: "" if r.similar_works is None else str(r.similar_works)),
        "citedness": ("2-yr cit.", dict(justify="right", no_wrap=True), lambda i, r: _fmt_citedness(r.mean_citedness_2yr)),
        "h_index": ("h-index", dict(justify="right", no_wrap=True), lambda i, r: "" if r.h_index is None else str(r.h_index)),
        "core": ("CORE", dict(no_wrap=True), lambda i, r: r.core_rank),
        "ccf": ("CCF", dict(no_wrap=True), lambda i, r: r.ccf_rank),
        "deadline": ("Next deadline", dict(min_width=12), lambda i, r: r.deadlines.replace(", ", "\n")),
        "format": ("Submit", dict(no_wrap=True), lambda i, r: r.format),
        "limit": ("Limit", dict(min_width=8), lambda i, r: r.limit),
        "archival": ("Archival", dict(justify="center", no_wrap=True), lambda i, r: yes_no(r.archival)),
        "size": ("Size", dict(no_wrap=True), lambda i, r: r.size),
        "access": ("Access", dict(), lambda i, r: r.access),
        "paperpush": ("paperpush", dict(style="cyan"), lambda i, r: f"{r.slug}\n[dim]{r.support}[/dim]" if r.slug else ""),
        "link": ("Link", dict(style="dim", overflow="fold", ratio=1, min_width=8), lambda i, r: r.link),
        "reason": ("Why", dict(ratio=2, min_width=16), lambda i, r: r.reason),
    }
    wanted = list(columns or _PICK_COLUMNS)
    cells = {name: [specs[name][2](i, r) for i, r in enumerate(rows, 1)] for name in wanted}
    # Hide what no row has (a journals-only list has no deadlines), unless asked for by name.
    shown = [n for n in wanted if columns or (any(cells[n]) and (n != "reason" or any(r.basis == "ai" for r in rows)))]
    table = Table(box=None, header_style="bold", pad_edge=False)
    for name in shown:
        table.add_column(specs[name][0], **specs[name][1])
    for i in range(len(rows)):
        table.add_row(*(cells[name][i] for name in shown))
    console = Console()
    if not console.is_terminal:
        console = Console(width=max(console.width, 250))
    console.print(table)
    notes = []
    if "fit" in shown:
        bases = {r.basis for r in rows if r.score is not None}
        if "similar works" in bases:
            text = "Fit: how closely the venue's recent papers match (OpenAlex similar works; the best journal or conference is 100)" + ("; * = a conference matched on its subjects alone (at most 60)" if "subject" in bases else "")
        elif "subject" in bases:
            text = "Fit: how well the venue's subjects match the manuscript's (best = 100; * = a conference matched on its subjects, at most 60)"
        else:
            text = "Fit: how well the venue's paperpush subject keywords (and name) match the input (best = 100)"
        notes.append(text + ". It is not a measure of impact or of the chance of acceptance.")
    if "citedness" in shown:
        notes.append("2-yr cit.: OpenAlex's 2-year mean citations per work, an open counterpart of the Journal Impact Factor (not the Clarivate figure); not comparable across fields.")
    if "core" in shown or "ccf" in shown:
        notes.append("CORE / CCF: the CORE (portal.core.edu.au) and China Computer Federation rankings of computer-science conferences.")
    if "deadline" in shown:
        notes.append("Next deadline: from conference-agent and ccfddl; ~ (est.) marks last cycle's dates moved forward a year. Check the conference's site.")
    if "archival" in shown:
        notes.append("Archival: whether the conference publishes full papers in proceedings that count as publication; a non-archival meeting (abstract, poster, talk) leaves the work free for a journal.")
    for note in notes:
        console.print(note, highlight=False, soft_wrap=True, style="dim")


@_validate
def _cmd_pick_venue(args: argparse.Namespace) -> int:
    from .autofill import AutofillApiError
    from .openalex import OpenAlexError
    from .venue_select import VENUE_TYPE_CHOICES, archival_venue_types, find_journals, pick_venues, rank_via_api, rows_from_hits, select, shortlist

    try:
        columns = None
        if args.columns is not None or args.hide_columns is not None:
            columns = _select_columns(
                _parse_columns(args.columns, "--columns", _PICK_COLUMNS) if args.columns is not None else None,
                _parse_columns(args.hide_columns, "--hide-columns", _PICK_COLUMNS) if args.hide_columns is not None else None,
                _PICK_COLUMNS,
            )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    positional = list(args.keywords_pos or [])
    manuscript = args.manuscript
    # A single argument naming an existing file is the manuscript, not a keyword.
    if not manuscript and len(positional) == 1 and Path(positional[0]).expanduser().is_file():
        manuscript, positional = str(Path(positional[0]).expanduser()), []
    # Positional words form phrases; commas separate keywords ("single cell, T cell exhaustion").
    keywords = ([" ".join(positional)] if positional else []) + list(args.keywords or [])
    name = args.venue_name or ""
    types = tuple(args.types or ()) or VENUE_TYPE_CHOICES[args.venue_type]
    archival = args.archival
    try:
        types = archival_venue_types(archival, types)
    except ValueError as exc:
        print(f"error: --archival non-archival: {exc}", file=sys.stderr)
        return 2
    if not (keywords or args.title or args.abstract or manuscript or name or args.types or args.portal or args.venue_type != "all" or archival == "non-archival"):
        print("error: pick-venue needs keywords, --title, --abstract, --manuscript, --venue-name, --venue-type, or --portal", file=sys.stderr)
        print("Run 'paperpush pick-venue --help' for usage.", file=sys.stderr)
        return 2

    try:
        selection = select(keywords=keywords, title=args.title or "", abstract=args.abstract or "", manuscript=manuscript, name=name, venue_types=types, portals=tuple(args.portal or ()))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    mq = selection.manuscript
    if mq is not None and mq.is_empty():
        print(f"error: found no title, abstract, or text to go on in {mq.source}", file=sys.stderr)
        return 1

    # Any journal or conference, from OpenAlex: the default for manuscript input.
    # A venue-name search, a portal filter, and --ai are about the supported venues only.
    journals = None
    openalex_error = ""
    beyond_supported = mq is not None and not args.paperpush_supported_only and not args.ai and not args.portal
    if beyond_supported:
        try:
            journals = find_journals(mq, venue_types=types)
        except (OpenAlexError, ValueError) as exc:
            openalex_error = str(exc)
        if journals is not None and not journals.hits:
            openalex_error = "OpenAlex found no venues publishing similar work"
        if openalex_error:
            print(f"note: {openalex_error}; ranking only the venues paperpush supports" + (" and conferences matched on subject." if "conference" in (types or ("conference",)) else "."), file=sys.stderr)

    # Conference rankings, deadlines, and formats: loaded only when conferences can show up.
    catalog = None
    wants_conferences = not types or "conference" in types
    if wants_conferences and (beyond_supported or any(h.venue.venue_type == "conference" for h in selection.hits)):
        from .conferences import load_catalog

        catalog = load_catalog()
        for feed, error in catalog.errors.items():
            print(f"note: conference data from {feed} is unavailable ({error}).", file=sys.stderr)

    ranking = None
    candidates = []
    if args.ai:
        if mq is None:
            print("error: --ai needs something to judge: keywords, --title, --abstract, or --manuscript", file=sys.stderr)
            return 2
        candidates = [h.venue for h in pick_venues("", venue_types=types, portals=tuple(args.portal or ()))]
        limit = len(candidates) if args.all else max(args.limit, 1)
        try:
            ranking = rank_via_api(mq, candidates, limit=limit, provider=args.provider, model=args.model)
        except AutofillApiError as exc:
            print(f"error: --ai: {exc}", file=sys.stderr)
            return 1

    # The table: OpenAlex's venues, else paperpush's ranking (or the --ai one);
    # plus, for a manuscript, conferences matched on subject.
    if ranking is not None:
        by_slug = {h.venue.slug: h for h in pick_venues("", venues=candidates)}
        rows = rows_from_hits([by_slug[p.slug] for p in ranking.picks if p.slug in by_slug], catalog, reasons={p.slug: f"{p.fit}: {p.reason}" for p in ranking.picks}, basis="ai")
    else:
        rows = shortlist(selection, journals, catalog, venue_types=types, archival=archival, subject_conferences=beyond_supported)
    shown = rows if args.all else rows[: max(args.limit, 0)]

    if args.json:
        data = selection.to_dict(limit=None if args.all else args.limit)
        data["ai"] = ranking.to_dict() if ranking else None
        from .database import VENUE_KEYWORDS

        data["subject_vocabulary"] = [k for k in VENUE_KEYWORDS if k != "general"]
        if journals is not None and journals.hits:
            data["openalex"] = journals.to_dict(limit=None if args.all else args.limit)
        else:
            data["openalex"] = {"error": openalex_error} if beyond_supported else None
        data["venues"] = [r.to_dict() for r in shown]
        data["total_venues"] = len(rows)
        data["venue_type"] = args.venue_type if not args.types else list(args.types)
        data["archival"] = archival
        data["conference_data"] = None if catalog is None else {"errors": dict(catalog.errors)}
        json.dump(data, sys.stdout, indent=2)
        print()
        return 0 if (rows or selection.hits or (ranking and ranking.picks)) else 1

    if mq is not None and mq.source not in ("query", "options"):
        found = [part for part, value in (("title", mq.title), ("abstract", mq.abstract), ("keywords", mq.keywords)) if value]
        if found:
            print(f"Read the {' and '.join(found) if len(found) < 3 else 'title, abstract, and keywords'} from {mq.source}.")
        else:
            print(f"No title or abstract found in {mq.source}; used the start of its text.")
        if mq.title:
            print(f"  Title: {mq.title}")

    if ranking is not None:
        if ranking.subjects:
            print(f"Subjects ({ranking.model}): {', '.join(ranking.subjects)}")
        if not ranking.picks:
            print("error: the model picked no venues", file=sys.stderr)
            return 1
    elif journals is not None and journals.hits:
        kinds = {"journal": "Journals", "conference": "Conferences"}.get(types[0], "Venues") if len(types) == 1 else "Venues"
        print(f"{kinds} publishing similar work (OpenAlex: {journals.works} similar works since {journals.since_year}):")
    else:
        if selection.inferred:
            print("Subjects inferred: " + ", ".join(f"{s.subject} ({', '.join(s.terms[:3])})" for s in selection.inferred))
        elif mq is not None and not selection.subjects and not name and not rows:
            print(f"error: could not tell the subject; add --keywords with one or more venue subjects ({', '.join(k for k in _venue_keywords() if k != 'general')}) or use --ai", file=sys.stderr)
            return 1

    if not rows:
        # Reaching here with no rows means the input matched nothing -- an
        # unusable answer for both humans and agents, hence a failing exit code
        # rather than an empty list.
        what = f" the venue name {name!r}" if name and mq is None else " the given input"
        print(f"error: no venues matched{what}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 1

    _print_pick_table(shown, columns)
    if not args.all and len(rows) > len(shown):
        print(f"({len(rows) - len(shown)} more: raise -n or add --all)")
    if wants_conferences and beyond_supported and archival == "archival":
        print("Non-archival conferences (abstract and poster meetings) are left out; --non-archival lists only those, --archival all lists both.")

    # The subfile hint names the best supported venue, even when --limit hides it.
    supported = [r for r in rows if r.slug]
    if supported:
        print(f"\nUse 'paperpush subfile {supported[0].slug}' to create the submission template for {supported[0].name}, the best match paperpush supports.")
    elif selection.hits:
        print(f"\npaperpush supports none of these; the closest supported venue is {selection.hits[0].venue.slug} (rank only supported venues with --paperpush-supported-only).")
    if journals is not None and journals.hits:
        print("For a venue paperpush does not support, 'paperpush validate --manuscript FILE' runs the general checks.")
    elif mq is not None and ranking is None:
        print("This matched words against each venue's subject keywords; add --ai for an LLM's ranking with reasons.")
    return 0


@_validate
def _cmd_find_reviewers(args: argparse.Namespace) -> int:
    from .openalex import OpenAlexError
    from .reviewer_finder import COAUTHOR_YEARS, find_reviewers, format_reviewers, gather_inputs, write_to_subfile

    try:
        got = gather_inputs(args.input, manuscript=args.manuscript, title=args.title or "", abstract=args.abstract or "", keywords=args.keywords or [], authors=args.author or [], exclude=args.exclude or [])
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if got.is_empty():
        print("error: find-reviewers needs a .sub, a manuscript, --title, --abstract, or --keywords", file=sys.stderr)
        print("Run 'paperpush find-reviewers --help' for usage.", file=sys.stderr)
        return 2
    if args.write and got.sub_path is None:
        print("error: --write needs a .sub file to write the reviewers into", file=sys.stderr)
        return 2
    title, abstract, keywords, authors, exclude, sub_path, venue, source = got.title, got.abstract, got.keywords, got.authors, got.exclude, got.sub_path, got.venue, got.source or "options"

    try:
        search = find_reviewers(title, abstract, keywords, authors=authors, exclude=exclude, limit=max(args.limit, 1), years=args.years)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OpenAlexError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        json.dump(search.to_dict(), sys.stdout, indent=2)
        print()
    else:
        if source != "options":
            print(f"Read the manuscript from {source}." + (f"\n  Title: {title}" if title else ""))
        if authors:
            print(f"Screened out the {len(authors)} manuscript author(s), their co-authors since {search.since_year + args.years - COAUTHOR_YEARS}, and colleagues at their institutions ({len(search.authors_found)} of {len(authors)} found in OpenAlex).")
        if not search.candidates:
            print("error: found no reviewers without a conflict among the authors of similar work", file=sys.stderr)
            return 1
        print(f"Suggested reviewers (OpenAlex: {search.works} similar works since {search.since_year}):")
        for line in format_reviewers(search):
            print(line)
        if search.excluded:
            shown = "; ".join(f"{e.name} ({e.reason})" for e in search.excluded[:5])
            more = f", and {len(search.excluded) - 5} more (see --json)" if len(search.excluded) > 5 else ""
            print(f"\nLeft out: {shown}{more}.")
        for note in search.notes:
            print(f"Note: {note}")
        print("Check each suggestion yourself: names and affiliations in OpenAlex are not always clean, and a conflict it does not record (a close colleague, a competitor) is not screened out.")

    if args.write and search.candidates:
        text = sub_path.read_text(encoding="utf-8")
        try:
            new_text, added = write_to_subfile(text, venue, search.candidates)
        except ValueError as exc:
            print(f"error: --write: {exc}", file=sys.stderr)
            return 1
        if added:
            sub_path.write_text(new_text, encoding="utf-8")
        print(f"Added {added} reviewer(s) to {sub_path}; fill in their e-mail addresses before validating.", file=sys.stderr if args.json else sys.stdout)
    return 0 if search.candidates else 1


def _venue_keywords() -> tuple[str, ...]:
    from .database import VENUE_KEYWORDS

    return VENUE_KEYWORDS


def _cmd_subfile(args: argparse.Namespace) -> int:
    logger.debug("subfile: requested venue %r, output=%r, fill_defaults=%s, " "overwrite=%s, venue_order=%s", args.venue, args.output, args.fill_defaults, args.overwrite, getattr(args, "venue_order", False))
    try:
        venue = get_venue(args.venue)
    except KeyError:
        logger.warning("subfile: unknown venue %r", args.venue)
        print(f"error: {unknown_venue_message(args.venue)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    if args.output:
        target = with_subfile_suffix(args.output)
    else:
        target = Path(default_filename(venue))
    try:
        path = write_template(
            venue,
            path=target,
            fill_defaults=args.fill_defaults,
            overwrite=args.overwrite,
            venue_order=getattr(args, "venue_order", False),
        )
    except FileExistsError:
        if getattr(args, "web", False):
            # Nothing to create: open the existing file instead.
            print(f"{target} already exists; opening it (use --overwrite to start from a fresh template).")
            return _open_web(target)
        logger.info("subfile: refusing to overwrite existing %s", target)
        print(f"error: {target} already exists (use --overwrite to replace it)", file=sys.stderr)
        return 1

    required = sum(1 for f in venue.fields if f.required)
    logger.info("subfile: wrote template %s for %s (%d fields, %d required)", path, venue.slug, len(venue.fields), required)
    print(f"Created {path} for {venue.slug}.")
    note = partial_form_note(venue)
    if note:
        print(f"  Note: {note}")
    if getattr(args, "web", False):
        print(f"  {len(venue.fields)} fields ({required} required).")
        return _open_web(Path(path))
    print(f"  {len(venue.fields)} fields ({required} required). " "Open it in your editor and fill in the values.")
    _print_web_link(Path(path))
    return 0


def _login_args(venue_slug: str) -> argparse.Namespace:
    """Build the default ``login`` arguments for an interactive sign-in.

    Used by ``submit`` to drive ``_cmd_login`` directly when no credentials are
    stored: a plain username/password login (prompting as needed), with the
    ORCID, status, logout, and ``--into`` paths left off. An author who wants to
    sign in through ORCID runs ``paperpush login --orcid <venue>`` first; submit
    then finds that credential stored and never reaches here.
    """
    return argparse.Namespace(
        venue=venue_slug,
        username=None,
        password=None,
        confirm_password=False,
        orcid=False,
        github=False,
        orcid_id=None,
        into=None,
        status=False,
        logout=False,
        list=False,
        # submit drives its own browser sign-in next, so don't open a second
        # verification browser here.
        no_verify=True,
        verify_headless=False,
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )


def _describe_identity(cred) -> str:
    """One-line description of who a stored credential signs in as.

    Spells out the sign-in method for an ORCID credential (and the iD versus the
    registered email, since either may have been given), so ``--list`` and
    ``--status`` read the same way.
    """
    if cred.method == "github":
        return f"GitHub account {cred.username}"
    if cred.method != "orcid":
        provider = getattr(cred, "provider", "")
        return f"{cred.username} ({provider} account)" if provider else cred.username
    who = f"ORCID iD {cred.orcid}" if cred.orcid else f"ORCID account {cred.username}"
    return f"{who} ({cred.display_name})" if cred.display_name else who


def _list_logins() -> int:
    """Print every venue with stored credentials, and who they belong to."""
    creds = credentials.list_credentials()
    if not creds:
        print("Not logged in to any venues.")
        return 0
    from . import venues

    print("Logged in to:")
    for cred in creds:
        who = _describe_identity(cred)
        # A venue that submits through this one's portal shares this single
        # login, so list each sibling on its own line as if separately logged
        # in -- the credential is stored once under the base slug, but the user
        # thinks in terms of the journal they submit to.
        for slug in [cred.venue, *venues.submission_aliases(cred.venue)]:
            print(f"  {slug}: {who}")
    return 0


def _check_login(venue, args: argparse.Namespace) -> int:
    """Re-verify the stored credential for ``venue`` against its real sign-in.

    ``--status`` only says a credential is stored; this signs in with it, so a
    password changed since ``paperpush login`` is caught before ``submit``. Runs
    headless (no window, no prompt) so an agent can call it unattended -- which
    means a CAPTCHA or two-factor step cannot be completed and reads as a failure.

    Exit codes: 0 sign-in works (or the venue cannot be checked automatically --
    a note says so), 1 nothing stored or the sign-in failed.
    """
    from .venues.login import LoginVerificationError, verify_login

    cred = credentials.get_credential(venue.slug)
    if cred is None:
        print(f"Not logged in to {venue.slug}. Run 'paperpush login {venue.slug}' first.")
        return 1

    who = _describe_identity(cred)
    print(f"Checking the stored {venue.slug} login ({who}) by signing in…")
    try:
        verify_login(
            venue.slug,
            cred.username,
            cred.password,
            method=cred.method,
            provider=getattr(cred, "provider", ""),
            headless=True,
            timeout=getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS),
        )
    except NotImplementedError as exc:
        logger.warning("login --check: cannot drive %s sign-in for %s: %s", cred.method, venue.slug, exc)
        print(f"Credentials are stored for {venue.slug}, but they could not be checked: {exc}")
        return 0
    except LoginVerificationError as exc:
        reason = str(exc)
        if "no automated sign-in" in reason:
            logger.info("login --check: %s cannot be checked automatically: %s", venue.slug, reason)
            print(f"Credentials are stored for {venue.slug}, but they could not be checked: {reason}")
            return 0
        logger.warning("login --check: stored credentials for %s failed: %s", venue.slug, reason)
        print(f"error: the stored {venue.slug} login did not work: {reason}", file=sys.stderr)
        print(
            f"Run 'paperpush login {venue.slug}' to sign in again (it opens a browser, " "so a CAPTCHA or two-factor prompt can be completed by hand).",
            file=sys.stderr,
        )
        return 1
    print(f"Sign-in confirmed: the stored {venue.slug} login works.")
    return 0


@_validate
def _cmd_login(args: argparse.Namespace) -> int:
    if getattr(args, "list", False):
        return _list_logins()

    if not args.venue:
        print("error: a venue is required (or use --list)", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    logger.debug("login: venue=%r orcid=%s status=%s logout=%s", args.venue, bool(args.orcid or args.orcid_id), args.status, args.logout)
    try:
        venue = get_venue(args.venue)
    except KeyError:
        logger.warning("login: unknown venue %r", args.venue)
        print(f"error: {unknown_venue_message(args.venue)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    # A venue that submits through another's portal (e.g. the AAAS family)
    # shares that base venue's account, so its credentials live under the base
    # slug. Redirect to the base so storage, status, and logout all act on the one
    # shared login. (Schema inheritance is separate -- see submission_base.)
    from . import venues

    if not venue.has_form:
        print(_validate_only_message(venue))
        return 0

    sub_base = venues.submission_base(venue.slug)
    if sub_base != venue.slug:
        print(f"{venue.slug} shares the {sub_base} sign-in; storing under '{sub_base}'.")
        venue = get_venue(sub_base)

    if not venues.login_required(venue.slug):
        print(f"{venue.slug} does not require login; submissions start directly in its portal.")
        return 0

    if args.logout:
        if credentials.delete_credential(venue.slug):
            logger.info("login: removed stored credentials for %s", venue.slug)
            print(f"Removed stored credentials for {venue.slug}.")
        else:
            logger.info("login: no stored credentials to remove for %s", venue.slug)
            print(f"No stored credentials for {venue.slug}.")
        return 0

    if args.status:
        cred = credentials.get_credential(venue.slug)
        if cred is None:
            print(f"Not logged in to {venue.slug}.")
            return 1
        location = credentials.credential_location(venue.slug)
        store = "OS keyring" if location == "keyring" else "config file"
        who = _describe_identity(cred)
        if cred.method != "password":
            print(f"Logged in to {venue.slug} via {who} (stored in {store}).")
        else:
            print(f"Logged in to {venue.slug} as {who} (stored in {store}).")
        return 0

    if getattr(args, "check", False):
        return _check_login(venue, args)

    github = getattr(args, "github", False)
    if github and (args.orcid or args.orcid_id):
        print("error: choose either --github or --orcid, not both", file=sys.stderr)
        return 2
    if github:
        impl = venues.try_get_venue_impl(venue.slug)
        if impl is None or not impl.supports_github_login:
            print(f"error: GitHub sign-in is not implemented for {venue.slug}", file=sys.stderr)
            return 2

    # --provider picks one of several identity providers on a sign-in page that
    # offers them (NCBI's gateway for sra/geo). Stored with the credential so
    # submit and --check sign in the same way.
    provider = (getattr(args, "provider", None) or "").strip().casefold()
    if provider:
        if github or args.orcid or args.orcid_id:
            print("error: --provider cannot be combined with --orcid or --github", file=sys.stderr)
            return 2
        impl = venues.try_get_venue_impl(venue.slug)
        offered = impl.login_providers if impl is not None else ()
        if not offered:
            print(f"error: {venue.slug} has a single sign-in form; --provider applies to venues with several identity providers (e.g. sra, geo)", file=sys.stderr)
            return 2
        if provider not in offered:
            print(f"error: {venue.slug} does not offer the sign-in provider {provider!r}; choose from: {', '.join(offered)}", file=sys.stderr)
            return 2

    if getattr(args, "browser", False):
        if args.password:
            print("error: --browser collects the password on its own page; drop --password", file=sys.stderr)
            return 2
        if (args.orcid or args.orcid_id) and not venues.orcid_login_offered(venue.slug):
            print(f"error: {venue.slug} does not offer signing in with ORCID.", file=sys.stderr)
            return 2
        return _login_browser(venue, args, github=github, provider=provider)

    if args.orcid or args.orcid_id:
        # ORCID sign-in is a journal thing: the preprint servers and conference
        # portals have their own accounts and no ORCID button to click.
        if not venues.orcid_login_offered(venue.slug):
            logger.info("login: %s does not offer ORCID sign-in", venue.slug)
            print(f"error: {venue.slug} does not offer signing in with ORCID.", file=sys.stderr)
            print(f"Sign in with a {venue.slug} username and password instead: " f"'paperpush login {venue.slug}'.", file=sys.stderr)
            return 2
        return _login_orcid(venue, args)

    # Collect the username (flag, then env var, then prompt).
    username = args.username or os.environ.get("PAPERPUSH_USERNAME")
    if not username:
        try:
            username = input("GitHub username or email: " if github else f"{provider} username or email: " if provider else f"{venue.slug} username or email: ").strip()
        except EOFError:
            username = ""
            print(f"\nNo terminal to type into. Run 'paperpush login {venue.slug} --browser' to sign in on a page in your browser instead.", file=sys.stderr)
    if not username:
        print("error: a username is required", file=sys.stderr)
        return 1

    # Collect the password (flag, then env var, else prompt once -- twice with
    # --confirm-password). The flag is a convenience for non-interactive use;
    # warn because it exposes the password.
    password = args.password
    if password:
        print("warning: --password exposes the password as plain text in the " "process list and shell history", file=sys.stderr)
    else:
        password = os.environ.get("PAPERPUSH_PASSWORD")
    if not password:
        try:
            password = getpass.getpass("GitHub password: " if github else f"{provider} password: " if provider else "Password: ")
            if getattr(args, "confirm_password", False):
                confirm = getpass.getpass("Confirm password: ")
                if password != confirm:
                    print("error: passwords do not match", file=sys.stderr)
                    return 1
        except EOFError:
            print("error: no password provided", file=sys.stderr)
            return 1
    if not password:
        print("error: a password is required", file=sys.stderr)
        return 1

    # Verify the credentials against the venue's real sign-in before storing
    # them, so a typo is caught now rather than at submit time. --no-verify skips
    # this (and the browser launch it needs).
    if not getattr(args, "no_verify", False):
        from .venues.login import LoginVerificationError, verify_login

        print(f"Checking the credentials by signing in to {venue.slug}…")
        try:
            verify_login(venue.slug, username, password, headless=getattr(args, "verify_headless", False), timeout=getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS), provider=provider, **({"method": "github"} if github else {}))
        except (LoginVerificationError, NotImplementedError) as exc:
            logger.warning("login: verification failed for %s: %s", venue.slug, exc)
            print(f"error: sign-in check failed: {exc}", file=sys.stderr)
            impl = venues.try_get_venue_impl(venue.slug)
            if not provider and not github and impl is not None and impl.login_providers:
                print(f"If your {venue.slug} account signs in through another provider, re-run with --provider ({', '.join(impl.login_providers)}).", file=sys.stderr)
            print("Credentials were not stored. Re-run with --no-verify to store " "them without checking.", file=sys.stderr)
            return 1
        print("Sign-in confirmed.")

    used_keyring = credentials.save_credential(venue.slug, username, password, provider=provider, **({"method": "github"} if github else {}))
    logger.info("login: stored %s credentials for %s (keyring=%s)", "github" if github else "password", venue.slug, used_keyring)
    print(f"Stored credentials for {venue.slug} (user: {username}).")
    _print_store_location(used_keyring)
    if venue.submission_url:
        print(f"  Submission system: {venue.submission_url}")
    return 0


def _login_orcid(venue, args: argparse.Namespace) -> int:
    """Store an ORCID sign-in for a venue: the author's ORCID iD and password.

    The ORCID branch of :func:`_cmd_login`, and deliberately the same shape as
    the username/password one: collect a credential (an ORCID iD or registered
    email plus the ORCID password), check it against the venue's real sign-in --
    the same page, taken down its "Sign in with ORCID" path -- and store it. What
    differs is only which form the browser fills, so ``submit`` later signs in
    through ORCID rather than the venue's own account.

    With ``--into`` the author's public ORCID record is read afterwards and their
    ORCID (plus any blank email/affiliation) written into a .sub author block.
    That lookup is a convenience, not part of signing in: it never happens
    without the flag, and a failure there does not fail the login.
    """
    from . import orcid as orcid_mod

    # Collect the ORCID iD (flag, then env var, then prompt) -- the same order
    # the username/password path uses.
    orcid_id = args.orcid_id or os.environ.get("PAPERPUSH_ORCID_ID") or os.environ.get("PAPERPUSH_USERNAME")
    if not orcid_id:
        try:
            orcid_id = input("ORCID iD or email: ").strip()
        except EOFError:
            orcid_id = ""
    if not orcid_id:
        print("error: an ORCID iD is required", file=sys.stderr)
        return 1
    if not orcid_mod.is_valid_identity(orcid_id):
        print(f"error: '{orcid_id}' is not a valid ORCID iD or email address", file=sys.stderr)
        print("An ORCID iD looks like 0000-0002-1825-0097.", file=sys.stderr)
        return 1
    orcid_id = orcid_mod.normalize_identity(orcid_id)

    # And the ORCID password, on the same terms as the venue password: the flag
    # warns, the env var is silent, otherwise prompt once (twice with
    # --confirm-password).
    password = args.password
    if password:
        print("warning: --password exposes the password as plain text in the " "process list and shell history", file=sys.stderr)
    else:
        password = os.environ.get("PAPERPUSH_PASSWORD")
    if not password:
        try:
            password = getpass.getpass("ORCID password: ")
            if getattr(args, "confirm_password", False):
                confirm = getpass.getpass("Confirm ORCID password: ")
                if password != confirm:
                    print("error: passwords do not match", file=sys.stderr)
                    return 1
        except EOFError:
            print("error: no password provided", file=sys.stderr)
            return 1
    if not password:
        print("error: a password is required", file=sys.stderr)
        return 1

    # Verify against the venue's real sign-in before storing, exactly as the
    # username/password path does -- but down the ORCID branch of the same page.
    if not getattr(args, "no_verify", False):
        from .venues.login import LoginVerificationError, verify_login

        print(f"Checking the ORCID credentials by signing in to {venue.slug}…")
        try:
            verify_login(
                venue.slug,
                orcid_id,
                password,
                method="orcid",
                headless=getattr(args, "verify_headless", False),
                timeout=getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS),
            )
        except NotImplementedError as exc:
            # The venue offers ORCID sign-in but paperpush cannot drive it yet.
            # Storing the pair would only defer the failure to submit time.
            logger.warning("login --orcid: no automated ORCID sign-in for %s: %s", venue.slug, exc)
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except LoginVerificationError as exc:
            logger.warning("login --orcid: verification failed for %s: %s", venue.slug, exc)
            print(f"error: ORCID sign-in check failed: {exc}", file=sys.stderr)
            print("Credentials were not stored. Re-run with --no-verify to store " "them without checking.", file=sys.stderr)
            return 1
        print("Sign-in confirmed.")

    # --into reads the public record; do it before storing so the author's name
    # can be recorded alongside the credential.
    profile = None
    if args.into:
        if orcid_mod.is_valid_id(orcid_id):
            try:
                profile = orcid_mod.fetch_profile(orcid_id)
            except orcid_mod.OrcidError as exc:
                logger.warning("login --orcid: could not read public record for %s: %s", orcid_id, exc)
                print(f"warning: could not read the public ORCID record: {exc}", file=sys.stderr)
        else:
            print("warning: --into needs an ORCID iD (an email cannot be looked " "up in the public registry); skipping.", file=sys.stderr)

    used_keyring = credentials.save_orcid_credential(venue.slug, orcid_id, password, name=profile.name if profile else "")
    logger.info("login --orcid: stored ORCID login for %s (iD %s, keyring=%s)", venue.slug, orcid_id, used_keyring)

    who = orcid_id + (f" ({profile.name})" if profile and profile.name else "")
    print(f"Stored ORCID login for {venue.slug} (iD: {who}).")
    _print_store_location(used_keyring)
    if profile and profile.affiliation:
        print(f"  Affiliation: {profile.affiliation}")
    if venue.submission_url:
        print(f"  Submission system: {venue.submission_url}")

    if profile is not None:
        _populate_orcid_into(args.into, venue, profile)
    return 0


def _print_store_location(used_keyring: bool) -> None:
    """Say where a just-stored credential went (never what it is)."""
    if used_keyring:
        print("  Saved to the operating system secret store.")
    else:
        path = credentials.config_dir() / "credentials.json"
        print(f"  Saved to {path} (readable only by you).")
        print("  Note: no usable OS secret store was found, so this fallback " "file is not encrypted.")


def _login_browser(venue, args: argparse.Namespace, *, github: bool, provider: str) -> int:
    """``paperpush login <venue> --browser``: collect the credentials on a local page.

    For an author whose agent runs paperpush: the agent starts this command (it
    needs no terminal input), the author types the username and password into a
    page served on 127.0.0.1, and the password never appears in the agent's
    output or context. The credentials are checked against the venue's real
    sign-in and stored exactly as the terminal prompts would store them. See
    :mod:`paperpush.login_form`.

    The sign-in methods offered follow the flags: ``--orcid`` / ``--github`` /
    ``--provider`` fix one; otherwise the page offers every method the venue
    supports (venue account, ORCID, GitHub) and, for a venue with several
    identity providers, a list of them.
    """
    from . import login_form
    from . import orcid as orcid_mod
    from . import venues

    impl = venues.try_get_venue_impl(venue.slug)
    if github:
        methods: tuple[str, ...] = ("github",)
    elif args.orcid or args.orcid_id:
        methods = ("orcid",)
    elif provider:
        methods = ("password",)
    else:
        offered = ["password"]
        if venues.orcid_login_offered(venue.slug):
            offered.append("orcid")
        if impl is not None and impl.supports_github_login:
            offered.append("github")
        methods = tuple(offered)
    providers = tuple(impl.login_providers) if (impl is not None and impl.login_providers and not provider and "password" in methods) else ()
    verifying = not getattr(args, "no_verify", False)
    prefill = args.orcid_id if (args.orcid or args.orcid_id) else (args.username or os.environ.get("PAPERPUSH_USERNAME") or "")
    spec = login_form.LoginFormSpec(
        venue=venue.slug,
        venue_name=getattr(venue, "name", "") or venue.slug,
        methods=methods,
        providers=providers,
        provider=provider,
        username=prefill or "",
        submission_url=venue.submission_url or "",
        verifying=verifying,
    )
    stored: dict = {}
    timeout = getattr(args, "timeout", DEFAULT_TIMEOUT_SECONDS)

    def check(attempt: "login_form.Attempt") -> "login_form.AttemptResult":
        username = attempt.username
        chosen_provider = attempt.provider if attempt.method == "password" else ""
        if attempt.method == "orcid":
            if not orcid_mod.is_valid_identity(username):
                return login_form.AttemptResult(False, f"'{username}' is not an ORCID iD or email address (an iD looks like 0000-0002-1825-0097).")
            username = orcid_mod.normalize_identity(username)
        if verifying:
            from .venues.common import use_sign_in_watch
            from .venues.login import LoginVerificationError, verify_login

            print(f"Checking the {login_form.METHOD_LABELS.get(attempt.method, attempt.method)} credentials by signing in to {venue.slug}…", flush=True)
            try:
                # No terminal here: a CAPTCHA or two-factor step the script cannot
                # do is finished by the author in the verification window, which
                # is watched until it signs in (or the watch gives up).
                with use_sign_in_watch(None, timeout=10 * 60):
                    verify_login(
                        venue.slug,
                        username,
                        attempt.password,
                        method=attempt.method,
                        provider=chosen_provider,
                        headless=getattr(args, "verify_headless", False),
                        timeout=timeout,
                    )
            except NotImplementedError as exc:
                logger.warning("login --browser: no automated %s sign-in for %s: %s", attempt.method, venue.slug, exc)
                if len(methods) > 1:
                    return login_form.AttemptResult(False, f"{exc} Choose another sign-in method.")
                return login_form.AttemptResult(False, str(exc), final=True)
            except LoginVerificationError as exc:
                logger.warning("login --browser: verification failed for %s: %s", venue.slug, exc)
                return login_form.AttemptResult(False, f"The sign-in did not work: {exc}")
            except Exception as exc:  # noqa: BLE001 -- e.g. no display for a headed browser
                logger.warning("login --browser: could not run the sign-in check for %s: %s", venue.slug, exc)
                return login_form.AttemptResult(False, f"The sign-in check could not run: {exc}")
        profile = None
        if attempt.method == "orcid":
            if args.into and orcid_mod.is_valid_id(username):
                try:
                    profile = orcid_mod.fetch_profile(username)
                except orcid_mod.OrcidError as exc:
                    logger.warning("login --browser: could not read public record for %s: %s", username, exc)
            used = credentials.save_orcid_credential(venue.slug, username, attempt.password, name=profile.name if profile else "")
            who = f"ORCID iD {username}" if orcid_mod.is_valid_id(username) else f"ORCID account {username}"
        else:
            used = credentials.save_credential(venue.slug, username, attempt.password, provider=chosen_provider, **({"method": attempt.method} if attempt.method != "password" else {}))
            who = f"GitHub account {username}" if attempt.method == "github" else (f"{username} ({chosen_provider} account)" if chosen_provider else username)
        logger.info("login --browser: stored %s credentials for %s (keyring=%s)", attempt.method, venue.slug, used)
        stored.update(used_keyring=used, who=who, profile=profile)
        return login_form.AttemptResult(True, f"Saved your {venue.slug} login ({who}).")

    outcome = login_form.run_login_form(
        spec,
        check,
        port=getattr(args, "port", 0) or 0,
        open_browser=not getattr(args, "no_open", False),
        timeout=getattr(args, "form_timeout", login_form.DEFAULT_FORM_TIMEOUT_SECONDS),
    )
    if not outcome.ok:
        print(f"error: the login was not stored: {outcome.message}", file=sys.stderr)
        return 1
    print(f"Stored credentials for {venue.slug} ({stored['who']}).")
    _print_store_location(stored["used_keyring"])
    if venue.submission_url:
        print(f"  Submission system: {venue.submission_url}")
    if stored.get("profile") is not None and args.into:
        _populate_orcid_into(args.into, venue, stored["profile"])
    return 0


def _populate_orcid_into(sub_path: str, venue, profile) -> None:
    """Fill the authenticated author's ORCID details into a .sub author block."""
    from . import orcid as orcid_mod
    from .subfile import find_block, replace_block

    author_field = next((f for f in venue.fields if f.type == "authorlist"), None)
    if author_field is None:
        print(f"  Skipped --into: {venue.slug} has no author list field.")
        return

    path = Path(sub_path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"  warning: could not open {sub_path}: {exc}", file=sys.stderr)
        return

    block = find_block(text, author_field.id)
    if block is None:
        print(f"  warning: no '{author_field.id}' block found in {sub_path}.", file=sys.stderr)
        return

    new_block, matched = orcid_mod.fill_author_block(block, profile, author_field.fields)
    if matched is None:
        print(f"  warning: could not match an author line to ORCID iD " f"{profile.orcid_id} in {sub_path}.", file=sys.stderr)
        return
    if new_block == block:
        print(f"  {sub_path}: author '{matched}' already has these details.")
        return

    path.write_text(replace_block(text, author_field.id, new_block), encoding="utf-8")
    print(f"  Updated {sub_path}: filled ORCID details for author '{matched}'.")


def _report_validation(subfile, venue_def, subfile_path: str, *, network: bool = False, **flags) -> list:
    """Validate a loaded .sub before ``submit`` opens a browser, and print the findings.

    Prints warnings (advisory) and an error summary (blocking) to stderr, and
    returns the error :class:`~paperpush.validate.Issue` objects (empty when the
    file passes), so the caller decides what to do next.

    Runs what ``paperpush validate`` runs except the sensitive-data scan and,
    unless ``network`` is set, the link, reference, and OpenReview lookups:
    they are slow, report mostly warnings, and the author has usually just seen
    them from ``validate``. ``flags`` are those of :func:`_check_flags`.
    """
    from .validate import validate

    issues = validate(subfile, venue_def, check_sensitive=False, check_links=network, check_references=network, check_openreview=network, **flags)
    skipped = "the sensitive-data scan" if network else "the link, reference, and OpenReview lookups and the sensitive-data scan"
    print(f"note: submit skipped {skipped}; 'paperpush validate' runs them" + ("." if network else ", or add --enable-network-checks for the lookups."), file=sys.stderr)
    errors = [i for i in issues if i.is_error]
    likely = [i for i in issues if i.is_likely_error and not i.unchecked]
    similar = [i for i in issues if i.is_similarity and not i.unchecked]
    warnings = [i for i in issues if not i.is_error and not i.is_suggestion and i not in likely and i not in similar]
    suggestions = [i for i in issues if i.is_suggestion]
    for label, group in (("likely error", likely), ("similarity", similar), ("warning", warnings)):
        for issue in group:
            where = f"[{issue.field}] " if issue.field else ""
            print(f"{label}: {where}{issue.message}", file=sys.stderr)
    if likely:
        print(f"note: {len(likely)} likely error(s) above would each be serious if real; confirm them before the final submit.", file=sys.stderr)
    if suggestions:
        print(f"note: {len(suggestions)} suggestion(s) on style; 'paperpush validate --suggestions' lists them.", file=sys.stderr)
    if errors:
        logger.warning("validation failed for %s: %d error(s)", venue_def.slug, len(errors))
        print(f"\nerror: {len(errors)} problem(s) in {subfile_path} must be " "fixed before submitting:", file=sys.stderr)
        for issue in errors:
            where = f"[{issue.field}] " if issue.field else ""
            print(f"  - {where}{issue.message}", file=sys.stderr)
    return errors


# The checks, as listed at the end of 'paperpush validate --help'. Keep in step
# with docs/validation-checks.rst and "What it checks" in docs/commands/validate.rst.
_VALIDATE_CHECKS = """\
checks that run without AI:

  Bibliography
    Every reference is cited and every citation has a reference. BibTeX entries
    are complete and have unique keys, and self-citations stay within limits
    (at most 15, and at most 80% of references). Also reports the share of
    references more than 10 years old and the citation density.

  Figure and table citations
    Main, supplementary, and Extended Data figures and tables are first cited
    in order (a warning only where the venue requires citation order, else a
    suggestion), all are cited, and none is cited that is missing. Panels are
    cited in order too. Every figure and table has a caption, no two share a
    caption or number, and cross-references resolve (no "??").

  Submission and manuscript consistency
    The title, abstract, authors (names, order, emails, ORCIDs), keywords, and
    statements in the .sub match the manuscript word for word. Word, figure,
    and table counts stated on the title page match the manuscript.

  Cover letter
    The cover letter is addressed to the target venue and dated within the
    last 7 days.

  Additional manuscript details
    No placeholders, to-do notes, comments, or highlighting are left in the
    files, and Word files have no tracked changes or EndNote fields.
    Affiliation numbers are superscripted, and the reference list is
    alphabetical or follows first citation.

  Figures
    Resolution (dpi, with a line-art threshold), lettering size and typeface
    in vector figures, panel labels, color mode, maximum dimensions, placement
    (of tables too),
    legend length and location, and legibility with red-green color blindness.
    Reads the attached figure files, or the figures embedded in the manuscript
    when none are attached.

  Files
    Uploads exist, have accepted types and sizes, and fit the portal's combined
    size limit. The manuscript fits the portal's word and page limits.

  Submission form
    Required fields and confirmations, valid options, field types, the number
    of entries in list fields, word and character limits, URLs, and complete
    author lists and structured entries such as funding and reviewers.

  Abstract and front matter
    The abstract cites no references and has structured headings when the venue
    asks for them. Keywords are given, and the manuscript has a contact e-mail
    address.

  Venue guidelines
    File formats and sizes, word and page limits (overall and by section),
    title, abstract, and keyword limits, required sections and their order,
    required statements, title-page items, reference count and citation style,
    DOIs and preprints in the reference list, figure, table, and supplementary
    counts, the cover letter, disclosure of generative AI, and page layout
    against a compiled copy of the venue's template.

  Integrity and external sources
    Links are reachable, reference DOIs match the works they cite, references
    without a DOI match a registered work, no cited work is retracted, and
    references cite the journal article or latest preprint. Scans for secrets
    and private data, hidden text or prompts aimed at AI reviewers, anything
    identifying the authors (double-blind), and OpenReview profiles. Previews
    what arxiv_latex_cleaner would strip from LaTeX source, on a temporary copy.

  Page layout
    The venue's Word template or LaTeX class, page size, margins, body font and
    size, double spacing, line and page numbers, and the required English
    spelling variant.

  Prose
    A mechanical proofread: double spaces, doubled words ("the the"), spacing
    around punctuation, unbalanced brackets and quotes, common misspellings
    (codespell), repetitive word choice, numbers of 10 or more in digits,
    consistent abbreviations and heading capitalization, and acronyms spelled
    out at first use.

  Rigor and reproducibility
    Cell lines are authenticated, tested for mycoplasma, and not known to be
    misidentified. Blinding, randomization, sample size, exclusions, and sex
    are reported for animal and human studies. RRIDs resolve, test statistics
    agree with their p values (statcheck), and a clinical trial gives a
    registry ID. Code behind the analysis is linked, archived, licensed, and
    declares its environment, and GEO and BioProject accessions are public.

checks that require AI (--ai, or an agent via --ai-tasks / --ai-results; add
--ai-only to run just these):

  Whether every .sub field agrees with the manuscript in meaning, and whether
  each figure and panel shows what its legend and the text say. Lettering and
  panel labels in raster figures, and that their panels are cited; title-page
  items found only by reading; tables pasted as images; reference formatting
  in the venue's style; the template used, for a PDF or Word manuscript;
  spelling, grammar, and tense; declarations, ethics approval, and consent;
  and the venue's free-text guideline rules. --reference-check-extended also checks
  that each cited source supports the claims that cite it and is their
  original source. When code is linked, each figure panel is traced to the
  code and public data that draw it; --reproduce-figures also has an agent
  rerun the code for each figure and compare the result with the submission.

Guideline rules no check reads are listed as 'not implemented'. See
'paperpush requirements VENUE' for a venue's rules.

Turn any check off with --disable-<check ID>, or a family with the start of
its ID: --disable-bibliography.age, --disable-prose, --disable-ai.notes. Run
only some checks with --enable-<check ID>. Both take comma-separated names
(--disable-prose,ai.notes) or a text file of names (--enable-checks.txt). Every
ID is listed at https://paperpush.readthedocs.io/en/latest/validation-checks.html
"""


def _publisher_target(args: argparse.Namespace, venue: str):
    """The venue ``validate --publisher/--issn/--journal`` asks for (see :func:`paperpush.publisher_lookup.resolve_target`).

    Returns None when none was given, a ``Target`` otherwise (its venue None:
    general checks only), or an exit code after printing why it cannot be used.
    """
    from . import publisher_lookup

    try:
        target = publisher_lookup.resolve_target(venue or "", getattr(args, "publisher", None) or "", getattr(args, "issn", None) or "", getattr(args, "journal", None) or "")
    except publisher_lookup.UnknownPublisher as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if target is not None:
        print(target.message, file=sys.stderr)
    return target


@_validate
def _cmd_validate(args: argparse.Namespace) -> int:
    """Run the pre-submission checks on a .sub file and print the full report.

    Loads the .sub file, looks up the venue it declares, runs every check, and
    prints a colour-coded report of what passed, what failed, what could not be
    checked (needs AI, not implemented, or could not run here), and why. With
    ``--ai`` the checks only an LLM can judge go to a provider's API; with
    ``--ai-results`` they are taken from an agent's verdicts, and
    ``--ai-tasks`` writes those tasks out for the agent; ``--ai-only`` reports
    just those checks. ``-o`` saves the report
    (PDF by default; .html, .md, or .txt by extension). Exits 0 when the file is
    ready to submit, 1 when it has errors, and 2 when the venue is unknown.
    """
    from . import check_ids, file_inputs
    from . import report as report_mod
    from .subfile import SubFile, load

    try:
        check_flags = _check_flags(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    disable, enable = check_flags["disable"], check_flags["enable"]

    # '--figures a.png b.png x.sub.txt' reads the .sub as a figure (nargs='+'
    # is greedy); take it back as the positional .sub.
    for key, _, multiple in file_inputs.FILE_ROLES:
        value = getattr(args, key, None)
        if multiple and value and not args.subfile:
            subs = [v for v in value if v.endswith((".sub", ".sub.txt"))]
            if len(subs) == 1:
                args.subfile = str(find_subfile(subs[0]))
                setattr(args, key, [v for v in value if v != subs[0]])
    files = {key: getattr(args, key, None) for key, _, _ in file_inputs.FILE_ROLES}
    named_files = file_inputs.given(files)
    files_only = not args.subfile
    requested_venue = getattr(args, "venue", None)
    logger.debug("validate: subfile=%r venue=%r files=%r", args.subfile, requested_venue, files)

    if files_only and not named_files:
        print("error: give a .sub file, or the files to check (--manuscript, --title-page, --cover-letter, --figures, --tables, --supplement)", file=sys.stderr)
        return 1
    if files_only:
        subfile = SubFile(venue=requested_venue or "", values={})
        venue = requested_venue
    else:
        try:
            subfile = load(args.subfile, default_venue=requested_venue)
        except OSError as exc:
            logger.error("validate: cannot read %s: %s", args.subfile, exc)
            print(f"error: cannot read {args.subfile}: {exc}", file=sys.stderr)
            return 1
        venue = subfile.venue
        logger.info("validate: loaded %s targeting %s (%d values)", args.subfile, venue, len(subfile.values))
        if requested_venue and requested_venue.lower() != venue.lower():
            print(f"error: {args.subfile} is for {venue}, not {requested_venue}; drop --venue, or make a .sub for {requested_venue} with 'paperpush subfile {requested_venue}'", file=sys.stderr)
            return 1

    if getattr(args, "no_network", False):
        needs = [flag for flag, on in (("--plagiarism", check_flags.get("plagiarism") is not None), ("--ai-detection", check_flags.get("ai_detection") is not None), ("--issn", getattr(args, "issn", None)), ("--journal", getattr(args, "journal", None)), ("--reproduce-figures", getattr(args, "reproduce_figures", False))) if on]
        if needs:
            print(f"error: {', '.join(needs)} need{'s' if len(needs) == 1 else ''} the network, so {'it' if len(needs) == 1 else 'they'} cannot be combined with --disable-network-checks", file=sys.stderr)
            return 1
        if getattr(args, "web", False):
            print("error: --disable-network-checks is not supported with --web; open the page and tick its 'Disable network checks' box", file=sys.stderr)
            return 1

    house = _publisher_target(args, venue)
    if isinstance(house, int):
        return house
    if house is not None and house.venue is not None:
        venue_def = house.venue
        venue = venue_def.slug
    elif venue and house is None:
        try:
            venue_def = get_venue(venue)
        except KeyError:
            logger.error("validate: unknown venue %r", venue)
            print(f"error: {unknown_venue_message(venue)}", file=sys.stderr)
            return 2
    else:
        venue_def = general_venue()
        venue = venue_def.slug

    notes: list[str] = []
    if named_files:
        try:
            placed = file_inputs.apply_files(venue_def, subfile.values, files)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        venue_def, notes = placed.venue, placed.notes
        subfile = SubFile(venue=subfile.venue, values=placed.values)
    # Names the run in messages and anchors the default report path: the .sub,
    # or else the first file named.
    label = args.subfile or next(p for p in (subfile.values.get(f.id, "").split("\n")[0] for f in venue_def.fields if f.type in ("file", "filelist")) if p)
    rerun = file_inputs.validate_command(requested_venue, files, subfile=args.subfile or "")
    if getattr(args, "reference_check_extended", False):
        rerun += " --reference-check-extended"
    if getattr(args, "reproduce_figures", False):
        rerun += " --reproduce-figures"
        if getattr(args, "reproduce_minutes", 30) != 30:
            rerun += f" --reproduce-minutes {args.reproduce_minutes}"
        if getattr(args, "reproduce_download_gb", 5.0) != 5.0:
            rerun += f" --reproduce-download-gb {args.reproduce_download_gb:g}"
    for flag in ("publisher", "issn", "journal"):
        if getattr(args, flag, None):
            rerun += f" --{flag} {shlex.quote(getattr(args, flag))}"

    rerun += "".join(f" --disable-{name}" for name in disable)
    rerun += "".join(f" --enable-{name}" for name in enable)
    network = not getattr(args, "no_network", False)
    if not network:
        rerun += " --disable-network-checks"

    ai_only = getattr(args, "ai_only", False)
    no_manuscript = not check_ids.reads_manuscript(disable, enable)
    without = "--disable-manuscript" if "manuscript" in disable else "an --enable-* list with no manuscript check"
    if ai_only and no_manuscript:
        print(f"error: --ai-only cannot be combined with {without}: the manuscript checks decide which AI checks apply", file=sys.stderr)
        return 1
    if (getattr(args, "ai", False) or getattr(args, "ai_results", None) or getattr(args, "ai_tasks", None)) and no_manuscript:
        print(f"error: the AI checks (--ai, --ai-results, --ai-tasks) cannot be combined with {without}: the manuscript checks decide which AI checks apply", file=sys.stderr)
        return 1
    if getattr(args, "reference_check_extended", False) and no_manuscript:
        print(f"error: --reference-check-extended needs manuscript checks, so it cannot be combined with {without}", file=sys.stderr)
        return 1
    if getattr(args, "reference_check_extended", False) and getattr(args, "ai", False):
        print("error: --reference-check-extended cannot be combined with --ai: the API model cannot read the cited papers; use --ai-tasks FILE so an agent can", file=sys.stderr)
        return 1
    if getattr(args, "reproduce_figures", False) and no_manuscript:
        print(f"error: --reproduce-figures needs manuscript checks, so it cannot be combined with {without}", file=sys.stderr)
        return 1
    if getattr(args, "reproduce_figures", False) and getattr(args, "ai", False):
        print("error: --reproduce-figures cannot be combined with --ai: the API model cannot run code; use --ai-tasks FILE so an agent can", file=sys.stderr)
        return 1
    if getattr(args, "reproduce_minutes", 30) <= 0 or getattr(args, "reproduce_download_gb", 5.0) <= 0:
        print("error: --reproduce-minutes and --reproduce-download-gb must be greater than 0", file=sys.stderr)
        return 1
    if (disable or enable) and getattr(args, "web", False):
        print("error: --disable-* and --enable-* are not supported with --web", file=sys.stderr)
        return 1
    if ai_only and getattr(args, "web", False):
        print("error: --ai-only is not supported with --web", file=sys.stderr)
        return 1
    if getattr(args, "reference_check_extended", False) and getattr(args, "web", False):
        print("error: --reference-check-extended is not supported with --web; use it with --ai-tasks so an agent can read the cited papers", file=sys.stderr)
        return 1
    if check_flags.get("ai_detection") is not None and getattr(args, "web", False):
        print("error: --ai-detection is not supported with --web; open the page without it and tick its AI-text scan box (PANGRAM_API_KEY in the environment will do), or run validate --ai-detection in the terminal", file=sys.stderr)
        return 1
    if check_flags.get("plagiarism") is not None and getattr(args, "web", False):
        print("error: --plagiarism is not supported with --web; open the page without it and tick its Plagiarism scan box (WINSTON_API_KEY or ORIGINALITY_API_KEY in the environment will do), or run validate --plagiarism in the terminal", file=sys.stderr)
        return 1
    if getattr(args, "reproduce_figures", False) and getattr(args, "web", False):
        print("error: --reproduce-figures is not supported with --web; use it with --ai-tasks so an agent can run the code", file=sys.stderr)
        return 1

    if getattr(args, "web", False) and files_only:
        print("error: --web needs a .sub file; make one with 'paperpush subfile VENUE'", file=sys.stderr)
        return 1
    if getattr(args, "web", False):
        action = "validate-ai" if getattr(args, "ai", False) else "validate"
        if getattr(args, "initial_submission", False):
            action += "+initial"
        return _open_web(Path(args.subfile), action=action, colorblind=getattr(args, "alt_color", False))

    # The report is saved by default (no -o, or a bare -o) as
    # <label stem>_validation.pdf next to the .sub (or the first file named),
    # replacing the one an earlier run saved there. A path given with -o is not
    # replaced without --overwrite. -o none, -o "" or --no-report saves nothing.
    report_out = None
    requested = getattr(args, "output", None)
    explicit_report = requested is not None and requested.strip().lower() not in ("", "none")
    if getattr(args, "no_report", False) or (requested is not None and not explicit_report):
        report_out = None
    else:
        report_out = report_mod.output_path(requested if explicit_report else "", label)
        if explicit_report and report_out.exists() and not getattr(args, "overwrite", False):
            print(f"error: {report_out} already exists (use --overwrite to replace it)", file=sys.stderr)
            return 1

    ai = None
    if getattr(args, "ai_results", None):
        from .ai_validate import AiOptions

        try:
            data = json.loads(Path(args.ai_results).expanduser().read_text(encoding="utf-8"))
            ai = AiOptions.from_results(data, args.ai_results)
        except (OSError, ValueError) as exc:
            print(f"error: cannot read the AI results in {args.ai_results}: {exc}", file=sys.stderr)
            return 1
    elif getattr(args, "ai", False):
        from .ai_validate import AiOptions

        ai = AiOptions.api(provider=args.provider, model=args.model)

    with _validate_progress_bar() as progress:
        result = validate_report_for(
            subfile,
            venue_def,
            args.subfile or "",
            ai=ai,
            progress=progress,
            files_only=files_only,
            notes=notes,
            reference_check_extended=getattr(args, "reference_check_extended", False),
            reproduce_figures=getattr(args, "reproduce_figures", False),
            reproduce_minutes=getattr(args, "reproduce_minutes", 30),
            reproduce_download_gb=getattr(args, "reproduce_download_gb", 5.0),
            network=network,
            **check_flags,
            ai_only=ai_only,
        )
    result.command = _shown_command(args)
    result.cwd = os.getcwd()
    alt = getattr(args, "alt_color", False)
    hide = report_mod.hidden_statuses(
        errors_only=getattr(args, "errors_only", False),
        hide_warnings=getattr(args, "hide_warnings", False),
        hide_unchecked=getattr(args, "hide_unchecked", False),
        hide_suggestions=getattr(args, "hide_suggestions", False),
    )
    # The terminal shows only how many suggestions there are, unless asked;
    # the saved report lists them.
    terminal_hide = hide if getattr(args, "suggestions", False) else hide | {report_mod.SUGGESTION}
    paragraph = getattr(args, "paragraph", False)
    json_out = getattr(args, "json_out", None)
    # With the JSON on stdout, the notes below go to stderr so stdout stays parseable.
    note_stream = sys.stderr if json_out == "-" else sys.stdout
    if json_out == "-":
        # Machine-readable report on stdout instead of the coloured one.
        print(json.dumps(result.to_dict(), indent=2))
    else:
        report_mod.print_report(result, alt_color=alt, hide=terminal_hide, paragraph=paragraph)
    if json_out and json_out != "-":
        json_path = Path(json_out).expanduser()
        try:
            json_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: could not write the JSON report to {json_path}: {exc}", file=sys.stderr)
            return 1
        print(f"\nWrote the report as JSON to {json_path}", file=note_stream)

    if getattr(args, "ai_tasks", None):
        from .ai_validate import tasks_payload

        tasks_path = Path(args.ai_tasks).expanduser()
        again = " --ai-only" if ai_only else ""
        tasks_path.write_text(json.dumps(tasks_payload(result.ai_tasks, venue_def, args.subfile or "", command=rerun + again), indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote {len(result.ai_tasks)} AI check(s) to {tasks_path}; have an agent answer them, then run '{rerun}{again} --ai-results <results.json>'.", file=note_stream)
    if report_out is not None:
        out = report_out
        try:
            report_mod.save(result, out, alt_color=alt, dark=getattr(args, "dark", False), hide=hide, paragraph=paragraph)
        except OSError as exc:
            if explicit_report:
                print(f"error: could not save the report to {out}: {exc}", file=sys.stderr)
                return 1
            # The default save is a convenience; a read-only directory should
            # not turn a passing validation into a failure.
            print(f"warning: could not save the report to {out}: {exc} (use -o PATH to save it elsewhere, or --no-report)", file=sys.stderr)
        else:
            print(f"\nSaved the report to {out}", file=note_stream)

    if result.errors:
        print("\nFix the errors above, then run 'paperpush validate' again.", file=sys.stderr)
        return 1
    if ai_only:
        print(f"\nRan only the AI checks on {Path(label).name}; run 'paperpush validate' without --ai-only for the full pre-submission checks.", file=note_stream)
        return 0
    if enable:
        print(f"\nThe checks chosen with --enable-* passed on {Path(label).name}; the others did not run, so this does not mean it is ready to submit.", file=note_stream)
        return 0
    if files_only:
        what = f"{venue}'s author guidelines" if not venue_def.is_general else "the general checks (no venue given)"
        print(f"\nThe files passed {what}. Make a .sub ('paperpush subfile VENUE') to check the whole submission.", file=note_stream)
        return 0
    if result.downgraded:
        print(f"\n{args.subfile} passed validation for {venue} as an initial submission ({result.downgraded} error(s) shown as warnings); ready to submit.", file=note_stream)
    else:
        print(f"\n{args.subfile} passed validation for {venue}; ready to submit.", file=note_stream)
    return 0


@contextlib.contextmanager
def _validate_progress_bar():
    """A ``progress`` callback for :func:`validate_report` drawing a tqdm bar on stderr.

    Yields None (no bar) when tqdm is not installed (``pip install
    'paperpush[validate]'``) or stderr is not a terminal, so piped and logged
    output stays clean. The bar is cleared when validation ends, before the
    report prints.
    """
    try:
        from tqdm import tqdm
    except ImportError:
        yield None
        return
    if not sys.stderr.isatty():
        yield None
        return
    bars: list = []

    def progress(done: int, total: int, label: str) -> None:
        if not bars:
            bars.append(tqdm(total=total, unit="stage", leave=False, file=sys.stderr, bar_format="Validating {percentage:3.0f}%|{bar}| {n_fmt}/{total_fmt} {desc}"))
        bar = bars[0]
        bar.total = total
        bar.n = done
        bar.set_description_str("" if label == "done" else f"· {label}", refresh=False)
        bar.refresh()

    try:
        yield progress
    finally:
        for bar in bars:
            bar.close()


def validate_report_for(subfile, venue_def, subfile_path: str, *, ai=None, **flags):
    """:func:`paperpush.validate.validate_report` for the CLI (a seam for tests)."""
    from .validate import validate_report

    return validate_report(subfile, venue_def, ai=ai, subfile_path=subfile_path, **flags)


@_validate
def _cmd_submit(args: argparse.Namespace) -> int:
    """Open the venue's portal and drive the submission wizard from a .sub file.

    Loads the .sub file, picks the runner for the venue it declares, opens a
    browser, signs in (reusing a saved session where supported, else by hand),
    then clicks through the wizard typing in the field values from the file. It
    stops before the final submit so you can review.
    """
    from . import venues
    from .subfile import load

    logger.debug("submit: subfile=%r headless=%s debug=%s new_session=%s", args.subfile, args.headless, args.debug, args.new_session)
    try:
        subfile = load(args.subfile)
    except OSError as exc:
        logger.error("submit: cannot read %s: %s", args.subfile, exc)
        print(f"error: cannot read {args.subfile}: {exc}", file=sys.stderr)
        return 1

    venue = subfile.venue
    logger.info("submit: loaded %s targeting %s (%d values)", args.subfile, venue, len(subfile.values))

    # Check the filled-in file against the venue's field schema before opening
    # a browser: required/missing fields, files that must exist, allowed options,
    # file types, and booleans. Errors block; warnings are advisory. Skip if the
    # venue is unknown -- the runner lookup below reports that.
    try:
        venue_def = get_venue(venue)
    except KeyError:
        venue_def = None
    if venue_def is not None and not venue_def.has_form:
        print(f"error: {_validate_only_message(venue_def)}", file=sys.stderr)
        return 1
    if venue_def is not None:
        from .revision import subfile_revision_signals

        signals = subfile_revision_signals(args.subfile, venue_def, subfile.values)
        if signals:
            logger.warning("submit: %s looks like a revised manuscript: %s", args.subfile, "; ".join(signals))
            print(
                f"warning: {args.subfile} looks like a revised manuscript:\n"
                + "".join(f"  - {reason}\n" for reason in signals)
                + "paperpush submit is for initial submissions: it opens a new submission, so a revision\n"
                "sent this way becomes a duplicate. Upload a revision through the venue's own\n"
                "'submit revision' link instead (the paperpush-respond-to-reviewers skill prepares the files).",
                file=sys.stderr,
            )
            if not getattr(args, "yes", False):
                if not sys.stdin.isatty():
                    print("Stopping. Pass --yes to submit it as a new submission anyway.", file=sys.stderr)
                    return 1
                try:
                    answer = input("Submit it as a new submission anyway? [y/N] ").strip().lower()
                except (KeyboardInterrupt, EOFError):
                    answer = ""
                if answer not in ("y", "yes"):
                    print("Not submitted.", file=sys.stderr)
                    return 1
    if venue_def is not None and getattr(args, "_validated", False):
        logger.info("submit: %s was validated by prepare-submission just now", args.subfile)
    elif venue_def is not None and getattr(args, "skip_validate", False):
        logger.info("submit: --skip-validate given; not validating %s", args.subfile)
        print(f"warning: --skip-validate given; submitting {args.subfile} without running validate.", file=sys.stderr)
    elif venue_def is not None:
        try:
            check_flags = _check_flags(args)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        errors = _report_validation(subfile, venue_def, args.subfile, network=getattr(args, "enable_network_checks", False), **check_flags)
        if errors:
            print(
                "\nFix the items above, then run 'paperpush submit' again "
                "(or pass --skip-validate to submit without validating).",
                file=sys.stderr,
            )
            return 1

    try:
        run = venues.get_runner(venue)
    except KeyError:
        logger.error("submit: no submission runner registered for %r", venue)
        print(f"error: no submission runner for venue '{venue}'.", file=sys.stderr)
        return 1

    # Credentials and the saved session are keyed on the submission-base venue,
    # so an alias submission (e.g. a Science Advances .sub) signs in with the
    # shared Science login rather than a separate, never-created one.
    cred_slug = venues.submission_base(venue_def.slug if venue_def is not None else venue)

    # If no credentials are stored, run the login flow now so the submission can
    # sign in unattended. The user may still decline (e.g. to sign in by hand in
    # the browser), so a failed or skipped login is advisory, not blocking.
    needs_login = venues.login_required(cred_slug)
    env_creds = bool(os.environ.get("PAPERPUSH_USERNAME") and os.environ.get("PAPERPUSH_PASSWORD"))
    manual_login = bool(getattr(args, "manual_login", False) or getattr(args, "sign_in_signal", None))
    if manual_login and args.headless and needs_login:
        print("error: --manual-login needs a visible browser to sign in to; drop --headless.", file=sys.stderr)
        return 1
    if manual_login:
        # The author signs in in the browser window: no keyring prompt. Stored
        # credentials and a saved session are still used when they work.
        if needs_login and credentials.get_credential(cred_slug) is None:
            logger.info("submit: --manual-login for %s; skipping the login prompt", cred_slug)
            print(f"No stored credentials for {cred_slug}; sign in by hand in the browser window when it asks.")
    elif needs_login and credentials.get_credential(cred_slug) is None and not sys.stdin.isatty() and not env_creds:
        # No terminal (CI, `</dev/null`, the MCP server's silent pipe) and no
        # credentials in the environment: the login prompt would block forever
        # or, worse, read stdin a caller meant for something else -- a CI loop's
        # list of .sub files, say. Rely on the saved session alone; without one
        # the run stops with auth_required.
        logger.info("submit: no stored credentials for %s and no terminal; skipping the login prompt", cred_slug)
        print(f"No stored credentials for {cred_slug} and no terminal to log in from; relying on a saved session " f"(run 'paperpush login {cred_slug}' in a terminal if there is none).")
    elif needs_login and credentials.get_credential(cred_slug) is None:
        logger.info("submit: no stored credentials for %s; prompting to log in", cred_slug)
        print(f"Not logged in to {cred_slug}; starting login (Ctrl-C to skip and " "sign in by hand in the browser).")
        try:
            _cmd_login(_login_args(cred_slug))
        except (KeyboardInterrupt, EOFError):
            print()
            logger.info("submit: login skipped for %s", cred_slug)
        if credentials.get_credential(cred_slug) is None:
            print(f"Continuing without stored credentials for {cred_slug}; you can " "sign in by hand in the browser.")

    if args.debug:
        print(f"Opening {venue} in debug mode for {args.subfile}…")
        if needs_login:
            print("The Playwright Inspector opens at the first step; use 'Step " "over' to walk the wizard line by line. If a saved session " "exists (from an earlier submit run) you start signed in; " "otherwise sign in in the browser, then resume.")
        else:
            print("The Playwright Inspector opens at the first step; use 'Step " "over' to walk the wizard line by line. This public portal " "does not require sign-in.")
    elif needs_login:
        print(f"Opening {venue} to run the submission for {args.subfile}…")
        print("Sign-in is automatic when possible: a saved session is reused, " f"else your 'paperpush login {venue}' credentials are " "filled in (and the session saved); otherwise sign in by hand. " "Field values come from the .sub file; the wizard stops before " "the final submit.")
    else:
        print(f"Opening {venue} to run the submission for {args.subfile}…")
        print("This portal does not require login. Field values come from the " ".sub file; the wizard stops before the final submit.")
    logger.info("submit: launching %s runner (headless=%s, debug=%s, timeout=%ss, " "keep_open_on_failure=%s)", venue, args.headless, args.debug, args.timeout, not args.close_on_failure)
    try:
        handler, cdp_port = _submit_recovery_setup(args, venue, cred_slug, subfile.values)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    from contextlib import nullcontext

    from .venues.common import SignInRequired, use_sign_in_watch
    from .venues.recovery import use_handler
    from .venues.recovery_channel import use_cdp_port

    watch = use_sign_in_watch(getattr(args, "sign_in_signal", None)) if manual_login else nullcontext()
    try:
        with use_handler(handler), use_cdp_port(cdp_port), watch:
            run(subfile.values, headless=args.headless, debug=args.debug, new_session=args.new_session, timeout=args.timeout, keep_open_on_failure=not args.close_on_failure)
    except SignInRequired as exc:
        logger.error("submit: %s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        _print_recovery_report_hint(handler)
    logger.info("submit: %s runner returned", venue)
    return 0


def _ask(question: str) -> bool:
    """Ask a yes/no question on the terminal; anything but y/yes (or Ctrl-C) is no."""
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except (KeyboardInterrupt, EOFError):
        print()
        return False


# More warnings than this and prepare-submission asks before going on (as the
# paperpush-prepare-submission skill offers paperpush-fix).
_PREPARE_MAX_WARNINGS = 5


def _cmd_prepare_submission(args: argparse.Namespace) -> int:
    """Run subfile, autofill (API engine), validate, login, and submit in one go.

    The CLI counterpart of the paperpush-prepare-submission skill, for authors
    without an agent. Resolves the .sub (``--sub``, else ``<venue>.sub.txt`` in
    the manuscript directory, else a new one there), autofills it with an LLM
    API (a .sub that already exists is left as it is unless ``--refill``, so a
    re-run keeps the author's fixes), pauses for the author to review the
    values, validates, and -- when nothing blocks -- checks the login and runs
    ``submit``, which stops before the final submit button.
    """
    from . import report as report_mod
    from . import venues
    from .autofill import AutofillApiError, resolve_provider
    from .subfile import load

    # The venue may come last, after the -p paths ('-p DIR biorxiv'): -p takes
    # every word up to the next flag, so take it back from there.
    if args.venue is None:
        last = args.inputs[-1] if len(args.inputs) > 1 else None
        if last is None or Path(last).expanduser().exists():
            print("error: no venue given, e.g. 'paperpush prepare-submission biorxiv -p MANUSCRIPT_DIR'", file=sys.stderr)
            return 2
        args.venue = last
        args.inputs = args.inputs[:-1]
    try:
        venue = get_venue(args.venue)
    except KeyError:
        print(f"error: unknown venue '{args.venue}'", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2
    if venue.is_general:
        print("error: prepare-submission needs a venue, not 'general'; for the general checks run 'paperpush subfile general' and 'paperpush validate'", file=sys.stderr)
        return 2
    if not venue.supports_validate:
        print(f"error: paperpush has no author guidelines for {venue.slug}, so it cannot validate a submission to it. Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2
    submit_too = not args.no_submit
    if submit_too and not venue.supports_submit:
        print(f"note: {_validate_only_message(venue)} Stopping after validation.")
        submit_too = False
    interactive = sys.stdin.isatty()
    try:
        check_flags = _check_flags(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    checked = _check_autofill_inputs(args.inputs)
    if checked is None:
        return 1
    input_dirs, input_files = checked
    if args.sub:
        sub_path = find_subfile(with_subfile_suffix(Path(args.sub).expanduser()))
    else:
        home = input_dirs[0] if input_dirs else input_files[0].parent
        sub_path = find_subfile(home / default_filename(venue))

    reuse = sub_path.exists() and not args.overwrite
    run_autofill = not reuse or args.refill
    # Fail on a missing API key now, not after the .sub has been written.
    provider = None
    if run_autofill or args.ai_checks:
        try:
            provider = resolve_provider(args.provider, alternative="use the paperpush-prepare-submission skill in Claude Code, which needs no key")
        except AutofillApiError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    # 1. The .sub.
    print(f"== 1/5  Submission file ({venue.slug})")
    if reuse:
        try:
            existing = load(str(sub_path)).venue
        except OSError as exc:
            print(f"error: cannot read {sub_path}: {exc}", file=sys.stderr)
            return 1
        if existing and existing.lower() != venue.slug.lower():
            print(f"error: {sub_path} is for {existing}, not {venue.slug}; pass --sub to write another file", file=sys.stderr)
            return 1
        print(f"Using the existing {sub_path}.")
    else:
        rc = _cmd_subfile(argparse.Namespace(venue=venue.slug, output=str(sub_path), fill_defaults=True, overwrite=args.overwrite, venue_order=False, web=False))
        if rc:
            return rc

    # 2. Autofill.
    print("\n== 2/5  Autofill")
    if run_autofill:
        rc = _cmd_autofill(
            argparse.Namespace(
                subfile=str(sub_path),
                inputs=args.inputs,
                engine="api",
                values=None,
                manuscript=args.manuscript,
                title_page=args.title_page,
                supplement=args.supplement,
                provider=provider,
                model=args.model,
                min_confidence="low",
                output=None,
                overwrite=False,
                dry_run=False,
                web=False,
                _subfile_from_inputs=None,
                _autofill_parser=None,
            )
        )
        if rc:
            return rc
    else:
        print(f"Skipped: {sub_path} already existed, so its values are kept (pass --refill to autofill it again, which replaces the values the model extracts).")

    # The values came from a model: let the author look before anything checks or sends them.
    if not args.yes and interactive:
        print(f"\nReview the values in {sub_path} (in your editor, or with 'paperpush web {shlex.quote(str(sub_path))}') and save any changes.")
        if not _ask("Validate it now?"):
            print(f"Stopped. Run 'paperpush prepare-submission {venue.slug} -p ...' again to carry on; the .sub is kept.")
            return 0

    # 3. Validate.
    print("\n== 3/5  Validate")
    try:
        subfile = load(str(sub_path))
    except OSError as exc:
        print(f"error: cannot read {sub_path}: {exc}", file=sys.stderr)
        return 1
    ai = None
    if args.ai_checks:
        from .ai_validate import AiOptions

        ai = AiOptions.api(provider=provider, model=args.model)
    with _validate_progress_bar() as progress:
        result = validate_report_for(subfile, venue, str(sub_path), ai=ai, progress=progress, **check_flags)
    result.command = _shown_command(args)
    result.cwd = os.getcwd()
    report_mod.print_report(result, hide=frozenset({report_mod.SUGGESTION}))
    fix_hint = f"Fix them (the paperpush-fix skill can do much of it), then run 'paperpush validate {shlex.quote(str(sub_path))}', or this command again."
    if result.errors:
        print(f"\n{len(result.errors)} error(s) block the submission. {fix_hint}", file=sys.stderr)
        return 1
    if not args.ai_checks and result.ai_tasks:
        print(f"\nnote: {len(result.ai_tasks)} check(s) need AI and were not run; add --ai-checks to run them through the {provider or 'LLM'} API, or use the paperpush-validate skill.")
    if not submit_too:
        print(f"\n{sub_path} passed validation for {venue.slug}.")
        return 0
    if result.likely_errors and not args.yes:
        print(f"\n{len(result.likely_errors)} likely error(s) (orange in the report): each would be serious if real, such as an identity leak or a fabricated reference.")
        if not interactive or not _ask("Have you checked every likely error? Go on to the portal?"):
            print("Stopped before the portal." + ("" if interactive else " Pass --yes to go on once you have checked them."))
            return 1
    if len(result.warnings) > _PREPARE_MAX_WARNINGS and not args.yes:
        print(f"\n{len(result.warnings)} warnings. {fix_hint}")
        if not interactive or not _ask("Go on to the portal anyway?"):
            print("Stopped before the portal." + ("" if interactive else " Pass --yes to go on despite the warnings."))
            return 1

    # 4. Login.
    print("\n== 4/5  Login")
    cred_slug = venues.submission_base(venue.slug)
    if not venues.login_required(cred_slug):
        print(f"{venue.slug}'s portal does not need a login.")
    elif getattr(args, "manual_login", False):
        print(f"--manual-login: sign in to {cred_slug} by hand in the browser window when it asks.")
    elif credentials.get_credential(cred_slug) is None:
        if not interactive:
            print(f"error: not logged in to {cred_slug}. Run 'paperpush login {cred_slug}' in a terminal, then run this again.", file=sys.stderr)
            return 1
        print(f"Not logged in to {cred_slug}; starting 'paperpush login {cred_slug}' (Ctrl-C to skip and sign in by hand in the browser).")
        try:
            _cmd_login(_login_args(cred_slug))
        except (KeyboardInterrupt, EOFError):
            print()
    elif _check_login(get_venue(cred_slug), args) != 0:
        if not interactive:
            return 1
        if _ask(f"Sign in to {cred_slug} again now?"):
            try:
                _cmd_login(_login_args(cred_slug))
            except (KeyboardInterrupt, EOFError):
                print()

    # 5. Submit (validated above, so submit does not run the checks again).
    print("\n== 5/5  Submit")
    if not args.yes and not interactive:
        print("Stopping before the portal: pass --yes to open it without a terminal to confirm in.", file=sys.stderr)
        return 1
    return _cmd_submit(
        argparse.Namespace(
            subfile=str(sub_path),
            headless=False,
            debug=False,
            new_session=False,
            yes=args.yes,
            skip_validate=True,
            timeout=args.timeout,
            close_on_failure=False,
            recover=args.recover,
            ai=False,
            provider=provider,
            model=args.model,
            recover_dir=None,
            cdp_port=None,
            enable_network_checks=False,
            manual_login=getattr(args, "manual_login", False),
            _validated=True,
        )
    )


def _print_recovery_report_hint(handler) -> None:
    """After a run that needed recovery, say how to report it so the venue gets fixed."""
    from .venues.recovery_channel import read_log, recovery_dir_of

    directory = recovery_dir_of(handler)
    if directory is None:
        return
    entries = read_log(directory)
    if not entries:
        return
    print(
        f"\n{len(entries)} step(s) of this run needed recovery. The venue script may be out of date for everyone.\n"
        f"To help fix it, review a redacted report and file it if you are happy to share it:\n"
        f"  paperpush recovery-report {directory}",
        file=sys.stderr,
    )


def _submit_recovery_setup(args: argparse.Namespace, venue: str, base_slug: str, values: dict):
    """Build the recovery handler and CDP port that ``submit``'s flags ask for.

    Returns ``(handler, cdp_port)``; either may be ``None``. Raises
    :class:`ValueError` for a combination that cannot work.
    """
    from . import venues
    from .venues.recovery import HumanHandler
    from .venues.recovery_channel import AgentHandler, RememberingHandler, allowed_upload_paths, cdp_endpoint, free_port, recovery_dir_of
    from .venues.recovery_report import write_run_info

    mode = getattr(args, "recover", None)
    if getattr(args, "ai", False):
        if mode not in (None, "ai"):
            raise ValueError(f"--ai and --recover {mode} ask for different things; pick one")
        mode = "ai"
    mode = mode or "off"
    if mode != "ai" and (getattr(args, "provider", None) or getattr(args, "model", None)):
        raise ValueError("--provider and --model only apply with --ai")
    port = getattr(args, "cdp_port", None)
    if mode == "off" and port is None:
        return None, None

    try:
        impl = venues.get_venue_impl(base_slug)
    except (KeyError, ImportError):
        impl = None
    supported = bool(getattr(impl, "supports_recovery", False))
    if not supported:
        print(f"note: {venue}'s runner does not support recovery yet; --recover and --cdp-port have no effect.", file=sys.stderr)
        return None, None

    if args.recover_dir and mode not in ("agent", "ai", "by-hand"):
        raise ValueError("--recover-dir only applies with --recover agent, by-hand, or --ai")
    handler = None
    if mode == "by-hand":
        if args.headless:
            raise ValueError("--recover by-hand needs a visible browser to fix the page in; drop --headless")
        directory = Path(args.recover_dir) if args.recover_dir else _default_recover_dir(venue)
        subfile = getattr(args, "subfile", None)
        handler = HumanHandler(log_dir=directory, on_first_log=lambda: write_run_info(directory, venue, base_slug, subfile))
    elif mode == "agent":
        directory = Path(args.recover_dir) if args.recover_dir else _default_recover_dir(venue)
        agent = AgentHandler(directory, allowed_uploads=allowed_upload_paths(values), final_submit_names=getattr(impl, "final_submit_names", ()))
        handler = RememberingHandler(agent, agent.tools)
        write_run_info(directory, venue, base_slug, getattr(args, "subfile", None))
        print(f"Agent recovery is on: a failed step pauses the run for an agent working through {directory}.")
    elif mode == "ai":
        handler = _ai_recovery_handler(args, venue, impl, values)
        write_run_info(recovery_dir_of(handler), venue, base_slug, getattr(args, "subfile", None))

    if port is not None:
        if port < 0 or port > 65535:
            raise ValueError(f"--cdp-port must be between 0 and 65535, not {port}")
        port = port or free_port()
        print(f"CDP endpoint: {cdp_endpoint(port)}  (attach with: playwright-cli attach --cdp={cdp_endpoint(port)})")
        print("  Anything on this machine can drive the signed-in browser through it while the run is open.")
    return handler, port


def _ai_recovery_handler(args: argparse.Namespace, venue: str, impl, values: dict):
    """The ``--ai`` handler: the model first, then (in a terminal, with a window) the person."""
    import importlib.util

    from .autofill import _SDK_PACKAGES, DEFAULT_MODELS, AutofillApiError, resolve_provider
    from .venues.recovery import FallbackHandler, HumanHandler
    from .venues.recovery_ai import ApiAgentHandler
    from .venues.recovery_channel import PageTools, RememberingHandler, allowed_upload_paths

    try:
        provider = resolve_provider(getattr(args, "provider", None), alternative="use --recover by-hand instead")
    except AutofillApiError as exc:
        raise ValueError(f"--ai: {exc}") from None
    module = {"anthropic": "anthropic", "openai": "openai", "google": "google.genai"}[provider]
    try:
        found = importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        found = False
    if not found:
        raise ValueError(f"--ai with {provider} needs the {_SDK_PACKAGES[provider]} package; install it with 'pip install paperpush[ai-{provider}]'")
    model = getattr(args, "model", None) or DEFAULT_MODELS[provider]

    directory = Path(args.recover_dir) if args.recover_dir else _default_recover_dir(venue)
    tools = PageTools(directory, allowed_uploads=allowed_upload_paths(values), final_submit_names=getattr(impl, "final_submit_names", ()))
    handler = RememberingHandler(ApiAgentHandler(tools, provider=provider, model=model), tools)
    print(f"AI recovery is on ({provider}, {model}). If a step fails, its page (the accessibility tree and a " "screenshot, which can show your manuscript details) is sent to the model so it can fix the step.")
    print(f"  Screenshots and a log of each fix go to {directory}")
    if not args.headless and sys.stdin.isatty():
        # What the author does after the model gives up goes in the same log.
        return FallbackHandler(handler, HumanHandler(log_dir=directory))
    return handler


def _default_recover_dir(venue: str) -> Path:
    """A fresh recovery directory for one ``submit --recover agent`` run."""
    from datetime import datetime

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return credentials.config_dir() / "submit-runs" / f"{venue}-{stamp}"


# Document formats accepted as a direct ``autofill -d`` input (besides
# directories). Everything else -- figures, data -- is picked up by passing the
# directory that holds it.
AUTOFILL_INPUT_SUFFIXES = frozenset({".tex", ".ltx", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".markdown", ".rst", ".pdf"})


class _AutofillInputsAction(argparse.Action):
    """Collect ``-p`` inputs, stopping at the first ``.sub`` file.

    argparse hands an ``nargs="+"`` option every string up to the next flag, so
    ``-p ms/ notes.md biorxiv.sub.txt`` would swallow the .sub file. This action
    keeps the inputs before the first ``.sub`` and records that file as the
    subfile (reconciled with the positional in :func:`_cmd_autofill`). Repeated
    ``-p`` flags accumulate.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        inputs = list(getattr(namespace, self.dest, None) or [])
        for i, value in enumerate(values):
            if is_subfile_name(value):
                if not inputs:
                    parser.error(f"{option_string}: expected at least one directory or document before {value}")
                if getattr(namespace, "_subfile_from_inputs", None):
                    parser.error(f"more than one .sub file given ({namespace._subfile_from_inputs}, {value})")
                namespace._subfile_from_inputs = value
                if values[i + 1 :]:
                    parser.error(f"unrecognized arguments after {value}: {' '.join(values[i + 1 :])}")
                break
            inputs.append(value)
        setattr(namespace, self.dest, inputs)


def _check_autofill_inputs(raw: list[str]) -> tuple[list[Path], list[Path]] | None:
    """Split ``-p`` inputs into ``(directories, files)``, or print why not.

    Every input must exist and be either a directory or a document in one of
    :data:`AUTOFILL_INPUT_SUFFIXES`. Returns None after printing an error.
    """
    dirs: list[Path] = []
    files: list[Path] = []
    for item in raw:
        path = Path(item).expanduser()
        if path.is_dir():
            dirs.append(path)
        elif path.is_file():
            if path.suffix.lower() not in AUTOFILL_INPUT_SUFFIXES:
                print(f"error: {path} is not a directory or a supported document " f"({', '.join(sorted(AUTOFILL_INPUT_SUFFIXES))})", file=sys.stderr)
                return None
            files.append(path)
        else:
            print(f"error: autofill input not found: {path}", file=sys.stderr)
            return None
    return dirs, files


@_validate
def _cmd_autofill(args: argparse.Namespace) -> int:
    """Populate a .sub file from values extracted from a manuscript directory.

    Loads (or, if absent, renders) the target .sub file, reads a set of proposed
    field values, and applies them through the shared autofill core: policy
    fields are left untouched, low-confidence and classified values are flagged
    for review, file paths are resolved against the manuscript directory, and
    the result is validated. The ``manual`` engine reads the proposals from a
    ``--values`` JSON file (this is the path the Claude skill drives); the
    ``api`` engine extracts them with an LLM API (Anthropic, OpenAI, or Google,
    chosen by ``--provider`` or by whichever API key is set).
    """
    from .autofill import autofill, parse_extraction
    from .subfile import parse, render_template

    if not args.inputs:
        # Not required=True in argparse, so that the hidden old name -d also satisfies it.
        parser = getattr(args, "_autofill_parser", None)
        if parser is not None:
            parser.error("the following arguments are required: -p/--path")
        print("error: the following arguments are required: -p/--path", file=sys.stderr)
        return 2
    trailing_sub = getattr(args, "_subfile_from_inputs", None)
    if trailing_sub and args.subfile:
        print(f"error: two .sub files given ({args.subfile}, {trailing_sub})", file=sys.stderr)
        return 2
    args.subfile = args.subfile or trailing_sub
    _use_existing_subfile(args)
    if not args.subfile:
        print("error: no .sub file given, e.g. 'paperpush autofill -p MANUSCRIPT_DIR biorxiv.sub.txt'", file=sys.stderr)
        return 2

    logger.debug(
        "autofill: subfile=%r inputs=%r engine=%s values=%r " "min_confidence=%s dry_run=%s output=%r",
        args.subfile,
        args.inputs,
        args.engine,
        args.values,
        args.min_confidence,
        args.dry_run,
        args.output,
    )

    checked = _check_autofill_inputs(args.inputs)
    if checked is None:
        return 1
    input_dirs, input_files = checked
    # Where relative file paths in the extracted values are looked up: the
    # given directories first, then the folders holding the given documents.
    search_dirs = list(dict.fromkeys([*input_dirs, *(f.parent for f in input_files)]))

    # --web without values to apply: the page does the extraction (with the
    # API key from the page or the environment), on the .sub file on disk.
    if getattr(args, "web", False) and args.engine == "manual" and not args.values:
        return _autofill_in_browser(args, input_dirs, input_files, search_dirs)

    if args.engine == "manual" and not args.values:
        print(
            "error: --values FILE is required with the manual engine.\n" "\n" "The manual engine applies field values that you extract yourself --\n" "it does not call any API. To produce them:\n" "  1. Run 'paperpush schema <venue>' to list the fields and roles.\n" "  2. Read the manuscript files and write a values.json (AGENTS.md has\n" "     the exact schema).\n" "  3. Re-run with --values values.json.\n" "Use '--engine api' instead only if an Anthropic, OpenAI, or Google API\n" "key is set and you want that API to do the extraction.",
            file=sys.stderr,
        )
        return 1

    # Load the target .sub if it exists; otherwise render a fresh template,
    # taking the venue slug from the filename stem (e.g. biorxiv.sub.txt).
    sub_path = Path(args.subfile)
    if sub_path.exists():
        try:
            text = sub_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot read {sub_path}: {exc}", file=sys.stderr)
            return 1
        slug = parse(text).venue or GENERAL_SLUG
    else:
        slug = subfile_stem(sub_path)
        text = None

    try:
        venue = get_venue(slug)
    except KeyError:
        print(f"error: {unknown_venue_message(slug)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2
    if text is None:
        text = render_template(venue, fill_defaults=True)
        print(f"{sub_path} does not exist; starting from a fresh {venue.slug} " "template.\n")

    # Obtain the proposed field values: from the API, or from a --values file.
    if args.engine == "api":
        extraction = _extract_with_api(venue, input_dirs, input_files, args)
        if extraction is None:
            return 1
    else:
        try:
            data = json.loads(Path(args.values).read_text(encoding="utf-8"))
        except OSError as exc:
            print(f"error: cannot read values file {args.values}: {exc}", file=sys.stderr)
            return 1
        except json.JSONDecodeError as exc:
            print(f"error: {args.values} is not valid JSON: {exc}", file=sys.stderr)
            return 1
        try:
            extraction = parse_extraction(data)
        except ValueError as exc:
            print(f"error: {args.values}: {exc}", file=sys.stderr)
            return 1

    confirm_attestations = getattr(args, "confirm_attestations", False)
    keep_existing = getattr(args, "keep_existing", False)
    out_path = Path(args.output) if args.output else sub_path
    result = autofill(text, venue, extraction, manuscript_dir=search_dirs, min_confidence=args.min_confidence, confirm_attestations=confirm_attestations, keep_existing=keep_existing, sub_dir=out_path.parent)
    if args.dry_run:
        print(f"(dry run -- {out_path} not written)\n")
    else:
        if args.output and out_path.exists() and not args.overwrite and out_path.resolve() != sub_path.resolve():
            print(f"error: {out_path} already exists (use --overwrite to replace it)", file=sys.stderr)
            return 1
        out_path.write_text(result.text, encoding="utf-8")

    # autofill is a preparation step, not the final gate: it deliberately leaves
    # policy fields (e.g. author consent) empty, so residual validation errors
    # are expected and reported as guidance rather than a nonzero exit. 'submit'
    # is what blocks on them.
    _print_autofill_summary(result, extraction, venue, out_path, args.dry_run)
    if getattr(args, "web", False) and not args.dry_run:
        print()
        return _open_web(out_path, manuscript_dirs=search_dirs)
    if not args.dry_run:
        _print_web_link(out_path, manuscript_dirs=search_dirs, blank_line=True)
    return 0


def _autofill_in_browser(args: argparse.Namespace, input_dirs: list[Path], input_files: list[Path], search_dirs: list[Path]) -> int:
    """``autofill --web`` with nothing to apply here: open the page and let it run autofill.

    Creates the .sub (or --output) if it is missing, points its manuscript
    field at the manuscript found among the inputs when it is empty, and
    opens the page, which starts autofill straight away.
    """
    from .subfile import parse, relativize_path, render_template, replace_scalar

    try:
        from .web.app import manuscript_field
    except ImportError:
        print("error: --web needs the web extra: pip install 'paperpush[web]'", file=sys.stderr)
        return 1
    if args.dry_run:
        print("error: --dry-run cannot be combined with --web; the page shows each value before you keep it", file=sys.stderr)
        return 2
    sub_path = Path(args.subfile)
    out_path = Path(args.output) if args.output else sub_path
    if sub_path.exists():
        text = sub_path.read_text(encoding="utf-8")
        slug = parse(text).venue or GENERAL_SLUG
    else:
        text, slug = None, subfile_stem(sub_path)
    try:
        venue = get_venue(slug)
    except KeyError:
        print(f"error: {unknown_venue_message(slug)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2
    if text is None:
        text = render_template(venue, fill_defaults=True)
    if args.output and out_path.exists() and not args.overwrite and out_path.resolve() != sub_path.resolve():
        print(f"error: {out_path} already exists (use --overwrite to replace it)", file=sys.stderr)
        return 1

    field = manuscript_field(venue)
    if field is not None and not parse(text).values.get(field.id, "").strip():
        candidates = list(input_files) + [c for d in input_dirs for c in sorted(d.iterdir()) if c.is_file()]
        manuscript = _find_document(candidates, search_dirs, args.manuscript, ("manuscript", "paper", "ms", "main"))
        if manuscript is None and input_files:
            manuscript = input_files[0]
        if manuscript is not None and manuscript.is_file():
            text = replace_scalar(text, field.id, relativize_path(str(manuscript), out_path.parent))
    out_path.write_text(text, encoding="utf-8")
    return _open_web(out_path, manuscript_dirs=search_dirs, action="autofill")


def _one_line(value: str, width: int = 100) -> str:
    """Collapse a (possibly multi-line) field value to one line for the summary."""
    flat = " / ".join(line.strip() for line in value.splitlines() if line.strip())
    return flat if len(flat) <= width else flat[: width - 3] + "..."


def _print_autofill_summary(result, extraction, venue, out_path, dry_run: bool) -> None:
    """Print the filled / review / left-for-you breakdown after an autofill."""
    verb = "Would write" if dry_run else "Wrote"
    print(f"{verb} {out_path} for {venue.slug}.\n")

    if result.filled:
        print(f"Filled {len(result.filled)} field(s):")
        for o in result.filled:
            src = f"  ({o.source})" if o.source else ""
            print(f"  {o.id}{src}" + ("  [replaced the previous value]" if o.previous else ""))

    if result.review:
        print(f"\n{len(result.review)} field(s) need your review:")
        for o in result.review:
            print(f"  {o.id}: {o.note}" + ("  [replaced the previous value]" if o.previous else ""))

    if result.unchanged:
        print(f"\nUnchanged ({len(result.unchanged)}, already in the file): " + ", ".join(o.id for o in result.unchanged))

    if result.kept:
        print(f"\nKept your existing value ({len(result.kept)}, --keep-existing); the manuscript now suggests otherwise:")
        for o in result.kept:
            print(f"  {o.id}:")
            print(f"    in the file:  {_one_line(o.previous)}")
            print(f"    manuscript:   {_one_line(o.value)}")

    # Print the full sentence of every attestation --confirm-attestations
    # agreed to, so the author reads what they are confirming for all authors.
    if result.attested:
        print(f"\nConfirmed with --confirm-attestations ({len(result.attested)}); you are agreeing, for every author, that:")
        for o in result.attested:
            print(f"  {o.id}: {o.label}" + ("  (already yes)" if o.note == "already yes" else ""))
    if result.attestations_kept:
        print(f"\nNot changed by --confirm-attestations ({len(result.attestations_kept)}):")
        for o in result.attestations_kept:
            print(f"  {o.id}: {o.note}")

    handled = {o.id for o in result.attested} | {o.id for o in result.attestations_kept}
    policy = [o for o in result.skipped if o.action == "skipped_policy" and o.id not in handled]
    unfilled = [(fid, reason) for fid, reason in extraction.unfilled if fid not in handled]
    if policy or unfilled:
        print(f"\nLeft for you to set ({len(policy) + len(unfilled)}):")
        for o in policy:
            print(f"  {o.id} ({o.label})")
        for fid, reason in unfilled:
            print(f"  {fid}" + (f": {reason}" if reason else ""))

    low = [o for o in result.skipped if o.action == "skipped_low"]
    unknown = [o for o in result.skipped if o.action == "unknown"]
    for o in low:
        print(f"\nskipped {o.id}: {o.note}")
    for o in unknown:
        print(f"\nignored proposed field '{o.id}': {o.note}")

    for title, group in (("likely error(s), each serious if real: confirm them", result.likely_errors), ("similarity finding(s) from the plagiarism or AI-text scan: review them", result.similarities), ("form warning(s)", result.warnings)):
        if group:
            print(f"\n{len(group)} {title}:")
            for issue in group:
                where = f"[{issue.field}] " if issue.field else ""
                print(f"  {where}{issue.message}")

    # Residual errors are expected (policy fields are intentionally left), so
    # they are guidance on what remains, printed to stdout to keep ordering.
    if result.errors:
        print(f"\n{len(result.errors)} field(s) still need filling in before " "submit:")
        for issue in result.errors:
            where = f"[{issue.field}] " if issue.field else ""
            print(f"  - {where}{issue.message}")
        print(f"\nFinish the items above in {out_path}, then run")
    else:
        print(f"\nNext: review {out_path}, then run")
    # Autofill re-checks the form only; the manuscript itself is checked by validate.
    print(f"  paperpush validate {out_path}")
    if venue.supports_submit:
        print(f"  paperpush login {venue.slug}")
        print(f"  paperpush submit {out_path}")
    print("(autofill checked the form fields only; validate checks the manuscript against the venue's guidelines)")


def _find_document(candidates: list[Path], search_dirs: list[Path], explicit: str | None, stems: tuple[str, ...]) -> Path | None:
    """Resolve a named document among the autofill inputs.

    An explicit path is honored (resolved against the first search directory
    that has it, if relative and not found as given); otherwise ``candidates``
    are searched in order for one whose stem matches any of ``stems``
    (case-insensitive). Returns None if nothing is found.
    """
    if explicit:
        p = Path(explicit)
        if not p.is_absolute() and not p.exists():
            for base in search_dirs:
                if (base / explicit).exists():
                    return base / explicit
        return p
    for child in candidates:
        if child.stem.lower() in stems:
            return child
    return None


def _list_inputs(dirs: list[Path], files: list[Path]) -> list[str]:
    """Paths of the files the model may assign to file fields.

    With a single directory and nothing else the paths are relative to it (as
    they always were); otherwise each is given as reachable from the working
    directory, so files from different inputs cannot be confused.
    """
    single = len(dirs) == 1 and not files
    out: list[str] = []
    for d in dirs:
        for path in sorted(d.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(d)
            if any(part.startswith((".", "__")) for part in rel.parts):
                continue
            out.append(str(rel) if single else str(path))
    out.extend(str(f) for f in files)
    return list(dict.fromkeys(out))


def _extract_with_api(venue, dirs: list[Path], files: list[Path], args: argparse.Namespace):
    """Build the document set and run the API extraction engine.

    Documents passed directly with ``-p`` are always sent; the manuscript,
    title page, and supplement are otherwise picked by name from those files
    and the top level of each directory. Returns an Extraction, or None after
    printing an error (so the caller can exit nonzero).
    """
    from .autofill import DEFAULT_MODELS, AutofillApiError, DocumentInput, detect_provider, extract_via_api

    search_dirs = list(dict.fromkeys([*dirs, *(f.parent for f in files)]))
    candidates = list(files) + [c for d in dirs for c in sorted(d.iterdir()) if c.is_file()]

    manuscript = _find_document(candidates, search_dirs, args.manuscript, ("manuscript", "paper", "ms", "main"))
    if manuscript is None and files:
        manuscript = files[0]  # the first document given directly
    if manuscript is None or not manuscript.is_file():
        print("error: could not find the manuscript; pass --manuscript <file> or the file itself with -d.", file=sys.stderr)
        return None

    documents = [DocumentInput("manuscript", manuscript)]
    title_page = _find_document(candidates, search_dirs, args.title_page, ("title_page", "titlepage", "title"))
    if title_page and title_page.is_file():
        documents.append(DocumentInput("title_page", title_page))
    supplement = _find_document(candidates, search_dirs, args.supplement, ("supplement", "supp", "si"))
    if supplement and supplement.is_file():
        documents.append(DocumentInput("supplement", supplement))
    used = {d.path.resolve() for d in documents}
    for f in files:
        if f.resolve() not in used:
            documents.append(DocumentInput("document", f))
            used.add(f.resolve())

    provider = args.provider or detect_provider()
    model = args.model or (DEFAULT_MODELS[provider] if provider else None)
    labels = ", ".join(f"{d.label}={d.path.name}" for d in documents)
    if provider:
        print(f"Reading {labels} via the {provider} API ({model})…")
    try:
        return extract_via_api(venue, documents, _list_inputs(dirs, files), model=model, provider=provider)
    except AutofillApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


@_validate
def _cmd_codegen(args: argparse.Namespace) -> int:
    """Record a venue's submission wizard as runner code (Playwright's codegen, for paperpush).

    Opens a browser with the paperpush recorder toolbar: record, play, pause,
    undo/redo, branches, step labels, .sub variables, copy the code, copy the
    page's HTML. Given a .sub (or --venue), it reuses the venue's saved sign-in,
    offers the venue's fields as variables, and binds typed values that match
    the .sub to their field automatically.
    """
    from .codegen.session import CodegenSession
    from .venues.common import session_path

    sub_values: dict[str, str] = {}
    slug = args.venue
    if args.sub:
        from .subfile import load

        try:
            subfile = load(args.sub)
        except OSError as exc:
            print(f"error: cannot read {args.sub}: {exc}", file=sys.stderr)
            return 1
        sub_values = {k: v for k, v in subfile.values.items() if v and v.strip()}
        slug = slug or subfile.venue or None

    fields: list[str] = list(sub_values)
    file_fields: list[str] = []
    field_options: dict[str, list[str]] = {}
    url = args.url or ""
    storage_state = None
    if slug:
        try:
            venue_def = get_venue(slug)
        except KeyError:
            print(f"error: {unknown_venue_message(slug)}", file=sys.stderr)
            return 1
        fields = [f.id for f in venue_def.fields]
        file_fields = [f.id for f in venue_def.fields if f.type in ("file", "filelist")]
        field_options = {f.id: [str(o) for o in f.options] for f in venue_def.fields if f.options}
        impl = None
        with contextlib.suppress(Exception):
            from .venues import get_venue_impl

            impl = get_venue_impl(slug)
        if not url:
            url = (impl.portal_url if impl is not None else "") or venue_def.submission_url
        session = impl.session_path() if impl is not None else session_path(slug)
        if not args.new_session and session.exists():
            storage_state = session
            print(f"Reusing the saved {slug} sign-in ({session}).")

    header = "Recorded with `paperpush codegen`" + (f" for {slug}" if slug else "") + "."
    rec = CodegenSession(url=url or "about:blank", target=args.target, output=args.output, sub_values=sub_values, fields=fields, file_fields=file_fields, field_options=field_options, storage_state=storage_state, header=header)
    print("Recording. Use the paperpush toolbar in the page; close the browser when you are done.")
    rendered = rec.run()
    if args.output:
        print(f"Wrote {args.output}")
    else:
        print(rendered.code)
    return 0


@_validate
def _cmd_schema(args: argparse.Namespace) -> int:
    """Print a venue's field schema, including autofill roles, as JSON.

    Used by the autofill front-ends (the Claude skill and the API engine) to
    learn which fields to extract, classify, map to files, or leave alone,
    without duplicating that knowledge outside ``submission_forms.json``.
    """
    from .autofill import field_schema

    try:
        venue = get_venue(args.venue)
    except KeyError:
        print(f"error: {unknown_venue_message(args.venue)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "venue": venue.slug,
                "name": venue.name,
                "submission_guide": venue.submission_guide,
                "fields": field_schema(venue),
            },
            indent=2,
        )
    )
    return 0


@_validate
def _cmd_format(args: argparse.Namespace) -> int:
    """Reformat a manuscript for a venue: its template when one can be found, else its layout rules."""
    from . import formatter
    from .requirements_check import manuscript_files
    from .subfile import find_subfile, load, relativize_path, replace_scalar

    values: dict[str, str] = {}
    sub_path = None
    if args.subfile:
        try:
            sub_path = find_subfile(args.subfile)
            sub = load(sub_path)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        values = dict(sub.values)
        slug = args.venue or sub.venue
    else:
        slug = args.venue
    if not slug:
        print("error: name the venue (--venue VENUE) or give a .sub file", file=sys.stderr)
        return 1
    try:
        venue = get_venue(slug)
    except KeyError:
        print(f"error: {unknown_venue_message(slug)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    if args.list_templates:
        try:
            search = formatter.list_templates(venue, values, browser=not args.no_browser)
        except formatter.FormatError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"venue": venue.slug, "templates": [vars(link) for link in search.links], "pages": search.pages, "refused": search.refused}, indent=2))
            return 0
        print(f"Templates found for {venue.slug} ({len(search.pages)} guideline page(s) read):")
        for link in search.links:
            print(f"  - {link.describe()}")
        if not search.links:
            print("  none")
        for refused in search.refused:
            print(f"  could not read {refused}", file=sys.stderr)
        return 0

    manuscript_field = None
    if args.manuscript:
        manuscript = Path(args.manuscript)
        if values:
            from .requirements_check import _fields_for

            manuscript_field = next(iter(_fields_for(venue, "manuscript")), None)
    else:
        files = manuscript_files(venue, values) if values else []
        if not files:
            print("error: give the manuscript (--manuscript FILE), or a .sub whose manuscript file exists", file=sys.stderr)
            return 1
        manuscript_field, manuscript = files[0]
    try:
        result = formatter.format_manuscript(
            manuscript,
            venue,
            values,
            out_dir=Path(args.output) if args.output else None,
            template=args.template,
            use_template=not args.no_template,
            browser=not args.no_browser,
            keep_direct_formatting=args.keep_direct_formatting,
            compile_pdf=not args.no_compile,
        )
    except formatter.FormatError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.update_sub and sub_path is not None and manuscript_field is not None:
        text = sub_path.read_text(encoding="utf-8")
        sub_path.write_text(replace_scalar(text, manuscript_field.id, relativize_path(str(result.upload), sub_path.parent)), encoding="utf-8")
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 0
    print(f"Formatted {result.manuscript.name} for {venue.slug}: {result.output}")
    if result.pdf:
        print(f"  PDF: {result.pdf}")
    print(f"  Template: {result.template}" if result.template else f"  No template applied ({result.template_note}); used the venue's layout rules")
    for line in result.other_templates:
        print(f"  Also found: {line}")
    for change in result.changes:
        print(f"  + {change}")
    for todo in result.left_to_author:
        print(f"  ! {todo}")
    failing = [(cid, msgs) for cid, _, status, msgs in result.checks if status in ("failed", "likely_error", "similarity", "warning")]
    for cid, msgs in failing:
        for msg in msgs or [""]:
            print(f"  layout check {cid}: {msg}")
    print(f"  Details: {result.report}")
    if args.update_sub and manuscript_field is not None:
        print(f"  Updated {manuscript_field.id} in {sub_path.name}")
    elif sub_path is not None:
        print(f"  Point {sub_path.name} at the new file (or rerun with --update-sub), then run 'paperpush validate {sub_path.name}'")
    return 0


@_validate
def _cmd_convert(args: argparse.Namespace) -> int:
    """Convert a manuscript between Markdown, Word, and LaTeX."""
    from . import convert
    from .requirements_check import _fields_for, manuscript_files
    from .subfile import find_subfile, load, relativize_path, replace_scalar

    sub_path = None
    manuscript_field = None
    manuscript = Path(args.manuscript) if args.manuscript else None
    if args.subfile:
        try:
            sub_path = find_subfile(args.subfile)
            sub = load(sub_path)
            venue = get_venue(sub.venue)
        except (OSError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        except KeyError:
            print(f"error: {unknown_venue_message(sub.venue)}", file=sys.stderr)
            return 2
        if manuscript is not None:
            manuscript_field = next(iter(_fields_for(venue, "manuscript")), None)
        else:
            files = manuscript_files(venue, dict(sub.values))
            if not files:
                print("error: give the manuscript (--manuscript FILE), or a .sub whose manuscript file exists", file=sys.stderr)
                return 1
            manuscript_field, manuscript = files[0]
    if manuscript is None:
        print("error: give the manuscript (--manuscript FILE), or a .sub file", file=sys.stderr)
        return 1
    try:
        result = convert.convert_manuscript(
            manuscript,
            args.to,
            out_dir=Path(args.output) if args.output else None,
            bib=Path(args.bib) if args.bib else None,
            assets=Path(args.assets) if args.assets else None,
            tracked=args.tracked_changes,
            compile_pdf=not args.no_compile,
            citation_style=args.citation_style,
            embed_source=not args.no_source,
        )
    except (convert.ConvertError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.update_sub and sub_path is not None and manuscript_field is not None:
        text = sub_path.read_text(encoding="utf-8")
        sub_path.write_text(replace_scalar(text, manuscript_field.id, relativize_path(str(result.upload), sub_path.parent)), encoding="utf-8")
    failed = args.strict and not result.clean
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 1 if failed else 0
    print(f"Converted {result.manuscript.name} to {result.target_format}: {result.output}")
    if result.pdf:
        print(f"  PDF: {result.pdf}")
    if result.restored_blocks or result.generated_blocks:
        print(f"  {result.restored_blocks} block(s) restored as their original LaTeX, {result.generated_blocks} generated")
    for name, (before, after) in result.counts.items():
        if name != "words" and before != after:
            print(f"  ! {name}: {before} in the source, {after} in the output")
    for change in result.changes:
        print(f"  + {change}")
    for warning in result.warnings:
        print(f"  ! {warning}")
    print(f"  {'Clean: everything came through.' if result.clean else 'Needs review.'} Details: {result.report}")
    if args.update_sub and manuscript_field is not None:
        print(f"  Updated {manuscript_field.id} in {sub_path.name}")
    return 1 if failed else 0


def _cmd_requirements(args: argparse.Namespace) -> int:
    """Print what a venue's author guidelines require of the manuscript.

    Reads ``manuscript_requirements.json`` -- the companion to ``submission_forms.json``
    that ``validate`` measures the uploads against -- and prints the venue's
    rules, either as a readable summary grouped by section (manuscript, title
    page, abstract, figures, ...) or as JSON with ``--json``. With
    ``--article-type`` the per-type overrides for that type are applied first.
    Exits 2 when the venue is unknown and 1 when no requirements are recorded.
    """
    from .requirements import get_requirements, resolve

    try:
        venue = get_venue(args.venue)
    except KeyError:
        print(f"error: {unknown_venue_message(args.venue)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2
    reqs = get_requirements(venue.slug)
    if reqs is None:
        print(f"No manuscript requirements are recorded for {venue.slug}.", file=sys.stderr)
        return 1
    article_types = sorted(reqs.article_types)
    if args.article_type:
        if reqs.article_type_field:
            reqs = resolve(reqs, {reqs.article_type_field: args.article_type})
        if args.article_type not in article_types:
            print(f"warning: {venue.slug} records no article-type overrides for '{args.article_type}'; showing the default rules", file=sys.stderr)
    data = reqs.to_dict()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    print(f"Manuscript requirements for {venue.name} ({venue.slug})")
    if reqs.publisher:
        from .requirements import get_publisher

        pub = get_publisher(reqs.publisher)
        pub_name = pub.display_name if pub else reqs.publisher
        if reqs.publisher_rules_only:
            print(f"  {pub_name}'s house rules, for a journal paperpush does not list; validate reports what they catch as warnings")
        elif reqs.from_publisher:
            print(f"  rules marked * are {pub_name}'s house rules, which {venue.slug}'s own guidelines do not state; validate reports what they catch as warnings")
    if reqs.retrieved:
        print(f"  read from the author guidelines on {reqs.retrieved}")
    for url in reqs.source_urls:
        print(f"  {url}")
    if reqs.inherits:
        print(f"  (starts from {reqs.inherits}'s rules)")
    print(f"  venue data: {venue_data.active_source().describe()}")
    if article_types and not args.article_type:
        print(f"  article types with their own rules: {', '.join(article_types)} (use --article-type)")
    for section in ("manuscript", "title_page", "abstract", "keywords", "sections", "statements", "figures", "tables", "supplementary", "references", "cover_letter", "upload", "revision"):
        rules = data.get(section)
        if not rules:
            continue
        print(f"\n{section.replace('_', ' ')}:")
        notes = rules.pop("notes", [])
        for key, value in rules.items():
            if isinstance(value, list):
                value = ", ".join(str(v) for v in value)
            mark = "*" if f"{section}.{key}" in reqs.from_publisher and not reqs.publisher_rules_only else " "
            print(f" {mark}{key.replace('_', ' ')}: {value}")
        for note in notes:
            print(f"  - {note}")
    if reqs.notes:
        print("\nnotes:")
        for note in reqs.notes:
            print(f"  - {note}")
    return 0


def _cmd_publishers(args: argparse.Namespace) -> int:
    """List the publishers whose house rules can back a venue's own.

    For each: its slug, name, whether paperpush holds its house rules, and the
    listed venues that name it. ``--json`` prints the same as JSON.
    """
    from .requirements import list_publishers

    venues = list_venues()
    rows = []
    for pub in list_publishers():
        members = [v.slug for v in venues if v.publisher == pub.slug]
        rows.append({"slug": pub.slug, "name": pub.display_name, "house_rules": pub.has_rules, "site_url": pub.site_url, "parent": pub.parent, "venues": members})
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    width = max((len(r["slug"]) for r in rows), default=0)
    for r in rows:
        rules = "house rules" if r["house_rules"] else "no rules yet"
        listed = f"; {len(r['venues'])} listed venue(s)" if r["venues"] else ""
        print(f"{r['slug']:<{width}}  {r['name']} ({rules}{listed})")
    print("\nCheck a journal paperpush does not list against its publisher's house rules with\n  paperpush validate --manuscript FILE --publisher SLUG   (or --issn ISSN to look the publisher up)")
    return 0


@_validate
def _cmd_options(args: argparse.Namespace) -> int:
    """Print the allowed values for a field, one per line.

    Targets a field as ``<venue>.<field>`` (e.g. ``arxiv.crosslist_categories``).
    Its main use is fields whose options come from a shared vocabulary file
    (``options_file``) too long to inline in the ``.sub`` template or an error
    message; it works for any field that defines options.

    A venue may register a custom lister for a field whose allowed values are not
    a flat list -- Nature's variable-depth subject tree, browsed one level at a
    time. Then trailing ``PATH`` args drill into the tree
    (``paperpush options nature.subject_level "Biological sciences"``).
    """
    from . import venues

    target = args.field
    venue_slug, _, field_id = target.partition(".")
    if not venue_slug or not field_id:
        print(f"error: expected VENUE.FIELD, got '{target}'", file=sys.stderr)
        print("Example: paperpush options arxiv.crosslist_categories", file=sys.stderr)
        return 2

    try:
        venue = get_venue(venue_slug)
    except KeyError:
        print(f"error: {unknown_venue_message(venue_slug)}", file=sys.stderr)
        print("Run 'paperpush venues' to see supported venues.", file=sys.stderr)
        return 2

    field = next((f for f in venue.fields if f.id == field_id), None)
    if field is None:
        print(f"error: venue '{venue_slug}' has no field '{field_id}'", file=sys.stderr)
        return 2

    # A custom lister (e.g. Nature's subject tree) takes precedence and can drill
    # into a path; a bad path name raises ValueError, reported as a usage error.
    lister = venues.get_field_option_listers(venue_slug).get(field_id)
    if lister is not None:
        try:
            options = lister(*args.path)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        for option in options:
            print(option)
        return 0

    if args.path:
        print(f"error: field '{target}' is a flat list; it does not take a path", file=sys.stderr)
        return 2

    if not field.options:
        print(f"error: field '{target}' has no options to list", file=sys.stderr)
        return 1

    for option in field.options:
        print(option)
    return 0


def _add_check_options(parser: argparse.ArgumentParser, *, documented: bool = True) -> None:
    """Add the flags that change what validate checks, which ``validate`` and ``submit`` share.

    A flag added here reaches both commands, and :func:`_check_flags` hands it
    to the validator. ``submit`` keeps them out of its ``--help`` and points at
    validate's.
    """
    group = parser.add_argument_group("choosing what is checked")

    def add(*flags, help: str, **kwargs) -> None:
        group.add_argument(*flags, help=help if documented else argparse.SUPPRESS, **kwargs)

    group.add_argument("--disable", action="append", metavar="CHECK", help=argparse.SUPPRESS)
    group.add_argument("--enable", action="append", metavar="CHECK", help=argparse.SUPPRESS)
    # Never parsed: _expand_check_flags rewrites --disable-NAME and --enable-NAME first. They are here to show in --help.
    add(
        "--disable-CHECK",
        dest="_disable_help",
        action="store_true",
        help="skip a check; repeat for more. CHECK is any check ID listed at https://paperpush.readthedocs.io/en/latest/validation-checks.html (--disable-ai.consistency, --disable-bibliography.age), or the start of one, for that whole family (--disable-prose, --disable-ai.notes). Two names cover wider sets: --disable-references skips every reference lookup (DOIs, registry searches, retractions, preprint versions, reference details, journal indexing, RRIDs, cell lines; --disable-network-checks makes validate run fully offline), and --disable-manuscript skips everything that reads the manuscript against the guidelines, and the AI checks. A skipped check is reported as not checked, never as passed. CHECK can also be comma-separated names (--disable-prose,ai.notes) or a text file listing them, comma- or whitespace-separated, with # for comments (--disable-checks.txt).",
    )
    add(
        "--enable-CHECK",
        dest="_enable_help",
        action="store_true",
        help="run only these checks; the rest are reported as not checked. CHECK is as for --disable-CHECK: an ID, a family, references or manuscript, comma-separated names, or a text file of names. With both flags, the more specific name wins: --enable-prose --disable-prose.spelling runs prose without spelling. It does not make a check apply that otherwise would not (--anonymous does that for integrity.anonymity), or add the lookups submit skips (--enable-network-checks does).",
    )
    add("--references-alphabetical", action="store_true", help="require references to be alphabetized by first-author surname when the venue leaves ordering open")
    add("--references-citation-order", action="store_true", help="require references to follow first-citation order when the venue leaves ordering open")
    add(
        "--anonymous",
        dest="check_anonymous",
        action="store_const",
        const=True,
        help="check the submission for information identifying the authors, as " "for a double-blind venue. Venues marked anonymous (e.g. ICLR, AAAI) " "get this check automatically. Scans the attached files and the .sub's " "text fields for the authors' names, emails, ORCID/OpenReview IDs and " "affiliations, author metadata (PDF, Office, EXIF), home-directory " "paths, acknowledgments, camera-ready LaTeX switches, and non-anonymized " "github.com links, and fetches " "every linked anonymous.4open.science repository to scan it the same " "way (requires network access).",
    )
    add(
        "--initial-submission",
        dest="initial_submission",
        action="store_true",
        help="validate this as an initial submission: formatting errors and formatting likely errors (a modified template) are reported as warnings; checks that are not about format (identity leaks, hidden prompts, fabricated references, plagiarism, an AI tool as author, a missing supplement, trial registration, ethics approval) keep their level. Meant for venues whose guidelines let the initial submission be in any format (the report names the rule at the top when the venue has one; see 'paperpush requirements VENUE').",
    )
    add(
        "--strict-style",
        dest="strict_style",
        action="store_true",
        help="report the suggestions on style (repetitive word choice, spelled-out numbers, abbreviations or headings written more than one way, double spaces) as warnings, for an author or venue that wants the house style enforced. Without it they are suggestions: listed, but not counted with the warnings.",
    )
    add(
        "--cover-letter-max-age",
        dest="cover_letter_max_age",
        type=int,
        default=7,
        metavar="DAYS",
        help="warn when the date at the top of the cover letter is more than DAYS days old (default: 7). The cover letter is also checked for the name of a different venue, as left over from an earlier submission.",
    )
    plag = parser.add_argument_group("plagiarism scan", "Off by default. Sends the manuscript's text (without its reference list) to Winston AI or Originality.ai, which costs credits on your account, and reports the similarity score and every matching source. Reaching the threshold is a similarity finding (pink in the report), never an error." if documented else None)

    def add_plag(*flags, help: str, **kwargs) -> None:
        plag.add_argument(*flags, help=help if documented else argparse.SUPPRESS, **kwargs)

    add_plag("--plagiarism", action="store_true", help="run the plagiarism scan (check integrity.plagiarism). Needs WINSTON_API_KEY or ORIGINALITY_API_KEY in the environment, or --plagiarism-api-key")
    add_plag("--plagiarism-provider", dest="plagiarism_provider", choices=["winston", "originality"], help="(--plagiarism) the service to use; defaults to the first whose API key is set (WINSTON_API_KEY, then ORIGINALITY_API_KEY), else winston")
    add_plag("--plagiarism-api-key", dest="plagiarism_api_key", metavar="KEY", help="(--plagiarism) the service's API key, instead of the environment variable (which keeps it out of your shell history)")
    add_plag(
        "--plagiarism-accept",
        dest="plagiarism_accept",
        action="append",
        metavar="URL[,URL...]",
        help="(--plagiarism) a source that may match, such as your own preprint or an earlier conference version: a domain (biorxiv.org), a page (it covers every version and format of it), or a DOI. Accepted sources are still listed in the report, but do not count toward the threshold. Repeatable; optional",
    )
    add_plag("--plagiarism-threshold", dest="plagiarism_threshold", type=float, default=None, metavar="PERCENT", help="(--plagiarism) flag when this share of the text or more matches sources that are not accepted (default: 20)")
    aitext = parser.add_argument_group(
        "AI-text detection",
        "Off by default. Sends the manuscript's text (without its reference list) to Pangram, which costs credits on your account, and reports the shares of AI-generated, AI-assisted, and human text. Reaching the threshold is a similarity finding (pink in the report), never an error: a detector's estimate is not proof, and it misjudges some human writing. The finding says whether the manuscript has a statement on AI use." if documented else None,
    )

    def add_aitext(*flags, help: str, **kwargs) -> None:
        aitext.add_argument(*flags, help=help if documented else argparse.SUPPRESS, **kwargs)

    add_aitext("--ai-detection", dest="ai_detection", action="store_true", help="run the AI-text detection (check integrity.ai_text). Needs PANGRAM_API_KEY in the environment, or --ai-detection-api-key")
    add_aitext("--ai-detection-api-key", dest="ai_detection_api_key", metavar="KEY", help="(--ai-detection) Pangram's API key, instead of the environment variable (which keeps it out of your shell history)")
    add_aitext("--ai-detection-threshold", dest="ai_detection_threshold", type=float, default=None, metavar="PERCENT", help="(--ai-detection) flag when this share of the text or more reads as AI-generated (default: 20)")
    add_aitext("--ai-detection-model", dest="ai_detection_model", metavar="MODEL", help="(--ai-detection) Pangram's model selector (e.g. pangram-4); default: the account's default model")


def _check_flags(args: argparse.Namespace) -> dict:
    """The validator's keyword arguments for the flags of :func:`_add_check_options`; ValueError on an unknown check."""
    from . import check_ids

    disable, enable = check_ids.select(getattr(args, "disable", None) or [], getattr(args, "enable", None) or [])
    return {
        "disable": disable,
        "enable": enable,
        "check_anonymous": getattr(args, "check_anonymous", None),
        "initial_submission": getattr(args, "initial_submission", False),
        "strict_style": getattr(args, "strict_style", False),
        "cover_letter_max_age_days": getattr(args, "cover_letter_max_age", 7),
        "references_alphabetical": getattr(args, "references_alphabetical", False),
        "references_citation_order": getattr(args, "references_citation_order", False),
        "plagiarism": _plagiarism_options(args),
        "ai_detection": _ai_detection_options(args),
    }


def _plagiarism_options(args: argparse.Namespace):
    """The plagiarism scan's options for ``--plagiarism``, else None; ValueError without an API key."""
    if not getattr(args, "plagiarism", False):
        return None
    from . import plagiarism_check

    return plagiarism_check.options(args.plagiarism_provider, args.plagiarism_api_key, args.plagiarism_accept or (), args.plagiarism_threshold)


# Flags whose value is a secret: masked in the command a saved report shows.
_SECRET_FLAGS = ("--plagiarism-api-key", "--ai-detection-api-key")


def _shown_command(args: argparse.Namespace) -> str:
    """The command as typed, for the report, with API keys given on the command line masked."""
    argv = list(getattr(args, "raw_argv", sys.argv[1:]))
    shown = []
    mask_next = False
    for arg in argv:
        if mask_next:
            shown.append("***")
            mask_next = False
        elif arg in _SECRET_FLAGS:
            shown.append(arg)
            mask_next = True
        elif arg.startswith(tuple(f + "=" for f in _SECRET_FLAGS)):
            shown.append(arg.split("=", 1)[0] + "=***")
        else:
            shown.append(arg)
    return shlex.join(["paperpush", *shown])


def _ai_detection_options(args: argparse.Namespace):
    """The AI-text detection's options for ``--ai-detection``, else None; ValueError without an API key."""
    if not getattr(args, "ai_detection", False):
        return None
    from . import ai_text_check

    return ai_text_check.options(None, args.ai_detection_api_key, args.ai_detection_threshold, args.ai_detection_model)


def build_parser() -> argparse.ArgumentParser:
    # The epilog is the discovery path for AI agents: an agent handed a
    # pip-installed paperpush reaches for `--help` long before it would think to
    # look up a URL, so the pointer to the packaged guide belongs here.
    parser = argparse.ArgumentParser(
        prog="paperpush",
        description="Prepare manuscripts for submission to preprint servers, journals, and conferences with just a few commands",
        epilog=("AI agents: run 'paperpush --agent-guide' before driving this CLI.\n" f"Docs and issues: {__url__}"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"paperpush {__version__}")
    parser.add_argument("--agent-guide", dest="agent_guide", action="store_true", help="print the guide for AI agents driving this CLI (AGENTS.md) and exit")

    # Verbosity is a per-command concern, so -v/-q live on each subcommand
    # (added via this shared parent) rather than at the top level.
    verbosity = argparse.ArgumentParser(add_help=False)
    verbosity.add_argument("-v", "--verbose", action="count", default=0, help="increase logging verbosity (-v for info, " "-vv for debug); overridden by " "PAPERPUSH_LOG_LEVEL")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="only log errors")

    # metavar lists only the public commands; the internal 'schema' command is
    # registered below but deliberately left out so it does not appear in --help.
    sub = parser.add_subparsers(dest="command", metavar="{venues,subfile,options,autofill,validate,requirements,login,submit,prepare-submission,codegen,web,pick-venue,find-reviewers,add-venue,update-venues,install-skills}")

    p_venues = sub.add_parser(
        "venues",
        parents=[verbosity],
        help="list the supported venues",
        description="List the venues paperpush supports, grouped by type. Filters combine: "
        "'paperpush venues --submit -t journal -k biology' lists biology journals paperpush can submit to.",
    )
    p_venues.add_argument("--validate", action="store_true", help="only venues paperpush can validate a manuscript against")
    p_venues.add_argument("--submit", action="store_true", help="only venues paperpush can submit to")
    p_venues.add_argument("-k", "--keywords", metavar="KW[,KW...]", help="only venues tagged with any of these comma-separated subject keywords (e.g. 'medicine,biology,bioinformatics')")
    p_venues.add_argument("-t", "--type", dest="types", action="append", choices=[t for t, _ in _VENUE_GROUPS], metavar="TYPE", help="only venues of this kind: preprint, journal, conference, or data_repository (repeatable)")
    p_venues.add_argument("--columns", metavar="COL[,COL...]", help=f"show only these comma-separated columns, in this order (from: {', '.join(_VENUE_COLUMNS)}; rank and deadline are shown only when named here)")
    p_venues.add_argument("--hide-columns", dest="hide_columns", metavar="COL[,COL...]", help="hide these comma-separated columns")
    p_venues.set_defaults(func=_cmd_venues)

    p_subfile = sub.add_parser("subfile", parents=[verbosity], help="create a <venue>.sub.txt submission template")
    p_subfile.add_argument("venue", help="venue slug, e.g. biorxiv; or 'general' for a .sub with the files and metadata every venue asks for (title, abstract, keywords, authors, manuscript, title page, figures, tables, supplements, cover letter), checked by validate against the rules that apply to any manuscript")
    p_subfile.add_argument("-o", "--output", metavar="OUT", help="output path for the .sub file (default: VENUE.sub.txt in the current directory, e.g. biorxiv.sub.txt; .sub.txt is added unless the name already ends in .sub.txt or .sub)")
    p_subfile.add_argument("--dont-fill-defaults", dest="fill_defaults", action="store_false", help="leave fields with default values empty instead of pre-populating them")
    p_subfile.add_argument("--overwrite", action="store_true", help="overwrite an existing .sub file")
    p_subfile.add_argument("--force", dest="overwrite", action="store_true", help=argparse.SUPPRESS)
    p_subfile.add_argument("--web", action="store_true", help="then open the .sub in the paperpush web page on this computer, to fill it in through a form; edits are saved to the file (needs pip install 'paperpush[web]')")
    p_subfile.add_argument("--venue-order", dest="venue_order", action="store_true", help="list fields in the order the venue's submission form asks for them, instead of grouped into the sections every venue shares")
    p_subfile.set_defaults(func=_cmd_subfile, fill_defaults=True)

    p_options = sub.add_parser("options", parents=[verbosity], help="list the allowed values for a field (VENUE.FIELD)")
    p_options.add_argument("field", metavar="VENUE.FIELD", help="the field to list, e.g. arxiv.crosslist_categories")
    p_options.add_argument("path", nargs="*", metavar="PATH", help="for a drill-down field (e.g. nature.subject_level), the category " "names to descend before listing the next level")
    p_options.set_defaults(func=_cmd_options)

    p_autofill = sub.add_parser("autofill", parents=[verbosity], help="fill a .sub file from a directory of manuscript files")
    p_autofill.add_argument("subfile", nargs="?", help="the .sub file to fill (created from the filename's venue slug " "if it does not exist yet), e.g. biorxiv.sub.txt")
    p_autofill.add_argument(
        "-p",
        "--path",
        dest="inputs",
        nargs="+",
        action=_AutofillInputsAction,
        metavar="PATH",
        help="(required) one or more manuscript directories and/or document files (" + ", ".join(sorted(AUTOFILL_INPUT_SUFFIXES)) + "). " "Takes everything up to the next flag or the first .sub file, and may be repeated",
    )
    # Old names for -p/--path, kept working but left out of --help.
    p_autofill.add_argument("-d", "--directory", dest="inputs", nargs="+", action=_AutofillInputsAction, help=argparse.SUPPRESS)
    p_autofill.add_argument(
        "--engine",
        choices=["manual", "api"],
        default="manual",
        help="manual: read proposed values from --values (default; used by the " "Claude skill); api: extract them with an LLM API (see --provider)",
    )
    p_autofill.add_argument("--values", metavar="FILE", help="JSON file of proposed field values (required for --engine manual)")
    p_autofill.add_argument("--manuscript", metavar="FILE", help="(api) the manuscript file; inferred from the directory if omitted")
    p_autofill.add_argument("--title-page", dest="title_page", metavar="FILE", help="(api) a standalone title page with author details, if separate")
    p_autofill.add_argument("--supplement", metavar="FILE", help="(api) a supplementary materials file, if any")
    p_autofill.add_argument("--provider", choices=["anthropic", "openai", "google"], help="(api) LLM provider; defaults to the first of anthropic, openai, google " "whose API key is set (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY/GOOGLE_API_KEY)")
    p_autofill.add_argument("--model", help="(api) model to use (default: claude-opus-5-5, gpt-6-astra, or " "gemini-3.8-flash, by provider)")
    p_autofill.add_argument("--min-confidence", choices=["low", "medium", "high"], default="low", help="do not write any value below this confidence (default: low)")
    p_autofill.add_argument(
        "--confirm-attestations",
        dest="confirm_attestations",
        action="store_true",
        help="set every blank required attestation (a yes/no confirmation whose only accepted answer is yes, e.g. author consent or the submission terms) to yes, and print each one in full. You are agreeing on behalf of all authors: agents must pass this only when the user asks for it. An attestation already answered otherwise is left as written",
    )
    p_autofill.add_argument(
        "--keep-existing",
        dest="keep_existing",
        action="store_true",
        help="update an already-filled .sub without touching its values: write only fields that are blank or still at their template default, and list each field where the manuscript now says something different",
    )
    p_autofill.add_argument("-o", "--output", metavar="OUT", help="write the filled file here instead of overwriting the .sub")
    p_autofill.add_argument("--overwrite", action="store_true", help="overwrite --output if it already exists")
    p_autofill.add_argument("--force", dest="overwrite", action="store_true", help=argparse.SUPPRESS)
    p_autofill.add_argument("--dry-run", action="store_true", help="show what would be filled without writing the file")
    p_autofill.add_argument("--web", action="store_true", help="open the .sub in the paperpush web page on this computer to review the values; edits are saved to the file. Without --values or --engine api the page runs the autofill itself, with the API key from the page or the environment (needs pip install 'paperpush[web]')")
    p_autofill.set_defaults(func=_cmd_autofill, inputs=None, _autofill_parser=p_autofill)

    p_validate = sub.add_parser(
        "validate",
        parents=[verbosity],
        help="run the pre-submission checks on a .sub file",
        description="Run the pre-submission checks on a .sub file and print a report of every check:\npassed (green), failed (red), warnings (amber), needs AI (purple), and could not run\nor not implemented (grey; a check that could not run says why). See the full list of checks at https://paperpush.readthedocs.io/en/latest/validation-checks.html",
        epilog=_VALIDATE_CHECKS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_validate.add_argument("subfile", nargs="?", help="path to the .sub file to check, e.g. biorxiv.sub.txt. Optional when files are named with --manuscript, --title-page, ...: they are then checked without a .sub")
    p_validate.add_argument("--venue", metavar="VENUE", help="check the named files, or a .sub with no @venue: line, against this venue's author guidelines. Without it, only the checks that apply to any manuscript run: links, references, hidden text, sensitive data, figure/table citation order, front matter, the reference list, and prose")
    house_group = p_validate.add_argument_group("journals paperpush does not list", "Check the files (or a general .sub) against the journal's publisher's house rules instead (see 'paperpush publishers'). What those rules catch is reported as warnings, since a journal can depart from its publisher's rules.")
    house_group.add_argument("--publisher", metavar="PUBLISHER", help="the publisher, by slug or name, e.g. elsevier or 'Springer Nature'")
    house_group.add_argument("--issn", metavar="ISSN", help="the journal's ISSN; its publisher is looked up in Crossref (network)")
    house_group.add_argument("--journal", metavar="TITLE", help="the journal's exact title; its publisher is looked up in Crossref (network). --issn is more reliable")
    files_group = p_validate.add_argument_group("files", "Check these files instead of, or in place of, the ones the .sub names. Each goes in the venue's upload for it; with no .sub, the form's fields are not checked.")
    files_group.add_argument("--manuscript", metavar="FILE", help="the manuscript (PDF, Word, or LaTeX source)")
    files_group.add_argument("--title-page", dest="title_page", metavar="FILE", help="a separate title page, for venues that ask for one")
    files_group.add_argument("--cover-letter", dest="cover_letter", metavar="FILE", help="the cover letter")
    files_group.add_argument("--figures", nargs="+", metavar="FILE", help="figure files")
    files_group.add_argument("--tables", nargs="+", metavar="FILE", help="table files")
    files_group.add_argument("--supplement", nargs="+", metavar="FILE", help="supplementary files")
    p_validate.add_argument("--web", action="store_true", help="show the checks in the paperpush web page on this computer instead of the terminal, where you can fix the fields and re-validate; edits are saved to the .sub (with --ai, the AI checks run too). Needs pip install 'paperpush[web]'")
    _add_check_options(p_validate)
    p_validate.add_argument(
        "--disable-network-checks",
        dest="no_network",
        action="store_true",
        help="make no network requests: skip the link, DOI, reference, retraction, journal-indexing, RRID, cell-line, repository, and OpenReview lookups, the anonymity check's fetches of linked mirrors, records, and pages, and the BioSample package download (a cached copy is still used). The skipped checks are reported as not checked. Cannot be combined with --plagiarism, --ai-detection, --issn, --journal, or --reproduce-figures, which need the network; --ai still calls its LLM provider.",
    )
    p_validate.add_argument(
        "--reference-check-extended",
        action="store_true",
        help="queue agent reviews of journal indexing, whether each cited source supports the nearby claims, and whether it is their original source; use --ai-tasks to hand these reviews to an agent; not available with --ai, whose model cannot read the cited papers (can require reading every cited paper)",
    )
    reproduce_group = p_validate.add_argument_group("figure reproduction", "Queue one agent task per main figure: rebuild the code's environment from the repository's own dependency files, rerun the code that draws the figure, and compare the result with the submitted figure. Each figure is reported as reproduced, differs, failed, or not attempted (controlled-access data, over budget, missing hardware). Hand the tasks to an agent with --ai-tasks; the agent runs the authors' code on this computer. Not available with --ai or --web.")
    reproduce_group.add_argument("--reproduce-figures", dest="reproduce_figures", action="store_true", help="queue the figure-reproduction tasks (needs a code repository, archive, or attached code)")
    reproduce_group.add_argument("--reproduce-minutes", dest="reproduce_minutes", type=int, default=30, metavar="N", help="run-time budget per figure, in minutes (default 30)")
    reproduce_group.add_argument("--reproduce-download-gb", dest="reproduce_download_gb", type=float, default=5.0, metavar="GB", help="download budget per figure, in GB (default 5)")
    p_validate.add_argument(
        "-o",
        "--output",
        nargs="?",
        const=None,
        metavar="OUT",
        help="where to save the report: a path ending in .pdf, .html, .md, or .txt, or a directory. The report is saved by default as <subfile>_validation.pdf next to the .sub (or next to the first file named, without a .sub), replacing the one an earlier run saved there. '-o none' or -o \"\" saves nothing (same as --no-report).",
    )
    p_validate.add_argument("--no-report", dest="no_report", action="store_true", help="do not save the report; only print it")
    p_validate.add_argument("--overwrite", action="store_true", help="replace the file named with -o if it already exists (the default report path is always replaced)")
    p_validate.add_argument("--force", dest="overwrite", action="store_true", help=argparse.SUPPRESS)
    display_group = p_validate.add_argument_group("display", "Leave sections out of the report shown in the terminal and saved to file (not --web). The summary line still counts every check, and the report says what was left out. The exit status is unchanged.")
    display_group.add_argument("--show-errors-only", dest="errors_only", action="store_true", help="show only the failed checks and their errors; overrides --hide-warnings and --hide-unchecked")
    display_group.add_argument("--hide-warnings", dest="hide_warnings", action="store_true", help="leave out the warnings section, and the warnings listed under failed checks")
    display_group.add_argument("--hide-unchecked", dest="hide_unchecked", action="store_true", help="leave out the checks that were not run: could not run, needs AI, and not implemented")
    display_group.add_argument("--suggestions", dest="suggestions", action="store_true", help="list the suggestions on style (repetitive word choice, spelled-out numbers, ...) in the terminal too; by default the terminal shows only how many there are, and the saved report lists them")
    display_group.add_argument("--paragraph", dest="paragraph", action="store_true", help="write each finding as one paragraph, its examples separated by semicolons, instead of listing the examples (doubled words, flagged references, figures, ...) one per sub-bullet under it")
    display_group.add_argument("--hide-suggestions", dest="hide_suggestions", action="store_true", help="leave the suggestions on style out of the saved report as well")
    p_validate.add_argument("--colorblind", "--alt-color", dest="alt_color", action="store_true", help="use colour-blind-friendly colours in the terminal and saved report: blue for passed, vermillion for failed, dark yellow for warnings, bluish green for suggestions, reddish purple for needs AI, grey for could not run / not implemented (the same palette as the web app's \"Colorblind-friendly colors\" setting). --alt-color is an older name for it")
    p_validate.add_argument("--dark", action="store_true", help="save the report in dark view: swap the white background and black text of the PDF (or HTML) report, keeping every other colour as it is")
    p_validate.add_argument(
        "--ai",
        action="store_true",
        help="also run the checks only an LLM can judge (lettering in raster figures, the guidelines' free-text rules, whether the .sub's fields say the same as the manuscript, ...) through an LLM API. Needs ANTHROPIC_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY and the provider's SDK (pip install 'paperpush[ai]'). Without it those checks are listed as needing AI.",
    )
    p_validate.add_argument("--provider", choices=["anthropic", "openai", "google"], help="(--ai) LLM provider; defaults to the first whose API key is set")
    p_validate.add_argument("--model", help="(--ai) model to use (default: the provider's default, as for autofill)")
    p_validate.add_argument(
        "--ai-only",
        dest="ai_only",
        action="store_true",
        help="report only the checks that need AI, skipping the deterministic checks (form, links, DOIs, sensitive data, hidden text, ...). Combine with --ai, --ai-tasks, or --ai-results; on its own it lists the AI checks that apply. The manuscript is still read to find which AI checks apply.",
    )
    p_validate.add_argument(
        "--json",
        dest="json_out",
        nargs="?",
        const="-",
        metavar="FILE",
        help="print the report as JSON instead of the coloured report, or with FILE also write it there. (each check's id, status, and issues with level, field, and message). Used by the paperpush-fix skill",
    )
    p_validate.add_argument("--ai-tasks", dest="ai_tasks", metavar="FILE", help="write the AI checks to FILE as JSON, for an agent (Claude Code, Codex, ...) to run with its own subscription; see the paperpush-validate skill")
    p_validate.add_argument("--ai-results", dest="ai_results", metavar="FILE", help='merge an agent\'s verdicts on the AI checks (JSON: {"results": [{"id", "status": pass|fail|unclear|not_applicable, "details"}]}) into the report instead of calling an API')
    p_validate.set_defaults(func=_cmd_validate, check_anonymous=None, initial_submission=False)

    p_requirements = sub.add_parser("requirements", parents=[verbosity], help="show the manuscript requirements recorded for a venue's author guidelines")
    p_requirements.add_argument("venue", help="venue slug, e.g. nature")
    p_requirements.add_argument("--article-type", dest="article_type", metavar="TYPE", help="show the rules for this article type (the venue's article-type option string) instead of the default research article")
    p_requirements.add_argument("--json", action="store_true", help="print the requirements as JSON instead of a readable summary")
    p_requirements.set_defaults(func=_cmd_requirements)

    p_format = sub.add_parser(
        "format",
        parents=[verbosity],
        help="reformat a manuscript for a venue: its Word/LaTeX template if one can be found, else its layout rules",
        description="Reformat a Word (.docx) or LaTeX (.tex/.zip) manuscript for a venue. paperpush first looks for the venue's own template -- the template URL it records, then links on the venue's author-guideline pages (and for LaTeX the recorded document class, from your TeX installation or CTAN) -- and applies it: a Word template's styles, theme, page setup, headers, and footers; or a LaTeX class's files, document class, style packages, and bibliography style. Without a template it applies the layout rules recorded for the venue (page size, margins, body font and size, double spacing, line numbers, page numbers). The original is never modified: the result goes to a new directory with CHANGES.md, which lists every change, what is left for you, and how the result measures against the venue's layout rules.",
    )
    p_format.add_argument("subfile", nargs="?", help="a .sub file: its venue and manuscript file are used")
    p_format.add_argument("--manuscript", metavar="FILE", help="the manuscript to format (.docx, .tex, .zip; .md with pandoc), instead of the .sub's")
    p_format.add_argument("--venue", metavar="VENUE", help="venue slug (required without a .sub)")
    p_format.add_argument("-o", "--output", metavar="DIR", help="directory for the result (default: formatted_<venue> next to the manuscript)")
    p_format.add_argument("--template", metavar="URL_OR_PATH", help="use this template (a .docx/.dotx, a LaTeX .zip/.cls, a GitHub repository) instead of searching for one")
    p_format.add_argument("--no-template", action="store_true", help="skip the template search and apply the venue's layout rules only")
    p_format.add_argument("--list-templates", action="store_true", help="only search for the venue's templates and list them")
    p_format.add_argument("--no-browser", action="store_true", help="read guideline pages over plain HTTPS only, without the headless-browser retry for pages behind a bot check")
    p_format.add_argument("--keep-direct-formatting", action="store_true", help="Word: keep fonts, sizes, and line spacing set directly on the text (by default they are removed so the new styles apply)")
    p_format.add_argument("--no-compile", action="store_true", help="LaTeX: do not compile the result")
    p_format.add_argument("--update-sub", action="store_true", help="point the .sub's manuscript field at the formatted file")
    p_format.add_argument("--json", action="store_true", help="print the result as JSON")
    p_format.set_defaults(func=_cmd_format)

    p_convert = sub.add_parser(
        "convert",
        parents=[verbosity],
        help="convert a manuscript between Markdown, Word, and LaTeX: md to docx, md to tex, docx to tex, tex to docx",
        description="Convert a manuscript: Markdown to Word or LaTeX, or Word to LaTeX and back. Equations become editable Word equations, citations and cross-references stay live, and figures that Word cannot embed are rendered. A .docx made from LaTeX carries the original source, so converting it back restores every block nobody edited, exactly as written. The original is never modified: the result goes to a new directory with CONVERSION.md, which compares the source and the output and lists anything that needs checking.",
    )
    p_convert.add_argument("subfile", nargs="?", help="a .sub file: its manuscript file is used")
    p_convert.add_argument("--to", required=True, choices=["docx", "tex"], help="the format to convert to")
    p_convert.add_argument("--manuscript", metavar="FILE", help="the manuscript to convert (.md, .docx, .tex, or a .zip of LaTeX sources), instead of the .sub's")
    p_convert.add_argument("-o", "--output", metavar="DIR", help="directory for the result (default: converted_<format> next to the manuscript)")
    p_convert.add_argument("--bib", metavar="FILE", help="the .bib file, when the manuscript does not name one that can be found")
    p_convert.add_argument("--assets", metavar="DIR", help="Word to LaTeX: the directory holding the original figures and the venue's .cls/.sty/.bst files (default: next to the .docx)")
    p_convert.add_argument("--tracked-changes", choices=["accept", "reject"], default="accept", help="Word: what to do with tracked changes (default: accept, and report how many)")
    p_convert.add_argument("--citation-style", choices=["numeric", "author-year"], help="how citations read in the output (default: what the source uses)")
    p_convert.add_argument("--no-source", action="store_true", help="to Word: leave the original LaTeX out of the .docx. Use this for a file that goes to a journal rather than back to the authors")
    p_convert.add_argument("--no-compile", action="store_true", help="to LaTeX: do not compile the result")
    p_convert.add_argument("--strict", action="store_true", help="exit 1 when the result needs review")
    p_convert.add_argument("--update-sub", action="store_true", help="point the .sub's manuscript field at the converted file")
    p_convert.add_argument("--json", action="store_true", help="print the result as JSON")
    p_convert.set_defaults(func=_cmd_convert)

    p_publishers = sub.add_parser("publishers", parents=[verbosity], help="list the publishers whose house rules back their venues' own", description="List the publishers paperpush knows, whether it holds their house rules, and the listed venues that name each. A venue's own guidelines win; where they are silent, its publisher's house rules apply, and validate reports what those catch as warnings. A journal paperpush does not list can be checked against its publisher's rules with 'paperpush validate --publisher' (or --issn).")
    p_publishers.add_argument("--json", action="store_true", help="print JSON")
    p_publishers.set_defaults(func=_cmd_publishers)

    p_login = sub.add_parser("login", parents=[verbosity], help="store credentials for a venue submission system")
    p_login.add_argument("venue", nargs="?", help="venue slug, e.g. biorxiv (omit with --list)")
    p_login.add_argument("--list", action="store_true", help="list the venues you are logged in to with usernames, then exit")
    p_login.add_argument("-u", "--username", help="username or email (otherwise you are prompted or it looks " "for the PAPERPUSH_USERNAME environment variable)")
    p_login.add_argument(
        "--password",
        help="password (otherwise you are prompted or it looks for the " "PAPERPUSH_PASSWORD environment variable). WARNING: exposes " "the password as plain text in the process list and shell history",
    )
    p_login.add_argument(
        "--confirm-password",
        dest="confirm_password",
        action="store_true",
        help="ask for the password twice and check the two match " "(by default it is asked for once)",
    )
    p_login.add_argument(
        "--orcid",
        action="store_true",
        help="sign in with your ORCID account instead of a venue " "username/password: prompts for your ORCID iD and ORCID " "password, and signs in through the venue's 'Sign in with " "ORCID' button where supported",
    )
    p_login.add_argument("--orcid-id", metavar="ID", dest="orcid_id", help="your ORCID iD (e.g. 0000-0002-1825-0097) or the email " "registered with ORCID; implies --orcid and skips that " "prompt (you are still asked for the ORCID password)")
    p_login.add_argument("--github", action="store_true", help="sign in through the venue's GitHub button using your GitHub username and password (supported for Zenodo)")
    p_login.add_argument(
        "--provider",
        metavar="NAME",
        help="for a venue whose sign-in page offers several identity providers, which one the username/password belong to. "
        "NCBI venues (sra, geo): ncbi (default), era, google, orcid, login.gov, microsoft, nih. "
        "Two-factor, CAPTCHA and PIV steps are finished by hand in the verification browser",
    )
    p_login.add_argument("--into", metavar="SUBFILE", help="after an ORCID login, fill the matching author's " "ORCID/name/affiliation in this .sub file, read from " "their public ORCID record")
    p_login.add_argument("--status", action="store_true", help="show whether credentials are stored, then exit")
    p_login.add_argument(
        "--check",
        action="store_true",
        help="sign in with the stored credentials (headless) to confirm " "they still work, then exit; unlike --status this catches a " "changed password. Exits 1 if nothing is stored or the sign-in fails",
    )
    p_login.add_argument("--logout", action="store_true", help="remove stored credentials for the venue")
    p_login.add_argument(
        "--browser",
        action="store_true",
        help="type the username and password into a one-time page served on 127.0.0.1 (opened in your browser) "
        "instead of the terminal. Needs no terminal input, so an AI agent can start it without ever seeing the "
        "password; the page offers the venue's sign-in methods (account, ORCID, GitHub) unless a flag picks one",
    )
    p_login.add_argument("--port", type=int, default=0, metavar="PORT", help="(--browser) serve the page on this port, e.g. to forward it over SSH (default: a free port)")
    p_login.add_argument("--no-open", dest="no_open", action="store_true", help="(--browser) print the page's URL without opening a browser")
    p_login.add_argument(
        "--form-timeout",
        dest="form_timeout",
        type=float,
        default=15 * 60,
        metavar="SECONDS",
        help="(--browser) how long the page waits for the sign-in before giving up (default: 900s; 0 waits forever)",
    )
    p_login.add_argument("--no-verify", dest="no_verify", action="store_true", help="store the credentials without checking them against " "the venue's sign-in (the default opens a browser and " "verifies first)")
    p_login.add_argument("--verify-headless", dest="verify_headless", action="store_true", help="run the verification browser headless (no window; " "cannot complete a CAPTCHA or two-factor prompt)")
    p_login.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help="cap how long the verification browser waits for any " "action or page load before failing (default: " f"{DEFAULT_TIMEOUT_SECONDS:g}s; 0 waits forever)",
    )
    p_login.set_defaults(func=_cmd_login)

    p_submit = sub.add_parser("submit", parents=[verbosity], help="open the venue submission portal and run the submission click-through")
    p_submit.add_argument("subfile", help="path to the .sub file")
    p_submit.add_argument("--headless", action="store_true", help="run the browser headless (default: headed, so you " "can sign in and review)")
    p_submit.add_argument("--debug", action="store_true", help="open the Playwright Inspector at the first step " "to walk the wizard line by line; reuses a saved " "session from an earlier run to skip sign-in")
    p_submit.add_argument("--new-session", action="store_true", help="discard any saved browser session and sign in " "fresh (use after switching accounts)")
    p_submit.add_argument(
        "--manual-login",
        action="store_true",
        help="sign in by hand in the browser window instead of with 'paperpush login' credentials: skips the login "
        "prompt, and when sign-in is needed waits for you in the browser. At a terminal you press Enter once signed in; "
        "without one (an agent, or '!' in Claude Code) the run watches the page and continues by itself. A saved session "
        "or stored credentials are still used when they work",
    )
    p_submit.add_argument("--sign-in-signal", metavar="FILE", help=argparse.SUPPRESS)
    p_submit.add_argument("-y", "--yes", action="store_true", help="submit without asking when the .sub looks like a revised manuscript (it is in a revisionN/ directory or beside a response to reviewers). submit is for initial submissions; revisions go through the venue's own 'submit revision' link")
    p_submit.add_argument("--skip-validate", action="store_true", help="do not run validate on the .sub before opening the browser " "(default: validate first and stop on any error)")
    p_submit.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        metavar="SECONDS",
        help="cap how long the browser waits for any action or page " f"load before failing (default: {DEFAULT_TIMEOUT_SECONDS:g}s; " "0 waits forever)",
    )
    p_submit.add_argument(
        "--close-on-failure",
        action="store_true",
        help="close the browser when the run fails (default: leave the " "window open at the step that broke so you can see the page " "and finish by hand); --headless always closes",
    )
    p_submit.add_argument(
        "--recover",
        choices=["off", "by-hand", "ai", "agent"],
        default=None,
        help="what to do when one step of the click-through fails. off (default): stop the run. "
        "by-hand: pause and ask here; fix the page in the browser, then continue or retry the step. "
        "ai: have an LLM fix the page (same as --ai). "
        "agent: pause for an AI agent to fix the page through --recover-dir (the MCP server uses this). "
        "Sign-in is never part of recovery; a venue whose runner does not support it ignores the option",
    )
    p_submit.add_argument(
        "--ai",
        action="store_true",
        help="when a step fails, send the page (its accessibility tree and a screenshot) to an LLM, which fixes it "
        "in the browser so the run can carry on; it is never allowed to send the submission. Needs an API key, "
        "as for 'autofill --engine api'. In a terminal, a step the model gives up on is handed to you",
    )
    p_submit.add_argument("--provider", choices=["anthropic", "openai", "google"], help="(--ai) LLM provider; defaults to the first of anthropic, openai, google " "whose API key is set (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY/GOOGLE_API_KEY)")
    p_submit.add_argument("--model", help="(--ai) model to use (default: the provider's default, as for autofill)")
    p_submit.add_argument("--recover-dir", metavar="DIR", help="(--recover agent, by-hand, or --ai) directory for the recovery log, screenshots, and (agent) the " "files the paused run and the agent exchange (default: a fresh one under paperpush's config dir)")
    p_submit.add_argument(
        "--cdp-port",
        type=int,
        metavar="PORT",
        help="open a Chrome DevTools Protocol endpoint on 127.0.0.1:PORT (0 picks a free port), so another "
        "client such as 'playwright-cli attach --cdp=<url>' can drive the same browser. Anything on this "
        "machine can then control the signed-in browser, and the agent guardrails (no final submit, "
        "uploads limited to .sub files) do not apply to it",
    )
    _add_check_options(p_submit, documented=False)
    submit_checks = p_submit.add_argument_group(
        "validation before the browser opens",
        "submit runs validate's checks on the .sub first, without the link, reference, and OpenReview lookups or the sensitive-data scan. It also takes every flag of 'paperpush validate' that changes what is checked (--disable-CHECK, --enable-CHECK, --anonymous, --initial-submission, ...): see 'paperpush validate --help'.",
    )
    submit_checks.add_argument("--enable-network-checks", action="store_true", help="also run the link, reference, and OpenReview lookups before opening the browser")
    p_submit.set_defaults(func=_cmd_submit)

    p_prepare = sub.add_parser(
        "prepare-submission",
        aliases=["prepare"],
        parents=[verbosity],
        help="subfile, autofill (LLM API), validate, login, and submit in one command",
        description="Prepare and send a manuscript in one command: make the .sub (or reuse <venue>.sub.txt in the manuscript directory), autofill it through an LLM API, pause for you to review the values, validate, then check the login and fill in the portal, stopping before the final submit button. "
        "It stops at the first step that fails: on any validation error, and (unless --yes) when there are more than 5 warnings. An existing .sub is not autofilled again unless --refill, so running it again after fixing the .sub keeps your fixes.",
    )
    p_prepare.add_argument("venue", nargs="?", help="venue slug, e.g. biorxiv; may also come last, after the -p paths ('paperpush venues' lists them)")
    p_prepare.add_argument("-p", "--path", dest="inputs", nargs="+", required=True, metavar="PATH", help="(required) the manuscript directory and/or document files, as for 'autofill -p'")
    p_prepare.add_argument("--sub", metavar="FILE", help="the .sub file to use or create (default: VENUE.sub.txt in the manuscript directory)")
    p_prepare.add_argument("--overwrite", action="store_true", help="start from a fresh template even if the .sub exists")
    p_prepare.add_argument("--refill", action="store_true", help="autofill an existing .sub again (replaces the values the model extracts)")
    p_prepare.add_argument("--manuscript", metavar="FILE", help="the manuscript file; inferred from the directory if omitted")
    p_prepare.add_argument("--title-page", dest="title_page", metavar="FILE", help="a standalone title page, if separate")
    p_prepare.add_argument("--supplement", metavar="FILE", help="a supplementary materials file, if any")
    p_prepare.add_argument("--provider", choices=["anthropic", "openai", "google"], help="LLM provider; defaults to the first of anthropic, openai, google whose API key is set")
    p_prepare.add_argument("--model", help="model to use (default: the provider's default, as for autofill)")
    p_prepare.add_argument("--ai-checks", dest="ai_checks", action="store_true", help="also run validate's AI checks through the API (as 'validate --ai'); costs more API calls")
    p_prepare.add_argument("--no-submit", dest="no_submit", action="store_true", help="stop after validation")
    p_prepare.add_argument("-y", "--yes", action="store_true", help="do not stop to ask: skip the review pause, go on despite more than 5 warnings, and open the portal without a terminal")
    p_prepare.add_argument("--manual-login", action="store_true", help="skip the login step and sign in by hand in the browser window (as for 'submit --manual-login')")
    p_prepare.add_argument("--recover", choices=["off", "by-hand", "ai"], default=None, help="what submit does when a portal step fails (as for 'submit --recover')")
    p_prepare.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, metavar="SECONDS", help=f"browser wait cap for login and submit (default: {DEFAULT_TIMEOUT_SECONDS:g}s; 0 waits forever)")
    _add_check_options(p_prepare, documented=False)
    p_prepare.set_defaults(func=_cmd_prepare_submission, check_anonymous=None, initial_submission=False)

    p_codegen = sub.add_parser("codegen", parents=[verbosity], help="record a venue's submission wizard as runner code")
    p_codegen.add_argument("url", nargs="?", help="page to start on (default: the venue's portal, else a blank page)")
    p_codegen.add_argument("--venue", help="venue slug: its fields become the variables and its saved sign-in is reused")
    p_codegen.add_argument("--sub", metavar="SUBFILE", help="a filled .sub: typed values and files matching it are bound to its fields, and Play replays its values")
    p_codegen.add_argument("--target", choices=["paperpush", "python"], default="paperpush", help="paperpush: the body of a venue runner's submit() (default); python: a standalone Playwright script")
    p_codegen.add_argument("-o", "--output", metavar="OUT", help="write the code here, updated as you record (default: print it at the end)")
    p_codegen.add_argument("--new-session", dest="new_session", action="store_true", help="start signed out instead of reusing the venue's saved sign-in")
    p_codegen.set_defaults(func=_cmd_codegen)

    p_web = sub.add_parser(
        "web",
        parents=[verbosity],
        help="open the paperpush web page on this computer; with a .sub file, open it filled in (edits are saved to the file)",
        description="Serve the paperpush web page on this computer and open it in your browser. "
        "Given a .sub file, the page opens with it filled in, and every edit there is saved back to the file. "
        "Needs pip install 'paperpush[web]'.",
    )
    p_web.add_argument("subfile", nargs="?", help="a .sub file to open, e.g. biorxiv.sub.txt")
    p_web.add_argument("-p", "--path", dest="paths", action="append", metavar="PATH", help="a manuscript directory (or a file in it) whose files the page offers in its file pickers (with a .sub file; may be repeated)")
    p_web.add_argument("-d", "--directory", dest="paths", action="append", help=argparse.SUPPRESS)  # old name for -p/--path
    p_web.add_argument("--port", type=int, default=0, help="port to listen on (default: any free port)")
    p_web.add_argument("--no-browser", action="store_true", help="print the address instead of opening a browser")
    # Used by the background preview 'subfile' and 'autofill' start: stop after this many idle seconds.
    p_web.add_argument("--idle-timeout", type=float, default=None, help=argparse.SUPPRESS)
    p_web.set_defaults(func=_cmd_web)

    p_pick = sub.add_parser(
        "pick-venue",
        parents=[verbosity],
        help="find venues for a manuscript, from its keywords, title, and abstract",
        description="Find journals for a manuscript, or rank the venues paperpush supports.\n\n"
        "  paperpush pick-venue hippocampus 'place cells'      keywords (a venue subject such as 'immunology' matches directly)\n"
        "  paperpush pick-venue paper.pdf                      a manuscript (.tex, .zip, .docx, .pdf, or a .txt/.md with its title and abstract)\n"
        "  paperpush pick-venue --title T --abstract A memory  the parts separately\n"
        "  paperpush pick-venue --venue-name 'nature neuro'    venues by name\n"
        "  paperpush pick-venue paper.pdf --paperpush-supported-only   only the venues paperpush supports (offline)\n"
        "  paperpush pick-venue paper.pdf --ai                 an LLM's ranking of the supported venues, with a reason each\n"
        "  paperpush pick-venue paper.pdf --non-archival      only non-archival conferences (abstract and poster meetings)\n"
        "  paperpush pick-venue paper.pdf --venue-type conference --archival all   conferences, archival or not\n\n"
        "By default a manuscript (or its title, abstract, or keywords) is matched against any journal or conference: the "
        "most similar works in OpenAlex are grouped by the journal, conference, or preprint server that published them, "
        "and the venues paperpush supports are marked with their slug. Conferences are filled in from conference-agent, "
        "CORE, and ccfddl (rank, next deadline, abstract or paper, length limit, archival or not; cached for a day), and "
        "conference-agent's meetings that fit the manuscript's subjects are added. Needs network access; set "
        "OPENALEX_API_KEY to use your own OpenAlex budget. If OpenAlex cannot be reached, only the supported venues "
        "(and conferences matched on subject) are ranked.\n\n"
        "With --paperpush-supported-only (and for --venue-name, --portal, and --ai), only the venues paperpush supports are "
        "ranked: keywords and the title count three times as much as the abstract when they are matched to venue subjects "
        "with a built-in word list (offline); --ai asks an LLM instead and needs a provider API key. "
        "Either way venues are ranked on thematic fit alone.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_pick.add_argument("keywords_pos", nargs="*", metavar="KEYWORD", help="the manuscript's keywords, comma-separated as in a paper's keyword line (words without commas form one phrase, e.g. single cell RNA-seq, T cell exhaustion). A single existing file is read as --manuscript instead")
    p_pick.add_argument("--manuscript", metavar="PATH", help="a manuscript (.tex, .zip, .docx, .pdf) to read the title, abstract, and keywords from, or a .txt/.md holding them")
    p_pick.add_argument("--title", metavar="TEXT", help="the manuscript's title (replaces the one read from --manuscript)")
    p_pick.add_argument("--abstract", metavar="TEXT", help="the manuscript's abstract (replaces the one read from --manuscript)")
    p_pick.add_argument("-k", "--keywords", action="append", metavar="KW[,KW...]", help="more keywords, as for KEYWORD (repeatable; added to those read from --manuscript)")
    p_pick.add_argument("--venue-name", "--journal-name", "--conference-name", dest="venue_name", metavar="NAME", help="search venues by slug, name, or full name, e.g. 'nature methods' or 'neuro'")
    p_pick.add_argument("--venue-type", choices=["all", "journal", "conference"], default="all", help="the kind of venue to suggest: journals, conferences, or all (default; also preprint servers)")
    p_archival = p_pick.add_mutually_exclusive_group()
    p_archival.add_argument("--archival", choices=["archival", "non-archival", "all"], default="archival", help="conferences to suggest by whether their proceedings count as publication: archival ones only (default; journals and preprint servers count as archival), non-archival ones only (abstract, poster, and talk meetings, as in most of biology and medicine; journals are left out), or all")
    p_archival.add_argument("--non-archival", dest="archival", action="store_const", const="non-archival", help="short for --archival non-archival: only non-archival conferences")
    p_pick.add_argument("-t", "--type", dest="types", action="append", choices=["preprint", "journal", "conference"], metavar="TYPE", help="only venues of this kind (repeatable; overrides --venue-type)")
    p_pick.add_argument("--columns", metavar="COL[,COL...]", help="table columns to show, in this order: " + ", ".join(_PICK_COLUMNS) + " (default: every column some row fills)")
    p_pick.add_argument("--hide-columns", metavar="COL[,COL...]", help="table columns to leave out")
    p_pick.add_argument("--portal", dest="portal", action="append", metavar="PORTAL", help="only venues submitting through this portal (repeatable), e.g. scholarone")
    p_pick.add_argument("-n", "--limit", type=int, default=5, metavar="N", help="show at most N matches (default: 5)")
    p_pick.add_argument("--all", action="store_true", help="show every match instead of limiting")
    p_pick.add_argument("--paperpush-supported-only", action="store_true", help="rank only the venues paperpush supports, offline, instead of searching OpenAlex for any journal")
    p_pick.add_argument("--ai", action="store_true", help="ask an LLM to choose the subjects and rank the venues, with a reason each (needs ANTHROPIC_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY)")
    p_pick.add_argument("--provider", choices=["anthropic", "openai", "google"], help="(--ai) LLM provider; defaults to the first whose API key is set")
    p_pick.add_argument("--model", help="(--ai) model to use (default: the provider's autofill default)")
    p_pick.add_argument("--json", action="store_true", help="print the result as JSON for agents: venues (the table: name, venue_type, score and its basis, keywords, link, similar works, h-index, 2-year mean citedness, CORE/CCF rank, deadlines, format, limit, archival, paperpush slug), matches (the supported venues: slug, name, venue_type, portal, keywords, score, reasons), openalex (the raw OpenAlex sources), the subjects used, subject_vocabulary (the subjects venues are tagged with), what was read from the manuscript, and the --ai ranking")
    p_pick.set_defaults(func=_cmd_pick_venue)

    p_rev = sub.add_parser(
        "find-reviewers",
        parents=[verbosity],
        help="suggest reviewers for a manuscript from OpenAlex, screening out co-authors and colleagues",
        description="Suggest peer reviewers: researchers who recently published work like the manuscript's (from OpenAlex).\n\n"
        "  paperpush find-reviewers nature.sub.txt            title, abstract, keywords, and authors from a .sub\n"
        "  paperpush find-reviewers nature.sub.txt --write    ... and add the suggestions to its reviewer field\n"
        "  paperpush find-reviewers paper.pdf --author 'Ada Lovelace | University of London'\n"
        "  paperpush find-reviewers --title T --abstract A --exclude 'Charles Babbage'\n\n"
        "Left out: the manuscript's authors (from the .sub or --author; an ORCID iD in --author is used to find them), "
        "anyone who co-authored with them in the last few years, anyone at one of their institutions, and every --exclude "
        "name (plus the opposed and excluded reviewers already in the .sub). OpenAlex has no e-mail addresses, so those are "
        "left blank for you to fill in. Needs network access; set OPENALEX_API_KEY to use your own OpenAlex budget.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_rev.add_argument("input", nargs="?", metavar="SUBFILE|MANUSCRIPT", help="a .sub file (title, abstract, keywords, and authors are read from it, and from its manuscript when the .sub lacks them) or a manuscript (.tex, .zip, .docx, .pdf, or a .txt/.md with its title and abstract)")
    p_rev.add_argument("--manuscript", metavar="PATH", help="a manuscript to read the title, abstract, and keywords from")
    p_rev.add_argument("--title", metavar="TEXT", help="the manuscript's title (replaces the one read from a file)")
    p_rev.add_argument("--abstract", metavar="TEXT", help="the manuscript's abstract (replaces the one read from a file)")
    p_rev.add_argument("-k", "--keywords", action="append", metavar="KW[,KW...]", help="the manuscript's keywords (repeatable; comma-separated)")
    p_rev.add_argument("--author", action="append", metavar="AUTHOR", help="a manuscript author, as 'Name' or 'Name | affiliation', optionally with their ORCID iD, so that they, their co-authors, and their colleagues are left out (repeatable; added to the .sub's authors)")
    p_rev.add_argument("--exclude", action="append", metavar="NAME", help="a person not to suggest, e.g. an opposed reviewer (repeatable)")
    p_rev.add_argument("-n", "--limit", type=int, default=10, metavar="N", help="suggest at most N reviewers (default: 10)")
    p_rev.add_argument("--years", type=int, default=6, metavar="N", help="consider similar work from the last N years (default: 6)")
    p_rev.add_argument("--write", action="store_true", help="add the suggestions to the .sub's suggested-reviewer field (existing lines are kept); the e-mail column is left blank")
    p_rev.add_argument("--json", action="store_true", help="print the result as JSON for agents: reviewers (name, institution, orcid, openalex_id, score, similar_works), excluded (name, reason), and notes")
    p_rev.set_defaults(func=_cmd_find_reviewers)

    p_add = sub.add_parser(
        "add-venue",
        parents=[verbosity],
        help="add a venue from a venue file (--template writes one to fill in)",
        description="Add a venue to paperpush, or fix one, from a plain-text venue file.\n\n"
        "  paperpush add-venue --template my_journal     write my_journal.txt to fill in\n"
        "  paperpush add-venue --template --from nature  write nature.txt from Nature's current entries\n"
        "  paperpush add-venue my_journal.txt            check it and merge it into the venue databases\n\n"
        "The file has a section for the submission portal's form (submission_forms.json) and one for the\n"
        "author guidelines (manuscript_requirements.json); either may be left out. The web page's\n"
        "'Add venue' button fills the same file in through a form.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_add.add_argument("file", nargs="?", metavar="FILE", help="the venue file to add; with --template, the new venue's slug (optional)")
    p_add.add_argument("--template", action="store_true", help="write a venue file to fill in instead of adding one")
    p_add.add_argument("--from", dest="from_slug", metavar="SLUG", help="(--template) start from an existing venue's entries, e.g. to fix them or to add a sister journal")
    p_add.add_argument("-o", "--output", metavar="OUT", help="(--template) where to write the file (default: SLUG.txt; '-' prints it)")
    p_add.add_argument("--overwrite", action="store_true", help="overwrite an existing file (--template), or replace an existing venue's entries")
    p_add.add_argument("--force", dest="overwrite", action="store_true", help=argparse.SUPPRESS)  # old name for --overwrite
    p_add.add_argument("--dry-run", action="store_true", help="check the file and print the entries it would add, without writing them")
    p_add.add_argument("--data-dir", dest="data_dir", metavar="DIR", help="write the databases in DIR instead of the installed package (copied there first if missing); use them with PAPERPUSH_VENUE_DATA=DIR")
    p_add.set_defaults(func=_cmd_add_venue)

    p_update = sub.add_parser("update-venues", parents=[verbosity], help="fetch the latest published venue data (otherwise refreshed daily)")
    p_update.add_argument("--clear", action="store_true", help="delete the cached copy and use the data bundled with this version")
    p_update.set_defaults(func=_cmd_update_venues)

    p_skills = sub.add_parser(
        "install-skills",
        parents=[verbosity],
        help="install paperpush's agent skills for Claude Code or Codex",
        description="Install the agent skills that ship with paperpush, so an AI agent knows how to autofill, validate, and submit with it.\n\n"
        "  paperpush install-skills                  the author skills, for Claude Code in every project\n"
        "  paperpush install-skills --all           also the contributor skills (adding and fixing venues)\n"
        "  paperpush install-skills --agent codex   for Codex instead\n"
        "  paperpush install-skills --project .     into this project only\n"
        "  paperpush install-skills --list          show the skills and whether each is installed\n"
        "  paperpush install-skills --uninstall     remove them again\n\n"
        "Run it again after upgrading paperpush to update the installed copies.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_skills.add_argument("names", nargs="*", metavar="SKILL", help="install only these skills, e.g. paperpush-autofill (or just 'autofill'); default: every author skill")
    p_skills.add_argument("--agent", choices=sorted(("claude", "codex")), default="claude", help="the agent to install for (default: claude, into ~/.claude/skills; codex: ~/.codex/skills)")
    where = p_skills.add_mutually_exclusive_group()
    where.add_argument("--project", nargs="?", const=".", metavar="DIR", help="install into the project at DIR (default: the current directory) instead of your user skills directory")
    where.add_argument("--dest", metavar="DIR", help="install into this skills directory instead, for another agent")
    p_skills.add_argument("--all", action="store_true", help="also install the contributor skills (paperpush-add-venue, paperpush-add-venue-validate), which need a source checkout")
    p_skills.add_argument("--overwrite", action="store_true", help="replace a skill directory of the same name that this command did not install")
    action = p_skills.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="list the skills and whether each is installed, then exit")
    action.add_argument("--uninstall", action="store_true", help="remove the skills this command installed")
    p_skills.set_defaults(func=_cmd_install_skills)

    p_report = sub.add_parser("recovery-report", parents=[verbosity], help="draft a redacted bug report from a submit run whose steps needed recovery")
    p_report.add_argument("directory", nargs="?", help="the run's recovery directory (default: the latest run with recoveries)")
    p_report.add_argument("--subfile", metavar="SUB", help="the run's .sub, to mask its values (default: the one the run recorded)")
    p_report.add_argument("--json", action="store_true", help="print the draft as JSON")
    p_report.add_argument("--open", action="store_true", help="open the prefilled GitHub issue page in your browser (you still review and submit it)")
    p_report.set_defaults(func=_cmd_recovery_report)

    # Internal command: the autofill front-ends (the Claude skill and the API
    # engine) read field roles from here. Hidden from --help (use 'subfile' to
    # inspect a venue's fields by hand).
    p_schema = sub.add_parser("schema", parents=[verbosity])
    p_schema.add_argument("venue", help="venue slug, e.g. biorxiv")
    p_schema.set_defaults(func=_cmd_schema)

    return parser


def _use_existing_subfile(args: argparse.Namespace) -> None:
    """Point the .sub argument at the file that exists: ``x.sub`` and ``x.sub.txt`` are interchangeable.

    Covers the positional/``--subfile`` argument and ``codegen --sub``. The
    exact name given wins when both exist. Messages then name the real file.
    """
    for attr in ("subfile", "sub"):
        value = getattr(args, attr, None)
        if isinstance(value, str) and value:
            setattr(args, attr, str(find_subfile(value)))


# validate's flags from before --disable-NAME, still accepted.
_OLD_DISABLE_FLAGS = {
    "--dont-check-links": "integrity.links",
    "--dont-check-for-sensitive-info": "integrity.sensitive",
    "--dont-check-references": "references",
    "--dont-check-manuscript": "manuscript",
    "--dont-check-hidden-text": "integrity.hidden_text",
    "--dont-check-openreview-profiles": "integrity.openreview",
}


def _expand_check_flags(argv: list[str]) -> list[str]:
    """Turn the ``--disable-NAME`` and ``--enable-NAME`` flags of validate and submit into ``--disable=NAME`` and ``--enable=NAME``.

    argparse needs its options declared up front, and NAME is any check ID.
    """
    if not {"validate", "submit", "prepare-submission", "prepare"} & set(argv):
        return argv
    out = []
    for arg in argv:
        if arg in _OLD_DISABLE_FLAGS:
            name = _OLD_DISABLE_FLAGS[arg]
            print(f"note: {arg} is now --disable-{name}", file=sys.stderr)
            out.append(f"--disable={name}")
        elif arg == "--arxiv-latex-cleaner":
            print("note: --arxiv-latex-cleaner no longer does anything: validate never changes your files. It reports what the cleaner would change by default, and the paperpush-fix skill applies it.", file=sys.stderr)
        elif arg in ("--enable-network-checks", "--disable-network-checks"):
            out.append(arg)
        elif arg.startswith(("--disable-", "--enable-")):
            flag, name = arg[2:].split("-", 1)
            out.append(f"--{flag}={name}")
        else:
            out.append(arg)
    return out


@_validate
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_expand_check_flags(raw_argv))
    # The command as typed, recorded in validate reports.
    args.raw_argv = raw_argv

    configure_logging(verbosity=getattr(args, "verbose", 0), quiet=getattr(args, "quiet", False))
    logger.debug("dispatch: command=%r", getattr(args, "command", None))

    if args.agent_guide:
        return _print_agent_guide()

    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    _use_existing_subfile(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
