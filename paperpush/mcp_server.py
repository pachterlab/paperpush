"""Model Context Protocol server exposing the paperpush toolkit.

Runs paperpush as an MCP server over stdio so any MCP client (Claude Code,
Claude Desktop, an IDE extension) can browse venues, create and inspect ``.sub``
files, autofill them, validate them, and check which venues have stored
credentials -- with typed arguments and structured results instead of parsed
CLI output.

    paperpush-mcp                 # or: python -m paperpush.mcp_server

Two things shape the design:

**stdio is the protocol channel.** On stdio transport the server's *stdout* is
the JSON-RPC stream, so nothing here may print to it. Every tool returns a
value; diagnostics go through :mod:`logging`, which
:func:`paperpush._logging.configure_logging` points at stderr.

**Paths are resolved explicitly.** The server process has its own working
directory, unrelated to the client's, so a bare ``figures/fig1.pdf`` would mean
different things to the two of them. Every path argument is resolved against an
explicit base -- ``manuscript_dir`` where there is one -- and absolute paths are
always safe. See :func:`_resolve`.

The tool functions below are plain functions with no MCP dependency;
:func:`build_server` registers them on a ``FastMCP`` instance. That keeps the
``mcp`` package an optional install and lets the tests call the tools directly.

**Submitting runs detached.** ``paperpush submit`` fills the portal and then
parks in :func:`~paperpush.venues.common.hold_open`, blocking on ``input()``
forever so the browser stays up for the author to review -- Playwright closes
any browser it launched the moment the process exits. A blocking
``subprocess.run`` therefore cannot both leave that window open *and* return, so
:func:`submit` launches the run in its own session and hands back a pid;
:func:`submit_status` and :func:`submit_close` cover the rest of its life. See
:func:`submit` for why its stdin is a pipe rather than the inherited stream.

One thing is deliberately *not* exposed: ``login``'s credential prompts.
Routing a password through a tool call would write it into the model's context
and the client's transcript. :func:`login` is a *guard* instead: it reports an
existing login, and otherwise either starts ``paperpush login --browser`` (with
``browser=True``: the author types the credentials into a one-time page on
127.0.0.1, and the tool returns only its URL) or hands back the exact command
for the user to run. It runs the terminal login itself only when both
``PAPERPUSH_USERNAME`` and ``PAPERPUSH_PASSWORD`` are already set in the
server's own environment.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal, Optional

from . import __version__
from . import credentials
from . import venue_metrics
from . import venues as venues_pkg
from ._logging import configure_logging
from .autofill import autofill as _apply_autofill
from .autofill import field_schema, parse_extraction
from .database import GENERAL_SLUG, Venue, get_venue, list_venues
from .subfile import default_filename, find_subfile, is_subfile_name, parse as parse_subfile, partial_form_note, subfile_stem, render_template, resolve_paths, write_template
from .validate import Issue
from .validate import validate_report as _run_validate_report

logger = logging.getLogger(__name__)

# How long to let a shelled-out `paperpush login` run before giving up. The
# default sign-in check opens a real browser, so this has to leave room for a
# page load and a CAPTCHA, but not hang the client forever.
LOGIN_TIMEOUT_SECONDS = 300.0
# The headless `login --check` never waits on a human, so it needs only the page
# loads of one sign-in.
LOGIN_CHECK_TIMEOUT_SECONDS = 120.0

# How many lines of a submission's output to hand back per status check. Enough
# to see the step it reached or the traceback that stopped it, without pasting a
# whole run into the conversation.
LOG_TAIL_LINES = 40

Confidence = Literal["low", "medium", "high"]

# Submissions launched by this server, keyed by pid.
#
# This registry is not just bookkeeping for `submit_status` -- it is what keeps
# each run alive. The child blocks on `input()` to hold its browser open, so its
# stdin must stay open; that stdin is the write end of a pipe owned by the Popen
# object here. Drop the reference and CPython finalizes the Popen, closes the
# pipe, the child's `input()` raises EOFError, the process exits, and Playwright
# takes the browser down with it. See :func:`submit`.
_RUNS: dict[int, "SubmissionRun"] = {}
# Recovery directories of closed runs, so recovery_report still finds them by pid.
_CLOSED_RECOVER_DIRS: dict[int, Path] = {}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve(path: str, base: Optional[str] = None) -> Path:
    """Turn a client-supplied path into an absolute one.

    An absolute path is taken as given. A relative one is resolved against
    ``base`` when supplied (the manuscript directory, for tools that have one)
    and against the server's working directory otherwise -- which is rarely
    what the caller means, hence the docstring advice to pass absolute paths.
    """
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    root = Path(base).expanduser() if base else Path.cwd()
    return root / p


def _venue_or_error(slug: str) -> Venue:
    """Look up a venue, raising a ValueError the client can show verbatim."""
    try:
        return get_venue(slug)
    except KeyError:
        from .database import suggest_venues

        known = ", ".join(v.slug for v in list_venues())
        hints = suggest_venues(slug)
        hint = f" Did you mean: {', '.join(hints)}?" if hints else ""
        raise ValueError(f"unknown venue {slug!r}.{hint} Supported venues: {known}") from None


def _slug_from_reference(reference: str) -> str:
    """Resolve a venue reference that may be a slug or a ``.sub`` file.

    Accepts ``biorxiv``, ``biorxiv.sub.txt``, ``biorxiv.sub``, or a path to either -- callers
    (and the people instructing them) tend to use these interchangeably. For an
    existing file the venue recorded *inside* it wins over the filename, since
    the file is the authority on which venue it targets.
    """
    reference = reference.strip()
    if not reference:
        raise ValueError("a venue slug or .sub file path is required")
    path = Path(reference).expanduser()
    if not is_subfile_name(path):
        return reference
    if path.is_file():
        try:
            recorded = parse_subfile(path.read_text(encoding="utf-8")).venue
        except OSError:
            recorded = ""
        return recorded or GENERAL_SLUG
    return subfile_stem(path)


def _load_subfile(subfile: str, base: Optional[str] = None, default_venue: Optional[str] = None) -> tuple[Path, str, Venue]:
    """Read a ``.sub`` file and resolve the venue it targets.

    Returns the resolved path, the file's text, and the venue. As in the CLI,
    the venue comes from the file's own ``@venue:`` line, and a file without
    one targets ``default_venue``, or without that the general venue (general
    checks only).
    """
    path = find_subfile(_resolve(subfile, base))
    if not path.is_file():
        raise ValueError(f"no .sub file at {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    return path, text, _venue_or_error(parse_subfile(text).venue or default_venue or GENERAL_SLUG)


def _issue_dicts(issues: list[Issue]) -> list[dict[str, Any]]:
    from .report import issue_dict

    return [issue_dict(i) for i in issues]


def _paperpush_command(*args: str) -> list[str]:
    """Build an argv that invokes this same paperpush install.

    ``sys.executable -m paperpush`` rather than a bare ``paperpush``: the server
    may well be running in a different virtualenv than the one whose script sits
    on ``PATH``, and the subprocess must share this process's venue database and
    credential store.
    """
    return [sys.executable, "-m", "paperpush", *args]


# ---------------------------------------------------------------------------
# Venue catalogue
# ---------------------------------------------------------------------------


# Why a venue with author guidelines but no submission form has no login or submit.
_VALIDATE_ONLY_REASON = "paperpush can check a manuscript against this venue's author guidelines (validate) but cannot submit to it, so there is nothing to log in to."


def list_supported_venues(include_deprecated: bool = False) -> list[dict[str, Any]]:
    """List the venues paperpush can submit to.

    Returns one summary per venue: slug (the identifier every other tool takes),
    display name, kind, portal URL, how many fields its submission form has, and
    `mean_citedness_2yr` (OpenAlex's 2-year mean citations per work, an open
    counterpart of the impact factor but not the Clarivate figure; null for
    preprint servers and venues without an OpenAlex match).
    Call `describe_venue` for the fields themselves.
    """
    return [
        {
            "slug": venue.slug,
            "name": venue.name,
            "full_name": venue.full_name,
            "venue_type": venue.venue_type,
            "publisher": venue.publisher,
            "description": venue.description,
            "keywords": list(venue.keywords),
            "submission_url": venue.submission_url,
            "submission_guide": venue.submission_guide,
            "login_required": venue.has_form and venues_pkg.login_required(venue.slug),
            "supports_validate": venue.supports_validate,
            "supports_submit": venue.supports_submit,
            "mean_citedness_2yr": venue_metrics.mean_citedness_2yr(venue.slug),
            "field_count": len(venue.fields),
            "required_field_count": sum(1 for f in venue.fields if f.required),
        }
        for venue in list_venues(include_deprecated=include_deprecated)
    ]


def pick_venue(
    keywords: Optional[list[str]] = None,
    title: str = "",
    abstract: str = "",
    manuscript: Optional[str] = None,
    venue_name: str = "",
    venue_types: Optional[list[Literal["preprint", "journal", "conference"]]] = None,
    limit: int = 10,
    paperpush_supported_only: bool = False,
    venue_type: Literal["all", "journal", "conference"] = "all",
    archival: Literal["archival", "non-archival", "all"] = "archival",
) -> dict[str, Any]:
    """Find journals and conferences for a manuscript, rank the supported venues for it, or search them by name.

    Give the manuscript's `title`, `abstract`, and `keywords`, or `manuscript`
    (an absolute path to a .tex/.zip/.docx/.pdf, or a .txt/.md holding them)
    to have them read from the file; title/abstract you pass replace what was
    read, keywords are added. They are matched to venue subjects with a word
    list, title and keywords counting more than the abstract. A keyword that is
    itself one of `subject_vocabulary` (the subjects every venue is tagged with)
    matches venues directly -- so when you can read the manuscript yourself,
    pass the subjects you judge it covers as `keywords`: that is the better
    ranking. `venue_name` searches venues by slug, name, or full name (e.g.
    "nature methods"); `venue_types` narrows the field.

    Returns the ranked `matches` among the venues paperpush supports (slug,
    name, venue_type, keywords, score, and the reasons it matched), the
    subjects used, what was read from the manuscript, and `subject_vocabulary`.

    Unless `paperpush_supported_only` is set, a manuscript (or its title,
    abstract, or keywords) is also matched against any journal: `openalex`
    holds the journals and preprint servers that published the most similar
    works in OpenAlex (name, publisher, similar works with examples, open
    access, APC, h-index, and `mean_citedness_2yr`: OpenAlex's
    2-year mean citations per work, an open analogue of the impact factor but
    not the Clarivate figure), each marked with its `paperpush_slug` when
    paperpush supports it. If OpenAlex cannot be reached, `openalex.error`
    says why and only `matches` is filled. Venues are ranked on thematic fit
    alone; follow up with `describe_venue` and `create_subfile` for a
    supported slug, or `validate_subfile` with venue "general" otherwise.

    `venues` is the shortlist as one table, best first, whatever found each
    venue: name, venue_type, `score` (0-100) and its `basis` ("similar works"
    from OpenAlex; "subject" for a conference matched on its subjects alone,
    at most 60; "keywords" for paperpush's own ranking), keywords, link,
    similar_works, h_index, mean_citedness_2yr, and, for conferences,
    `core_rank`/`ccf_rank`, the next `abstract_deadline`/`paper_deadline`
    (`deadline_estimated` when last cycle's dates were moved forward a year),
    `format` (paper, abstract, or abstract + paper), `limit`, and `archival`
    (whether its proceedings count as publication). Conference data comes from
    conference-agent, CORE, and ccfddl; `conference_data.errors` names any feed
    that could not be read. `venue_type` ("journal", "conference", or "all")
    picks the kind of venue (`venue_types` overrides it). `archival` filters
    conferences by whether their proceedings count as publication:
    "archival" (default) leaves out non-archival meetings (abstract, poster,
    talk); "non-archival" lists only those (journals and preprint servers are
    archival, so they are left out); "all" lists both.
    """
    from .database import VENUE_KEYWORDS
    from .openalex import OpenAlexError
    from .venue_select import VENUE_TYPE_CHOICES, archival_venue_types, find_journals, select, shortlist

    if venue_type not in VENUE_TYPE_CHOICES:
        raise ValueError(f"venue_type must be one of {', '.join(VENUE_TYPE_CHOICES)}")
    types = archival_venue_types(archival, tuple(venue_types or ()) or VENUE_TYPE_CHOICES[venue_type])
    if not (keywords or title.strip() or abstract.strip() or manuscript or venue_name.strip() or types):
        raise ValueError("give keywords, a title, abstract, manuscript, venue_name, venue_type, or venue_types")
    selection = select(keywords=keywords or (), title=title, abstract=abstract, manuscript=str(_resolve(manuscript)) if manuscript else None, name=venue_name, venue_types=types)
    result = selection.to_dict(limit=limit)
    result["subject_vocabulary"] = [k for k in VENUE_KEYWORDS if k != "general"]
    result["openalex"] = None
    journals = None
    beyond_supported = selection.manuscript is not None and not paperpush_supported_only
    if beyond_supported:
        try:
            journals = find_journals(selection.manuscript, venue_types=types)
            result["openalex"] = journals.to_dict(limit=limit)
        except (OpenAlexError, ValueError) as exc:
            result["openalex"] = {"error": f"{exc}; only the supported venues (and conferences matched on subject) were ranked"}
    catalog = None
    if (not types or "conference" in types) and (beyond_supported or any(h.venue.venue_type == "conference" for h in selection.hits)):
        from .conferences import load_catalog

        catalog = load_catalog()
    rows = shortlist(selection, journals, catalog, venue_types=types, archival=archival, subject_conferences=beyond_supported)
    result["venues"] = [r.to_dict() for r in rows[: max(limit, 0)]]
    result["total_venues"] = len(rows)
    result["archival"] = archival
    result["conference_data"] = None if catalog is None else {"errors": dict(catalog.errors)}
    if selection.manuscript is not None and not selection.subjects and not (result["openalex"] or {}).get("journals"):
        result["note"] = "No subject could be inferred; read the manuscript and pass subjects from subject_vocabulary as `keywords`."
    return result


def find_reviewers(
    subfile: Optional[str] = None,
    manuscript: Optional[str] = None,
    title: str = "",
    abstract: str = "",
    keywords: Optional[list[str]] = None,
    authors: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    limit: int = 10,
    years: int = 6,
    write: bool = False,
) -> dict[str, Any]:
    """Suggest peer reviewers: researchers who recently published work like the manuscript's (OpenAlex).

    Give a `subfile` (an absolute path to a .sub: its title, abstract,
    keywords, authors, and already-opposed reviewers are read, and its
    manuscript when the .sub lacks a title or abstract), a `manuscript`
    (absolute path), or the `title`, `abstract`, and `keywords`. `authors`
    adds manuscript authors as "Name | affiliation" strings (an ORCID iD in the
    string is used to find them); `exclude` names people not to suggest.

    Left out: the manuscript's authors, anyone who co-authored with them in the
    last four years, anyone at one of their institutions, and the excluded
    names; `excluded` lists who was left out and why. Each of `reviewers`
    carries name, institution, ORCID, OpenAlex id, a score, and the similar
    works behind the suggestion. OpenAlex has no e-mail addresses, so `email`
    is blank: tell the author to add them. With `write` (needs `subfile`) the
    suggestions are appended to the .sub's suggested-reviewer field. Present
    them as suggestions for the author to vet, not a conflict-of-interest check.
    """
    from .openalex import OpenAlexError
    from .reviewer_finder import find_reviewers as _find
    from .reviewer_finder import gather_inputs, write_to_subfile

    got = gather_inputs(str(_resolve(subfile)) if subfile else None, manuscript=str(_resolve(manuscript)) if manuscript else None, title=title, abstract=abstract, keywords=keywords or (), authors=authors or (), exclude=exclude or ())
    if got.is_empty():
        raise ValueError("give a subfile, manuscript, title, abstract, or keywords")
    if write and got.sub_path is None:
        raise ValueError("write needs a subfile")
    try:
        search = _find(got.title, got.abstract, got.keywords, authors=got.authors, exclude=got.exclude, limit=max(limit, 1), years=years)
    except OpenAlexError as exc:
        raise ValueError(f"{exc}; find_reviewers needs OpenAlex") from exc
    result = search.to_dict()
    result["manuscript"] = {"source": got.source or "arguments", "title": got.title, "keywords": list(got.keywords), "authors": [a.name for a in got.authors]}
    if write and search.candidates:
        text = got.sub_path.read_text(encoding="utf-8")
        new_text, added = write_to_subfile(text, got.venue, search.candidates)
        if added:
            got.sub_path.write_text(new_text, encoding="utf-8")
        result["written"] = {"subfile": str(got.sub_path), "added": added}
    return result


def format_manuscript(
    venue: Optional[str] = None,
    subfile: Optional[str] = None,
    manuscript: Optional[str] = None,
    output_dir: Optional[str] = None,
    template: Optional[str] = None,
    use_template: bool = True,
    list_templates_only: bool = False,
    keep_direct_formatting: bool = False,
    update_subfile: bool = False,
) -> dict[str, Any]:
    """Reformat a Word (.docx) or LaTeX (.tex/.zip) manuscript for a venue.

    The venue's own template comes first: its recorded template URL, then
    template links on its author-guideline pages (and for LaTeX its recorded
    document class, from the TeX installation or CTAN). A Word template's
    styles, theme, page setup, headers, and footers are applied; a LaTeX
    template's class, style packages, and bibliography style. Without one, the
    venue's recorded layout rules are applied (page size, margins, body font and
    size, double spacing, line numbers, page numbers). Pass `template` (URL or
    absolute path) to use a specific one, `use_template=False` for the rules
    only, or `list_templates_only=True` to just see what the search finds.

    Give `subfile` (absolute path; its venue and manuscript are used) or
    `venue` and `manuscript` (absolute path). The original is never changed;
    the result goes to `output_dir` (default: formatted_<venue> next to the
    manuscript) with CHANGES.md. Returns the output path, the template used (or
    why none was), `changes`, `left_to_author` (reference style, figure
    placement, front matter a class wants, ... -- tell the author), and
    `layout_checks`, validate's page-layout checks run on the result.
    `update_subfile` points the .sub's manuscript field at the new file.
    """
    from . import formatter
    from .requirements_check import manuscript_files
    from .subfile import load, relativize_path, replace_scalar

    values: dict[str, str] = {}
    sub_path = None
    if subfile:
        sub_path, _text, venue_obj = _load_subfile(subfile)
        values = dict(load(sub_path).values)
        if venue:
            venue_obj = _venue_or_error(venue)
    elif venue:
        venue_obj = _venue_or_error(venue)
    else:
        raise ValueError("give a subfile, or a venue and a manuscript")
    if list_templates_only:
        search = formatter.list_templates(venue_obj, values)
        return {"venue": venue_obj.slug, "templates": [{"url": link.url, "kind": link.kind, "text": link.text, "found_on": link.found_on, "description": link.describe()} for link in search.links], "pages_read": search.pages, "pages_refused": search.refused}
    field = None
    if manuscript:
        path = _resolve(manuscript)
        if values:
            from .requirements_check import _fields_for

            field = next(iter(_fields_for(venue_obj, "manuscript")), None)
    else:
        files = manuscript_files(venue_obj, values) if values else []
        if not files:
            raise ValueError("give `manuscript`, or a subfile whose manuscript file exists")
        field, path = files[0]
    try:
        result = formatter.format_manuscript(path, venue_obj, values, out_dir=_resolve(output_dir) if output_dir else None, template=str(_resolve(template)) if template and not template.startswith(("http://", "https://")) else template, use_template=use_template, keep_direct_formatting=keep_direct_formatting)
    except formatter.FormatError as exc:
        raise ValueError(str(exc)) from exc
    out = result.to_dict()
    if update_subfile and sub_path is not None and field is not None:
        sub_path.write_text(replace_scalar(sub_path.read_text(encoding="utf-8"), field.id, relativize_path(str(result.upload), sub_path.parent)), encoding="utf-8")
        out["subfile_updated"] = {"subfile": str(sub_path), "field": field.id}
    return out


def convert_manuscript(
    to: str,
    manuscript: Optional[str] = None,
    subfile: Optional[str] = None,
    output_dir: Optional[str] = None,
    bib: Optional[str] = None,
    assets: Optional[str] = None,
    tracked_changes: str = "accept",
    citation_style: Optional[str] = None,
    embed_source: bool = True,
    compile_pdf: bool = True,
    update_subfile: bool = False,
) -> dict[str, Any]:
    """Convert a manuscript between Markdown, Word, and LaTeX.

    `to` is "docx" or "tex". Supported: .md to either, .docx to tex, and .tex
    (or a .zip of LaTeX sources) to docx. Equations become editable Word
    equations, and citations and cross-references stay live.

    Give `manuscript` (absolute path) or `subfile` (absolute path; its
    manuscript is used). The original is never changed: the result goes to
    `output_dir` (default: converted_<format> next to the manuscript) with
    CONVERSION.md. A .docx made from LaTeX embeds the original source so that
    converting it back restores whatever nobody edited; set
    `embed_source=False` for a .docx that goes to a journal. `assets` is the
    directory with the original figures and the venue's style files when the
    .docx is away from its project. Returns `clean`, `counts` (each item in
    the source and in the output), `warnings` (tell the author), `changes`,
    and `upload`, the file to name in the .sub. `update_subfile` points the
    .sub's manuscript field at it.
    """
    from . import convert
    from .requirements_check import _fields_for, manuscript_files
    from .subfile import load, relativize_path, replace_scalar

    sub_path = None
    field = None
    path = _resolve(manuscript) if manuscript else None
    if subfile:
        sub_path, _text, venue_obj = _load_subfile(subfile)
        if path is not None:
            field = next(iter(_fields_for(venue_obj, "manuscript")), None)
        else:
            files = manuscript_files(venue_obj, dict(load(sub_path).values))
            if not files:
                raise ValueError("give `manuscript`, or a subfile whose manuscript file exists")
            field, path = files[0]
    if path is None:
        raise ValueError("give `manuscript` or `subfile`")
    try:
        result = convert.convert_manuscript(path, to, out_dir=_resolve(output_dir) if output_dir else None, bib=_resolve(bib) if bib else None, assets=_resolve(assets) if assets else None, tracked=tracked_changes, compile_pdf=compile_pdf, citation_style=citation_style, embed_source=embed_source)
    except convert.ConvertError as exc:
        raise ValueError(str(exc)) from exc
    out = result.to_dict()
    if update_subfile and sub_path is not None and field is not None:
        sub_path.write_text(replace_scalar(sub_path.read_text(encoding="utf-8"), field.id, relativize_path(str(result.upload), sub_path.parent)), encoding="utf-8")
        out["subfile_updated"] = {"subfile": str(sub_path), "field": field.id}
    return out


def describe_venue(venue: str) -> dict[str, Any]:
    """Describe one venue's submission form, field by field.

    Each field carries its id, label, type, whether it is required, and its
    autofill role: `extract` (copy from the manuscript), `classify` (a judgment
    call to confirm), `filemap` (a path to a file on disk), or `never` (a
    policy/consent field a human must set). Constraints -- option lists,
    accepted file extensions, word and character caps, item counts -- come
    along too, so a caller can propose values that will pass validation.
    `manuscript_requirements` carries what the venue's author guidelines
    demand of the manuscript itself (formats, length, sections, statements,
    title page, figures, references); `validate_subfile` checks against it.

    This is the same data `paperpush schema <venue>` prints, plus the
    requirements `paperpush requirements <venue>` prints.
    """
    resolved = _venue_or_error(venue)
    return {
        "slug": resolved.slug,
        "name": resolved.name,
        "full_name": resolved.full_name,
        "venue_type": resolved.venue_type,
        "description": resolved.description,
        "submission_url": resolved.submission_url,
        "submission_guide": resolved.submission_guide,
        "site_url": resolved.site_url,
        "login_required": resolved.has_form and venues_pkg.login_required(resolved.slug),
        "supports_validate": resolved.supports_validate,
        "supports_submit": resolved.supports_submit,
        "max_upload_mb": resolved.max_upload_mb,
        "anonymous": resolved.anonymous,
        "file_type_options": resolved.file_type_options,
        "default_subfile_name": default_filename(resolved),
        "fields": field_schema(resolved),
        "manuscript_requirements": _requirements_dict(resolved.slug),
    }


def _requirements_dict(slug: str) -> Optional[dict[str, Any]]:
    """The venue's manuscript requirements as plain data, or None if none are recorded."""
    from .requirements import get_requirements

    reqs = get_requirements(slug)
    return None if reqs is None else reqs.to_dict()


def field_options(venue: str, field: str, path: Optional[list[str]] = None) -> dict[str, Any]:
    """List the values a `choice` or `multichoice` field accepts.

    Use this rather than guessing at a controlled vocabulary: several venues
    draw their options from shared keyword files too long to inline in a
    template or an error message.

    A few fields are trees rather than flat lists (Nature's subject areas, for
    one). For those, pass `path` as the category names to descend before
    listing -- `path=["Biological sciences"]` lists that category's children.
    An empty `path` lists the top level.
    """
    resolved = _venue_or_error(venue)
    definition = next((f for f in resolved.fields if f.id == field), None)
    if definition is None:
        known = ", ".join(f.id for f in resolved.fields)
        raise ValueError(f"venue {resolved.slug!r} has no field {field!r}. Fields: {known}")

    # A venue may register a custom lister for a field whose values are not a
    # flat list; it takes precedence and is the only path that accepts `path`.
    lister = venues_pkg.get_field_option_listers(resolved.slug).get(field)
    if lister is not None:
        try:
            options = lister(*(path or []))
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return {"venue": resolved.slug, "field": field, "hierarchical": True, "path": path or [], "options": options}

    if path:
        raise ValueError(f"{resolved.slug}.{field} is a flat list; it does not take a path")
    return {
        "venue": resolved.slug,
        "field": field,
        "hierarchical": False,
        "path": [],
        "options": definition.options or [],
        "options_are_recommendations": definition.options_recommended,
    }


# ---------------------------------------------------------------------------
# .sub files
# ---------------------------------------------------------------------------


def create_subfile(
    venue: str,
    path: Optional[str] = None,
    fill_defaults: bool = True,
    overwrite: bool = False,
    venue_order: bool = False,
) -> dict[str, Any]:
    """Create a blank `.sub` submission template for a venue.

    Fields are grouped into the sections every venue shares (manuscript type,
    files, details, authors, reviewers, declarations, additional, attestations). Set
    `venue_order` to list them in the order the venue's portal asks instead.

    `path` is where to write it; pass an absolute path, since a relative one is
    resolved against the server's working directory rather than yours. Omit it
    to write `<venue>.sub.txt` there.

    Pass `venue="general"` when the author has not chosen a venue yet: the
    `.sub` then holds only what every venue asks for (title, abstract,
    keywords, authors, manuscript, title page, figures, tables, supplements,
    cover letter), and validate runs the checks that apply to any manuscript.
    It cannot be submitted; once a venue is chosen, create that venue's `.sub`
    and carry the values across.

    Refuses to clobber an existing file unless `overwrite` is true.
    """
    resolved = _venue_or_error(venue)
    target = _resolve(path, None) if path else Path(default_filename(resolved)).resolve()
    try:
        written = write_template(resolved, target, fill_defaults=fill_defaults, overwrite=overwrite, venue_order=venue_order)
    except FileExistsError:
        raise ValueError(f"{target} already exists; pass overwrite=true to replace it") from None
    except OSError as exc:
        raise ValueError(f"cannot write {target}: {exc}") from exc

    return {
        "path": str(written),
        "venue": resolved.slug,
        "field_count": len(resolved.fields),
        "required_field_count": sum(1 for f in resolved.fields if f.required),
        "filled_with_defaults": fill_defaults,
        "venue_order": venue_order,
        # Non-empty for a validate-only venue: the .sub is not the venue's full submission form.
        "partial_form_note": partial_form_note(resolved),
    }


def read_subfile(subfile: str, manuscript_dir: Optional[str] = None) -> dict[str, Any]:
    """Read a `.sub` file and report which fields still need values.

    Returns the venue it targets, every field's current value, and the ids of
    the required fields that are still empty. Relative paths resolve against
    `manuscript_dir` when given.
    """
    path, text, venue = _load_subfile(subfile, manuscript_dir)
    values = parse_subfile(text).values
    empty_required = [f.id for f in venue.fields if f.required and not values.get(f.id, "").strip()]
    return {
        "path": str(path),
        "venue": venue.slug,
        "values": values,
        "empty_required_fields": empty_required,
    }


def _validation_inputs(subfile: Optional[str], manuscript_dir: Optional[str], venue: Optional[str], files: dict[str, Any], publisher: Optional[str] = None, issn: Optional[str] = None, journal: Optional[str] = None):
    """The ``(path, SubFile, Venue, files_only, notes)`` to validate.

    From the ``.sub`` when one is given, with any named files replacing its
    paths; else from the named files alone, checked against ``venue`` or, with
    none, the general venue (general checks only). See :mod:`paperpush.file_inputs`.
    ``publisher`` / ``issn`` / ``journal`` pick the house rules of a journal
    paperpush does not list (:func:`paperpush.publisher_lookup.resolve_target`).
    """
    from . import file_inputs, publisher_lookup
    from .database import general_venue
    from .subfile import SubFile

    named = file_inputs.given(files)
    if subfile:
        path, text, venue_def = _load_subfile(subfile, manuscript_dir, default_venue=venue)
        if venue and _venue_or_error(venue).slug != venue_def.slug:
            raise ValueError(f"{path.name} is for {venue_def.slug}, not {venue}; leave venue out, or make a .sub for {venue} with create_subfile")
        sub = resolve_paths(parse_subfile(text), path.parent)
    elif not named:
        raise ValueError("pass a .sub file, or the files to check (manuscript, title_page, cover_letter, figures, tables, supplement)")
    else:
        path, venue_def = None, _venue_or_error(venue) if venue else general_venue()
        sub = SubFile(venue=venue_def.slug, values={})
    notes: list[str] = []
    target = publisher_lookup.resolve_target(venue_def.slug, publisher or "", issn or "", journal or "")
    if target is not None:
        notes.append(target.message)
        if target.venue is not None:
            venue_def = target.venue
    if named:
        base = Path(manuscript_dir).expanduser() if manuscript_dir else None
        placed = file_inputs.apply_files(venue_def, sub.values, files, base=base)
        venue_def, notes = placed.venue, notes + placed.notes
        sub = SubFile(venue=sub.venue, values=placed.values)
    return path, sub, venue_def, not subfile, notes


def validate_subfile(
    subfile: Optional[str] = None,
    manuscript_dir: Optional[str] = None,
    venue: Optional[str] = None,
    manuscript: Optional[str] = None,
    title_page: Optional[str] = None,
    cover_letter: Optional[str] = None,
    figures: Optional[list[str]] = None,
    tables: Optional[list[str]] = None,
    supplement: Optional[list[str]] = None,
    check_links: bool = True,
    check_sensitive: bool = True,
    check_references: bool = True,
    reference_check_extended: bool = False,
    reproduce_figures: bool = False,
    reproduce_minutes: int = 30,
    reproduce_download_gb: float = 5.0,
    references_alphabetical: bool = False,
    references_citation_order: bool = False,
    check_manuscript: bool = True,
    anonymous: Optional[bool] = None,
    check_hidden_text: bool = True,
    check_openreview: bool = True,
    disable_network_checks: bool = False,
    ai_results: Optional[list[dict[str, Any]]] = None,
    output: Optional[str] = None,
    colorblind: bool = False,
    dark: bool = False,
    initial_submission: bool = False,
    strict_style: bool = False,
    ai_only: bool = False,
    cover_letter_max_age_days: int = 7,
    publisher: Optional[str] = None,
    issn: Optional[str] = None,
    journal: Optional[str] = None,
    disable: Optional[list[str]] = None,
    enable: Optional[list[str]] = None,
    plagiarism: bool = False,
    plagiarism_provider: Optional[str] = None,
    plagiarism_accept: Optional[list[str]] = None,
    plagiarism_threshold: Optional[float] = None,
    ai_detection: bool = False,
    ai_detection_threshold: Optional[float] = None,
) -> dict[str, Any]:
    """Run paperpush's pre-submission checks on a `.sub` file and report every check.

    Checks required fields, value types and option sets, length and count
    limits, and that referenced upload files exist, are the right type, and fit
    the portal's size caps.

    Three heavier passes are on by default and can be turned off:
    `check_links` probes the URLs cited in the manuscript for 404s and
    still-private repositories (needs network); `check_references` resolves the
    DOIs in the submission's bibliography -- its .bib files, and the
    manuscript's own reference list -- and reports references whose title,
    author, or year does not match the work the DOI points to (also needs
    network); `disable_network_checks=true` (CLI `--disable-network-checks`)
    makes no network request at all: those lookups, OpenReview, registries,
    repositories, and the anonymity check's fetches of linked records are
    skipped and reported as not checked (not with `plagiarism` or
    `ai_detection`);
    `check_sensitive` scans the referenced files for API keys, passwords,
    private keys, GPS data in figures, and LaTeX source comments.
    `check_manuscript` measures the uploads against the venue's author
    guidelines (`manuscript_requirements.json`, also returned by
    `describe_venue`): manuscript format and length (LaTeX is compiled for a
    page count), required sections and statements, title-page items, page
    layout (page size, margins, body font and size, double spacing, line and
    page numbers, template, spelling variant), figures (resolution, lettering
    size and typeface, panel labels, placement, legends), the order figures and
    tables are cited in, whether the title, abstract, authors, keywords,
    and statements in the `.sub` match the manuscript, whether the word,
    figure, and table counts stated on the title page are right, whether the
    cover letter is recently dated and names this venue, whether the abstract
    cites references (or lacks the structure the venue asks for), whether the
    manuscript gives a contact e-mail, whether every reference is cited and how
    many are self-citations, and the prose (double spaces, doubled words,
    punctuation spacing, unbalanced brackets and quotes, common misspellings,
    repetitive word choice).
    Where the venue's own guidelines are silent, its publisher's house rules
    apply (see `list_publishers`); what those catch comes back as warnings
    marked "house rule", never errors. For a journal paperpush does not list,
    pass `publisher` (slug or name), `issn`, or `journal` (exact title; both
    looked up in Crossref, needs network) with a general `.sub` or the named
    files, to check against the publisher's house rules.
    `reference_check_extended` (default false) adds three agent tasks per cited
    source: verify claim support from its abstract or paper, check that it
    is the original source of each claim, and verify journal indexing. The
    regular manuscript pass measures reference
    age and citation occurrences per 1,000 words without this flag.
    `reproduce_figures` (default false) adds one agent task per main figure
    (`ai.figure_reproduction.<n>`): build a fresh environment from the code
    repository's own dependency files, rerun the code that draws the figure
    within `reproduce_minutes` (default 30) and `reproduce_download_gb`
    (default 5) per figure, and compare the result with the submitted figure.
    You run the authors' code on this machine to do them. Without it, a
    manuscript that links code still gets `ai.rigor.figure_provenance`
    (trace each panel to its code and data, without running anything).
    `anonymous` checks a double-blind submission for information identifying
    its authors -- their names, emails, IDs and affiliations from the author
    list, author metadata, home-directory paths, acknowledgments -- in the
    attached files and in every linked anonymous.4open.science repository
    (needs network). It defaults to the venue's `anonymous` flag (on for ICLR
    and AAAI); pass true to check any venue.
    `check_hidden_text` looks for white, invisible, microscopic, or off-page
    text in the PDF/LaTeX/Word uploads; a hidden instruction to an AI reviewer
    (prompt injection) is an error. `check_openreview` looks up each author's
    OpenReview profile for OpenReview venues (ICLR, AAAI) using the stored
    login -- missing, ambiguous, or inactive profiles, name or email-suffix
    mismatches, no current position (needs network).

    Some checks need a reader's judgement (lettering in raster figures, the
    guidelines' free-text rules, whether every `.sub` field says what the
    manuscript says). They come back with status `needs_ai` and are listed in
    `ai_tasks`: do each task yourself by reading the files it names, then call
    this tool again with `ai_results` = `[{"id", "status": "pass"|"fail"|
    "suggest"|"unclear"|"not_applicable", "details", "evidence"}]` to merge your verdicts
    (or get the same list from `validation_ai_tasks`). `ai_only` reports just
    those checks and skips the deterministic ones (the manuscript is still read
    to find which apply; it cannot be combined with `check_manuscript=false`).

    Files can be checked without a `.sub`: pass any of `manuscript`,
    `title_page` (a separate title page), `cover_letter`, `figures`, `tables`,
    and `supplement` and leave `subfile` out. With `venue` they are checked
    against that venue's author guidelines; the form checks come back
    not_applicable. Without `venue` only the checks that apply to any
    manuscript run (links, references, hidden text, sensitive data, citation
    order, front matter, the reference list, prose). With a `.sub`, a named
    file replaces the path the `.sub` gives for it. `scope` is "" (a `.sub`),
    "files" (files for a venue), or "general" (no venue); `notes` says how the
    files were placed, e.g. a file the venue's portal has no upload for.

    `cover_letter_max_age_days` (default 7): the cover letter's date may be at
    most this old; the letter is also checked for the name of a different
    venue left over from an earlier submission.

    `disable` turns checks off by name, as `--disable-NAME` does on the command
    line: a check ID (`bibliography.age`), the dotted start of one (`prose`,
    `ai.notes`), or a group (`references`, `manuscript`). A disabled check comes
    back as unchecked with the name that switched it off. `enable` takes the
    same names and runs only those checks; a check both name goes with the more
    specific one. An item of either can also be comma-separated names or the
    absolute path of a text file listing them.

    `initial_submission` validates the file as an initial submission: every
    error comes back as a warning, so nothing blocks it. Use it when the venue
    lets the initial submission be in any format; that rule, when the venue
    has one, is returned as `initial_submission_rule` either way.

    `strict_style` reports every suggestion on style as a warning instead
    (only when the author or the venue wants the house style enforced).

    `plagiarism` (off by default; only when the author asks for it) sends the
    manuscript's text, without its reference list, to Winston AI or
    Originality.ai (`plagiarism_provider`: winston, the default, or originality;
    the key comes from WINSTON_API_KEY or ORIGINALITY_API_KEY in this server's environment)
    and reports check integrity.plagiarism: the similarity score and every
    matching source in its detail, and `similarities` (pink in the report)
    when the score reaches `plagiarism_threshold` percent (default 20). It
    costs credits on the author's account. `plagiarism_accept` lists sources
    that may match (the author's preprint: a domain, page URL, or DOI); they
    are still listed but do not count toward the threshold.

    `ai_detection` (off by default; only when the author asks for it) sends the
    same text to Pangram (the key comes from PANGRAM_API_KEY in this server's
    environment) and reports check integrity.ai_text: the shares of
    AI-generated, AI-assisted, and human text in its detail, and
    `similarities` when the AI-generated share reaches `ai_detection_threshold`
    percent (default 20), saying whether the manuscript has a statement on AI
    use. It costs credits on the author's account.

    `similarities` are the plagiarism and AI-text scans' findings at their
    threshold: a score from an outside service, never an error and not a
    warning. Relay them to the author as matches to review; never rewrite the
    text to lower an AI-detection score (the remedy for AI use a venue allows
    is the disclosure it asks for).

    `checks` lists every check with its status: passed, failed, likely_error,
    similarity, warning, suggestion, unchecked (could not run here), needs_ai,
    not_implemented, or not_applicable. `errors` block submission;
    `likely_errors` would be critical if real (an identity leak, a fabricated
    reference) but are not certain: they do not block, but ask the author to
    confirm each before submitting; `warnings` are advisory;
    `suggestions` are points of style (repetitive word choice, spelled-out
    numbers, abbreviations or headings written more than one way, double
    spaces) an editor could leave as they are: mention them to the author,
    but do not count them as warnings or rewrite the prose for them unasked.
    `ok` is true when there are no errors. `output`, an absolute path ending in .pdf,
    .html, .md, or .txt, also saves the colour-coded report there
    (`colorblind` for a colour-blind-friendly palette, the same as
    `paperpush validate --colorblind`; `dark` swaps the white background and
    black text for a dark-view report, the same as `paperpush validate --dark`).
    """
    from . import report as report_mod
    from .ai_validate import AiOptions, tasks_payload

    files = {"manuscript": manuscript, "title_page": title_page, "cover_letter": cover_letter, "figures": figures, "tables": tables, "supplement": supplement}
    path, sub, venue_def, files_only, notes = _validation_inputs(subfile, manuscript_dir, venue, files, publisher, issn, journal)
    ai = AiOptions.from_results(ai_results, "the agent") if ai_results is not None else None
    plagiarism_opts = None
    if plagiarism:
        from . import plagiarism_check

        plagiarism_opts = plagiarism_check.options(plagiarism_provider, None, plagiarism_accept or (), plagiarism_threshold)
    ai_detection_opts = None
    if ai_detection:
        from . import ai_text_check

        ai_detection_opts = ai_text_check.options(None, None, ai_detection_threshold)
    result = _run_validate_report(sub, venue_def, plagiarism=plagiarism_opts, ai_detection=ai_detection_opts, check_sensitive=check_sensitive, check_links=check_links, check_references=check_references, reference_check_extended=reference_check_extended, reproduce_figures=reproduce_figures, reproduce_minutes=reproduce_minutes, reproduce_download_gb=reproduce_download_gb, references_alphabetical=references_alphabetical, references_citation_order=references_citation_order, check_manuscript=check_manuscript, check_anonymous=anonymous, check_hidden_text=check_hidden_text, check_openreview=check_openreview, network=not disable_network_checks, disable=disable or (), enable=enable or (), initial_submission=initial_submission, strict_style=strict_style, cover_letter_max_age_days=cover_letter_max_age_days, ai=ai, subfile_path=str(path or ""), ai_only=ai_only, files_only=files_only, notes=notes)
    out: dict[str, Any] = {
        "path": str(path or ""),
        # When it ran and a fingerprint of each input, to tell later whether the result is stale.
        "generated": result.generated,
        "inputs": result.inputs,
        "venue": venue_def.slug,
        "scope": result.scope,
        "files": result.files,
        "notes": result.notes,
        "ok": None if result.ai_only else result.ok,  # an AI-only run gives no verdict
        "initial_submission_rule": result.initial_submission_rule,
        "initial_submission": result.initial_submission,
        "downgraded": result.downgraded,
        "ai_only": result.ai_only,
        "errors": _issue_dicts(result.errors),
        # Serious if real but not certain: confirm each before submitting.
        "likely_errors": _issue_dicts(result.likely_errors),
        # The plagiarism and AI-text scans at their threshold (pink): review, not a verdict.
        "similarities": _issue_dicts(result.similarities),
        "warnings": _issue_dicts(result.warnings),
        "suggestions": _issue_dicts(result.suggestions),
        "strict_style": result.strict_style,
        "counts": result.counts(),
        "checks": [r.to_dict() for r in result.results],
        "ai_tasks": tasks_payload([t for t in result.ai_tasks if t.id in {r.id for r in result.by_status(report_mod.NEEDS_AI)}], venue_def, str(path or ""))["tasks"],
    }
    if output:
        saved = report_mod.save(result, report_mod.output_path(str(_resolve(output, manuscript_dir)), str(path or (result.files or ["paperpush"])[0])), alt_color=colorblind, dark=dark)
        out["report"] = str(saved)
    return out


def validation_ai_tasks(
    subfile: Optional[str] = None,
    manuscript_dir: Optional[str] = None,
    venue: Optional[str] = None,
    manuscript: Optional[str] = None,
    title_page: Optional[str] = None,
    cover_letter: Optional[str] = None,
    figures: Optional[list[str]] = None,
    tables: Optional[list[str]] = None,
    supplement: Optional[list[str]] = None,
    reference_check_extended: bool = False,
    reproduce_figures: bool = False,
    reproduce_minutes: int = 30,
    reproduce_download_gb: float = 5.0,
    publisher: Optional[str] = None,
    issn: Optional[str] = None,
    journal: Optional[str] = None,
    check_references: bool = False,
    disable: Optional[list[str]] = None,
    enable: Optional[list[str]] = None,
) -> dict[str, Any]:
    """The validation checks that need a reader's judgement, for you to do yourself.

    Runs the deterministic checks offline (no link, DOI, or OpenReview lookups)
    to find which judgement checks apply -- lettering in raster figures, the
    venue's free-text guideline rules, whether each `.sub` field agrees with
    the manuscript, and so on -- and returns them as tasks: an id, the
    instructions, and the files to read. Do each one, then pass your verdicts
    to `validate_subfile` as `ai_results` (`[{"id", "status": "pass"|"fail"|
    "suggest"|"unclear"|"not_applicable", "details", "evidence"}]`). No API key is
    needed: you are the reader.
    Set `reference_check_extended=true` to add per-source claim-support,
    original-source, and journal-indexing tasks; these may require reading external papers and
    authoritative journal indexes.
    Set `reproduce_figures=true` to add one task per main figure that reruns
    the authors' code in a fresh environment and compares the output with the
    submitted figure (budgets: `reproduce_minutes`, `reproduce_download_gb`
    per figure); pass the same flag to `validate_subfile` with your verdicts.
    Set `check_references=true` to run the reference lookups as well (network),
    which adds the `ai.unverified_references` task; `validate_subfile` returns
    that task in its `ai_tasks` by default. `disable` leaves out checks by name
    and `enable` keeps only the named ones, as for `validate_subfile`.

    As with `validate_subfile`, files can be named instead of (or on top of) a
    `.sub`, with or without a `venue`, and `publisher` / `issn` / `journal`
    check a journal paperpush does not list against its publisher's house rules.
    """
    from .ai_validate import tasks_payload

    files = {"manuscript": manuscript, "title_page": title_page, "cover_letter": cover_letter, "figures": figures, "tables": tables, "supplement": supplement}
    path, sub, venue_def, files_only, notes = _validation_inputs(subfile, manuscript_dir, venue, files, publisher, issn, journal)
    result = _run_validate_report(sub, venue_def, check_links=False, check_references=check_references, reference_check_extended=reference_check_extended, reproduce_figures=reproduce_figures, reproduce_minutes=reproduce_minutes, reproduce_download_gb=reproduce_download_gb, check_openreview=False, disable=disable or (), enable=enable or (), subfile_path=str(path or ""), files_only=files_only, notes=notes)
    from .file_inputs import validate_command

    command = validate_command(None if path else venue, files, subfile=str(path or ""))
    if reference_check_extended:
        command += " --reference-check-extended"
    if reproduce_figures:
        command += " --reproduce-figures"
        if reproduce_minutes != 30:
            command += f" --reproduce-minutes {reproduce_minutes}"
        if reproduce_download_gb != 5.0:
            command += f" --reproduce-download-gb {reproduce_download_gb:g}"
    return tasks_payload(result.ai_tasks, venue_def, str(path or ""), command=command)


def autofill_subfile(
    subfile: str,
    manuscript_dir: str,
    values: dict[str, Any],
    min_confidence: Confidence = "low",
    output: Optional[str] = None,
    dry_run: bool = False,
    keep_existing: bool = False,
) -> dict[str, Any]:
    """Write extracted field values into a `.sub` file, through paperpush's gates.

    You do the extraction; this applies it. Read the manuscript yourself, call
    `describe_venue` for the field list and roles, then pass `values` in the
    documented shape:

        {"fields": [{"id": "title", "value": "...", "confidence": "high",
                     "source": "manuscript.pdf p.1"}],
         "unfilled": [["consent", "a policy field only the author can set"]]}

    `confidence` is `high` (copied verbatim / unambiguous), `medium`, or `low`
    -- lower it rather than guessing high. Values below `min_confidence` are
    reported but not written.

    The gates are deliberate and not negotiable from here: `never`-role fields
    are always left alone, `classify`-role and sub-`high` values are written
    but flagged for review, and `filemap` paths are resolved against
    `manuscript_dir`. The result's form fields are re-checked before
    returning (required fields, options, file paths, authors); the manuscript
    itself is not -- run validate_subfile next for that.

    `subfile` may name a file that does not exist yet -- a fresh template is
    rendered from the venue in its filename. Relative paths resolve against
    `manuscript_dir`. Set `dry_run` to see the outcome without writing.

    On a `.sub` that is already filled (an update after the manuscript
    changed), values the file already holds are reported in `unchanged`, and
    written values that replaced an earlier one carry it in `previous`. Set
    `keep_existing` to leave every non-blank, non-default value alone; the
    differing proposals come back in `kept` for the author to decide.
    """
    directory = _resolve(manuscript_dir, None)
    if not directory.is_dir():
        raise ValueError(f"manuscript directory not found: {directory}")

    sub_path = find_subfile(_resolve(subfile, str(directory)))
    if sub_path.is_file():
        _, text, venue = _load_subfile(str(sub_path))
        created_from_template = False
    else:
        venue = _venue_or_error(subfile_stem(sub_path))
        # render_template is what `subfile` writes; autofill on a missing file
        # starts from the same place rather than an empty document.
        text = render_template(venue, fill_defaults=True)
        created_from_template = True

    try:
        extraction = parse_extraction(values)
    except (TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"`values` is not a valid extraction payload: {exc}") from exc

    out_path = _resolve(output, str(directory)) if output else sub_path
    result = _apply_autofill(text, venue, extraction, manuscript_dir=directory, min_confidence=min_confidence, keep_existing=keep_existing, sub_dir=out_path.parent)
    if not dry_run:
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(result.text, encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot write {out_path}: {exc}") from exc

    def _outcomes(items) -> list[dict[str, str]]:
        return [
            {
                "id": o.id,
                "label": o.label,
                "value": o.value,
                "confidence": o.confidence,
                "source": o.source,
                "note": o.note,
                "previous": o.previous,
            }
            for o in items
        ]

    return {
        "path": str(out_path),
        "venue": venue.slug,
        "written": not dry_run,
        "started_from_fresh_template": created_from_template,
        "filled": _outcomes(result.filled),
        "needs_review": _outcomes(result.review),
        "skipped": _outcomes(result.skipped),
        "unchanged": _outcomes(result.unchanged),
        "kept": _outcomes(result.kept),
        "left_for_the_author": [{"id": fid, "reason": reason} for fid, reason in extraction.unfilled],
        # autofill is a preparation step, not the final gate -- it leaves policy
        # fields empty on purpose, so leftover errors here are expected. Run
        # validate_subfile once a human has filled those in.
        "checked": "form fields only (required fields, options, file paths, authors); run validate_subfile next to check the manuscript against the venue's guidelines",
        "errors": _issue_dicts(result.errors),
        "likely_errors": _issue_dicts(result.likely_errors),
        "warnings": _issue_dicts(result.warnings),
        "suggestions": _issue_dicts(result.suggestions),
    }


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def _check_stored_login(base: str, timeout_seconds: float = LOGIN_CHECK_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Run `paperpush login <base> --check` and classify the outcome.

    A subprocess, like `login`: the check drives Playwright's sync API, which
    cannot run inside the server's event loop. The CLI prints only the venue and
    the login's identity, never the password.
    """
    command = _paperpush_command("login", base) + ["--check"]
    display_command = f"paperpush login {base} --check"
    logger.info("login_status: running %s", display_command)
    try:
        # Audited for B603: fixed argv list; the only interpolated element is a
        # venue slug already checked against the database by _venue_or_error.
        completed = subprocess.run(  # nosec B603
            command,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_seconds if timeout_seconds > 0 else None,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timed_out", "command": display_command, "reason": f"the sign-in check did not finish within {timeout_seconds:g}s"}
    except OSError as exc:
        raise ValueError(f"could not run {display_command}: {exc}") from exc

    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
    if completed.returncode == 0:
        status = "unchecked" if "could not be checked" in completed.stdout else "ok"
    else:
        status = "failed"
    return {"status": status, "command": display_command, "output": output}


def login_status(venue: Optional[str] = None, check: bool = False) -> dict[str, Any]:
    """Report which venues have stored submission credentials.

    Call this before `login` (or before telling the user to run
    `paperpush login`) -- it is the cheap, offline check for whether a sign-in
    is needed at all. By default it never touches the network, and it never
    returns a secret.

    With no argument, lists every stored login. With `venue` (a slug or a `.sub`
    path), reports just that one, including the `login_command` to run if it is
    not signed in.

    `check=true` (needs `venue`) also signs in with the stored credentials in a
    headless browser -- `paperpush login <venue> --check` -- and adds a `check`
    entry: `status` is `ok`, `failed` (e.g. the password changed since login, or
    the portal showed a CAPTCHA / two-factor prompt), `unchecked` (paperpush
    cannot sign in to this venue automatically; treat as a pass) or `timed_out`.
    On `failed` or `timed_out`, `logged_in` is false and `login_command` is set:
    ask the user to run it in their own terminal. Use this right before `submit`.

    Venues that submit through a shared portal (the AAAS and Nature families)
    share one credential, stored under the base venue; each sibling is listed
    separately here, since that is how an author thinks about it.
    """
    if check and venue is None:
        raise ValueError("check=true needs a venue: it signs in to that one venue's portal")
    if venue is not None:
        slug = _slug_from_reference(venue)
        resolved = _venue_or_error(slug)
        base = venues_pkg.submission_base(resolved.slug)
        if not resolved.has_form or not venues_pkg.login_required(base):
            return {
                "venue": resolved.slug,
                "credential_stored_under": base,
                "shares_login_with_base_venue": base != resolved.slug,
                "login_required": False,
                "logged_in": True,
                "reason": _VALIDATE_ONLY_REASON if not resolved.has_form else "This venue uses a public submission form and does not require login.",
            }
        credential = credentials.get_credential(base)
        entry: dict[str, Any] = {
            "venue": resolved.slug,
            "credential_stored_under": base,
            "shares_login_with_base_venue": base != resolved.slug,
            "login_required": True,
            "logged_in": credential is not None,
        }
        progress = _login_progress(base)
        if progress is not None:
            entry["login_progress"] = progress
        if credential is None:
            entry["login_command"] = " ".join(["paperpush", "login", base])
            return entry
        entry["method"] = credential.method
        entry["identity"] = credential.identity
        if credential.provider:
            entry["provider"] = credential.provider
        if credential.display_name:
            entry["display_name"] = credential.display_name
        entry["stored_in"] = "OS keyring" if credentials.credential_location(base) == "keyring" else "config file"
        if check:
            entry["check"] = _check_stored_login(base)
            if entry["check"]["status"] in ("failed", "timed_out"):
                entry["logged_in"] = False
                entry["login_command"] = " ".join(["paperpush", "login", base])
        return entry

    logins: list[dict[str, Any]] = []
    for credential in credentials.list_credentials():
        identity = credential.identity
        for slug in [credential.venue, *venues_pkg.submission_aliases(credential.venue)]:
            logins.append(
                {
                    "venue": slug,
                    "credential_stored_under": credential.venue,
                    "method": credential.method,
                    "identity": identity,
                    "display_name": credential.display_name,
                }
            )
    return {"logged_in_venues": sorted(entry["venue"] for entry in logins), "logins": logins}


def login(
    venue: str,
    verify: bool = True,
    verify_headless: bool = False,
    timeout_seconds: float = LOGIN_TIMEOUT_SECONDS,
    method: str = "password",
    provider: str = "",
    browser: bool = False,
) -> dict[str, Any]:
    """Ensure credentials are stored for a venue, running `paperpush login` if it can.

    `method` selects "password" (venue email/username), "orcid", or "github".
    GitHub is supported for Zenodo. Provider credentials stay in the terminal.
    `provider` (with method "password") names the identity provider on a sign-in
    page that offers several -- for the NCBI venues (sra, geo): ncbi (default),
    era, google, orcid, login.gov, microsoft, nih. Ask the author which one their
    account uses.

    Checks `login_status` first and returns `already_logged_in` without doing
    anything when credentials exist -- so it is safe to call unconditionally
    before a submission.

    When there is no stored login, what happens depends on the environment:

    - If `PAPERPUSH_USERNAME` and `PAPERPUSH_PASSWORD` are both set in the
      *server's* environment, it runs `paperpush login <venue>` for real and
      returns `logged_in` or `failed`.
    - With `browser=true`, it starts `paperpush login <venue> --browser` in the
      background and returns `awaiting_sign_in` with the `url` of a one-time
      page served on 127.0.0.1 (a browser tab opens on it). The author types the
      username and password there, not in the chat; the page checks them
      against the venue and stores them. Tell the author to sign in on that
      page, then poll `login_status(venue=...)` until `logged_in` is true (or
      `login_progress` says the page closed). This is the way to sign in
      without the author running a command.
    - Otherwise it returns `action_required` with the exact `command` for the
      user to run in their own terminal (and `browser_command`, the same with
      `--browser`).

    There is deliberately no way to pass a username or password to this tool: a
    credential sent as a tool argument ends up in the model's context and the
    client's transcript. Collecting one belongs in the user's terminal.

    `verify` (on by default) opens a browser and checks the credentials against
    the venue's real sign-in before storing them, so a typo surfaces now rather
    than at submit time. That browser may need a human for a CAPTCHA or a
    two-factor prompt, which is why this can time out -- when it does, the user
    should run the command themselves.

    Accepts a slug or a `.sub` path. A venue that submits through another's
    portal is redirected to that base venue, where the shared credential lives.
    """
    slug = _slug_from_reference(venue)
    resolved = _venue_or_error(slug)
    base = venues_pkg.submission_base(resolved.slug)
    if method not in {"password", "orcid", "github"}:
        raise ValueError("method must be password, orcid, or github")
    if method == "github":
        impl = venues_pkg.try_get_venue_impl(base)
        if impl is None or not impl.supports_github_login:
            raise ValueError(f"GitHub sign-in is not implemented for {base}")
    if method == "orcid" and not venues_pkg.orcid_login_offered(base):
        raise ValueError(f"ORCID sign-in is not offered for {base}")
    provider = provider.strip().casefold()
    if provider:
        if method != "password":
            raise ValueError("provider applies only with method='password'")
        impl = venues_pkg.try_get_venue_impl(base)
        offered = impl.login_providers if impl is not None else ()
        if provider not in offered:
            raise ValueError(f"{base} does not offer the sign-in provider {provider!r}" + (f"; choose from: {', '.join(offered)}" if offered else " (it has a single sign-in form)"))
    if not resolved.has_form or not venues_pkg.login_required(base):
        return {
            "status": "not_required",
            "venue": resolved.slug,
            "credential_stored_under": base,
            "reason": _VALIDATE_ONLY_REASON if not resolved.has_form else "This venue uses a public submission form and does not require login.",
        }
    command = _paperpush_command("login", base)
    display_command = " ".join(["paperpush", "login", base])
    if method != "password":
        command.append(f"--{method}")
        display_command += f" --{method}"
    if provider:
        command += ["--provider", provider]
        display_command += f" --provider {provider}"

    existing = credentials.get_credential(base)
    if existing is not None and (method == "password" or existing.method == method) and (not provider or existing.provider == provider):
        identity = existing.identity
        return {
            "status": "already_logged_in",
            "venue": resolved.slug,
            "credential_stored_under": base,
            "method": existing.method,
            "identity": identity,
        }

    if not verify:
        command.append("--no-verify")
        display_command += " --no-verify"
    elif verify_headless:
        command.append("--verify-headless")
        display_command += " --verify-headless"

    if browser:
        return _start_browser_login(command, display_command, resolved.slug, base)

    # The CLI collects the username and password from these env vars when they
    # are set, and prompts otherwise. A prompt has no terminal to read from
    # here, so unless both are already present, hand the command back instead of
    # running a subprocess that can only fail.
    if not (os.environ.get("PAPERPUSH_USERNAME") and os.environ.get("PAPERPUSH_PASSWORD")):
        return {
            "status": "action_required",
            "venue": resolved.slug,
            "credential_stored_under": base,
            "command": display_command,
            "browser_command": display_command + " --browser",
            "reason": (
                f"No credentials are stored for {base} and signing in needs a username and "
                "password. Call login again with browser=true to open a sign-in page in the "
                "user's browser, or ask the user to run this command in their own terminal -- "
                "either way the password never passes through this conversation."
            ),
        }

    logger.info("login: running %s for %s", display_command, base)
    try:
        # Audited for B603 (subprocess without shell=True check): argv is a
        # fixed list, never a shell string, and its only interpolated elements are
        # a venue slug already checked against the database by _venue_or_error
        # and a provider checked against the venue's login_providers.
        completed = subprocess.run(  # nosec B603
            command,
            capture_output=True,
            text=True,
            # No terminal to prompt on: any unexpected prompt should hit EOF and
            # fail fast rather than block until the timeout.
            stdin=subprocess.DEVNULL,
            timeout=timeout_seconds if timeout_seconds > 0 else None,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "timed_out",
            "venue": resolved.slug,
            "credential_stored_under": base,
            "command": display_command,
            "reason": (f"`{display_command}` did not finish within {timeout_seconds:g}s. The sign-in " "check may be waiting on a CAPTCHA or two-factor prompt. Ask the user to run " "the command themselves, or retry with verify=false to store the credentials " "without checking them."),
        }
    except OSError as exc:
        raise ValueError(f"could not run {display_command}: {exc}") from exc

    if completed.returncode == 0 and credentials.get_credential(base) is not None:
        return {
            "status": "logged_in",
            "venue": resolved.slug,
            "credential_stored_under": base,
            "command": display_command,
            "output": completed.stdout.strip(),
        }
    return {
        "status": "failed",
        "venue": resolved.slug,
        "credential_stored_under": base,
        "command": display_command,
        "exit_code": completed.returncode,
        "output": (completed.stderr or completed.stdout).strip(),
        "reason": "The sign-in did not complete. Ask the user to run the command in their own terminal.",
    }


# `paperpush login --browser` processes started by `login(browser=True)`, keyed
# by the base venue slug: one page per venue at a time. Kept so a second call
# returns the open page instead of starting another, and so finished processes
# are reaped (no zombies) when login_status looks at them.
_LOGIN_RUNS: dict[str, tuple[subprocess.Popen, Path]] = {}
#: How long login(browser=True) waits for the page's URL to be printed.
LOGIN_PAGE_START_SECONDS = 20.0


def _login_page_url(log_path: Path) -> Optional[str]:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for token in text.split():
        if token.startswith("http://127.0.0.1:"):
            return token
    return None


def _login_progress(base: str) -> Optional[dict[str, Any]]:
    """The state of a sign-in page started for ``base``, reaping it once it exits."""
    entry = _LOGIN_RUNS.get(base)
    if entry is None:
        return None
    process, log_path = entry
    code = process.poll()
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:]
    except OSError:
        tail = []
    if code is None:
        return {"state": "waiting", "pid": process.pid, "url": _login_page_url(log_path), "output_tail": tail}
    del _LOGIN_RUNS[base]
    return {"state": "finished" if code == 0 else "failed", "exit_code": code, "output_tail": tail}


def _start_browser_login(command: list[str], display_command: str, slug: str, base: str) -> dict[str, Any]:
    """Run ``paperpush login --browser`` detached and hand back its page's URL."""
    progress = _login_progress(base)
    if progress is not None and progress["state"] == "waiting":
        return {
            "status": "awaiting_sign_in",
            "venue": slug,
            "credential_stored_under": base,
            "pid": progress["pid"],
            "url": progress["url"],
            "reason": "A sign-in page for this venue is already open. Ask the user to sign in there, then poll login_status.",
        }
    command = [*command, "--browser"]
    display_command += " --browser"
    log_dir = Path(tempfile.mkdtemp(prefix="paperpush-login-"))
    log_path = log_dir / "login.log"
    log_file = log_path.open("wb")
    try:
        # Audited for B603: a fixed argv (see login) with --browser added. stdin
        # is DEVNULL: the page collects the credentials, so nothing is read from
        # it, and this server's own stdin is the JSON-RPC stream.
        process = subprocess.Popen(  # nosec B603
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except OSError as exc:
        raise ValueError(f"could not run {display_command}: {exc}") from exc
    finally:
        log_file.close()
    _LOGIN_RUNS[base] = (process, log_path)
    logger.info("login: started %s for %s as pid %d", display_command, base, process.pid)

    deadline = time.monotonic() + LOGIN_PAGE_START_SECONDS
    url = None
    while time.monotonic() < deadline:
        url = _login_page_url(log_path)
        if url or process.poll() is not None:
            break
        time.sleep(0.2)
    if url is None:
        progress = _login_progress(base) or {}
        return {
            "status": "failed",
            "venue": slug,
            "credential_stored_under": base,
            "command": display_command,
            "output": "\n".join(progress.get("output_tail", [])),
            "reason": "The sign-in page did not start. Ask the user to run `paperpush login` in their own terminal.",
        }
    return {
        "status": "awaiting_sign_in",
        "venue": slug,
        "credential_stored_under": base,
        "pid": process.pid,
        "url": url,
        "command": display_command,
        "reason": (
            f"A sign-in page for {base} is open at this URL (a browser tab should have opened on it). "
            "Ask the user to sign in there -- never in the chat -- then poll login_status(venue=...) "
            "until logged_in is true. The page checks the details against the venue before saving "
            "them, may open a browser window for a CAPTCHA or two-factor code, and closes after 15 minutes."
        ),
    }


# ---------------------------------------------------------------------------
# Submitting
# ---------------------------------------------------------------------------


class SubmissionRun:
    """A detached ``paperpush submit`` process and the log it is writing."""

    def __init__(self, process: subprocess.Popen, log_path: Path, log_file: IO[bytes], venue: str, subfile: Path, recover_dir: Optional[Path] = None, cdp_port: Optional[int] = None, sign_in_signal: Optional[Path] = None):
        self.process = process
        self.sign_in_signal = sign_in_signal
        self.recover_dir = recover_dir
        self.cdp_port = cdp_port
        self.log_path = log_path
        self.log_file = log_file
        self.venue = venue
        self.subfile = subfile
        self.started_at = datetime.now().isoformat(timespec="seconds")

    @property
    def pid(self) -> int:
        return self.process.pid

    def snapshot(self) -> dict[str, Any]:
        """Current state plus the tail of the run's output."""
        from .venues.common import AWAITING_SIGN_IN_BANNER, HOLD_OPEN_FAILED_BANNER, HOLD_OPEN_FINISHED_BANNER, SIGN_IN_DONE_BANNER

        exit_code = self.process.poll()
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        paused = None
        if self.recover_dir is not None and exit_code is None:
            from .venues import recovery_channel

            paused = recovery_channel.read_paused(self.recover_dir)
        # The banner hold_open printed last says why the process is parked: a
        # finished wizard and a failed one both stay `running` to keep the window.
        # A manual sign-in prints its own pair of banners; the last banner of any
        # kind is the one that says where the run is now.
        held = next((line.strip() for line in reversed(lines) if line.strip() in (HOLD_OPEN_FINISHED_BANNER, HOLD_OPEN_FAILED_BANNER, AWAITING_SIGN_IN_BANNER, SIGN_IN_DONE_BANNER)), None)
        if exit_code is not None:
            state = "exited"
        elif paused:
            state = "paused"
        elif held == AWAITING_SIGN_IN_BANNER:
            state = "awaiting_sign_in"
        elif held == HOLD_OPEN_FINISHED_BANNER:
            state = "ready_for_review"
        elif held == HOLD_OPEN_FAILED_BANNER:
            state = "stopped_on_error"
        else:
            state = "filling"
        report: dict[str, Any] = {
            "pid": self.pid,
            "venue": self.venue,
            "subfile": str(self.subfile),
            "started_at": self.started_at,
            "state": state,
            "running": exit_code is None,
            "exit_code": exit_code,
            "log_path": str(self.log_path),
            "log_tail": lines[-LOG_TAIL_LINES:],
        }
        if state == "awaiting_sign_in":
            report["next_step"] = _AWAITING_SIGN_IN_NEXT_STEP
        elif state == "ready_for_review":
            report["next_step"] = _READY_NEXT_STEP
        elif state == "stopped_on_error":
            report["next_step"] = _STOPPED_NEXT_STEP
        if self.recover_dir is not None:
            from .venues import recovery_channel

            report["recovery"] = {
                "enabled": True,
                "directory": str(self.recover_dir),
                "paused": paused,
                "resolved_so_far": recovery_channel.read_log(self.recover_dir),
            }
            if paused:
                report["next_step"] = _PAUSED_NEXT_STEP
            elif report["recovery"]["resolved_so_far"]:
                report["recovery"]["report"] = (
                    "Steps of this run needed recovery, so the venue script is probably out of date for everyone. "
                    "Once the author is done, call recovery_report to draft a redacted GitHub issue, show them the draft, "
                    "and give them the link to file it only if they want to. Never file it yourself."
                )
        if self.cdp_port is not None:
            from .venues.recovery_channel import cdp_endpoint

            report["cdp_endpoint"] = cdp_endpoint(self.cdp_port)
        return report


def _submit_log_path(venue: str) -> Path:
    """A fresh log file for one submission run, under paperpush's config dir."""
    directory = credentials.config_dir() / "submit-logs"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = directory / f"{venue}-{stamp}.log"
    # Two runs of the same venue inside one second would collide.
    suffix = 2
    while path.exists():
        path = directory / f"{venue}-{stamp}-{suffix}.log"
        suffix += 1
    return path


def _reap_finished_runs() -> None:
    """Drop finished runs whose output has already been collected."""
    for pid, run in list(_RUNS.items()):
        if run.process.poll() is not None and run.log_file.closed:
            del _RUNS[pid]


_PAUSED_NEXT_STEP = (
    "A step failed and the run is paused in its browser, waiting for you. Call submit_page to see "
    "the page (accessibility snapshot plus a screenshot path) and what the script was trying to do. "
    "Then use submit_act to make the page look the way that step should have left it (click, fill, "
    "select, check, upload a .sub file). Finally call submit_resume with 'resolved' if the step is "
    "now done, 'retry' to have the script try it again, or 'abort' to stop. Never try to send the "
    "submission; it is refused, and that step is the author's."
)

_AWAITING_SIGN_IN_NEXT_STEP = (
    "The portal needs a sign-in and the browser is waiting on its sign-in page. Ask the user to sign in "
    "there themselves (password, ORCID, CAPTCHA, two-factor -- never ask for any of it in the chat). The "
    "run notices the sign-in by itself and goes on filling; if it still says awaiting_sign_in after they "
    "say they are signed in, call submit_signed_in. Poll submit_status sparingly meanwhile. The wait "
    "gives up after 30 minutes."
)

_READY_NEXT_STEP = (
    "The wizard has finished: the form is filled and the browser is parked open for the author. "
    "This is the normal end state, so the process stays `running` until they close it. Tell the "
    "user to review the form and click the final submit themselves, then stop polling and end your "
    "turn. Call submit_close only when they say they are done."
)

_STOPPED_NEXT_STEP = (
    "A step failed and the run could not pause for recovery, so it is holding the browser open at "
    "the failed page. Tell the user which step it stopped at (from log_tail) and stop polling; the "
    "state will not change. Offer the paperpush-portal-debug skill, and call submit_close when the "
    "user is done with the window."
)


def _supports_recovery(base_slug: str) -> bool:
    """Whether the venue's runner can pause and resume on a failed step."""
    try:
        return bool(getattr(venues_pkg.get_venue_impl(base_slug), "supports_recovery", False))
    except (KeyError, ImportError):
        return False


def _submit_run_dir(venue: str) -> Path:
    """A fresh recovery directory for one submission run."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    directory = credentials.config_dir() / "submit-runs" / f"{venue}-{stamp}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _paused_run(pid: int) -> "SubmissionRun":
    run = _RUNS.get(pid)
    if run is None:
        raise ValueError(f"no submission with pid {pid} was started by this server; " f"known pids: {sorted(_RUNS) or 'none'}")
    if run.recover_dir is None:
        raise ValueError(f"submission {pid} was started without recovery, so it cannot be paused or resumed")
    exit_code = run.process.poll()
    if exit_code is not None:
        raise ValueError(f"submission {pid} has already exited (code {exit_code})")
    return run


def _send(run: "SubmissionRun", command: dict[str, Any]) -> dict[str, Any]:
    from .venues import recovery_channel

    try:
        return recovery_channel.send_command(run.recover_dir, command, is_alive=lambda: run.process.poll() is None)
    except recovery_channel.ChannelError as exc:
        raise ValueError(f"submission {run.pid}: {exc}") from None


def submit(
    subfile: str,
    manuscript_dir: Optional[str] = None,
    headless: bool = False,
    new_session: bool = False,
    close_on_failure: bool = False,
    recover: bool = True,
    expose_cdp: bool = False,
    skip_validate: bool = False,
    confirm_new_submission: bool = False,
    manual_login: bool = False,
    network_checks: bool = False,
    disable: Optional[list[str]] = None,
    enable: Optional[list[str]] = None,
    anonymous: Optional[bool] = None,
    initial_submission: bool = False,
    cover_letter_max_age_days: int = 7,
    references_alphabetical: bool = False,
    references_citation_order: bool = False,
) -> dict[str, Any]:
    """Open the venue's portal and fill in the submission form from a `.sub` file.

    This does **not** submit the manuscript. It signs in, clicks through the
    wizard typing in the values from the file, and stops before the final submit
    button, leaving the browser open on the review page for the author to check
    and send themselves.

    Returns as soon as the run has started, not when it finishes -- the run
    parks with its browser open and would otherwise never return. Use
    `submit_status` to follow it and `submit_close` to shut the browser when the
    author is done. A `pid` in the result means the browser is opening.

    The preflights below run first, and each stops before any browser opens:

    - `submit` is for initial submissions. A `.sub` in a `revisionN/` directory,
      or beside a response-to-reviewers document, comes back as
      `confirmation_required` with the reasons: a revision goes through the
      venue's own "submit revision" link, and a new submission would duplicate
      it. Ask the author; pass `confirm_new_submission=true` only if they want a
      brand-new submission anyway.

    - The `.sub` file is validated, without the sensitive-data scan and, unless
      `network_checks` is set, the link, reference, and OpenReview lookups.
      `disable`, `enable`, `anonymous`, `initial_submission`, `cover_letter_max_age_days`,
      `references_alphabetical`, and `references_citation_order` work as for
      `validate_subfile`. Errors come back as `blocked`, with the same
      list `validate_subfile` gives. `skip_validate` turns this off (the CLI's
      `--skip-validate`): use it only when the author asked to skip
      validation, since an empty required field or missing file is then likely
      to break the run partway.
    - A venue that requires login must already have stored credentials, unless
      `manual_login` is set. Without either, it comes back as `action_required`
      with the `paperpush login` command instead. Loginless public forms skip
      this preflight. Call `login_status` first to tell which case applies.

    `manual_login` is for an author who would rather sign in in the browser
    window than store a login with `paperpush login`: the run opens the portal's
    sign-in page and waits there (state `awaiting_sign_in`) until they have
    signed in, then fills the form. A saved session or stored credentials are
    still used first when they work. Even without it, a headed run whose stored
    credentials stop working falls back to the same wait. It needs a visible
    browser, so it cannot be combined with `headless`.

    `headless` runs without a visible window -- only useful for a smoke test,
    since the point is a browser the author can look at. `new_session` discards
    the saved browser session and signs in fresh, for use after switching
    accounts. `close_on_failure` shuts the browser if the run breaks partway;
    the default leaves it open at the step that failed so the page can be read.

    `recover` (default on, for venues whose runner supports it) pauses the run
    when one step fails instead of failing it. `submit_status` then reports
    `recovery.paused` with what failed. Look at the page with `submit_page`,
    fix it with `submit_act`, and continue with `submit_resume`. The paused run
    waits 30 minutes for that, then fails as it would without `recover`.

    `expose_cdp` also opens a Chrome DevTools Protocol endpoint on 127.0.0.1
    (reported as `cdp_endpoint`), so a client with a shell can attach with
    `playwright-cli attach --cdp=<endpoint>`. Leave it off unless that is
    needed: anything on the machine can then drive the signed-in browser, and
    the guardrails `submit_act` enforces do not apply there.
    """
    path, _, venue = _load_subfile(subfile, manuscript_dir)

    if not venue.has_form:
        if venue.is_general:
            raise ValueError("A general .sub is not tied to a venue, so there is no portal to submit to; create the chosen venue's .sub and carry the values across.")
        raise ValueError(f"{venue.slug} is validate-only: {_VALIDATE_ONLY_REASON}")
    try:
        venues_pkg.get_runner(venue.slug)
    except KeyError:
        raise ValueError(f"no submission runner is registered for {venue.slug!r}; " "this venue can be prepared but not driven") from None

    if not confirm_new_submission:
        from .revision import subfile_revision_signals
        from .subfile import load as _load

        signals = subfile_revision_signals(path, venue, _load(str(path)).values)
        if signals:
            return {
                "status": "confirmation_required",
                "venue": venue.slug,
                "subfile": str(path),
                "signals": signals,
                "reason": ("This looks like a revised manuscript. submit is for initial submissions: it opens a new submission, " "so a revision sent this way becomes a duplicate. Revisions go through the venue's own 'submit revision' link. " "Ask the author; call submit again with confirm_new_submission=true only if they want a new submission."),
            }

    check_flags = dict(disable=disable, enable=enable, anonymous=anonymous, initial_submission=initial_submission, cover_letter_max_age_days=cover_letter_max_age_days, references_alphabetical=references_alphabetical, references_citation_order=references_citation_order)
    checked = None if skip_validate else validate_subfile(str(path), check_links=network_checks, check_sensitive=False, check_references=network_checks, check_openreview=network_checks, **check_flags)
    if checked is not None and not checked["ok"]:
        return {
            "status": "blocked",
            "venue": venue.slug,
            "subfile": str(path),
            "errors": checked["errors"],
            "reason": "The .sub file has validation errors. Fix them and call submit again; no browser was opened.",
        }

    base = venues_pkg.submission_base(venue.slug)
    needs_login = venues_pkg.login_required(base)
    if manual_login and headless and needs_login:
        raise ValueError("manual_login needs a visible browser for the author to sign in to; drop headless")
    if needs_login and not manual_login and credentials.get_credential(base) is None:
        return {
            "status": "action_required",
            "venue": venue.slug,
            "credential_stored_under": base,
            "subfile": str(path),
            "command": f"paperpush login {base}",
            "reason": (f"No credentials are stored for {base}, so nothing was launched. Ask the user " "to run this command in their own terminal first, or, if they would rather sign in " "in the browser window, call submit again with manual_login=true."),
        }

    command = _paperpush_command("submit", str(path))
    recover_dir: Optional[Path] = None
    cdp_port: Optional[int] = None
    if (recover or expose_cdp) and _supports_recovery(base):
        if recover:
            recover_dir = _submit_run_dir(venue.slug)
            command += ["--recover", "agent", "--recover-dir", str(recover_dir)]
        if expose_cdp:
            from .venues.recovery_channel import free_port

            cdp_port = free_port()
            command += ["--cdp-port", str(cdp_port)]
    # A headed run that has to sign in by hand waits on the page rather than on a
    # terminal it does not have; submit_signed_in creates this file to say "done".
    sign_in_signal: Optional[Path] = None
    if needs_login and not headless:
        sign_in_signal = (recover_dir or _submit_run_dir(venue.slug)) / "signed-in"
        command += ["--sign-in-signal", str(sign_in_signal)]
    if manual_login:
        command.append("--manual-login")
    if headless:
        command.append("--headless")
    if new_session:
        command.append("--new-session")
    if close_on_failure:
        command.append("--close-on-failure")
    if skip_validate:
        command.append("--skip-validate")
    # The child validates again, so it has to be told the same things.
    command += [f"--disable-{name}" for name in disable or ()]
    command += [f"--enable-{name}" for name in enable or ()]
    if network_checks:
        command.append("--enable-network-checks")
    if anonymous:
        command.append("--anonymous")
    elif anonymous is False:
        command.append("--disable-integrity.anonymity")
    if initial_submission:
        command.append("--initial-submission")
    if references_alphabetical:
        command.append("--references-alphabetical")
    if references_citation_order:
        command.append("--references-citation-order")
    if cover_letter_max_age_days != 7:
        command += ["--cover-letter-max-age", str(cover_letter_max_age_days)]
    if confirm_new_submission:
        command.append("--yes")

    log_path = _submit_log_path(venue.slug)
    log_file = log_path.open("wb")
    try:
        # stdin is a pipe we open and never write to. It cannot be inherited --
        # this process's stdin is the client's JSON-RPC stream, and a child
        # reading it would eat the protocol -- and it cannot be DEVNULL, because
        # hold_open's `input()` would hit EOF immediately, the process would
        # exit, and Playwright would close the very browser this call exists to
        # leave open. An open, silent pipe blocks instead, which is the hold.
        #
        # start_new_session detaches the child from this server's process group,
        # so quitting the client does not take the author's browser down mid-review.
        process = subprocess.Popen(  # nosec B603
            command,
            stdin=subprocess.PIPE,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            # Unbuffered, so the log (and submit_status's log_tail) shows the
            # wizard's progress as it happens rather than when a buffer fills.
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except OSError as exc:
        log_file.close()
        raise ValueError(f"could not start the submission: {exc}") from exc

    run = SubmissionRun(process, log_path, log_file, venue.slug, path, recover_dir=recover_dir, cdp_port=cdp_port, sign_in_signal=sign_in_signal)
    _RUNS[run.pid] = run
    logger.info("submit: launched %s for %s as pid %d (log: %s)", venue.slug, path, run.pid, log_path)

    return {
        "status": "running",
        "pid": run.pid,
        "venue": venue.slug,
        "subfile": str(path),
        "log_path": str(log_path),
        "headless": headless,
        "recovery": recover_dir is not None,
        **({"cdp_endpoint": f"http://127.0.0.1:{cdp_port}"} if cdp_port is not None else {}),
        "next_step": ("The browser is opening and the wizard will fill itself in from the .sub file. " "Poll submit_status for progress until its `state` is no longer `filling`. If it is `awaiting_sign_in`, ask the user to sign in in the browser window. If it reports recovery.paused, a step failed: " "inspect it with submit_page, fix it with submit_act, then call submit_resume. " "It stops before the final submit (state `ready_for_review`) -- tell the " "user to review the form in the browser and click submit themselves, then stop polling; call " "submit_close to shut the browser once they say they are done."),
    }


def submit_status(pid: Optional[int] = None) -> dict[str, Any]:
    """Check on a submission started by `submit`.

    With no argument, reports every run this server has launched. With `pid`,
    reports just that one.

    Each report says whether the run is still going, its exit code once it is
    not, and the tail of its output -- which is where the step it reached, or
    the traceback that stopped it, will appear.

    `state` says where the run is: `filling` (keep polling), `awaiting_sign_in`
    (the browser waits on the portal's sign-in page for the author; see
    submit_signed_in), `paused` (a step
    failed and waits for submit_page / submit_act / submit_resume),
    `ready_for_review` (the wizard finished and the browser is parked open for
    the author -- the normal, good end state; stop polling), `stopped_on_error`
    (a step failed and the window is held open at it; stop polling), or
    `exited` (see `exit_code`). The process stays `running` in the
    `ready_for_review` and `stopped_on_error` states until submit_close.
    """
    if pid is not None:
        run = _RUNS.get(pid)
        if run is None:
            raise ValueError(f"no submission with pid {pid} was started by this server; " f"known pids: {sorted(_RUNS) or 'none'}")
        return run.snapshot()
    return {"submissions": [run.snapshot() for run in _RUNS.values()]}


def submit_signed_in(pid: int) -> dict[str, Any]:
    """Tell a run waiting at the sign-in page (`awaiting_sign_in`) that the author has signed in.

    The run normally notices a finished sign-in on the page by itself. Call this
    only when the author says they are signed in and `submit_status` still says
    `awaiting_sign_in` -- a portal whose page cannot be read for it, or one that
    left them somewhere unexpected. The run then saves the session and fills
    the form. Never sign in for the author.
    """
    run = _RUNS.get(pid)
    if run is None:
        raise ValueError(f"no submission with pid {pid} was started by this server; " f"known pids: {sorted(_RUNS) or 'none'}")
    if run.process.poll() is not None:
        raise ValueError(f"submission {pid} has already exited (code {run.process.returncode})")
    if run.sign_in_signal is None:
        raise ValueError(f"submission {pid} does not sign in by hand (it is headless, or the portal needs no login)")
    run.sign_in_signal.parent.mkdir(parents=True, exist_ok=True)
    run.sign_in_signal.touch()
    snapshot = run.snapshot()
    snapshot["status"] = "signalled"
    return snapshot


def submit_close(pid: int) -> dict[str, Any]:
    """Close the browser a submission is holding open, ending the run.

    Call this once the author has reviewed the filled form -- and submitted it
    themselves, if they chose to. Ending the process is what closes the window,
    since Playwright owns the browser it launched.

    Nothing in the portal is undone by this: whatever the wizard typed stays as
    the venue recorded it.
    """
    run = _RUNS.get(pid)
    if run is None:
        raise ValueError(f"no submission with pid {pid} was started by this server; " f"known pids: {sorted(_RUNS) or 'none'}")

    already_finished = run.process.poll() is not None
    if not already_finished:
        run.process.terminate()
        try:
            run.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            logger.warning("submit_close: pid %d ignored terminate; killing", pid)
            run.process.kill()
            run.process.wait(timeout=10)

    if run.process.stdin is not None and not run.process.stdin.closed:
        run.process.stdin.close()
    run.log_file.close()
    snapshot = run.snapshot()
    if run.recover_dir is not None:
        _CLOSED_RECOVER_DIRS[pid] = run.recover_dir
    _RUNS.pop(pid, None)
    _reap_finished_runs()

    snapshot["status"] = "already_finished" if already_finished else "closed"
    return snapshot


def recovery_report(pid: Optional[int] = None, directory: Optional[str] = None) -> dict[str, Any]:
    """Draft a bug report from a submission run whose steps needed recovery.

    When steps of a `submit` run failed and were fixed (with submit_act /
    submit_resume), the run logged what failed and what worked instead. On a
    pip install nobody else sees that log, so the next author hits the same
    broken step. This turns it into a GitHub issue draft for the paperpush
    maintainers: `title`, a Markdown `body`, and a prefilled `issue_url`.

    The draft is redacted (typed values, file paths, e-mail addresses, values
    from the .sub, URL query strings) and screenshots are left out, but it is
    still the author's to share. Show them the title and body, and give them the
    `issue_url` to review and submit themselves if they agree. Never open or
    submit it on their behalf.

    Pass the `pid` of a run this server started (also after submit_close), or
    the run's recovery `directory` (absolute path).
    """
    from .venues import recovery_report as rr

    if directory:
        root = Path(directory).expanduser()
    elif pid is not None:
        run = _RUNS.get(pid)
        root = run.recover_dir if run is not None else _CLOSED_RECOVER_DIRS.get(pid)
        if root is None:
            raise ValueError(f"no submission with pid {pid} and a recovery directory was started by this server")
    else:
        root = rr.latest_run_with_recoveries()
        if root is None:
            raise ValueError("no submission run with recoveries was found; pass pid or directory")
    try:
        return rr.build_report(root).as_dict()
    except FileNotFoundError as exc:
        raise ValueError(str(exc)) from None


def submit_page(pid: int) -> dict[str, Any]:
    """Look at the page a paused submission is stuck on.

    Returns the URL, the step label, what the script was trying to do and the
    error it got (`failure`), an accessibility snapshot of the page
    (`aria_snapshot`, roles and accessible names, which are what `submit_act`
    targets), and the path of a fresh screenshot to view.

    Only works while `submit_status` reports `recovery.paused`.
    """
    return _send(_paused_run(pid), {"op": "snapshot"})


def submit_act(
    pid: int,
    action: Literal["click", "fill", "select", "check", "uncheck", "press", "upload", "wait"],
    target: Optional[dict[str, Any]] = None,
    value: Optional[str] = None,
) -> dict[str, Any]:
    """Do one thing on the page of a paused submission.

    `target` picks the element and names exactly one of:
    `{"role": "button", "name": "Save / Continue"}` (optionally `"exact": true`),
    `{"label": "First Name"}`, `{"text": "No, I don't have funding"}`,
    `{"placeholder": "..."}`, or `{"css": "#reuse_cc_by"}`. Add `"nth": 0` when
    several elements match.

    `value` is the text for `fill`, the option label (or value) for `select`, the
    key for `press` (e.g. `Tab`, `Escape`), an absolute file path for `upload`,
    or milliseconds for `wait` (no target; at most 10000).

    Refused: anything whose label reads as the final submit (`Submit`,
    `Approve`, ...), pressing Enter, and uploading a file the `.sub` does not
    name. The reply has `ok` and, on failure, `error`. Call `submit_page` again
    to see the result.
    """
    command: dict[str, Any] = {"op": action}
    if target is not None:
        command["target"] = target
    if value is not None:
        command["value"] = value
    if action != "wait" and target is None:
        raise ValueError(f"{action} needs a target")
    return _send(_paused_run(pid), command)


def submit_resume(pid: int, resolution: Literal["resolved", "retry", "abort"], note: str = "") -> dict[str, Any]:
    """Let a paused submission carry on.

    - `resolved`: the page is now in the state the failed step should have left
      it in, so the script skips that step and goes on with the next one.
    - `retry`: the obstacle is gone (a dialog closed, a slow page loaded); run
      the failed step again.
    - `abort`: give up. The run fails as it would without recovery, with the
      browser left open at that page.

    `note` says what was wrong and what fixed it, e.g. "button renamed to
    'Next'". It is saved with the run's recovery log so the venue script can be
    fixed later.
    """
    reply = _send(_paused_run(pid), {"op": "resume", "resolution": resolution, "note": note})
    return {**reply, "pid": pid, "next_step": "Poll submit_status: the run continues, and may pause again at a later step."}


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def venues_resource() -> str:
    """The full catalogue of supported venues, as JSON."""
    return json.dumps(list_supported_venues(), indent=2)


def venue_resource(slug: str) -> str:
    """One venue's submission form and field definitions, as JSON."""
    return json.dumps(describe_venue(slug), indent=2)


# ---------------------------------------------------------------------------
# Server assembly
# ---------------------------------------------------------------------------


def list_publishers() -> list[dict[str, Any]]:
    """List the publishers whose house rules can back a venue's own.

    Each: its slug, name, whether paperpush holds its house rules
    (`house_rules`), its author-guidelines URL, and the listed venues that name
    it. A venue's own guidelines win; where they are silent, its publisher's
    house rules apply and `validate_subfile` reports what they catch as
    warnings. Pass a publisher with house rules to `validate_subfile`
    (`publisher`, or `issn` / `journal` to look it up) to check a journal
    paperpush does not list.
    """
    from .requirements import list_publishers as _publishers

    venues = list_venues()
    return [{"slug": pub.slug, "name": pub.display_name, "house_rules": pub.has_rules, "site_url": pub.site_url, "parent": pub.parent, "venues": [v.slug for v in venues if v.publisher == pub.slug]} for pub in _publishers()]


TOOLS = (
    list_supported_venues,
    list_publishers,
    pick_venue,
    find_reviewers,
    describe_venue,
    field_options,
    create_subfile,
    read_subfile,
    validate_subfile,
    validation_ai_tasks,
    format_manuscript,
    convert_manuscript,
    autofill_subfile,
    login_status,
    login,
    submit,
    submit_status,
    submit_page,
    submit_act,
    submit_resume,
    submit_signed_in,
    submit_close,
    recovery_report,
)


def _server_class():
    """Return the MCP SDK's server class, whichever release is installed.

    The class was renamed from ``FastMCP`` to ``MCPServer`` in MCP SDK 2.0. The
    parts used here -- ``tool()``, ``resource()``, ``run()`` -- kept the same
    shape across the rename, so supporting both is a matter of finding the
    class. Newer name first.
    """
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError as exc:  # pragma: no cover - depends on optional install
        raise SystemExit("paperpush's MCP server needs the 'mcp' package.\n" "Install it with:  pip install 'paperpush[mcp]'") from exc


def build_server():
    """Build the MCP server with every tool and resource registered."""
    server_class = _server_class()

    # MCP SDK 2.0 reports a server version to the client; 1.x has no such
    # parameter and rejects the keyword, so only pass it where it lands.
    import inspect

    extra: dict[str, Any] = {}
    if "version" in inspect.signature(server_class.__init__).parameters:
        extra["version"] = __version__

    server = server_class(
        "paperpush",
        **extra,
        instructions=(f"paperpush {__version__} -- prepare and check academic manuscript submissions.\n\n" "Typical flow: list_supported_venues (or pick_venue, to find venues for a manuscript; find_reviewers suggests reviewers) -> describe_venue -> create_subfile -> " "autofill_subfile (you extract the values from the manuscript; the tool applies " "them) -> validate_subfile (format_manuscript reformats a .docx/.tex for the venue, with its template when one is found; convert_manuscript moves a manuscript between Markdown, Word, and LaTeX) -> login_status -> submit.\n\n" "validate_subfile reports every check (passed, failed, not checked). Checks that need a " "reader's judgement come back as needs_ai with tasks in `ai_tasks` (or from " "validation_ai_tasks): do them yourself and pass your verdicts back as `ai_results`.\n\n" "Pass absolute paths: this server has its own working directory, so a relative " "path means something different here than it does to you. Tools that take a " "manuscript_dir resolve relative paths against it.\n\n" "submit fills the venue's form and stops before the final submit button, leaving " "the browser open for the author to review and send themselves -- so it returns a " "pid, not a finished run. Follow it with submit_status until `state` is `ready_for_review` (then stop polling; the process stays running to hold the browser); if a step fails the run pauses " "(recovery.paused) for you to fix with submit_page, submit_act and submit_resume. Call submit_close when the " "author says they are done. If steps needed recovery, offer the author a redacted bug report " "(recovery_report) that they can file so the venue gets fixed for everyone. It needs a .sub file that passes validation (unless the author asked to skip it: skip_validate) and, for " "portals that require authentication, a stored login (check login_status first) -- " "or manual_login=true, when the author would rather sign in in the browser window: the run then waits " "(state `awaiting_sign_in`) until they have, continuing by itself or on submit_signed_in; " "it refuses rather than opening a browser otherwise.\n\n" "Never ask for a password in the chat. To sign the user in, call login(venue, browser=true): it opens a one-time sign-in page on " "this computer where they type their credentials (you get only the URL), then poll login_status(venue=...) until logged_in. " "Alternatively, login hands back a `paperpush login <venue>` command for them to run in their own terminal, and a manual_login run waits for them to sign in in the browser."),
    )
    for tool in TOOLS:
        server.tool()(tool)
    server.resource("paperpush://venues")(venues_resource)
    server.resource("paperpush://venue/{slug}")(venue_resource)
    return server


def main(argv: Optional[list[str]] = None) -> int:
    """Run the MCP server on stdio."""
    # Diagnostics must go to stderr; stdout carries the JSON-RPC stream.
    configure_logging(verbosity=0)
    logger.info("paperpush %s MCP server starting on stdio", __version__)
    build_server().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
