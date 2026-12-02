"""Read and write ``.sub`` submission files.

A ``.sub`` file is a human-editable, line-based description of one manuscript
submission to one venue. It is generated from a venue's field list and is
meant to be opened in a text editor and filled in by the author. The format is
deliberately simple so that ``submit`` can round-trip it:

    # comment lines start with '#'
    @venue: biorxiv          # the target venue slug

    key: value                 # single-line field
    key: |                     # block field; indented lines that follow
      first line               # are the value, with two-space indentation
      second line

Block syntax (``key: |``) is used for any multi-line value (abstracts, author
lists, file lists). Everything else is a single ``key: value`` line.

Fields are grouped into the same sections, in the same order, for every venue
(manuscript type, files, details, authors, reviewers, declarations,
additional, attestations; see :func:`ordered_fields`), so ``.sub`` files for
different venues line up. Attestations (required confirmations whose only
accepted answer is yes) always get their own section, last.
``venue_order=True`` lists them in the order the venue's portal asks instead.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

from .database import GENERAL_SLUG, SECTION_TITLES, Field, Venue, options_command, section_title

logger = logging.getLogger(__name__)

BLOCK_INDENT = "  "
_MULTILINE_TYPES = {"textarea", "authorlist", "filelist"}


@dataclass
class SubFile:
    """Parsed contents of a ``.sub`` file."""

    venue: str
    values: dict[str, str]


# The hosted paperpush web page; a .sub dropped onto it opens filled in.
WEB_URL = "https://paperpush.onrender.com"

# Ranks the field ids many venues share and gives each its section; see the
# file's own "$comment" and ordered_fields below.
COMMON_FIELDS_PATH = Path(__file__).with_name("common_fields.json")

# Section a field lands in when neither it nor common_fields.json names one.
FALLBACK_SECTION = "additional"


@lru_cache(maxsize=1)
def common_fields() -> dict[str, tuple[str, int]]:
    """Map each field id in ``common_fields.json`` to its (section, rank).

    Raises ``ValueError`` when the file names an unknown section or lists an id
    twice, since either would make the layout ambiguous.
    """
    data = json.loads(COMMON_FIELDS_PATH.read_text(encoding="utf-8"))
    ranks: dict[str, tuple[str, int]] = {}
    for section, ids in data.items():
        if section.startswith("$"):
            continue
        if section not in SECTION_TITLES:
            raise ValueError(f"{COMMON_FIELDS_PATH.name}: unknown section {section!r}")
        for rank, field_id in enumerate(ids):
            if field_id in ranks:
                raise ValueError(f"{COMMON_FIELDS_PATH.name}: {field_id!r} is listed twice")
            ranks[field_id] = (section, rank)
    return ranks


def is_attestation(field: Field) -> bool:
    """Whether ``field`` is an attestation: a required yes/no confirmation that only yes satisfies."""
    return field.type == "boolean" and field.confirm and field.required


def field_section(field: Field) -> str:
    """The section of a ``.sub`` template that ``field`` is listed under.

    The field's own ``section`` wins; otherwise the section
    ``common_fields.json`` gives its id; otherwise :data:`FALLBACK_SECTION`. An
    unknown ``section`` value (e.g. from a newer published database) falls
    through rather than failing. An attestation (a required yes/no confirmation
    whose only accepted answer is yes) is always listed under "attestations".
    """
    if is_attestation(field):
        return "attestations"
    if field.section in SECTION_TITLES:
        return field.section
    common = common_fields().get(field.id)
    return common[0] if common else FALLBACK_SECTION


def ordered_fields(venue: Venue, venue_order: bool = False) -> list[tuple[Optional[str], Field]]:
    """Return ``venue``'s fields as (section, field) pairs in template order.

    With ``venue_order`` the fields keep the order the venue defines (its
    portal's order) and every section is None, so no headings are printed.

    Otherwise fields are grouped by :func:`field_section`, sections in
    :data:`~paperpush.database.SECTION_TITLES` order. Within a section, fields
    ``common_fields.json`` ranks for that section come first, in rank order,
    then the rest in venue order. Finally a field whose ``required_if`` target
    would come after it is moved to just after that target (taking the target's
    section), so a conditional question is never asked before the answer it
    depends on.
    """
    if venue_order:
        return [(None, f) for f in venue.fields]

    section_rank = {name: i for i, name in enumerate(SECTION_TITLES)}
    ranks = common_fields()

    def key(item: tuple[int, Field]) -> tuple[int, int, int]:
        index, field = item
        section = field_section(field)
        common = ranks.get(field.id)
        if common and common[0] == section:
            return (section_rank[section], 0, common[1])
        return (section_rank[section], 1, index)

    ordered = [(field_section(f), f) for _, f in sorted(enumerate(venue.fields), key=key)]

    # Move each dependent after its target. A pass can only move a field later,
    # and a chain of n dependents settles in at most n passes.
    for _ in range(len(ordered)):
        moved = False
        position = {f.id: i for i, (_, f) in enumerate(ordered)}
        for i, (_, field) in enumerate(ordered):
            target = position.get(field.required_if or "")
            if target is not None and target > i:
                ordered.pop(i)
                # The target shifted one place left when the dependent was popped.
                ordered.insert(target, (ordered[target - 1][0], field))
                moved = True
                break
        if not moved:
            break
    return ordered


# Submission files are written as ``<venue>.sub.txt`` so they open in a text
# editor on a double-click and downloaded copies are not flagged as an unknown
# file type. The older bare ``.sub`` suffix is still read everywhere.
SUFFIX = ".sub.txt"
LEGACY_SUFFIX = ".sub"
SUFFIXES = (SUFFIX, LEGACY_SUFFIX)


def partial_form_note(venue: Venue) -> str:
    """Why a validate-only venue's ``.sub`` is not the venue's full submission form, or "" when it is.

    Shown in the ``.sub``'s header, by ``paperpush subfile``, and in the
    validate report, so an author (or a co-author the file is passed to) does
    not take it for everything the venue's portal will ask.
    """
    if not venue.form_is_partial:
        return ""
    name = venue.full_name or venue.name or venue.slug
    text = (
        f"paperpush cannot submit to {name} yet, so this file is NOT the venue's full submission form. "
        "It holds only what paperpush's checks need (title, abstract, authors, files, and the statements the guidelines ask for). "
        "The venue's submission system will ask for more"
    )
    return text + (f"; see its submission guide: {venue.submission_guide}" if venue.submission_guide else ".")


def is_subfile_name(name: str | Path) -> bool:
    """Whether ``name`` ends in a submission-file suffix (``.sub.txt`` or ``.sub``)."""
    lower = Path(name).name.lower()
    return any(lower.endswith(s) for s in SUFFIXES)


def subfile_stem(name: str | Path) -> str:
    """``name`` without its submission-file suffix: ``biorxiv.sub.txt`` -> ``biorxiv``.

    A name with neither suffix loses only its last extension, like ``Path.stem``.
    """
    base = Path(name).name
    lower = base.lower()
    for s in SUFFIXES:
        if lower.endswith(s) and len(base) > len(s):
            return base[: -len(s)]
    return Path(base).stem


def with_subfile_suffix(path: str | Path) -> Path:
    """``path`` as a submission file: kept if it already ends in ``.sub.txt`` or ``.sub``, else ``.sub.txt`` is appended."""
    path = Path(path)
    return path if is_subfile_name(path) else path.with_name(path.name + SUFFIX)


def find_subfile(path: str | Path) -> Path:
    """``path``, or its other-suffix twin when only that one exists.

    ``.sub.txt`` and ``.sub`` name the same submission file: asking for
    ``biorxiv.sub`` finds ``biorxiv.sub.txt`` and vice versa. When both exist,
    or neither does, ``path`` is returned as given.
    """
    path = Path(path)
    if path.exists() or not is_subfile_name(path):
        return path
    name = path.name
    if name.lower().endswith(SUFFIX):
        twin = name[: -len(SUFFIX)] + LEGACY_SUFFIX
    else:
        twin = name + SUFFIX[len(LEGACY_SUFFIX) :]
    other = path.with_name(twin)
    if other.exists():
        logger.info("%s not found; using %s", path, other)
        return other
    return path


def default_filename(venue: Venue) -> str:
    """Conventional submission filename for a venue (e.g. ``biorxiv.sub.txt``; ``publisher_elsevier.sub.txt`` for ``publisher:elsevier``)."""
    return f"{venue.slug.replace(':', '_')}{SUFFIX}"


def _format_default(field: Field) -> str:
    """Render a field's default value as text for a fresh template."""
    if field.type == "boolean":
        if is_attestation(field) and not field.default:
            # An attestation: "no" is not an answer the venue accepts, so a fresh
            # template leaves it blank for the author (or --confirm-attestations)
            # rather than pre-filling a refusal nobody chose.
            return ""
        return "yes" if field.default else "no"
    if field.default is None:
        return ""
    return str(field.default)


def _partial_form_header(venue: Venue) -> list[str]:
    """The header comment block warning that a validate-only venue's ``.sub`` is not its full form (empty otherwise)."""
    note = partial_form_note(venue)
    if not note:
        return []
    import textwrap

    # Keep the URL on a line of its own so it is not broken across lines.
    body, sep, guide = note.partition("; see its submission guide: ")
    lines = textwrap.wrap("NOTE: " + body + ("." if sep else ""), width=76)
    if sep:
        lines += ["See its submission guide:", f"  {guide}"]
    return [f"# {line}" for line in lines] + ["#"]


def render_template(
    venue: Venue,
    fill_defaults: bool = False,
    values: dict[str, str] | None = None,
    venue_order: bool = False,
) -> str:
    """Build the text of a ``.sub`` template for ``venue``.

    Fields are grouped into the shared sections of :func:`ordered_fields`, each
    under a comment heading; ``venue_order=True`` lists them in the venue's own
    (portal) order with no headings instead.

    When ``values`` is given, a field whose id appears there is pre-populated
    with that value (this is how ``autofill`` carries extracted values into the
    template). Otherwise, when ``fill_defaults`` is True, fields with
    a declared default are pre-populated; failing both, value slots are left
    empty. ``values`` takes precedence over ``fill_defaults`` for any field it
    names.
    """
    # The leading "-*- mode: yaml -*-" is an Emacs file-local mode line and the
    # trailing "# vim: set filetype=yaml :" (added below) is a Vim modeline.
    # Both make editors color the .sub as YAML -- which the format already
    # resembles -- so highlighting works without any plugin or per-user config.
    lines: list[str] = [
        f"# paperpush submission file for {venue.slug}  -*- mode: yaml -*-",
        f"# {venue.full_name or venue.slug}",
        "#",
        "# Edit the values below, then:",
        *(
            [
                f"#   - to run the checks that apply to any manuscript: `paperpush validate {default_filename(venue)}`",
                "#   - to move it to a specific venue once you choose one: run /paperpush-transfer in an AI agent,",
                "#     or create that venue's .sub (`paperpush subfile VENUE`) and copy the values across",
            ]
            if venue.is_general
            else [f"#   - to validate against venue guidelines: `paperpush validate {default_filename(venue)}`"]
        ),
        # Validate-only venues (and the general placeholder) have no portal runner.
        *([f"#   - to fill out submission portal: `paperpush submit {default_filename(venue)}`"] if venue.supports_submit and not venue.is_general else []),
        "# Lines starting with '#' are comments and are ignored.",
        "#",
        *_partial_form_header(venue),
        "# To fill this in through a form instead, open it in the paperpush web page:",
        f"#   - run:  paperpush web {default_filename(venue)}   (use this file's path)",
        f"#   - or visit {WEB_URL} and drag this file onto the page",
        "#",
        "# To fill this out with AI from your manuscript files:",
        f"#   - run this prompt in an AI agent (e.g. Claude Code):  /paperpush-autofill {default_filename(venue)}",
        f"#   - or run:  paperpush autofill --engine api -p MANUSCRIPT_DIR {default_filename(venue)}",
        "",
        f"@venue: {venue.slug}",
    ]
    if venue.submission_guide:
        lines.append(f"# submission guide: {venue.submission_guide}")
    if venue_order:
        lines.append("# Fields are listed in the order the venue's submission form asks for them.")
    lines.append("")

    current_section: Optional[str] = None
    for section, field in ordered_fields(venue, venue_order=venue_order):
        if section is not None and section != current_section:
            current_section = section
            rule = "# " + "-" * 70
            lines += [rule, f"# {section_title(section, venue.venue_type)}", rule, ""]
        flag = "REQUIRED" if field.required else "optional"
        if is_attestation(field):
            flag += "; must be yes to submit"
        lines.append(f"# {field.label} ({field.type}, {flag})")
        if field.help:
            lines.append(f"#   {field.help}")
        if field.min_count is not None or field.max_count is not None:
            lo = field.min_count if field.min_count is not None else 0
            hi = "any" if field.max_count is None else field.max_count
            if field.type == "multichoice":
                lines.append(f"#   select {lo}-{hi}, comma-separated")
            else:
                lines.append(f"#   provide {lo}-{hi} item(s), one per line")
        if field.word_count is not None:
            lines.append(f"#   at most {field.word_count} words")
        if field.character_count is not None:
            lines.append(f"#   at most {field.character_count} characters")
        if field.min_character_count is not None:
            lines.append(f"#   at least {field.min_character_count} characters")
        if field.require_url:
            lines.append("#   each non-blank line must be a valid http/https URL")
        # A venue that names its own main_text_end_headings excludes more than the
        # references from these limits, so the hint says "main text" rather than
        # naming the one section it stops at.
        before = "in the main text" if field.main_text_end_headings else "before the references"
        if field.max_words_before_refs is not None:
            lines.append(f"#   at most {field.max_words_before_refs} words {before}")
        if field.max_pages_before_refs is not None:
            lines.append(f"#   at most {field.max_pages_before_refs} pages {before}")
        if field.type == "int" and (field.min_value is not None or field.max_value is not None):
            lo = "any" if field.min_value is None else field.min_value
            hi = "any" if field.max_value is None else field.max_value
            lines.append(f"#   whole number, range {lo}-{hi} inclusive")
        if field.max_file_size_mb is not None:
            lines.append(f"#   each file at most {field.max_file_size_mb:g} MB")
        if field.options_file:
            # The options live in a shared vocabulary file that can run to
            # hundreds of entries (e.g. the arXiv categories); point at the
            # command that prints them rather than inlining the whole list.
            lines.append(f"#   options: run '{options_command(venue.slug, field.id)}' to list the choices")
        elif field.options:
            lines.append("#   options: " + " | ".join(field.options))
        if field.type_options:
            lines.append("#   file types: " + " | ".join(field.type_options))

        if values is not None and field.id in values:
            value = values[field.id]
        elif fill_defaults:
            value = _format_default(field)
        else:
            value = ""

        if field.type in _MULTILINE_TYPES:
            lines.append(f"{field.id}: |")
            if value:
                for v in value.splitlines() or [value]:
                    lines.append(f"{BLOCK_INDENT}{v}")
            else:
                lines.append(f"{BLOCK_INDENT}")
        else:
            lines.append(f"{field.id}: {value}")
        lines.append("")

    lines.append("# vim: set filetype=yaml :")
    return "\n".join(lines).rstrip() + "\n"


def write_template(
    venue: Venue,
    path: str | Path | None = None,
    fill_defaults: bool = False,
    overwrite: bool = False,
    venue_order: bool = False,
) -> Path:
    """Write a ``.sub`` template for ``venue`` and return its path.

    ``venue_order`` is passed to :func:`render_template`.
    """
    target = Path(path) if path is not None else Path(default_filename(venue))
    if target.exists() and not overwrite:
        logger.debug("write_template: %s exists and overwrite=False", target)
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_template(venue, fill_defaults=fill_defaults, venue_order=venue_order), encoding="utf-8")
    logger.debug(
        "write_template: wrote %s template to %s (fill_defaults=%s, venue_order=%s)",
        venue.slug,
        target,
        fill_defaults,
        venue_order,
    )
    return target


def parse(text: str) -> SubFile:
    """Parse the text of a ``.sub`` file into a :class:`SubFile`."""
    venue = ""
    values: dict[str, str] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        i += 1

        if not stripped or stripped.startswith("#"):
            continue

        if stripped.startswith("@venue:"):
            venue = stripped.split(":", 1)[1].strip()
            continue

        if ":" not in raw:
            continue

        key, _, rest = raw.partition(":")
        key = key.strip()
        rest = rest.strip()

        if rest == "|":
            # Block value: consume following indented lines.
            block: list[str] = []
            while i < len(lines):
                nxt = lines[i]
                if nxt.startswith(BLOCK_INDENT):
                    block.append(nxt[len(BLOCK_INDENT) :])
                    i += 1
                elif nxt.strip() == "":
                    block.append("")
                    i += 1
                else:
                    break
            values[key] = "\n".join(block).strip("\n")
        else:
            # YAML-style quoting ('Cover letter.txt', "a: b"): drop the quotes.
            if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in "'\"":
                rest = rest[1:-1]
            values[key] = rest

    logger.debug("Parsed .sub: venue=%r, %d field value(s)", venue, len(values))
    return SubFile(venue=venue, values=values)


def resolve_relative_path(raw: str, base: Path) -> str:
    """Resolve one relative upload path against ``base`` (the .sub's folder).

    An absolute path is kept. A relative one that exists beside the .sub wins;
    one that exists only relative to the working directory is kept as written
    (older .sub files were run from their own folder); anything else is
    resolved against ``base`` so a "file not found" error names the right place.
    """
    text = raw.strip()
    if not text:
        return raw
    try:
        p = Path(text).expanduser()
        if p.is_absolute():
            return str(p)
        beside = base / p
        if beside.exists() or not p.exists():
            return str(beside)
    except (RuntimeError, OSError, ValueError):
        # Not a usable path at all; the validate file checks report it.
        pass
    return text


def relativize_path(raw: str, base: str | Path) -> str:
    """The form of one upload path to store in a .sub that lives in ``base``.

    A file inside ``base`` (or a folder below it) is written relative to it,
    so the .sub keeps working when its folder is moved, copied (transfer,
    revisions), or sent to a co-author, and does not carry the author's home
    directory. A file elsewhere keeps an absolute path. A relative path is
    taken as relative to the working directory when the file exists there;
    a path that names no existing file is left as written.
    """
    text = raw.strip()
    if not text:
        return raw
    try:
        p = Path(text).expanduser()
        if not p.is_absolute():
            if not p.exists():
                return text
            p = Path.cwd() / p
        base_path = Path(base).expanduser()
        for file_str, base_str in ((os.path.abspath(p), os.path.abspath(base_path)), (os.path.realpath(p), os.path.realpath(base_path))):
            if os.path.commonpath([file_str, base_str]) == base_str:
                return Path(os.path.relpath(file_str, base_str)).as_posix()
        return os.path.abspath(p)
    except (RuntimeError, OSError, ValueError):
        return text


def relativize_value(field_type: str, value: str, base: str | Path) -> str:
    """Apply :func:`relativize_path` to a ``file`` value or each ``filelist`` line's path."""
    if field_type == "file":
        return relativize_path(value, base)
    if field_type != "filelist":
        return value
    lines = []
    for line in value.splitlines():
        head, sep, rest = line.partition("|")
        if not head.strip():
            lines.append(line)
            continue
        lines.append(relativize_path(head, base) + (" " + sep + rest if sep else ""))
    return "\n".join(lines)


def resolve_paths(sub: SubFile, base: str | Path) -> SubFile:
    """Make the relative paths in a .sub's file/filelist fields absolute.

    Paths in a .sub are relative to the .sub file itself, not to wherever the
    command happens to run. Unknown venues are returned unchanged.
    """
    from .database import get_venue

    try:
        venue = get_venue(sub.venue)
    except KeyError:
        return sub
    base = Path(base).expanduser().resolve()
    values = dict(sub.values)
    for field in venue.fields:
        raw = values.get(field.id)
        if not raw or not raw.strip():
            continue
        if field.type == "file":
            values[field.id] = resolve_relative_path(raw, base)
        elif field.type == "filelist":
            lines = []
            for line in raw.splitlines():
                if not line.strip():
                    lines.append(line)
                    continue
                head, sep, rest = line.partition("|")
                lines.append(resolve_relative_path(head, base) + (" " + sep + rest if sep else ""))
            values[field.id] = "\n".join(lines)
    return SubFile(venue=sub.venue, values=values)


def load(path: str | Path, default_venue: str | None = None) -> SubFile:
    """Read and parse a ``.sub`` file from disk.

    Relative upload paths are resolved against the .sub file's own folder. A
    file with no ``@venue:`` line targets ``default_venue``, or without one the
    general venue (general checks only).
    """
    path = find_subfile(path)
    logger.debug("Loading .sub file %s", path)
    sub = parse(path.read_text(encoding="utf-8"))
    if not sub.venue:
        sub = SubFile(venue=default_venue or GENERAL_SLUG, values=sub.values)
    return resolve_paths(sub, path.parent)


def find_block(text: str, key: str) -> str | None:
    """Return the value of block field ``key`` (``key: |``) from raw text.

    The result matches what :func:`parse` stores for that field: the indented
    body with the common two-space indentation removed and surrounding blank
    lines trimmed. Returns None if ``key`` is not present as a block field.
    """
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        head, sep, rest = lines[i].partition(":")
        i += 1
        if not sep or head.strip() != key or rest.strip() != "|":
            continue
        block: list[str] = []
        while i < len(lines):
            nxt = lines[i]
            if nxt.startswith(BLOCK_INDENT):
                block.append(nxt[len(BLOCK_INDENT) :])
                i += 1
            elif nxt.strip() == "":
                block.append("")
                i += 1
            else:
                break
        return "\n".join(block).strip("\n")
    return None


def replace_scalar(text: str, key: str, new_value: str) -> str:
    """Return ``text`` with single-line field ``key``'s value replaced.

    Rewrites only the value on a ``key: value`` line, preserving the key,
    comments, and every other line. Block fields (``key: |``) are left
    untouched -- use :func:`replace_block` for those. If ``key`` is not present
    as a scalar field the text is returned unchanged. ``new_value`` is written
    verbatim, so it must not contain a newline.
    """
    lines = text.splitlines()
    out: list[str] = []
    replaced = False
    for raw in lines:
        if not replaced:
            head, sep, rest = raw.partition(":")
            if sep and head.strip() == key and rest.strip() != "|":
                out.append(f"{head}: {new_value}")
                replaced = True
                continue
        out.append(raw)
    result = "\n".join(out)
    if text.endswith("\n"):
        result += "\n"
    return result


def replace_block(text: str, key: str, new_value: str) -> str:
    """Return ``text`` with block field ``key``'s body replaced by ``new_value``.

    Only the indented body following ``key: |`` is rewritten; comments, other
    fields, and blank-line spacing are preserved. If ``key`` is not a block
    field in ``text`` the text is returned unchanged.
    """
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        raw = lines[i]
        head, sep, rest = raw.partition(":")
        if not replaced and sep and head.strip() == key and rest.strip() == "|":
            out.append(raw)
            i += 1
            body: list[str] = []
            while i < len(lines) and (lines[i].startswith(BLOCK_INDENT) or lines[i].strip() == ""):
                body.append(lines[i])
                i += 1
            # Preserve blank lines that separate this block from what follows.
            trailing_blanks = 0
            while body and body[-1].strip() == "":
                trailing_blanks += 1
                body.pop()
            for value_line in new_value.splitlines() or [""]:
                out.append(f"{BLOCK_INDENT}{value_line}" if value_line else BLOCK_INDENT)
            out.extend([""] * trailing_blanks)
            replaced = True
            continue
        out.append(raw)
        i += 1
    result = "\n".join(out)
    if text.endswith("\n"):
        result += "\n"
    return result
