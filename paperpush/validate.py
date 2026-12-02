"""Pre-submission checks for a filled-in ``.sub`` file.

``validate`` takes a parsed :class:`~paperpush.subfile.SubFile` plus its
:class:`~paperpush.database.Venue` definition and returns a list of
:class:`Issue` objects. Errors must be fixed before a submission can proceed;
warnings are advisory. The checks here are deliberately venue-agnostic and
driven by the field metadata in the database.

``validate_report`` runs the same checks through a :class:`Checks` collector
and returns a :class:`~paperpush.report.ValidationReport` recording every
check, including the ones that passed and the ones that could not run or need
an AI reader (see :mod:`paperpush.report` and :mod:`paperpush.ai_validate`).

Two layers of checking run, both reporting through the same :class:`Issue`
list so the author sees one combined, actionable summary:

* A pydantic model built from the venue's field schema enforces the value
  rules encoded in ``submission_forms.json``: a ``choice`` field's value must be one of
  its ``options``; a ``filelist``'s per-line file-type subfield must be one of
  its ``type_options``; a ``boolean`` must read as yes/no; and no unknown field
  ids are allowed.
* Hand-written checks cover what a schema cannot: required-but-empty fields,
  files that must exist on disk (with PDF sanity), and author-list shape.
"""

from __future__ import annotations

import hashlib
import logging
import re
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Iterable, Literal, Optional

from pydantic import AfterValidator, BeforeValidator, ConfigDict, ValidationError, create_model

from . import check_ids
from .database import Field, Venue, accepted_options, options_command
from .subfile import SubFile

logger = logging.getLogger(__name__)

ERROR = "error"
# Serious and probably real, but not certain: reported with the errors, and it is a
# warning for the verdict (it does not block submission on its own).
LIKELY_ERROR = "likely_error"
WARNING = "warning"
# A stylistic finding a reasonable editor could leave as it is (repetitive
# word choice, a spelled-out number): reported, but it never makes a check a
# warning, and it is not counted with the warnings (see paperpush.report).
SUGGESTION = "suggestion"
# The share of the text a plagiarism or AI-text scan matched (see
# paperpush.plagiarism_check and paperpush.ai_text_check): shown in pink, kept for
# those two scans only. A score from an outside service is a reason to look,
# not a verdict, so it never blocks and is not counted with the warnings.
SIMILARITY = "similarity"

# Below this DPI, raster figures tend to look soft in print.
MIN_FIGURE_DPI = 300
# A manuscript PDF smaller than this is suspiciously empty.
MIN_PDF_BYTES = 1024
# Bytes per megabyte. Portals' "MB" upload limits are interpreted as binary
# megabytes (MiB), matching how most file managers report file sizes.
BYTES_PER_MB = 1024 * 1024

# Tokens accepted for boolean fields, in either direction.
_TRUE = {"yes", "y", "true", "1", "on"}
_FALSE = {"no", "n", "false", "0", "off"}


@dataclass(frozen=True)
class Issue:
    level: str  # ERROR, LIKELY_ERROR, SIMILARITY, WARNING, or SUGGESTION
    field: str  # field id the issue concerns ("" for file-level)
    message: str
    # Id of the check that raised it (see paperpush.report); stamped by the
    # check runner, so producers need not set it.
    check: str = ""
    # The message says a rule could not be checked (an unreadable file, a
    # missing tool), rather than that it was broken.
    unchecked: bool = False
    # The message says part of the check could not be done (a registry or web
    # service did not answer, so some lookups were not made). Like ``unchecked``
    # it does not set the check's status: a check that found nothing else is
    # INCOMPLETE, and one that did find something is also listed as incomplete.
    incomplete: bool = False
    # The separate findings the message lists ("doubled words: "a a"; "b b""),
    # each written exactly as it appears in ``message``. A report shows them as
    # sub-bullets under the rest of the message (see paperpush.report), or
    # leaves the message as one paragraph with ``--paragraph``.
    items: tuple[str, ...] = ()

    @property
    def is_error(self) -> bool:
        return self.level == ERROR

    @property
    def is_likely_error(self) -> bool:
        return self.level == LIKELY_ERROR

    @property
    def is_suggestion(self) -> bool:
        return self.level == SUGGESTION

    @property
    def is_similarity(self) -> bool:
        return self.level == SIMILARITY

    @property
    def is_warning(self) -> bool:
        return self.level == WARNING


def unchecked(field: str, message: str, items: tuple[str, ...] = ()) -> Issue:
    """A WARNING saying a rule went unchecked, and why."""
    return Issue(WARNING, field, message, unchecked=True, items=items)


def incomplete(field: str, message: str, items: tuple[str, ...] = ()) -> Issue:
    """A WARNING saying part of a check could not be done (a service did not answer), and what."""
    return Issue(WARNING, field, message, incomplete=True, items=items)


def _truthy_bool(value: str) -> bool:
    return value.strip().lower() in _TRUE


def _falsey_bool(value: str) -> bool:
    return value.strip().lower() in _FALSE


# The legacy author column order, used by venues that don't declare their own
# ``fields`` list. Most venues follow this; Bioinformatics (ScholarOne) is the
# exception and declares its own order in submission_forms.json. The ``?`` suffixes mark
# the optional columns (see ``_subfield_specs``): only a name is strictly
# required, matching the historical behaviour for venues that omit ``fields``.
DEFAULT_AUTHOR_FIELDS = ["name", "email?", "affiliation?", "orcid?", "corresponding"]


def _subfield_specs(fields: list[str]) -> list[tuple[str, bool]]:
    """Split a structured field's column list into ``(name, required)`` pairs.

    A trailing ``?`` on a column name marks it optional; every other column is
    required -- it must be present and non-empty on each item line. The marker
    is stripped from the returned name, so callers always work with the clean
    column name (``"department?"`` -> ``("department", False)``). This is the
    single place the ``?`` convention is interpreted, shared by ``parse_authors``
    (which only needs the names), ``_check_authors``, and ``_check_subfields``.
    """
    specs: list[tuple[str, bool]] = []
    for col in fields:
        if col.endswith("?"):
            specs.append((col[:-1], False))
        else:
            specs.append((col, True))
    return specs


def parse_authors(value: str, fields: list[str] | None = None) -> list[dict]:
    """Parse an author block into a list of dicts.

    Each non-empty line is the ``|``-delimited columns named by ``fields``, in
    order (default: ``Name | email | affiliation | ORCID | corresponding``).
    ``fields`` comes from the venue's ``authorlist`` definition so a venue
    can use a different column set -- Bioinformatics, for instance, is
    ``email | prefix | name | institution | country | city | corresponding``.
    Missing trailing columns are tolerated. The ``corresponding`` column is
    coerced to a bool; every other column is kept as its trimmed string. A
    ``?`` suffix on a column name (an optional-column marker, see
    ``_subfield_specs``) is stripped, so the returned dict keys are always the
    clean names.
    """
    if fields is None:
        fields = DEFAULT_AUTHOR_FIELDS
    names = [name for name, _ in _subfield_specs(fields)]
    authors: list[dict] = []
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (len(names) - len(parts))
        authors.append({name: (_truthy_bool(parts[i]) if name == "corresponding" else parts[i]) for i, name in enumerate(names)})
    return authors


def _usable_path(raw: str) -> Optional[Path]:
    """``raw`` as an expanded path, or None when the system cannot even look it up.

    A value such as ``~nosuchuser/a.pdf`` or a paragraph pasted into a file field
    raises out of ``expanduser`` or ``exists``; such a value is reported as a bad
    path by the per-field file check instead of ending the whole validation.
    """
    try:
        path = Path(raw.strip()).expanduser()
        path.exists()
    except (RuntimeError, OSError, ValueError):
        return None
    return path


def _without_unusable_paths(venue: Venue, values: dict[str, str]) -> dict[str, str]:
    """``values`` minus the upload paths :func:`_usable_path` rejects, for the checks that read files."""
    out = dict(values)
    for field in venue.fields:
        raw = out.get(field.id, "")
        if not raw.strip():
            continue
        if field.type == "file" and _usable_path(raw) is None:
            out[field.id] = ""
        elif field.type == "filelist":
            out[field.id] = "\n".join(line for line in raw.splitlines() if not line.strip() or _usable_path(line.split("|", 1)[0]) is not None)
    return out


def _accepts_name(name: str, accept: list[str]) -> bool:
    """Whether ``name`` ends in one of ``accept`` (which may be multi-part, like ``.tar.gz``)."""
    return name.lower().endswith(tuple(s.lower() for s in accept))


# A page object, not the page tree (``/Type /Pages``).
_PDF_PAGE_OBJECT = re.compile(rb"/Type\s*/Page(?![A-Za-z])")


def _check_pdf(path: Path, field_id: str) -> list[Issue]:
    """Lightweight, dependency-free sanity checks on a PDF manuscript."""
    issues: list[Issue] = []
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [Issue(ERROR, field_id, f"cannot read {path}: {exc}")]

    if not data.startswith(b"%PDF-"):
        issues.append(
            Issue(
                ERROR,
                field_id,
                f"{path.name} does not look like a valid PDF " "(missing %PDF header)",
            )
        )
        return issues
    if len(data) < MIN_PDF_BYTES:
        issues.append(
            Issue(
                WARNING,
                field_id,
                f"{path.name} is only {len(data)} bytes; it may be empty",
            )
        )
    # Rough page count: count page objects. Good enough to flag a 0-page file.
    pages = len(_PDF_PAGE_OBJECT.findall(data))
    if pages == 0:
        # PDF 1.5+ can keep its page objects in compressed object streams.
        try:
            from pypdf import PdfReader

            pages = len(PdfReader(str(path)).pages)
        except Exception:  # noqa: BLE001 -- unreadable: leave the count at 0
            pages = 0
    if pages == 0:
        issues.append(Issue(WARNING, field_id, f"could not detect any pages in {path.name}"))
    return issues


def _check_file_field(field: Field, raw: str) -> list[Issue]:
    issues: list[Issue] = []
    path = _usable_path(raw)
    if path is None:
        issues.append(Issue(ERROR, field.id, f"not a usable file path: {raw.strip()[:120]}"))
        return issues
    if not path.exists():
        issues.append(Issue(ERROR, field.id, f"file not found: {path}"))
        return issues
    if not path.is_file():
        issues.append(Issue(ERROR, field.id, f"not a regular file: {path}"))
        return issues
    if field.accept:
        if not _accepts_name(path.name, field.accept):
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{path.name} has extension '{path.suffix}'; " f"{field.label} expects one of {', '.join(field.accept)}",
                )
            )
    if field.max_file_size_mb:
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        if size is None:
            issues.append(unchecked(field.id, f"could not read the size of {path.name}; the {field.max_file_size_mb:g} MB per-file limit for {field.label} was not checked"))
        elif size > field.max_file_size_mb * BYTES_PER_MB:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{path.name} is {size / BYTES_PER_MB:.1f} MB, over the " f"{field.max_file_size_mb:g} MB per-file limit for {field.label}",
                )
            )
    if path.suffix.lower() == ".pdf":
        issues.extend(_check_pdf(path, field.id))
    return issues


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError("expected a yes/no value (e.g. yes, no, true, false)")


def _type_options_validator(field: Field):
    """Reject a filelist line whose file-type subfield is not an allowed type.

    Each line is ``path | type | ...``; the ``type`` subfield (column 2), when
    given, must be one of the field's ``type_options``.
    """
    allowed = {opt.lower() for opt in (field.type_options or [])}

    def check(value: str) -> str:
        for lineno, line in enumerate(value.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 2 and parts[1] and parts[1].lower() not in allowed:
                raise ValueError(f"line {lineno}: file type '{parts[1]}' is not allowed; " f"choose one of: {', '.join(field.type_options or [])}")
        return value

    return AfterValidator(check)


def _int_validator(field: Field):
    """Reject a non-integer value or one outside a field's inclusive bounds."""

    def check(value: str) -> str:
        try:
            number = int(value.strip())
        except ValueError:
            raise ValueError(f"'{value}' is not a whole number")
        if field.min_value is not None and number < field.min_value:
            raise ValueError(f"must be at least {field.min_value} (got {number})")
        if field.max_value is not None and number > field.max_value:
            raise ValueError(f"must be at most {field.max_value} (got {number})")
        return value

    return AfterValidator(check)


def _annotation_for(field: Field, custom_validator=None):
    """Map one venue field to the pydantic type used to validate its value.

    A ``choice`` field's closed option set is taken straight from its ``options``
    in ``submission_forms.json`` and enforced as a ``Literal``, so the allowed values live
    in one place (the database) and are not duplicated in this module. When the
    field sets ``options_recommended`` the list is advisory instead (the portal
    offers an "Other" free-text entry), so it validates as a plain string and an
    off-list value produces only a suggestion in :func:`validate`.

    ``custom_validator``, when given, is a venue-specific check contributed by
    the venue's runner module (see
    :func:`paperpush.venues.get_field_validators`) -- a callable that takes
    the field's raw string and returns it, or raises ``ValueError`` with a clear
    message. It is layered on top of the base type as an ``AfterValidator`` so a
    venue can enforce rules the generic field metadata cannot express (for
    example that Nature's subject paths exist in the category tree).
    """
    if field.type == "choice" and field.options and not field.options_recommended:
        base, metadata = Literal[tuple(field.options)], []
    elif field.type == "boolean":
        base, metadata = bool, [BeforeValidator(_parse_bool)]
    elif field.type == "int":
        base, metadata = str, [_int_validator(field)]
    elif field.type == "filelist" and field.type_options:
        base, metadata = str, [_type_options_validator(field)]
    else:
        # text, textarea, authorlist, file, and unconstrained filelist: any string.
        # Existence and shape of files/authors are checked separately below.
        base, metadata = str, []

    if custom_validator is not None:
        metadata = [*metadata, AfterValidator(custom_validator)]

    annotation = base
    for item in metadata:
        annotation = Annotated[annotation, item]
    return Optional[annotation]


# One built pydantic model per field list. Keyed on the fields as well as the
# slug: named files can add an upload field to a venue, and a long-running server
# sees the venue data change, so the same slug can carry different fields.
_MODELS: dict[tuple[str, str], Any] = {}


def _model_for(venue: Venue):
    key = (venue.slug, repr(venue.fields))
    model = _MODELS.get(key)
    if model is None:
        # Lazy import to avoid a module-load cycle (a venue runner imports this
        # module for parse_authors). Venue-specific field validators extend the
        # generic schema with rules the field metadata cannot express.
        from . import venues

        validators = venues.get_field_validators(venue.slug)
        logger.debug(
            "Building validation model for %s (%d fields, %d custom validator(s))",
            venue.slug,
            len(venue.fields),
            len(validators),
        )
        definitions = {field.id: (_annotation_for(field, validators.get(field.id)), None) for field in venue.fields}
        model = create_model(
            f"{venue.slug}_subfile",
            __config__=ConfigDict(extra="forbid"),
            **definitions,
        )
        _MODELS[key] = model
    return model


def _schema_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Run the venue's pydantic schema over the filled values.

    Only non-blank values are checked here (an empty required field is caught
    by the required-field pass in :func:`validate`, with a clearer message).
    Each pydantic complaint becomes one ERROR :class:`Issue`.
    """
    filled = {k: v.strip() for k, v in values.items() if v and v.strip()}
    if not filled:
        raise NotApplicable("no fields filled in")
    try:
        _model_for(venue).model_validate(filled)
    except ValidationError as exc:
        labels = {f.id: f.label for f in venue.fields}
        options = {f.id: f.options for f in venue.fields if f.options}
        issues: list[Issue] = []
        for err in exc.errors():
            field_id = str(err["loc"][0]) if err["loc"] else ""
            if err["type"] == "extra_forbidden":
                issues.append(
                    Issue(
                        ERROR,
                        field_id,
                        f"unknown field '{field_id}' is not part of the " f"{venue.slug} template; remove it or fix the spelling",
                    )
                )
                continue
            label = labels.get(field_id, field_id)
            # A Literal mismatch (a closed ``choice`` field) reads more clearly
            # spelled against the field's own options than via pydantic's default
            # "Input should be ..." wording.
            if err["type"] == "literal_error":
                allowed = options.get(field_id, [])
                issues.append(
                    Issue(
                        ERROR,
                        field_id,
                        f"{label}: '{err.get('input')}' is not a valid option; choose one of: {', '.join(allowed)}",
                    )
                )
                continue
            # pydantic prefixes custom messages with "Value error, "; drop it.
            msg = err["msg"]
            if msg.startswith("Value error, "):
                msg = msg[len("Value error, ") :]
            issues.append(Issue(ERROR, field_id, f"{label}: {msg}"))
        return issues
    return []


def _iter_upload_paths(venue: Venue, values: dict[str, str]):
    """Yield every existing upload file path named by the filled-in values.

    Covers both ``file`` fields (one path) and ``filelist`` fields (one path per
    non-empty line, taken from the leading ``path |`` segment). Paths that do
    not resolve to an existing regular file are skipped here -- their absence is
    reported separately by the per-field file checks.
    """
    for field in venue.fields:
        raw = values.get(field.id, "")
        if not raw.strip():
            continue
        if field.type == "file":
            candidates = [raw.strip()]
        elif field.type == "filelist":
            candidates = [line.split("|", 1)[0].strip() for line in raw.splitlines() if line.strip()]
        else:
            continue
        for candidate in candidates:
            if not candidate:
                continue
            path = _usable_path(candidate)
            if path is not None and path.is_file():
                yield path
                if path.suffix.lower() == ".tex":
                    yield from _tex_bib_files(path)


def _tex_bib_files(tex: Path) -> list[Path]:
    """The .bib files a LaTeX source names (``\\bibliography{a,b}``, ``\\addbibresource{x.bib}``) that exist beside it.

    A LaTeX manuscript's references live in its .bib, so the reference checks
    (DOIs, duplicates, entry structure) read it without the author having to
    attach it separately.
    """
    try:
        text = tex.read_text(errors="replace")
    except OSError:
        return []
    names: list[str] = []
    for m in re.finditer(r"(?<!%)\\(?:bibliography|addbibresource|addglobalbib)\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}", text):
        names += [n.strip() for n in m.group(1).split(",") if n.strip()]
    out = []
    for name in names:
        cand = tex.parent / (name if name.lower().endswith(".bib") else name + ".bib")
        if cand.is_file() and cand not in out:
            out.append(cand)
    return out


def _upload_size_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Flag a submission whose combined upload size exceeds the portal's limit.

    Sums the size of every uploaded file (across all ``file`` and ``filelist``
    fields) and, when the venue declares ``max_upload_mb``, reports one
    file-level ERROR if the total is over that limit. Venues without a
    documented limit are skipped.
    """
    if not venue.max_upload_mb:
        return []
    total = 0
    unread: list[str] = []
    for path in _iter_upload_paths(venue, values):
        try:
            total += path.stat().st_size
        except OSError:
            unread.append(path.name)
    limit_bytes = venue.max_upload_mb * BYTES_PER_MB
    if total > limit_bytes:
        total_mb = total / BYTES_PER_MB
        return [
            Issue(
                ERROR,
                "",
                f"total upload size is {total_mb:.1f} MB, over {venue.slug}'s " f"{venue.max_upload_mb:g} MB limit; reduce file sizes or split the submission",
            )
        ]
    if unread:
        return [unchecked("", f"could not read the size of {', '.join(unread)}; the {venue.max_upload_mb:g} MB combined limit was not checked")]
    return []


def _multichoice_items(field: Field, raw: str) -> list[str]:
    """The entries of a comma-separated ``multichoice`` value.

    An option may itself hold commas (``Association study (GWAS, EWAS)``), so
    known options are matched whole, longest first; anything else ends at the
    next comma.
    """
    known = sorted((o for o in accepted_options(field) if o), key=len, reverse=True)
    items: list[str] = []
    rest = raw.strip()
    while rest:
        for option in known:
            if rest.startswith(option) and (not rest[len(option) :].strip() or rest[len(option) :].lstrip().startswith(",")):
                items.append(option)
                rest = rest[len(option) :]
                break
        else:
            head, _, rest = rest.partition(",")
            items.append(head.strip())
        rest = rest.lstrip(", \t\r\n")
    return [item for item in items if item]


def _count_items(field: Field, raw: str) -> int:
    """Number of items in a multi-item field's value.

    A ``multichoice`` is comma-separated, so its items are the comma-delimited
    options; every other multi-item field (a ``filelist``, ``authorlist``, or a
    list-style ``textarea`` such as a reviewer list) carries one item per
    non-empty line.
    """
    if field.type == "multichoice":
        return len(_multichoice_items(field, raw))
    return sum(1 for line in raw.splitlines() if line.strip())


def _check_length(field: Field, raw: str) -> list[Issue]:
    """Flag a text value that runs past its word or character limit.

    ``word_count`` and ``character_count`` are upper bounds declared on a
    ``text``/``textarea`` field (or on a ``choice`` whose off-list value goes
    into a portal free-text box); either or both may be set. Words are
    whitespace-delimited tokens; characters count the trimmed value.
    ``min_character_count`` is the matching lower bound (e.g. arXiv's 20-character
    minimum abstract); a blank value is left to the required/optional check.
    """
    issues: list[Issue] = []
    if field.word_count is not None:
        words = len(raw.split())
        if words > field.word_count:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: {words} words exceeds the {field.word_count}-word limit",
                )
            )
    if field.character_count is not None:
        chars = len(raw.strip())
        if chars > field.character_count:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: {chars} characters exceeds the {field.character_count}-character limit",
                )
            )
    if field.min_character_count is not None:
        chars = len(raw.strip())
        if chars < field.min_character_count:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: {chars} characters is under the " f"{field.min_character_count}-character minimum",
                )
            )
    return issues


def _is_http_url(value: str) -> bool:
    """True if ``value`` is an http/https URL with a host.

    A liberal check: an ``http``/``https`` scheme plus a non-empty network
    location. Enough to reject a bare word, a ``doi:...`` string, or a link with
    no scheme without attempting full RFC 3986 validation.
    """
    text = value.strip()
    if any(c.isspace() for c in text):
        return False
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:  # e.g. an unbalanced "[" in the host
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _check_url(field: Field, raw: str) -> list[Issue]:
    """Flag a ``require_url`` value whose lines are not valid http/https URLs.

    When a ``text``/``textarea`` field sets ``require_url``, every non-blank line
    of its value must be an http(s) link (e.g. a data-availability field that
    collects repository URLs). One ERROR is reported per offending line.
    """
    if not field.require_url:
        return []
    issues: list[Issue] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if line and not _is_http_url(line):
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: line {lineno} '{line}' is not a valid " "http/https URL",
                )
            )
    return issues


def _resolve_conditional(scalar: int | None, by, values: dict[str, str]) -> int | None:
    """Resolve a length limit that may depend on a sibling field's value.

    When ``by`` (a ``ConditionalLimit``) is set, the limit is selected by the
    current value of the field it names: the matching entry in its ``values``
    map, else its ``default``. Falls back to the plain ``scalar`` limit when no
    conditional limit resolves (no ``by``, or its value matches nothing and it
    carries no default).
    """
    if by is not None:
        selected = values.get(by.field, "").strip()
        if selected in by.values:
            return by.values[selected]
        if by.default is not None:
            return by.default
    return scalar


def _manuscript_limits(field: Field, values: dict[str, str]) -> tuple[int | None, int | None, int | None, int | None]:
    """A manuscript field's resolved limits: words before references, pages before references, total words, total pages."""
    return (
        _resolve_conditional(field.max_words_before_refs, field.max_words_before_refs_by, values),
        _resolve_conditional(field.max_pages_before_refs, field.max_pages_before_refs_by, values),
        _resolve_conditional(field.max_words, field.max_words_by, values),
        _resolve_conditional(field.max_pages, field.max_pages_by, values),
    )


def _check_manuscript_length(field: Field, raw: str, values: dict[str, str]) -> list[Issue]:
    """Flag a manuscript whose length runs past its word or page limit.

    Each measure is capped in two scopes: before the reference list
    (``max_words_before_refs`` / ``max_pages_before_refs``) and across the whole
    document (``max_words`` / ``max_pages``). Any limit may instead be selected
    by a sibling field's value through its ``*_by`` companion (e.g. a page cap
    that varies with the article type); see :func:`_resolve_conditional`. The
    uploaded file is parsed and measured (see :mod:`paperpush.manuscript`); a
    LaTeX source is compiled to a scratch PDF for its page count when a TeX
    toolchain is installed. When the measure cannot be taken for the file's
    format -- a word count of a ``.doc`` binary, or a page count of a format
    without fixed pagination -- the limit is reported as unchecked (a WARNING)
    rather than assumed satisfied or violated.
    """
    word_before, page_before, word_total, page_total = _manuscript_limits(field, values)
    if all(limit is None for limit in (word_before, page_before, word_total, page_total)):
        return []
    path = _usable_path(raw)
    if path is None or not path.is_file():
        # The error itself comes from _check_file_field; this says the limit went unmeasured.
        return [unchecked(field.id, f"could not measure {raw.strip()[:120]} (no such file), so {field.label}'s length limit was not checked")]

    from . import manuscript

    issues: list[Issue] = []
    # Sections beyond the references that this venue leaves out of its main-text
    # count (an appendix, a required statement); empty for most venues.
    headings = tuple(field.main_text_end_headings or ())
    scope_before = "before references" if not headings else "in the main text"

    def _words_before(path: Path) -> int | None:
        return manuscript.words_before_references(path, headings)

    def _pages_before(path: Path) -> int | None:
        return manuscript.pages_before_references(path, headings)

    # (limit, counter, scope phrase). An empty scope means the whole document.
    for limit, count, scope in (
        (word_before, _words_before, scope_before),
        (word_total, manuscript.total_words, ""),
    ):
        if limit is None:
            continue
        words = count(path)
        where = f" {scope}" if scope else ""
        if words is None:
            issues.append(
                Issue(
                    WARNING,
                    field.id,
                    unchecked=True,
                    message=f"could not count words in {path.name} ('{path.suffix}' is not supported for word counting); the {limit}-word limit was not checked",
                )
            )
        elif words > limit:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: {words} words{where} exceeds the {limit}-word limit",
                )
            )
    for limit, count, scope, unsupported in (
        (page_before, _pages_before, scope_before, "page counts can only be verified for PDF or LaTeX source rendered with latexmk/pdflatex"),
        (page_total, manuscript.total_pages, "", "page counts can only be verified for PDF, LaTeX source rendered with latexmk/pdflatex, or a Word (.docx) file with a saved page count"),
    ):
        if limit is None:
            continue
        pages = count(path)
        where = f" {scope}" if scope else ""
        if pages is None:
            issues.append(
                Issue(
                    WARNING,
                    field.id,
                    unchecked=True,
                    message=f"could not count pages in {path.name} ({unsupported}); the {limit}-page limit was not checked",
                )
            )
        elif pages > limit:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{field.label}: {pages} pages{where} exceeds the {limit}-page limit",
                )
            )
    return issues


def _upload_paths_or_skip(venue: Venue, values: dict[str, str]) -> list[Path]:
    """The existing upload files, or :class:`NotApplicable` when none are attached."""
    paths = list(_iter_upload_paths(venue, values))
    if not paths:
        raise NotApplicable("no files attached")
    return paths


def _findings_to_issues(findings) -> list[Issue]:
    """Turn scanner :class:`~paperpush.sensitive.Finding` objects into issues at each finding's level (WARNING unless it says otherwise).

    A file-scoped finding names its file in the message (``... (in main.tex)``);
    a submission-level one (``where == "submission"``) is shown as-is.
    """
    from .sensitive import NOT_FETCHED, NOT_SCANNED

    issues: list[Issue] = []
    for finding in findings:
        not_scanned = finding.category == NOT_SCANNED
        partial = finding.category == NOT_FETCHED
        level = getattr(finding, "level", WARNING)
        if finding.where and finding.where != "submission":
            issues.append(Issue(level, "", f"{finding.detail} (in {finding.where})", unchecked=not_scanned, incomplete=partial))
        else:
            issues.append(Issue(level, "", finding.detail, unchecked=not_scanned, incomplete=partial))
    return issues


def _field_urls(venue: Venue, values: dict[str, str]) -> dict[str, str]:
    """The http(s) URLs typed into the venue's ``require_url`` fields, mapped to the field label."""
    urls: dict[str, str] = {}
    for field in venue.fields:
        if field.require_url:
            for line in values.get(field.id, "").splitlines():
                if _is_http_url(line.strip()):
                    urls.setdefault(line.strip(), field.label)
    return urls


def _link_issues(venue: Venue, values: dict[str, str]) -> Outcome:
    """Flag URLs in the manuscript files and URL fields that an anonymous reader can't reach.

    Scans the referenced upload files (and archive/PDF text) for http(s) links,
    adds the URLs given in the venue's ``require_url`` fields (a demo-video link,
    say), and reports the ones that are definitively broken -- a 404/gone page, or a
    still-private GitHub repository. Runs by default (disable with
    ``--disable-integrity.links``) and makes network requests. Links that get no
    answer (timeouts, bot blocks, no network) are not reported as broken, but
    they are said to be unverified, so the check never reads as passed when it
    could not look.
    """
    from . import sensitive

    paths = list(_iter_upload_paths(venue, values))
    field_urls = _field_urls(venue, values)
    if not paths and not field_urls:
        raise NotApplicable("no files attached")
    logger.info("Checking %d upload file(s) and %d URL field value(s) for unreachable links (%s)", len(paths), len(field_urls), venue.slug)
    stats: dict = {}
    issues = _findings_to_issues(sensitive.scan_links(paths, stats=stats, urls=field_urls))
    probed, unanswered = stats.get("probed", 0), stats.get("unanswered", [])
    if probed and len(unanswered) == probed and not issues:
        raise Unchecked(f"none of the {probed} link(s) could be verified (no network, or the sites blocked the automated check or did not answer)")
    if unanswered:
        issues.append(incomplete("", f"{len(unanswered)} of {probed} link(s) could not be verified (the site blocked the automated check or did not answer); open them in a browser to confirm: {_listed(unanswered)}", _shown(unanswered)))
    unread = [path.name for path in paths if path.suffix.lower() in (".pdf", ".docx") and not any(True for _ in sensitive._iter_text_blobs(path))]
    if unread:
        issues.append(unchecked("", f"no text could be read from {_listed(unread)}, so any links in it were not checked"))
    return Outcome(issues, f"probed {probed} link(s)" if probed else "found no links in the files")


def _reference_issues(venue: Venue, values: dict[str, str], retracted: list | None = None, resolved: dict | None = None, coverage: dict | None = None, flagged: dict | None = None) -> list[Issue]:
    """Flag references whose DOI does not match the work they cite.

    Reads the submission's bibliography whichever way it ships it -- the ``.bib``
    files among the referenced uploads (including one inside a source archive),
    and the manuscript's own reference list -- resolves each DOI through
    doi.org, and reports the ones that are malformed, duplicated, unregistered,
    or registered to a different title/author/year, which is the signature of a
    DOI copied from the wrong row. Runs by default (disable with
    ``--disable-references``) and makes network requests; anything
    inconclusive is left unreported. The retracted works it finds are not
    reported here: they go into ``retracted``, for :func:`_retraction_issues`.
    ``resolved`` is filled with the registry records of the DOIs that check out,
    for :func:`_reference_version_issues`. ``coverage`` is filled with how many
    DOIs got an answer: none is unchecked, some is a note saying which were not.
    ``flagged`` is filled with the DOI mismatches, for ``ai.flagged_references``.
    """
    from . import references

    paths = _upload_paths_or_skip(venue, values)
    logger.info("Checking %d upload file(s) for reference DOI problems (%s)", len(paths), venue.slug)
    coverage = {} if coverage is None else coverage
    findings = references.scan_references(paths, resolved_out=resolved, coverage_out=coverage)
    if retracted is not None:
        retracted.extend(f for f in findings if f.category == references.RETRACTED)
    reported = [f for f in findings if f.category not in (references.RETRACTED, references.TRUNCATED)]
    issues = _findings_to_issues(reported)
    _note_flags("integrity.dois", reported, issues, flagged, {references.DOI_MISMATCH})
    return _with_coverage(issues, coverage)


def _note_flags(check_id: str, findings: list, issues: list[Issue], flagged: dict | None, categories: set[str]) -> None:
    """Record the findings of ``categories`` in ``flagged``, by flag id, for ``ai.flagged_references``.

    ``issues`` are ``findings`` turned into issues by :func:`_findings_to_issues`
    (one each, in order); the issue's message is what the AI is shown and what
    :func:`_clear_reference_flags` finds the issue by afterwards.
    """
    from .reference_search import flag_id

    if flagged is None:
        return
    for finding, issue in zip(findings, issues):
        if finding.category in categories and issue.is_likely_error:
            flagged[flag_id(issue.message)] = (check_id, issue.message)


def _with_coverage(issues: list[Issue], coverage: dict | None) -> list[Issue]:
    """``issues`` plus a note on the DOIs not looked up; :class:`Unchecked` if nothing was and nothing is reported."""
    from . import references

    note = references.coverage_note(coverage or {})
    if not note:
        return issues
    if references.nothing_looked_up(coverage) and not issues:
        raise Unchecked(note)
    return issues + [incomplete("", note)]


def _retraction_issues(venue: Venue, values: dict[str, str], retracted: list | None, coverage: dict | None = None) -> list[Issue]:
    """Report the cited works whose DOI record carries a retraction notice.

    The notices come with the DOI lookups :func:`_reference_issues` already
    made (``retracted`` is the list it filled), so this makes no requests of
    its own. ``None`` means that lookup did not finish.
    """
    _upload_paths_or_skip(venue, values)
    if retracted is None:
        raise Unchecked("the reference lookups did not finish")
    return _with_coverage(_findings_to_issues(retracted), coverage)


@dataclass
class _ReferenceContext:
    """What the reference checks share: the DOI lookups feed the search, and both feed the version check."""

    resolved: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)
    refs: list | None = None
    files: list[str] = field(default_factory=list)
    search: object = None
    ai_tasks: list = field(default_factory=list)
    # Likely errors the AI may clear: flag id -> (check id, issue message).
    flagged: dict = field(default_factory=dict)
    # A reference's label -> the Open Library record of the book its ISBN belongs to.
    books: dict = field(default_factory=dict)


# How many references a message lists by name.
_MAX_LISTED_REFERENCES = 8


def _shown(labels: list[str]) -> tuple[str, ...]:
    """The labels :func:`_listed` names, one per item."""
    return tuple(labels[:_MAX_LISTED_REFERENCES])


def _listed(labels: list[str]) -> str:
    shown = ", ".join(_shown(labels))
    return shown + (f" and {len(labels) - _MAX_LISTED_REFERENCES} more" if len(labels) > _MAX_LISTED_REFERENCES else "")


def _bibliography_refs(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> list:
    """The submission's references: its ``.bib`` entries, or else its manuscript's reference list."""
    if ctx.refs is not None:
        return ctx.refs
    from . import reference_search, references

    paths = _upload_paths_or_skip(venue, values)
    entries = references.printed_entries(paths)
    ctx.files = [str(p) for p in paths if p.suffix.lower() in references.BIB_EXTS]
    from .requirements_check import manuscript_files

    manuscripts = manuscript_files(venue, values)
    ctx.files += [str(path) for _, path in manuscripts]
    if entries:
        ctx.refs = reference_search.references_from_entries(entries)
    else:
        ctx.refs = []
        for _, path in manuscripts[:1]:
            try:
                ctx.refs = reference_search.references_from_text(path)
            except Exception:  # noqa: BLE001 -- an unreadable manuscript leaves nothing to search
                logger.debug("could not read the reference list of %s", path, exc_info=True)
    return ctx.refs


def _ai_files(paths: list[str]) -> list[str]:
    """The files to show the AI: archives are not unpacked for it, so leave them out when anything else is there."""
    from .sensitive import ARCHIVE_EXTS

    unique = list(dict.fromkeys(paths))
    readable = [p for p in unique if Path(p).suffix.lower() not in ARCHIVE_EXTS and "".join(Path(p).suffixes[-2:]).lower() not in ARCHIVE_EXTS]
    return readable or unique


def _unmatched_reference_issues(venue: Venue, values: dict[str, str], ctx: _ReferenceContext, retracted: list | None = None) -> Outcome:
    """Search the registries for every reference without a DOI (see :mod:`paperpush.reference_search`).

    A ``.bib`` journal or conference entry no registry can match is reported,
    as is one whose authors or year disagree with the work its title matches.
    A matched entry with no DOI is told the DOI. Near misses, unindexed kinds of
    work (books, software, ...), and reference-list entries read from a PDF or
    Word file are listed as unverified and queued for ``ai.unverified_references``.
    Makes network requests; runs with the DOI check (``--disable-references``).
    """
    from . import ai_validate, reference_search, references

    refs = _bibliography_refs(venue, values, ctx)
    if not refs:
        raise NotApplicable("found no .bib file or reference list to read")
    without_doi = [r for r in refs if not r.doi]
    if not without_doi:
        return Outcome([], f"all {len(refs)} references have a DOI (checked by the DOI check)")
    result = reference_search.search_references(refs)
    ctx.search = result
    # A retracted work found by its title belongs with the ones found by DOI.
    moved = [f for f in result.findings if retracted is not None and f.category == references.RETRACTED]
    if retracted is not None:
        retracted.extend(moved)
    kept = [f for f in result.findings if f not in moved]
    issues = _findings_to_issues(kept)
    _note_flags("integrity.unmatched_references", kept, issues, ctx.flagged, {reference_search.WRONG_MATCH, reference_search.NO_MATCH})

    suggestions = result.suggestions
    if suggestions:
        listed = [f"{lk.ref.label} -> {lk.record['DOI'].lower()}" for lk in suggestions]
        # Advice, not a problem: a found work is confirmed, and many styles (natbib's ML ones) print
        # no DOIs. A venue that requires them is checked by references.doi_required.
        issues.append(Issue(SUGGESTION, "", f"{len(suggestions)} reference(s) have no DOI but match a registered work; add the DOI so readers (and this check) can follow them: {_listed(listed)}", items=_shown(listed)))

    unverified = result.unverified
    unknown = result.by_status(reference_search.UNKNOWN)
    pending = [lk.ref for lk in unknown] + result.skipped
    loose = result.loose
    if unverified or pending or loose:
        # Near misses need a reader; lookups that were never made (no answer, or skipped) mean the
        # check is incomplete, which is a different thing from a doubtful reference.
        if unverified:
            labels = [lk.ref.label for lk in unverified]
            issues.append(unchecked("", f"{len(labels)} reference(s) without a DOI are unverified: they could not be matched with certainty (near misses, or kinds of work the registries often miss). Check them by hand, or run the AI check: {_listed(labels)}", _shown(labels)))
        if pending:
            why = []
            if unknown:
                why.append(f"{len(unknown)} could not be looked up (the registries did not answer)")
            if result.skipped:
                why.append(f"{len(result.skipped)} were not looked up ({result.skipped_reason})")
            labels = [r.label for r in pending]
            issues.append(incomplete("", f"{len(labels)} reference(s) without a DOI were not checked: {'; '.join(why)}. Run validate again later, check them by hand, or run the AI check: {_listed(labels)}", _shown(labels)))
        if ctx.files:
            ctx.ai_tasks.append(
                ai_validate.AiTask(
                    id="ai.unverified_references",
                    title="References that could not be verified are real",
                    category="Integrity",
                    instructions=reference_search.ai_task_instructions(unverified + unknown, result.skipped, loose),
                    files=_ai_files(ctx.files),
                )
            )
    searched = len(result.lookups)
    if searched and len(unknown) == searched and not result.findings:
        raise Unchecked("the registries (Crossref, OpenAlex, arXiv) did not answer")
    matched = len(result.by_status(reference_search.MATCHED))
    also = f" ({len(loose)} only loosely, left to the AI check)" if loose else ""
    return Outcome(issues, f"looked up {searched} of {len(without_doi)} reference(s) without a DOI: {matched} matched a registered work{also}")


FLAGGED_REFERENCES_TASK = "ai.flagged_references"
# What a cleared flag's message says after it.
_CLEARED_SUFFIX = " [lowered from a likely error: the AI check ai.flagged_references found the work and that the entry describes it, so the registry match probably misfired; confirm it]"


def _flagged_reference_task(checks: Checks, venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> dict[str, str]:
    """Queue ``ai.flagged_references`` for the reference likely errors a reader can overturn; return them by flag id.

    The lookups match titles and names as strings, so a title worded unlike the
    registered one, a paper indexed under its proceedings, or a group author can
    be reported as wrong or missing when it is not. An unregistered or malformed
    DOI and a retraction notice are facts of the registry, and are not offered.
    Flags from a check that is switched off are left out.
    """
    from . import ai_validate, reference_search

    flags = {fid: message for fid, (check_id, message) in ctx.flagged.items() if not checks.disabled_by(check_id)}
    if not flags:
        return {}
    files = ctx.files
    if not files:
        try:
            files = [str(p) for p in _upload_paths_or_skip(venue, values)]
        except NotApplicable:
            files = []
    ctx.ai_tasks.append(
        ai_validate.AiTask(
            id="ai.flagged_references",
            title="References the registry lookups flagged are really wrong",
            category="Integrity",
            instructions=reference_search.flagged_task_instructions(flags),
            files=_ai_files(files),
        )
    )
    return flags


def _cleared_ids(value) -> set[str]:
    """The flag ids in a verdict's ``cleared``: a list of ids (or of objects with an ``id``), or a comma-separated string."""
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    if not isinstance(value, list):
        return set()
    out = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("id", "")
        if isinstance(item, str) and item.strip():
            out.add(item.strip())
    return out


def _clear_reference_flags(checks: Checks, flags: dict[str, str]) -> int:
    """Lower to warnings the reference likely errors the AI verdict on ``ai.flagged_references`` cleared; return how many.

    A ``pass`` clears the ids in ``cleared``, or every flag it was shown when
    that list is missing or empty (``pass`` means all were false positives); a
    ``fail`` clears only the ids in ``cleared``. ``unclear`` and ``not_applicable`` clear
    nothing. An AI verdict is not certain, so a cleared flag stays in the report
    as a warning saying why it was lowered.
    """
    verdict = checks.ai_verdicts.get(FLAGGED_REFERENCES_TASK) if flags else None
    if not verdict or verdict.get("status") not in ("pass", "fail"):
        return 0
    cleared = _cleared_ids(verdict.get("cleared")) & set(flags)
    if verdict["status"] == "pass" and not cleared:
        from .reference_search import MAX_AI_ITEMS

        # Only the flags the task listed were judged.
        cleared = set(list(flags)[:MAX_AI_ITEMS])
    messages = {flags[fid] for fid in cleared}
    if not messages:
        return 0
    from dataclasses import replace

    lowered = 0
    for result in checks.results:
        if result.id not in ("integrity.dois", "integrity.unmatched_references", "integrity.isbns", "integrity.reference_details") or not result.issues:
            continue
        issues = []
        for issue in result.issues:
            if issue.is_likely_error and issue.message in messages:
                issue = replace(issue, level=WARNING, message=issue.message + _CLEARED_SUFFIX)
                lowered += 1
            issues.append(issue)
        if issues != result.issues:
            result.issues = issues
            result.status = _status_for(issues)
    return lowered


def _reference_version_issues(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> Outcome:
    """Report preprints that have been published, preprints cited with their own article, and old arXiv versions."""
    from . import reference_search

    refs = _bibliography_refs(venue, values, ctx)
    search = ctx.search
    cited: list = []
    labelled: set[str] = set()
    for r in refs:
        record = ctx.resolved.get(r.doi) if r.doi else None
        if record is not None:
            cited.append(reference_search.Cited(r.label, r.where, r.doi, record, preprint_version=r.preprint_version))
            labelled.add(r.doi)
    for doi, record in ctx.resolved.items():
        if doi not in labelled:
            cited.append(reference_search.Cited(f"the reference with DOI {doi}", "", doi, record))
    matched_dois: set[str] = set()
    if search is not None:
        for lk in search.by_status(reference_search.MATCHED):
            if lk.record and not lk.problems and lk.source != "arXiv" and lk.record.get("DOI"):
                doi = str(lk.record["DOI"]).lower()
                matched_dois.add(doi)
                cited.append(reference_search.Cited(lk.ref.label, lk.ref.where, doi, lk.record))
    arxiv_refs = [r for r in refs if r.arxiv_id]
    if not cited and not arxiv_refs:
        raise NotApplicable("no reference with a registry record or an arXiv identifier to check")
    all_dois = {r.doi for r in refs if r.doi} | set(ctx.resolved) | matched_dois
    findings = reference_search.version_findings(
        cited,
        arxiv_refs,
        all_dois,
        arxiv_records=getattr(search, "arxiv_records", None),
        arxiv_checked=getattr(search, "arxiv_checked", ()),
    )
    issues = _findings_to_issues(findings)
    # Citing an older arXiv version, or a preprint that has since been published, is an
    # improvement the author can leave (the preprint is still the work cited, and ML venues
    # cite arXiv routinely: 65-68% of accepted ICLR 2026 papers did); a work listed twice
    # (preprint and article both cited) is a real reference error and stays a warning.
    _MINOR = ("older preprint version", "preprint has been published")
    issues = [replace(i, level=SUGGESTION) if f.category in _MINOR else i for f, i in zip(findings, issues)]
    return Outcome(issues, f"checked {len(cited) + len(arxiv_refs)} cited work(s) for a newer version")


REFERENCE_DETAILS_TITLE = "Each reference's authors, journal, year, volume, issue, pages, and (for a book) edition and publisher match the work it cites, and nothing it needs is missing"
ISBNS_TITLE = "Reference ISBNs are valid and belong to the books cited"
JOURNAL_INDEXING_TITLE = "Each cited journal is in an index OpenAlex tracks (CWTS core, DOAJ, MEDLINE, SciELO)"


def _isbn_issues(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> Outcome:
    """Check every ISBN the references give: its check digit, then the book Open Library files under it.

    An invalid ISBN (a wrong check digit, or not 10 or 13 digits) is a warning,
    found offline. A valid one that Open Library files under a plainly different
    title is a likely error, offered to ``ai.flagged_references``. The books
    found are kept in ``ctx.books`` for :func:`_reference_detail_issues`, which
    then compares their edition and publisher.
    """
    from . import reference_search

    refs = _bibliography_refs(venue, values, ctx)
    if not refs:
        raise NotApplicable("found no .bib file or reference list to read")
    if not any(r.isbns for r in refs):
        raise NotApplicable("no reference gives an ISBN")
    result = reference_search.isbn_findings(refs)
    ctx.books.update(result.records)
    issues = _findings_to_issues(result.findings)
    _note_flags("integrity.isbns", result.findings, issues, ctx.flagged, {reference_search.WRONG_ISBN})
    looked_up = result.valid if result.answered else 0
    if not result.answered and result.valid:
        issues.append(incomplete("", f"Open Library did not answer, so the {result.valid} valid ISBN(s) were not looked up; run validate again later"))
    return Outcome(issues, f"checked {result.read} ISBN(s): {result.valid} valid" + (f", {result.found} of {looked_up} found in Open Library" if looked_up else ""))


def _matched_references(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> list:
    """Every reference whose registered record is known: by its DOI, or matched by the registry search.

    A ``.bib`` entry is compared field by field; an entry of the manuscript's
    own reference list by its text. A reference-list entry the search matched
    by its text already had its authors compared there, so they are not compared
    again.
    """
    from . import reference_details, reference_search, references

    refs = _bibliography_refs(venue, values, ctx)
    search = ctx.search
    matched_lookups = [lk for lk in (search.by_status(reference_search.MATCHED) if search is not None else []) if lk.record and not lk.problems and lk.source != "arXiv"]
    out: list = []

    paths = _upload_paths_or_skip(venue, values)
    entries = references.printed_entries(paths)
    if entries:
        by_label: dict[str, object] = {}
        for e in entries:
            label = reference_search._cite(e)
            by_label.setdefault(label, e)
            if e.doi and e.doi in ctx.resolved and label not in {m.label for m in out}:
                out.append(reference_details.Matched(label, e.where, ctx.resolved[e.doi], entry=e, doi=e.doi))
        for lk in matched_lookups:
            entry = by_label.get(lk.ref.label)
            if entry is not None and lk.ref.label not in {m.label for m in out}:
                out.append(reference_details.Matched(lk.ref.label, lk.ref.where, lk.record, entry=entry))
        # A book found by its ISBN, when neither its DOI nor the search placed it.
        for label, record in ctx.books.items():
            entry = by_label.get(label)
            if entry is not None and label not in {m.label for m in out}:
                out.append(reference_details.Matched(label, entry.where, record, entry=entry))
        return _with_book_details(out, ctx.books)
    for r in refs or []:
        if r.doi and r.doi in ctx.resolved and r.text:
            out.append(reference_details.Matched(r.label, r.where, ctx.resolved[r.doi], text=r.text, doi=r.doi))
    for lk in matched_lookups:
        if lk.ref.text:
            out.append(reference_details.Matched(lk.ref.label, lk.ref.where, lk.record, text=lk.ref.text, check_authors=False))
    placed = {m.label for m in out}
    for r in refs or []:
        if r.label in ctx.books and r.label not in placed and r.text:
            out.append(reference_details.Matched(r.label, r.where, ctx.books[r.label], text=r.text, check_authors=False))
    return _with_book_details(out, ctx.books)


def _with_book_details(matched: list, books: dict) -> list:
    """``matched``, each book's record given the publisher and edition Open Library has under its ISBN when it lacks them.

    Crossref records no edition for a book, and not always its publisher.
    """
    from dataclasses import replace

    out = []
    for m in matched:
        book = books.get(m.label)
        if book is not None and book is not m.record:
            extra = {k: book[k] for k in ("publisher", "publishers", "edition") if book.get(k) and not m.record.get(k)}
            if extra:
                m = replace(m, record={**m.record, **extra})
        out.append(m)
    return out


def _reference_detail_issues(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> Outcome:
    """Hold each reference against the whole of its registered record (see :mod:`paperpush.reference_details`).

    Reads the records the DOI check and the registry search fetched, so it makes
    no requests. A reference that names other people than the work's authors is
    a likely error, offered to ``ai.flagged_references``; other differences are
    warnings, and a journal article's missing volume or pages a suggestion.
    """
    from . import reference_details

    matched = _matched_references(venue, values, ctx)
    if not matched:
        raise NotApplicable("no reference was matched to a registered work (by its DOI or a registry search)")
    findings = reference_details.detail_findings(matched)
    issues = _findings_to_issues(findings)
    _note_flags("integrity.reference_details", findings, issues, ctx.flagged, {reference_details.WRONG_AUTHORS})
    return Outcome(issues, f"compared {len(matched)} reference(s) with their registered records")


def _journal_indexing_issues(venue: Venue, values: dict[str, str], ctx: _ReferenceContext) -> Outcome:
    """Look up the cited journals in OpenAlex by ISSN and report the ones in no index it tracks."""
    from . import reference_details
    from .reference_search import _Service

    journals = reference_details.cited_journals(_matched_references(venue, values, ctx))
    if not journals:
        raise NotApplicable("no cited journal article has an ISSN on its registered record")
    issns = list(dict.fromkeys(i for j in journals for i in j.issns))
    service = _Service("OpenAlex", 2 * (len(issns) // reference_details.OPENALEX_SOURCE_BATCH + 1))
    sources, complete = reference_details.lookup_sources(issns, service)
    if not sources and not complete:
        raise Unchecked("OpenAlex did not answer (set OPENALEX_API_KEY if its shared free budget is used up)")
    findings, found = reference_details.journal_indexing_findings(journals, sources)
    if not complete:
        # A journal missing from an unanswered batch is not "unknown to OpenAlex".
        findings = [f for f in findings if f.category != reference_details.UNKNOWN_JOURNAL]
    issues = _findings_to_issues(findings)
    if not complete:
        issues.append(incomplete("", "OpenAlex did not answer for some of the cited journals, so they were not looked up; run validate again later"))
    return Outcome(issues, f"looked up {len(journals)} cited journal(s) in OpenAlex: {found} found")


def _sensitive_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Scan every referenced upload for information not meant to be public.

    Runs the :mod:`paperpush.sensitive` scanner over each ``file``/``filelist``
    path (and, for LaTeX/source bundles, their archive members): pasted API keys
    and passwords, private keys, GPS coordinates in figure photos, editable
    Google-Docs links, and LaTeX ``%`` comments. It also nudges when the
    manuscript links no public code repository, and -- for an arXiv submission
    whose LaTeX source still carries comments/junk -- reminds the author to run
    ``arxiv_latex_cleaner``. (Reachability of the links it *does* cite is a
    separate, on-by-default check; see :func:`_link_issues`.)

    Findings never block a submission. Credentials and study participants'
    personal data are LIKELY_ERRORs (a leak would be serious, but the patterns
    can match harmless text); the rest are WARNINGs. Runs by default in
    ``paperpush validate`` (``--dont-check-for-sensitive-info`` skips it); the
    validation ``paperpush submit`` runs first leaves it out.
    """
    from . import sensitive

    paths = _upload_paths_or_skip(venue, values)
    logger.info("Scanning %d upload file(s) for sensitive information (%s)", len(paths), venue.slug)
    findings = sensitive.scan_paths(paths)
    findings.extend(sensitive.scan_missing_code_link(paths))

    # Suggestions, not problems: a paper with no secrets in it should pass this check.
    notes = [f.detail for f in findings if f.category in ("missing code link", "bandit not installed")]
    issues = _findings_to_issues([f for f in findings if f.category not in ("missing code link", "bandit not installed")])
    issues.extend(_arxiv_cleaner_reminder(venue, findings))
    return Outcome(issues, "; ".join(notes))


def _anonymity_issues(venue: Venue, values: dict[str, str], *, check_repos: bool = True) -> list[Issue]:
    """Flag information that identifies the authors of a double-blind submission.

    Runs for venues marked ``"anonymous": true`` in ``venues.json`` (and for any
    venue under ``validate --anonymous``). Scans the uploads, the ``.sub``'s
    free-text values, and every anonymous.4open.science repository they link
    for the authors' names, emails, ORCID/OpenReview IDs and affiliations (taken
    from the author list), author metadata, home-directory paths, an
    acknowledgments section, camera-ready LaTeX switches, and an author's handle
    or surname in any link (see :mod:`paperpush.anonymity`). ``check_repos``
    fetches the linked mirrors and the records and pages the other links lead
    to (Zenodo/Figshare/OSF/DOI creators, GitHub and Hugging Face READMEs, a
    page presented as the authors' own), which needs network access. Findings
    never block: LaTeX in camera-ready
    mode and an author named in a file's metadata are ERRORs; an author's
    name, email, ORCID or OpenReview ID in the text, a link naming an author,
    people named in image or comment metadata, a copyright holder in a linked
    repository, and an author found in a linked record or page are
    LIKELY_ERRORs; the rest are WARNINGs.
    """
    from . import anonymity

    # Reviewers do not see a title page or cover letter; the authors' names belong there.
    reviewer_values = {k: v for k, v in values.items() if not anonymity.EDITOR_ONLY_FIELDS.search(k)}
    paths = list(_iter_upload_paths(venue, reviewer_values))
    terms = anonymity.identity_terms(venue, values)
    field_texts = {f.label or f.id: reviewer_values[f.id] for f in venue.fields if f.type in ("text", "textarea") and reviewer_values.get(f.id, "").strip()}
    if not paths and not field_texts:
        raise NotApplicable("no files attached and no free-text fields filled in")
    logger.info("Checking %d upload file(s) for identifying information (%s, %d identity term(s))", len(paths), venue.slug, len(terms))
    return _findings_to_issues(anonymity.scan_submission(paths, terms, field_texts, check_repos=check_repos))


def _hidden_text_level(finding) -> str:
    """ERROR for a hidden prompt, else WARNING (a visible one may quote an example)."""
    from . import hidden_text

    if finding.is_error:
        return ERROR
    # Visible text addressed to an AI reviewer is a WARNING: a paper on prompt injection quotes such
    # text as its subject, and a hidden prompt (the desk-rejection case) is caught as an ERROR above.
    return WARNING


def _hidden_text_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Flag text a reader cannot see, above all prompts aimed at AI reviewers.

    Scans every PDF, LaTeX source, and Word upload for white, invisible,
    microscopic, or off-page text (see :mod:`paperpush.hidden_text`). Hidden
    text that instructs a reviewer or language model is an ERROR -- conferences
    treat it as an ethics violation --, visible text addressed to an AI reviewer
    is a WARNING (it may be a quoted example), as is other hidden prose. Runs by default (disable with
    ``--disable-integrity.hidden_text``); makes no network requests.
    """
    from . import hidden_text, pdf_layout

    paths = _upload_paths_or_skip(venue, values)
    logger.info("Checking %d upload file(s) for hidden text (%s)", len(paths), venue.slug)
    issues: list[Issue] = []
    for finding in hidden_text.scan_paths(paths):
        level = _hidden_text_level(finding)
        issues.append(Issue(level, "", f"{finding.detail} (in {finding.where})", unchecked=finding.category == hidden_text.NOT_SCANNED))
    if not pdf_layout.available():
        pdfs = [path.name for path in paths if path.suffix.lower() == ".pdf"]
        if pdfs and not issues:
            raise Unchecked(f"{_listed(pdfs)} could not be scanned for hidden text: reading a PDF needs pdfminer.six (`{pdf_layout.INSTALL_HINT}`)")
    return issues


def _pdf_reader_issues(venue: Venue, values: dict[str, str], *, check_hidden_text: bool, check_manuscript: bool) -> list[Issue]:
    """Say once that PDF checks were skipped because pdfminer.six is not installed.

    The hidden-text scan and the modified-template check read PDFs glyph by
    glyph through the optional ``pdf`` extra. Without it they pass over every
    PDF silently, which would hide a prompt-injection error, so this WARNING
    names what was skipped and how to install it. Quiet when nothing a skipped
    check would read was uploaded.
    """
    from . import pdf_layout

    if pdf_layout.available():
        return []
    skipped: list[str] = []
    if check_hidden_text:
        skipped.append("hidden text / prompt injection")
    if check_manuscript:
        from .requirements import get_requirements

        reqs = get_requirements(venue.slug)
        if reqs is not None and reqs.manuscript.template_layout is not None:
            skipped.append("modified template")
    if not skipped:
        return []
    # A LaTeX manuscript is compiled to a PDF for the template check.
    measured = {".pdf", ".tex", ".zip"} if "modified template" in skipped else {".pdf"}
    if not any(path.suffix.lower() in measured for path in _iter_upload_paths(venue, values)):
        return []
    return [Issue(WARNING, "", f"PDF checks skipped ({', '.join(skipped)}): they need pdfminer.six; install it with `{pdf_layout.INSTALL_HINT}`")]


def _openreview_profile_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Check the authors' OpenReview profiles, for venues submitted through OpenReview.

    Applies when the venue's author list carries an Open Review ID column (ICLR,
    AAAI). Looks each author up through the OpenReview API with the stored
    login (see :mod:`paperpush.openreview_profiles`): a missing, ambiguous, or
    inactive profile, a name mismatch, no current position, email suffixes the
    profile does not carry. Runs by default (disable with
    ``--disable-integrity.openreview``) and needs network access.
    """
    from . import openreview_profiles

    if not openreview_profiles.applies(venue):
        return []
    logger.info("Checking OpenReview author profiles (%s)", venue.slug)
    return [Issue(ERROR if p.error else WARNING, p.field, f"openreview: {p.message}", unchecked=p.unchecked, incomplete=p.incomplete) for p in openreview_profiles.check(venue, values)]


def _scan_text(venue: Venue, values: dict[str, str]) -> tuple[str, str, str]:
    """``(field id, text without the reference list, full text)`` of the manuscript, for the outside scans."""
    from .manuscript import manuscript_text, without_reference_list
    from .requirements_check import manuscript_files

    files = manuscript_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript file to scan")
    texts = []
    for _, path in files:
        text = manuscript_text(path)
        if text is None:
            raise Unchecked(f"could not read the text of {path.name}")
        texts.append(text)
    return files[0][0].id, "\n\n".join(without_reference_list(t) for t in texts), "\n\n".join(texts)


def _plagiarism_issues(venue: Venue, values: dict[str, str], options) -> "Outcome":
    """Scan the manuscript's text with a plagiarism service (see :mod:`paperpush.plagiarism_check`).

    Opt-in (``--plagiarism``); sends the text, without its reference list, to
    the service. The score and the matching sources are always reported, in the
    check's note; reaching the threshold is a SIMILARITY finding (pink).
    """
    from . import plagiarism_check

    field_id, text, _ = _scan_text(venue, values)
    try:
        issues, detail = plagiarism_check.check_text(text, options, field_id)
    except plagiarism_check.PlagiarismError as exc:
        raise Unchecked(f"{options.name}: {exc}") from None
    return Outcome(issues, detail)


def _ai_text_issues(venue: Venue, values: dict[str, str], options) -> "Outcome":
    """Estimate the share of AI-generated text with a detector (see :mod:`paperpush.ai_text_check`).

    Opt-in (``--ai-detection``); sends the text, without its reference list, to
    the service. The shares are always reported, in the check's note; reaching
    the threshold is a SIMILARITY finding (pink).
    """
    from . import ai_text_check

    field_id, text, full = _scan_text(venue, values)
    try:
        issues, detail = ai_text_check.check_text(text, options, field_id, full_text=full)
    except ai_text_check.AiTextError as exc:
        raise Unchecked(f"{options.name}: {exc}") from None
    return Outcome(issues, detail)


CHATBOT_RESIDUE_TITLE = "No text left over from a chatbot's reply (\"As an AI language model\", \"Regenerate response\")"


def _chatbot_residue_issues(venue: Venue, values: dict[str, str]) -> "Outcome":
    """A chatbot's own words pasted into the files or text fields (see :mod:`paperpush.chatbot_residue`).

    Runs by default (disable with ``--disable-integrity.chatbot_residue``);
    deterministic, no network. Each find is a LIKELY_ERROR.
    """
    from . import chatbot_residue

    return chatbot_residue.check(venue, values)


STALE_PDF_TITLE = "Each uploaded PDF is up to date with the source file beside it (.tex, .docx, .md)"


def _stale_pdf_issues(venue: Venue, values: dict[str, str]) -> "Outcome":
    """A PDF older than the same-named source beside it (see :mod:`paperpush.stale_pdf`).

    Runs by default (disable with ``--disable-integrity.stale_pdf``);
    deterministic, no network, never compiles. Each find is a WARNING.
    """
    from . import stale_pdf

    return stale_pdf.check(venue, values)


def _manuscript_requirement_issues(venue: Venue, values: dict[str, str]) -> list[Issue]:
    """Measure the uploads against the venue's author guidelines.

    Delegates to :func:`paperpush.requirements_check.check_manuscript_requirements`,
    which reads ``manuscript_requirements.json`` -- the companion to
    ``submission_forms.json`` that records what the guidelines demand of the manuscript
    itself (formats, length, sections, statements, title page, figures,
    references). Runs by default (disable with ``--disable-manuscript``).
    Reads and, for LaTeX, compiles the manuscript; makes no network requests.
    """
    from .requirements_check import check_manuscript_requirements

    return check_manuscript_requirements(venue, values)


# Scan categories that mean an arXiv source bundle still carries author-only
# content -- i.e. arxiv_latex_cleaner (or an equivalent) has not been run.
_UNCLEANED_LATEX = {"LaTeX comments", "LaTeX note comment", "unnecessary file"}


def _submits_through_arxiv(venue: Venue) -> bool:
    """True for arXiv and the venues that submit through it."""
    from . import venues

    try:
        base = venues.submission_base(venue.slug)
    except Exception:
        logger.debug("Could not resolve submission base for %s; using slug as-is", venue.slug, exc_info=True)
        base = venue.slug
    return base == "arxiv"


def _arxiv_cleaner_reminder(venue: Venue, findings) -> list[Issue]:
    """Remind an arXiv submitter to sanitise their LaTeX source, if it looks unclean.

    arXiv publishes the uploaded source, so leftover comments and build/VCS junk
    become public. When the venue is arXiv (or an arXiv-based alias) and the scan
    turned up any of those, emit one reminder to run ``arxiv_latex_cleaner``.
    Their absence is treated as "already cleaned", so a sanitised submission
    stays quiet. With the package installed, ``integrity.latex_cleaner`` says
    exactly what it would change, so this reminder would only repeat it.
    """
    from . import latex_cleaner

    if latex_cleaner.available() or not _submits_through_arxiv(venue):
        return []
    if not any(f.category in _UNCLEANED_LATEX for f in findings):
        return []
    return [
        Issue(
            WARNING,
            "",
            "arXiv publishes your uploaded LaTeX source publicly; run arxiv_latex_cleaner on " "your source to strip the comments and unneeded files above before submitting " "(`pip install 'paperpush[validate]'` lets validate preview it, and the paperpush-fix skill applies it)",
        )
    ]


_LATEX_CLEANER_ADVICE = "Validate changed nothing. The paperpush-fix skill applies the cleaner after checking its output, because it can drop a file whose path a macro builds or cut a % inside verbatim."


def _latex_cleaner_issues(venue: Venue, values: dict[str, str]) -> "Outcome":
    """Report what ``arxiv_latex_cleaner`` would change in the LaTeX uploads.

    Cleans temporary copies only and compares them with the originals (see
    :mod:`paperpush.latex_cleaner`). A WARNING where the source goes public
    (arXiv and the venues submitting through it), a note in the check's detail
    elsewhere. Runs by default when the package is installed (disable with
    ``--disable-integrity.latex_cleaner``); makes no network requests.
    """
    from . import latex_cleaner

    sources = [path for path in _iter_upload_paths(venue, values) if latex_cleaner.is_latex_source(path)]
    if not sources:
        raise NotApplicable("no LaTeX source among the uploads")
    if not latex_cleaner.available():
        raise Unchecked(f"previewing the LaTeX cleanup needs arxiv_latex_cleaner (`{latex_cleaner.INSTALL_HINT}`)")
    logger.info("Previewing arxiv_latex_cleaner on %d LaTeX upload(s) (%s)", len(sources), venue.slug)
    previews, failures = latex_cleaner.preview(sources)
    issues = [Issue(WARNING, "", f"arxiv_latex_cleaner could not process {path.name}: {reason}", unchecked=True) for path, reason in failures]
    if not previews:
        return Outcome(issues, "" if failures else "arxiv_latex_cleaner would change nothing")
    if _submits_through_arxiv(venue):
        issues += [Issue(WARNING, "", f"{p.describe()}; arXiv publishes the uploaded source. {_LATEX_CLEANER_ADVICE}") for p in previews]
        return Outcome(issues)
    return Outcome(issues, f"{'; '.join(p.describe() for p in previews)}. {_LATEX_CLEANER_ADVICE}")


class NotApplicable(Exception):
    """Raised by a check that has nothing to look at for this submission."""


class Unchecked(Exception):
    """Raised by a check that applies but cannot run here (the message says why)."""


@dataclass
class Outcome:
    """What a check function found, plus a note on what it measured."""

    issues: list[Issue]
    detail: str = ""


def _status_for(issues: list[Issue]) -> str:
    from . import report

    # Lookups that could not be made (a service did not answer) are not findings: a check
    # whose other issues are at most style suggestions is INCOMPLETE rather than passed.
    status = _finding_status([i for i in issues if not i.incomplete])
    if len(issues) > len([i for i in issues if not i.incomplete]) and status in (report.PASSED, report.SUGGESTION, report.UNCHECKED):
        return report.INCOMPLETE
    return status


def _finding_status(issues: list[Issue]) -> str:
    from . import report

    if any(i.is_error for i in issues):
        return report.FAILED
    if any(i.is_likely_error and not i.unchecked for i in issues):
        return report.LIKELY_ERROR
    if any(i.is_similarity and not i.unchecked for i in issues):
        return report.SIMILARITY
    if any(i.is_warning and not i.unchecked for i in issues):
        return report.WARNING
    if any(i.is_suggestion for i in issues):
        return report.SUGGESTION
    if issues:
        return report.UNCHECKED
    return report.PASSED


@dataclass(frozen=True)
class PublisherFallback:
    """The venue's rules include its publisher's house rules (see :meth:`Checks.use_publisher_fallback`)."""

    publisher: str  # display name
    venue: str  # display name
    rules_only: bool  # a journal paperpush does not list: every rule is the publisher's
    own: Any  # the venue's own resolved ManuscriptRequirements, house rules left out

    @property
    def suffix(self) -> str:
        if self.rules_only:
            return f" ({self.publisher} house rule; check that the journal's own guidelines keep it)"
        return f" ({self.publisher} house rule; {self.venue}'s own guidelines do not state it, so check that it applies)"


# Disabled alone, these still run, unreported: the checks after them read what they find.
_REFERENCE_CHECK_IDS = ("integrity.dois", "integrity.unmatched_references", "integrity.retractions", "integrity.reference_versions", "integrity.isbns")
_FEEDS_LATER_CHECKS = frozenset(_REFERENCE_CHECK_IDS[:2])


class Checks:
    """Runs checks and keeps one :class:`~paperpush.report.CheckResult` each.

    A check function returns a list of :class:`Issue` (or an :class:`Outcome`
    carrying a note on what it measured), raises :class:`NotApplicable` when
    there is nothing for it to look at, or :class:`Unchecked` when it cannot
    run. An unexpected exception is logged and recorded as unchecked, so one
    broken heuristic never hides the rest of the report.
    """

    def __init__(self, options: dict | None = None, disabled: Iterable[str] = (), enabled: Iterable[str] = ()) -> None:
        from . import report

        self._report = report
        # Canonical names from --disable-NAME and --enable-NAME (see paperpush.check_ids).
        self.disabled: tuple[str, ...] = tuple(disabled)
        self.enabled: tuple[str, ...] = tuple(check_ids.expand_enabled(enabled))
        self.results: list = []
        self.ai_tasks: list = []
        # The AI's verdicts by task id, raw (with any extra keys, such as
        # ``cleared``), set by paperpush.ai_validate.resolve.
        self.ai_verdicts: dict = {}
        # Settings the check modules read (e.g. ``cover_letter_max_age_days``).
        self.options: dict = dict(options or {})
        # Set by use_publisher_fallback when the venue's rules include its
        # publisher's house rules: what those rules catch is relabelled.
        self.publisher_fallback: Optional[PublisherFallback] = None
        self._rerunning = False

    def use_publisher_fallback(self, venue: Venue, values: dict[str, str]) -> None:
        """Report what the publisher's house rules (not the venue's own) catch as warnings.

        A rule the venue's own guidelines do not state, taken from its
        publisher's (see :func:`paperpush.requirements.get_requirements`), may not
        hold for this journal, so it never fails the check outright. A check that
        finds anything is run again without those rules; an issue only the full
        rules raise is the publisher's, and becomes a warning that says so.
        """
        from .requirements import ManuscriptRequirements, get_publisher, get_requirements, own_rules_only, resolve

        reqs = get_requirements(venue.slug)
        if reqs is None or not reqs.publisher:
            self.publisher_fallback = None
            return
        with own_rules_only():
            own = get_requirements(venue.slug)
        own = resolve(own, values) if own is not None else ManuscriptRequirements(slug=venue.slug)
        pub = get_publisher(reqs.publisher)
        self.publisher_fallback = PublisherFallback(publisher=pub.display_name if pub else reqs.publisher, venue=venue.name, rules_only=reqs.publisher_rules_only, own=own)

    def _own_args(self, args: tuple, kwargs: dict) -> tuple[tuple, dict]:
        from .requirements import SECTION_TYPES, ManuscriptRequirements

        own = self.publisher_fallback.own
        by_type = {typ: key for key, typ in SECTION_TYPES.items()}

        def swap(value):
            if isinstance(value, ManuscriptRequirements):
                return own if value.slug == own.slug or not value.publisher else value.without_publisher_rules()
            key = by_type.get(type(value))
            return getattr(own, key) if key else value

        return tuple(swap(a) for a in args), {k: swap(v) for k, v in kwargs.items()}

    def _label_publisher_issues(self, fn, args: tuple, kwargs: dict, out: "Outcome") -> "Outcome":
        """Label publisher-only findings, capping errors at warning and preserving suggestions."""
        from dataclasses import replace

        from .requirements import own_rules_only

        fallback = self.publisher_fallback
        own_args, own_kwargs = self._own_args(args, kwargs)
        results, tasks = len(self.results), len(self.ai_tasks)
        self._rerunning = True
        try:
            with own_rules_only():
                own_out = fn(*own_args, **own_kwargs)
        except (NotApplicable, Unchecked):
            own_out = []
        except Exception as exc:  # noqa: BLE001 -- cannot tell; leave the issues as they are
            logger.debug("re-running %s without the publisher's rules failed: %s", getattr(fn, "__name__", fn), exc)
            return out
        finally:
            self._rerunning = False
            # The re-run must leave no trace: drop what it recorded or queued.
            del self.results[results:]
            del self.ai_tasks[tasks:]
        own_issues = own_out.issues if isinstance(own_out, Outcome) else (own_out or [])
        own_keys = {(i.field, i.message) for i in own_issues}
        labelled = [i if i.unchecked or (i.field, i.message) in own_keys else replace(i, level=WARNING if i.is_error else i.level, message=i.message + fallback.suffix) for i in out.issues]
        return Outcome(labelled, out.detail)

    def disabled_by(self, check_id: str) -> str:
        """What switches ``check_id`` off, as the report words it, or ``""`` when it runs."""
        return check_ids.off_reason(check_id, self.disabled, self.enabled)

    def _runs_unreported(self, check_id: str) -> bool:
        """Whether a switched-off check must run anyway, for what depends on it; its result is dropped."""
        if check_id in _FEEDS_LATER_CHECKS:
            return True
        # The manuscript checks queue many of the AI tasks, so an --enable list
        # naming AI checks needs them. A check named by --disable stays off.
        wants_ai = any(n == "ai" or n.startswith("ai.") for n in self.enabled)
        return wants_ai and check_id.split(".")[0] not in check_ids.NON_MANUSCRIPT_FAMILIES and not check_ids.most_specific(check_id, self.disabled)

    def run(self, check_id: str, title: str, category: str, fn, *args, **kwargs):
        report = self._report
        if self.disabled_by(check_id) and not self._runs_unreported(check_id):
            return self.record(check_id, title, category, report.UNCHECKED)
        try:
            out = fn(*args, **kwargs)
        except NotApplicable as exc:
            return self.record(check_id, title, category, report.NOT_APPLICABLE, detail=str(exc))
        except Unchecked as exc:
            return self.record(check_id, title, category, report.UNCHECKED, detail=str(exc))
        except Exception as exc:  # noqa: BLE001 -- report it, keep validating
            logger.warning("check %s failed to run: %s", check_id, exc)
            logger.debug("check %s traceback", check_id, exc_info=True)
            return self.record(check_id, title, category, report.UNCHECKED, detail=f"the check itself failed ({type(exc).__name__}: {exc}); please report this")
        if out is None:
            out = Outcome([])
        elif isinstance(out, list):
            out = Outcome(out)
        # The integrity checks read no guideline rule, and many of them go to the network: a re-run could not change their findings' source.
        if self.publisher_fallback is not None and not self._rerunning and not check_id.startswith("integrity.") and any(not i.unchecked for i in out.issues):
            out = self._label_publisher_issues(fn, args, kwargs, out)
        return self.record(check_id, title, category, _status_for(out.issues), issues=out.issues, detail=out.detail)

    def record(self, check_id: str, title: str, category: str, status: str, *, issues: list[Issue] | None = None, detail: str = "", source: str = ""):
        from dataclasses import replace

        stamped = [replace(i, check=i.check or check_id) for i in (issues or [])]
        result = self._report.CheckResult(id=check_id, title=title, category=category, status=status, issues=stamped, detail=detail, source=source)
        off = self.disabled_by(check_id)
        if off and status != self._report.NOT_APPLICABLE:
            # The report says it was switched off; the caller still gets what a
            # check in _FEEDS_LATER_CHECKS really found.
            self.results.append(self._report.CheckResult(id=check_id, title=title, category=category, status=self._report.UNCHECKED, detail=f"switched off ({off})"))
        else:
            self.results.append(result)
        return result

    def needs_ai(self, task) -> None:
        """Queue an :class:`~paperpush.ai_validate.AiTask`; it is resolved after the deterministic checks."""
        self.ai_tasks.append(task)


def _record_switched_off(checks: "Checks", check_id: str, title: str, category: str, venue: Venue, values: dict[str, str], detail: str) -> None:
    """Record a file-reading check that was switched off: unchecked, or not applicable when no files are attached."""
    from . import report

    try:
        _upload_paths_or_skip(venue, values)
    except NotApplicable as exc:
        checks.record(check_id, title, category, report.NOT_APPLICABLE, detail=str(exc))
        return
    checks.record(check_id, title, category, report.UNCHECKED, detail=detail)


class _Progress:
    """Reports how far :func:`validate_report` has got to an optional callback.

    ``callback(done, total, label)`` is called as each stage starts (``label``
    names it, ``done`` stages are finished) and once more at the end with
    ``done == total`` and ``label == "done"``. A failing callback is logged and
    ignored: a progress display must never break validation.
    """

    def __init__(self, callback, stages: list[str]) -> None:
        self._callback = callback
        self._total = len(stages)
        self._done = 0

    def _emit(self, label: str) -> None:
        if self._callback is None:
            return
        try:
            self._callback(self._done, self._total, label)
        except Exception:  # noqa: BLE001 -- a progress display must not break validation
            logger.debug("validate progress callback failed", exc_info=True)

    def run(self, label: str, fn, *args, **kwargs):
        """Report ``label`` as started, run ``fn``, then count the stage done."""
        self._emit(label)
        try:
            return fn(*args, **kwargs)
        finally:
            self._done = min(self._done + 1, self._total)

    def finish(self) -> None:
        self._done = self._total
        self._emit("done")


# The manuscript-check modules validate_report runs, in order, with the stage
# name the progress bar shows for each.
_MANUSCRIPT_STAGES = (
    ("requirements_check", "Author guidelines"),
    ("layout_check", "Page layout"),
    ("density_check", "Page density and balance"),
    ("figure_check", "Figures"),
    ("citation_check", "Figure and table order"),
    ("consistency", "Form against the manuscript"),
    ("front_matter_check", "Abstract and front matter"),
    ("bibliography_check", "Reference list"),
    ("feature_check", "Additional manuscript checks"),
    ("reference_review", "Reference age and density"),
    ("cover_letter_check", "Cover letter"),
    ("prose_check", "Spelling and prose"),
    ("rigor_check", "Rigor and reproducibility"),
    ("reproducibility_check", "Code and figure reproducibility"),
)


def _run_manuscript_stages(bar: _Progress, checks: Checks, venue: Venue, values: dict[str, str]) -> None:
    import importlib

    for name, label in _MANUSCRIPT_STAGES:
        module = importlib.import_module(f".{name}", __package__)
        bar.run(label, module.run_checks, checks, venue, values)


def _ai_only_report(checks: Checks, subfile: SubFile, venue: Venue, *, ai, subfile_path: str, initial_submission: bool, strict_style: bool = False, progress=None, check_anonymous: bool = False):
    """The :func:`validate_report` for ``ai_only``: just the checks that need AI."""
    from . import ai_validate, report
    from .requirements import any_format_initial_rule

    values = subfile.values
    bar = _Progress(progress, [label for _, label in _MANUSCRIPT_STAGES] + ["AI checks"])
    # These checks queue the AI tasks that apply (raster figures, a PDF's
    # template, title-page items, ...); their own results are not reported.
    _run_manuscript_stages(bar, checks, venue, values)
    if check_anonymous:
        from . import anonymity

        checks.needs_ai(anonymity.ai_task(venue, values))
    checks.results = []
    tasks = bar.run("AI checks", ai_validate.resolve, checks, venue, values, ai)
    bar.finish()
    result = report.ValidationReport(venue=venue.slug, subfile=subfile_path, results=checks.results, ai_tasks=tasks, ai_only=True)
    _record_inputs(result, venue, values, subfile_path)
    result.initial_submission_rule = any_format_initial_rule(venue.slug, values)
    if strict_style:
        result.strict_style = True
        result.promoted = promote_suggestions(result.results)
    if initial_submission:
        result.initial_submission = True
        result.downgraded = downgrade_errors(result.results)
    if ai is not None:
        result.ai = ai.description
        result.ai_error = ai.error
    logger.info("Validated %s subfile (AI checks only): %d AI check(s)", venue.slug, len(tasks))
    return result


def _off(flag: str) -> Unchecked:
    return Unchecked(f"switched off ({flag})")


def validate(
    subfile: SubFile,
    venue: Venue,
    *,
    check_sensitive: bool = True,
    check_links: bool = True,
    check_references: bool = True,
    reference_check_extended: bool = False,
    reproduce_figures: bool = False,
    reproduce_minutes: int = 30,
    reproduce_download_gb: float = 5.0,
    check_manuscript: bool = True,
    check_anonymous: Optional[bool] = None,
    check_hidden_text: bool = True,
    check_openreview: bool = True,
    network: bool = True,
    initial_submission: bool = False,
    strict_style: bool = False,
    cover_letter_max_age_days: int = 7,
    references_alphabetical: bool = False,
    references_citation_order: bool = False,
    plagiarism=None,
    ai_detection=None,
    disable: Iterable[str] = (),
    enable: Iterable[str] = (),
) -> list[Issue]:
    """Return all issues found in ``subfile`` against ``venue``.

    Combines schema-level checks (allowed options, file types, booleans, and
    stray fields, via pydantic) with required-field, file-existence, and
    author-list checks. Every problem is reported, so the author can fix them
    in one pass. This is the flat list of problems from
    :func:`validate_report`, which also records the checks that passed or did
    not run; see it for what each flag does.
    """
    return validate_report(
        subfile,
        venue,
        check_sensitive=check_sensitive,
        check_links=check_links,
        check_references=check_references,
        reference_check_extended=reference_check_extended,
        reproduce_figures=reproduce_figures,
        reproduce_minutes=reproduce_minutes,
        reproduce_download_gb=reproduce_download_gb,
        check_manuscript=check_manuscript,
        check_anonymous=check_anonymous,
        check_hidden_text=check_hidden_text,
        check_openreview=check_openreview,
        network=network,
        initial_submission=initial_submission,
        strict_style=strict_style,
        cover_letter_max_age_days=cover_letter_max_age_days,
        references_alphabetical=references_alphabetical,
        references_citation_order=references_citation_order,
        plagiarism=plagiarism,
        ai_detection=ai_detection,
        disable=disable,
        enable=enable,
    ).issues()


def validate_report(
    subfile: SubFile,
    venue: Venue,
    *,
    check_sensitive: bool = True,
    check_links: bool = True,
    check_references: bool = True,
    reference_check_extended: bool = False,
    reproduce_figures: bool = False,
    reproduce_minutes: int = 30,
    reproduce_download_gb: float = 5.0,
    check_manuscript: bool = True,
    check_anonymous: Optional[bool] = None,
    check_hidden_text: bool = True,
    check_openreview: bool = True,
    network: bool = True,
    initial_submission: bool = False,
    strict_style: bool = False,
    cover_letter_max_age_days: int = 7,
    references_alphabetical: bool = False,
    references_citation_order: bool = False,
    plagiarism=None,
    ai_detection=None,
    ai=None,
    subfile_path: str = "",
    ai_only: bool = False,
    progress=None,
    files_only: bool = False,
    notes: Optional[list[str]] = None,
    disable: Iterable[str] = (),
    enable: Iterable[str] = (),
):
    """Run every check on ``subfile`` and return a :class:`~paperpush.report.ValidationReport`.

    The report holds one entry per check -- passed, failed, likely error,
    similarity, warning, suggestion, incomplete, could not run, needs AI, not
    implemented, or not applicable -- so the author sees what was verified as
    well as what is wrong.

    When ``check_sensitive`` is set (the default), the referenced upload files
    are scanned for information that was never meant to be shared -- secrets, GPS
    metadata, editable-document links, and LaTeX source comments (see
    :func:`_sensitive_issues`) -- and reported as WARNINGs or, for credentials
    and participants' personal data, LIKELY_ERRORs; none blocks. When
    ``check_links`` is set (also the default), the URLs those files cite are
    probed and any that are unreachable (404/gone, including a still-private
    GitHub repo) are likewise flagged. When ``check_references`` is set (also
    the default), the DOIs in the submission's bibliography -- its ``.bib``
    files and the manuscript's own reference list -- are resolved and compared
    against the title, author, and year each reference claims (see
    :func:`_reference_issues`). Both make network requests. When
    ``check_manuscript`` is set (also the default), the manuscript, figures,
    and other uploads are measured against the venue's author guidelines as
    recorded in ``manuscript_requirements.json`` -- formats, length, required
    sections and statements, title-page items, figure resolution, reference
    count (see :mod:`paperpush.requirements_check`); a LaTeX manuscript is
    compiled to a scratch PDF for its page count. The same switch covers the
    page layout (:mod:`paperpush.layout_check`), how full a conference paper's
    pages are and how its space is split (:mod:`paperpush.density_check`), the figures' resolution,
    lettering, and type (:mod:`paperpush.figure_check`), the order figures and
    tables are cited in (:mod:`paperpush.citation_check`), and whether the
    title, abstract, authors, keywords, and statements in the ``.sub`` match
    the manuscript and whether the word, figure, and table counts stated on its
    title page are right (:mod:`paperpush.consistency`), whether the cover
    letter is recently dated and names this venue
    (:mod:`paperpush.cover_letter_check`), whether the abstract cites
    references or lacks the structure the venue asks for and whether the
    manuscript gives a contact e-mail (:mod:`paperpush.front_matter_check`),
    whether every reference is cited and how many are self-citations
    (:mod:`paperpush.bibliography_check`), and the manuscript's prose
    for double spaces, doubled words, punctuation spacing, unbalanced
    brackets and quotes, common misspellings, and repetitive word choice
    (:mod:`paperpush.prose_check`).

    ``check_anonymous`` scans the submission for information identifying its
    authors, including every linked anonymous.4open.science repository and the
    records and pages its other links lead to (see :func:`_anonymity_issues`).
    Those fetches run only when ``check_links`` is set too; without it the
    files are still scanned offline.
    It defaults to the venue's ``anonymous`` flag, so double-blind venues are
    always checked; pass True to check any venue.

    ``check_hidden_text`` (default on) looks for white, invisible, microscopic,
    or off-page text in the uploads and reports hidden instructions to AI
    reviewers as errors (see :func:`_hidden_text_issues`). ``check_openreview``
    (default on; network) looks up each author's OpenReview profile for venues
    submitted through OpenReview (see :func:`_openreview_profile_issues`).

    ``disable`` switches checks off by name, as ``--disable-NAME`` does on the
    command line: a check ID, the dotted start of one (``prose``), or a group
    (``references``, ``manuscript``; see :mod:`paperpush.check_ids`). An
    unknown name raises ValueError. A disabled check does not run, and is
    reported as unchecked, with the name that turned it off. ``enable`` takes
    the same names and runs only those checks; the rest are reported as
    unchecked. A check both name goes with the more specific one. Either can
    give comma-separated names or the path of a text file listing them.

    ``initial_submission`` validates the file as an initial submission: every
    formatting error and likely error (a modified template, say) is reported
    as a warning instead. The checks that are not about format
    (:data:`NOT_FORMAT_CHECKS`: identity leaks, hidden prompts, fabricated
    references, plagiarism, an AI tool as author, a missing supplement, trial
    registration, ethics approval) keep their errors and likely errors, since
    no initial submission may have them. It is meant
    for venues whose guidelines let the initial submission be in any format
    (``manuscript.initial_submission_any_format``); that rule is put on the
    report (``initial_submission_rule``) whether or not the flag is set.

    ``strict_style`` reports every suggestion (a stylistic finding, such as
    repetitive word choice or a spelled-out number) as a warning instead, for
    an author or venue that wants the house style enforced.

    ``plagiarism`` (a :class:`~paperpush.plagiarism_check.PlagiarismOptions`)
    sends the manuscript's text to Winston AI or Originality.ai and reports the
    similarity score and the matching sources, with a SIMILARITY finding (pink)
    at the threshold (see :mod:`paperpush.plagiarism_check`). None (the
    default) leaves the check off: it costs credits and shares the text with
    the service.

    ``ai_detection`` (a :class:`~paperpush.ai_text_check.AiTextOptions`) sends
    the same text to Pangram and reports the shares of AI-generated,
    AI-assisted, and human text, with a SIMILARITY finding at the threshold and
    whether the manuscript has a statement on AI use (see
    :mod:`paperpush.ai_text_check`). None (the default) leaves it off.

    ``cover_letter_max_age_days`` is how old the cover letter's date may be
    before it is reported (see :mod:`paperpush.cover_letter_check`, which also
    checks that the letter does not name another venue).

    ``ai`` (an :class:`~paperpush.ai_validate.AiOptions`) decides what happens
    to the checks only an LLM can judge: run them through a provider's API,
    take an agent's answers from a results file, or (None) list them as
    needing AI.

    ``ai_only`` reports only those AI checks. The manuscript checks still run,
    since they decide which AI checks apply, but their results are dropped, and
    the form, link, DOI, sensitive-data, anonymity, hidden-text, and OpenReview
    checks are skipped. It needs ``check_manuscript``.

    ``files_only`` is for files named without a ``.sub`` (see
    :mod:`paperpush.file_inputs`): ``subfile`` then holds only upload paths, so
    the form checks and the OpenReview lookup are reported as not applicable
    instead of failing on every empty field. With the general venue
    (:func:`paperpush.database.general_venue`) the author-guideline checks are
    not applicable too, leaving the checks that apply to any manuscript.
    ``notes`` are put at the top of the report (how the files were placed).

    ``progress``, if given, is called as ``progress(done, total, label)`` when
    each stage starts (``label`` names it) and once at the end with
    ``done == total``; the CLI's progress bar and the web page's use it.

    ``network=False`` (``--disable-network-checks``) makes no network request
    at all: the link, reference, OpenReview, registry (RRID, cell line), and
    repository lookups, the anonymity check's fetches of linked mirrors,
    records, and pages, and the BioSample package download (a cached copy is
    still used) are all skipped, and reported as not checked. The plagiarism
    and AI-text scans send the text to an outside service, so asking for one
    with ``network=False`` is a ValueError.
    """
    from . import openreview_profiles, report

    if not network:
        if plagiarism is not None or ai_detection is not None:
            raise ValueError("the plagiarism and AI-text scans send the manuscript's text to an outside service; they cannot run with the network checks disabled")
        check_links = check_references = check_openreview = False
        reproduce_figures = False  # downloads the linked code and data
    # Why a network check did not run, for the report.
    links_off = "network checks disabled (--disable-network-checks)" if not network else "switched off (--disable-integrity.links)"
    references_off = "network checks disabled (--disable-network-checks)" if not network else "switched off (--disable-references)"
    openreview_off = "network checks disabled (--disable-network-checks)" if not network else "switched off (--disable-integrity.openreview)"
    if check_anonymous is None:
        check_anonymous = venue.anonymous
    disable, enable = check_ids.select(disable, enable)
    enable = check_ids.expand_enabled(enable)
    check_manuscript = check_manuscript and check_ids.reads_manuscript(disable, enable)

    def switched_off(*ids: str) -> bool:
        return all(check_ids.off_reason(i, disable, enable) for i in ids)

    lookups = check_references and "references" not in disable
    # With every reference check off, nothing needs the lookups they share. An
    # --enable list can still want the AI task those lookups queue.
    check_references = lookups and not (switched_off(*_REFERENCE_CHECK_IDS) and (not enable or switched_off("ai.unverified_references")))
    check_registries = lookups and not (enable and switched_off("rigor.rrids", "rigor.cell_lines"))
    logger.info(
        "Validating %s: %d field(s) (sensitive-scan=%s, link-check=%s, reference-check=%s, manuscript-check=%s, anonymity-check=%s, hidden-text-check=%s, openreview-check=%s)",
        venue.slug,
        len(venue.fields),
        check_sensitive,
        check_links,
        check_references,
        check_manuscript,
        check_anonymous,
        check_hidden_text,
        check_openreview,
    )
    # Paths the system cannot look up stay in the form checks, which report them,
    # and are hidden from every check that opens files.
    form_values = subfile.values
    subfile = replace(subfile, values=_without_unusable_paths(venue, subfile.values))
    values = subfile.values
    if ai is not None and not check_manuscript:
        raise ValueError("the AI checks need check_manuscript: the manuscript checks decide which AI checks apply")
    if reference_check_extended and not check_manuscript:
        raise ValueError("reference_check_extended needs check_manuscript to read citation contexts")
    if reproduce_figures and not check_manuscript:
        raise ValueError("reproduce_figures needs check_manuscript to find the figures and the code")
    if reproduce_figures and ai is not None and ai.mode == "api":
        raise ValueError("reproduce_figures needs an agent that can run code; the API model cannot (export the tasks for an agent instead)")
    checks = Checks(options={"cover_letter_max_age_days": cover_letter_max_age_days, "reference_check_extended": reference_check_extended, "reproduce_figures": reproduce_figures, "reproduce_minutes": reproduce_minutes, "reproduce_download_gb": reproduce_download_gb, "check_repositories": check_links and not check_ids.off_reason("integrity.links", disable), "references_alphabetical": references_alphabetical, "references_citation_order": references_citation_order, "check_registries": check_registries}, disabled=disable, enabled=enable)
    checks.use_publisher_fallback(venue, subfile.values)
    if ai_only:
        if not check_manuscript:
            raise ValueError("ai_only needs check_manuscript: the manuscript checks decide which AI checks apply")
        result = _ai_only_report(checks, subfile, venue, ai=ai, subfile_path=subfile_path, initial_submission=initial_submission, strict_style=strict_style, progress=progress, check_anonymous=check_anonymous)
        _set_scope(result, venue, values, files_only, notes)
        return result

    openreview_applies = openreview_profiles.applies(venue)
    optional = (
        (check_links, "Links"),
        (check_references, "Reference DOIs"),
        (check_references, "Reference search"),
        (check_references, "Journal indexing"),
        (check_sensitive, "Sensitive information"),
        (True, "LaTeX source"),
        (check_anonymous, "Anonymity"),
        (check_hidden_text, "Hidden text"),
        (True, "Chatbot leftovers"),
        (True, "Stale PDFs"),
        (openreview_applies and check_openreview, "OpenReview profiles"),
        (plagiarism is not None, "Plagiarism"),
        (ai_detection is not None, "AI-text detection"),
    )
    stages = ["Submission form"] + [label for on, label in optional if on]
    if check_manuscript:
        stages += [label for _, label in _MANUSCRIPT_STAGES] + ["AI checks"]
    bar = _Progress(progress, stages)

    form = "Submission form"

    def _form_checks() -> None:
        if files_only:
            # No .sub: check just the named files, and say the form was not.
            uploads = replace(venue, fields=[f for f in venue.fields if f.type in ("file", "filelist") and form_values.get(f.id, "").strip()])
            _field_checks(checks, uploads, form_values)
            checks.results = [r for r in checks.results if not r.id.startswith("form.")]
            checks.record("form", "Submission form checked (needs a .sub file)", form, report.NOT_APPLICABLE, detail="no .sub file, so the form's fields were not checked (only the files named)")
        else:
            checks.run("form.schema", "Field values have the right type and known field ids", form, _schema_issues, venue, values)
            _field_checks(checks, venue, form_values)
        checks.run("files.total_size", "Combined upload size within the portal's limit", "Files", _total_size_check, venue, values)
        if not files_only and any(f.id == "biosample_attributes_file" for f in venue.fields):
            checks.run("files.biosample_attributes", "BioSample attributes file follows its NCBI package (mandatory attributes, allowed values, formats)", "Files", _biosample_attributes_issues, venue, values, offline=not network)

    bar.run("Submission form", _form_checks)

    integrity = "Integrity"
    if check_links:
        bar.run("Links", checks.run, "integrity.links", "Links cited in the files and URL fields are reachable", integrity, _link_issues, venue, values)
    else:
        _record_switched_off(checks, "integrity.links", "Links cited in the files and URL fields are reachable", integrity, venue, values, links_off)
    retractions_title = "No cited work has been retracted"
    ref_flags: dict[str, str] = {}
    unmatched_title = "References without a DOI match a registered work"
    versions_title = "References cite the journal article, or the latest preprint"
    if check_references:
        retracted: list = []
        ref_ctx = _ReferenceContext()
        dois = bar.run("Reference DOIs", checks.run, "integrity.dois", "Reference DOIs match the works they cite", integrity, _reference_issues, venue, values, retracted, ref_ctx.resolved, ref_ctx.coverage, ref_ctx.flagged)
        unmatched = bar.run("Reference search", checks.run, "integrity.unmatched_references", unmatched_title, integrity, _unmatched_reference_issues, venue, values, ref_ctx, retracted)
        # With no DOI to look up, the title search is all the retraction check has to go on.
        looked_up = dois.status != report.UNCHECKED and (unmatched.status != report.UNCHECKED or ref_ctx.coverage.get("total"))
        checks.run("integrity.retractions", retractions_title, integrity, _retraction_issues, venue, values, retracted if looked_up else None, ref_ctx.coverage)
        checks.run("integrity.reference_versions", versions_title, integrity, _reference_version_issues, venue, values, ref_ctx)
        bar.run("Reference ISBNs", checks.run, "integrity.isbns", ISBNS_TITLE, integrity, _isbn_issues, venue, values, ref_ctx)
        checks.run("integrity.reference_details", REFERENCE_DETAILS_TITLE, integrity, _reference_detail_issues, venue, values, ref_ctx)
        bar.run("Journal indexing", checks.run, "integrity.journal_indexing", JOURNAL_INDEXING_TITLE, integrity, _journal_indexing_issues, venue, values, ref_ctx)
        ref_flags = _flagged_reference_task(checks, venue, values, ref_ctx)
        for task in ref_ctx.ai_tasks:
            checks.needs_ai(task)
    else:
        for check_id, title in (("integrity.dois", "Reference DOIs match the works they cite"), ("integrity.retractions", retractions_title), ("integrity.unmatched_references", unmatched_title), ("integrity.reference_versions", versions_title), ("integrity.isbns", ISBNS_TITLE), ("integrity.reference_details", REFERENCE_DETAILS_TITLE), ("integrity.journal_indexing", JOURNAL_INDEXING_TITLE)):
            _record_switched_off(checks, check_id, title, integrity, venue, values, references_off)
    if check_sensitive:
        bar.run("Sensitive information", checks.run, "integrity.sensitive", "No secrets or private information in the files", integrity, _sensitive_issues, venue, values)
    else:
        checks.record("integrity.sensitive", "No secrets or private information in the files", integrity, report.UNCHECKED, detail="switched off (--disable-integrity.sensitive)")
    bar.run("LaTeX source", checks.run, "integrity.latex_cleaner", "Nothing for arxiv_latex_cleaner to strip from the LaTeX source", integrity, _latex_cleaner_issues, venue, values)
    if check_anonymous:
        # The linked mirrors, records, and pages are fetched only with the network checks (check_links).
        anon = bar.run("Anonymity", checks.run, "integrity.anonymity", "Nothing identifies the authors (double-blind)", integrity, _anonymity_issues, venue, values, check_repos=check_links)
        # A reader catches the self-identification no keyword list covers ("as we showed in [5]", "our lab").
        from . import anonymity as _anonymity

        checks.needs_ai(_anonymity.ai_task(venue, values, known=[i.message for i in getattr(anon, "issues", []) if not i.unchecked]))
    else:
        checks.record("integrity.anonymity", "Nothing identifies the authors (double-blind)", integrity, report.NOT_APPLICABLE, detail="the venue is not double-blind (use --anonymous to check anyway)")
    if check_hidden_text:
        bar.run("Hidden text", checks.run, "integrity.hidden_text", "No hidden text or prompts aimed at AI reviewers", integrity, _hidden_text_issues, venue, values)
    else:
        checks.record("integrity.hidden_text", "No hidden text or prompts aimed at AI reviewers", integrity, report.UNCHECKED, detail="switched off (--disable-integrity.hidden_text)")
    bar.run("Chatbot leftovers", checks.run, "integrity.chatbot_residue", CHATBOT_RESIDUE_TITLE, integrity, _chatbot_residue_issues, venue, values)
    bar.run("Stale PDFs", checks.run, "integrity.stale_pdf", STALE_PDF_TITLE, integrity, _stale_pdf_issues, venue, values)
    pdf_reader = _pdf_reader_issues(venue, values, check_hidden_text=check_hidden_text and not checks.disabled_by("integrity.hidden_text"), check_manuscript=check_manuscript)
    if pdf_reader:
        checks.record("integrity.pdf_reader", "PDF text extractor (pdfminer.six) installed, which the PDF-based checks need", integrity, report.UNCHECKED, issues=[replace_unchecked(i) for i in pdf_reader])
    if not openreview_applies:
        checks.record("integrity.openreview", "Each author has an active OpenReview profile matching their name and email domain", integrity, report.NOT_APPLICABLE, detail="the venue is not submitted through OpenReview")
    elif files_only:
        checks.record("integrity.openreview", "Each author has an active OpenReview profile matching their name and email domain", integrity, report.NOT_APPLICABLE, detail="no .sub file, so there is no author list to look up")
    elif check_openreview:
        bar.run("OpenReview profiles", checks.run, "integrity.openreview", "Each author has an active OpenReview profile matching their name and email domain", integrity, _openreview_profile_issues, venue, values)
    else:
        checks.record("integrity.openreview", "Each author has an active OpenReview profile matching their name and email domain", integrity, report.UNCHECKED, detail=openreview_off)
    plagiarism_title = "The manuscript's text does not match other sources (plagiarism scan)"
    if plagiarism is not None:
        bar.run("Plagiarism", checks.run, "integrity.plagiarism", plagiarism_title, integrity, _plagiarism_issues, venue, values, plagiarism)
    else:
        checks.record("integrity.plagiarism", plagiarism_title, integrity, report.UNCHECKED, detail="off by default: run with --plagiarism and WINSTON_API_KEY or ORIGINALITY_API_KEY set (sends the manuscript's text to that service; costs credits)")
    ai_text_title = "Share of the text an AI-text detector reads as AI-generated (AI-detection scan)"
    if ai_detection is not None:
        bar.run("AI-text detection", checks.run, "integrity.ai_text", ai_text_title, integrity, _ai_text_issues, venue, values, ai_detection)
    else:
        checks.record("integrity.ai_text", ai_text_title, integrity, report.UNCHECKED, detail="off by default: run with --ai-detection and PANGRAM_API_KEY set (sends the manuscript's text to Pangram; costs credits)")

    if check_manuscript:
        from . import requirements_check

        _run_manuscript_stages(bar, checks, venue, values)
        requirements_check.not_implemented(checks, venue, values)
    else:
        checks.record("guidelines", "Author-guideline checks ran (needs a venue with recorded guidelines)", "Guidelines", report.UNCHECKED, detail="switched off (--disable-manuscript)")

    from . import ai_validate

    tasks = bar.run("AI checks", ai_validate.resolve, checks, venue, values, ai) if check_manuscript else []
    _clear_reference_flags(checks, ref_flags)
    bar.finish()

    from .requirements import any_format_initial_rule

    result = report.ValidationReport(venue=venue.slug, subfile=subfile_path, results=checks.results, ai_tasks=tasks)
    _set_scope(result, venue, values, files_only, notes)
    _record_inputs(result, venue, values, subfile_path)
    result.initial_submission_rule = any_format_initial_rule(venue.slug, values)
    if strict_style:
        result.strict_style = True
        result.promoted = promote_suggestions(result.results)
    if initial_submission:
        result.initial_submission = True
        result.downgraded = downgrade_errors(result.results)
    if ai is not None:
        result.ai = ai.description
        result.ai_error = ai.error
    errors = len(result.errors)
    logger.info(
        "Validated %s subfile: %d issue(s) (%d error(s), %d warning(s), %d suggestion(s))",
        venue.slug,
        len(result.issues()),
        errors,
        len(result.warnings),
        len(result.suggestions),
    )
    return result


# Files larger than this (a data repository's multi-GB uploads) are fingerprinted
# by size and modification time only: hashing tens of GB on every validate run
# would take minutes.
FINGERPRINT_HASH_MAX_BYTES = 256 * 1024 * 1024


def file_fingerprint(path: Path) -> dict:
    """``{path, size, modified, sha256}`` for ``path``, to tell later whether it changed.

    ``sha256`` is ``None`` for a file over :data:`FINGERPRINT_HASH_MAX_BYTES`;
    its size and modification time still identify the version.
    """
    import datetime

    path = Path(path).expanduser().resolve()
    stat = path.stat()
    sha256 = None
    if stat.st_size <= FINGERPRINT_HASH_MAX_BYTES:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        sha256 = digest.hexdigest()
    modified = datetime.datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds")
    return {"path": str(path), "size": stat.st_size, "modified": modified, "sha256": sha256}


def _record_inputs(result, venue: Venue, values: dict[str, str], subfile_path: str) -> None:
    """Stamp ``result`` with when it ran and a fingerprint of the .sub and each upload."""
    import datetime

    result.generated = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    candidates = ([Path(subfile_path)] if subfile_path else []) + list(_iter_upload_paths(venue, values))
    seen: set[str] = set()
    for path in candidates:
        try:
            info = file_fingerprint(path)
        except OSError:
            continue
        if info["path"] not in seen:
            seen.add(info["path"])
            result.inputs.append(info)


def _set_scope(result, venue: Venue, values: dict[str, str], files_only: bool, notes: Optional[list[str]]) -> None:
    """Record on ``result`` what was validated: a .sub, files for a venue, or files alone."""
    result.notes = list(notes or [])
    if not files_only and venue.form_is_partial:
        from .subfile import partial_form_note

        result.notes.append(partial_form_note(venue).replace("this file", "this .sub", 1))
    if venue.is_general:
        result.scope = "general"
    elif files_only:
        result.scope = "files"
    if result.scope:
        result.files = [str(p) for p in _iter_upload_paths(venue, values)]


# Checks that are not about format: an initial submission in any format still
# may not leak the authors' identity, hide prompts, cite fabricated work,
# plagiarize, list an AI tool as an author, leave out the supplement it cites,
# or report a trial or human/animal study without registration or ethics
# approval. --initial-submission leaves their errors and likely errors as they
# are; every other check is formatting, and its errors and likely errors (a
# modified template, say) become warnings.
NOT_FORMAT_CHECKS = (
    "integrity.",
    "guidelines.ai_policy",
    "ai.unverified_references",
    "citations.supplementary_attachments",
    "rigor.trial_registration",
    "ai.rigor.trial_registration",
    "ai.details.ethics",
)


def is_format_check(check_id: str) -> bool:
    return not check_id.startswith(NOT_FORMAT_CHECKS)


def downgrade_errors(results: list) -> int:
    """Turn the errors and likely errors of formatting checks into warnings, in place; return how many.

    Used by ``--initial-submission``: the venue lets the first submission be
    in any format, so its formatting rules do not apply yet. The checks in
    :data:`NOT_FORMAT_CHECKS` (integrity, ethics, a cited supplement) are left
    as they are.
    """
    from dataclasses import replace

    from . import report

    count = 0
    for result in results:
        if not is_format_check(result.id):
            continue
        serious = [i for i in result.issues if i.is_error or (i.is_likely_error and not i.unchecked)]
        if serious:
            count += len(serious)
            result.issues = [replace(i, level=WARNING) if i in serious else i for i in result.issues]
        if result.status in (report.FAILED, report.LIKELY_ERROR):
            result.status = report.WARNING
    return count


def promote_suggestions(results: list) -> int:
    """Turn every suggestion in ``results`` into a warning, in place; return how many.

    A suggestion check becomes a warning check. Used by ``--strict-style``.
    """
    from dataclasses import replace

    from . import report

    count = 0
    for result in results:
        if any(i.is_suggestion for i in result.issues):
            count += sum(1 for i in result.issues if i.is_suggestion)
            result.issues = [replace(i, level=WARNING) if i.is_suggestion else i for i in result.issues]
        if result.status == report.SUGGESTION:
            result.status = report.WARNING
    return count


def replace_unchecked(issue: Issue) -> Issue:
    from dataclasses import replace

    return replace(issue, unchecked=True)


def _named_upload_count(venue: Venue, values: dict[str, str]) -> int:
    """How many upload paths the values name, whether or not the files exist."""
    count = 0
    for field in venue.fields:
        raw = values.get(field.id, "")
        if field.type == "file" and raw.strip():
            count += 1
        elif field.type == "filelist":
            count += sum(1 for line in raw.splitlines() if line.split("|", 1)[0].strip())
    return count


def _total_size_check(venue: Venue, values: dict[str, str]) -> list[Issue]:
    if not venue.max_upload_mb:
        raise NotApplicable("the portal states no combined upload limit")
    named, found = _named_upload_count(venue, values), sum(1 for _ in _iter_upload_paths(venue, values))
    if not named:
        raise NotApplicable("no files attached")
    if not found:
        raise Unchecked("none of the named files could be found")
    issues = _upload_size_issues(venue, values)
    if found < named and not issues:
        issues = [unchecked("", f"{named - found} of the {named} named file(s) could not be found, so the combined size is incomplete")]
    return issues


def _biosample_attributes_issues(venue: Venue, values: dict[str, str], *, offline: bool = False) -> Outcome:
    """Hold an NCBI BioSample attributes file to its package's attribute definitions (see :mod:`paperpush.biosample`).

    ``offline`` uses only a cached copy of the package's definitions, never downloading one.
    """
    from . import biosample

    package = str(values.get("biosample_package") or "").strip()
    raw = str(values.get("biosample_attributes_file") or "").strip()
    if not package and not raw:
        raise NotApplicable("no new BioSamples (no biosample_package or biosample_attributes_file)")
    if not raw:
        return Outcome([Issue(ERROR, "biosample_attributes_file", f"is empty, but biosample_package is {package}: fill in its attributes template, one row per sample")], biosample.template_links(package))
    if not package:
        return Outcome([Issue(ERROR, "biosample_package", f"is empty: name the BioSample package whose template biosample_attributes_file follows ({biosample.PACKAGES_URL})")])
    path = Path(raw).expanduser()
    if not path.is_file():
        raise NotApplicable(f"biosample_attributes_file does not exist: {path} (reported under files.uploads)")
    samples = None
    metadata = Path(str(values.get("sra_metadata_file") or "").strip()).expanduser()
    if str(values.get("sra_metadata_file") or "").strip() and metadata.is_file():
        try:
            header, rows = biosample.read_table(metadata, "SRA_data" if metadata.suffix.lower() == ".xlsx" else "")
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            logger.debug("could not read %s for its sample names: %s", metadata, exc)
        else:
            if "sample_name" in header:
                samples = [row.get("sample_name", "") for row in rows if not row.get("biosample_accession")]
    try:
        issues, pkg = biosample.check_attributes(path, package, metadata_samples=samples, offline=offline)
    except (ValueError, UnicodeDecodeError) as exc:
        return Outcome([Issue(ERROR, "biosample_attributes_file", f"could not be read ({exc}); save it as tab-delimited text or .xlsx")], biosample.template_links(package))
    detail = f"{pkg.display_name if pkg else package}: {biosample.template_links(package)}"
    return Outcome(issues, detail)


def _field_checks(checks: Checks, venue: Venue, values: dict[str, str]) -> None:
    """The per-field checks, each recorded as its own check in the report."""
    from . import report

    buckets: dict[str, list[Issue]] = {key: [] for key in ("required", "options", "counts", "lengths", "urls", "uploads", "manuscript_length", "authors", "subfields")}
    applied: set[str] = {"required"}

    def check_field(field: Field) -> None:
        raw = values.get(field.id, "")
        present = bool(raw.strip())

        # A field is required either unconditionally (``required``) or when its
        # ``required_if`` target carries a value (e.g. funding_country is required
        # only once funding is given). A yes/no target is the exception: only an
        # affirmative triggers the requirement, since answering the question "no"
        # is itself a value but means the dependent fields do not apply (e.g.
        # Discrete Mathematics' repository fields under share_data).
        trigger_field = next((f for f in venue.fields if f.id == field.required_if), None) if field.required_if else None
        trigger_raw = values.get(field.required_if, "") if field.required_if else ""
        if trigger_field is not None and trigger_field.type == "boolean":
            triggered = _truthy_bool(trigger_raw)
        else:
            triggered = bool(trigger_raw.strip())
        required = field.required or triggered

        # Required fields must carry a value. A required confirmation boolean (a
        # consent checkbox, ``confirm: true``) must additionally be affirmative,
        # so an empty one asks to be set to yes rather than just "filled in". A
        # plain required yes/no question only needs an answer.
        if required and not present:
            if field.type == "boolean" and field.confirm:
                buckets["required"].append(Issue(ERROR, field.id, f"{field.label} must be confirmed (set to yes)"))
            elif field.type == "boolean":
                buckets["required"].append(Issue(ERROR, field.id, f"{field.label} must be answered (yes or no)"))
            elif field.required_if:
                trigger = trigger_field.label if trigger_field is not None else field.required_if
                when = "is yes" if trigger_field is not None and trigger_field.type == "boolean" else "is provided"
                buckets["required"].append(Issue(ERROR, field.id, f"{field.label} is required when {trigger} {when}"))
            else:
                buckets["required"].append(Issue(ERROR, field.id, f"{field.label} is required but empty"))
            return

        if not present:
            return

        # Option membership for the two option-bearing types. A ``choice`` holds
        # one value; a ``multichoice`` a comma-separated list, whose selection
        # count is bounded by the generic item-count check below.
        #
        # When ``options_recommended`` is set, the list is advisory: an off-list
        # value is allowed and only flagged as a SUGGESTION (e.g. Bioinformatics'
        # free Keywords box, where any typed term is accepted, or Discrete
        # Mathematics' research-data statement, whose dropdown has an "Other"
        # free-text entry). Otherwise the list is closed. A closed multichoice is
        # not modelled in pydantic, so the ERROR is raised here; a closed
        # ``choice`` is already a ``Literal`` in the schema pass and would only be
        # reported twice. A ``text`` field with options (arXiv's primary_category,
        # drawn from a vocabulary file) holds one value from a closed list too, and
        # a ``textarea`` with options (PLOS's classifications) one per line.
        # Options written "code (Label)" also accept the bare code.
        if field.options and field.type in ("choice", "multichoice", "text", "textarea"):
            applied.add("options")
            accepted = set(accepted_options(field))
            if field.type == "multichoice":
                chosen = _multichoice_items(field, raw)
            elif field.type == "textarea":
                chosen = [line.strip() for line in raw.splitlines()]
            else:
                chosen = [raw.strip()]
            for choice in chosen:
                if not choice or choice in accepted:
                    continue
                if field.options_recommended:
                    entered = "added as a custom keyword" if field.type == "multichoice" else "entered as custom text"
                    buckets["options"].append(
                        Issue(
                            SUGGESTION,
                            field.id,
                            f"{field.label}: '{choice}' is not in the recommended " f"list; it will be {entered}",
                        )
                    )
                elif field.type in ("multichoice", "text", "textarea"):
                    if field.options_file:
                        valid = f"run '{options_command(venue.slug, field.id)}' to list the valid options"
                    else:
                        valid = " | ".join(field.options)
                    buckets["options"].append(
                        Issue(
                            ERROR,
                            field.id,
                            f"{field.label}: '{choice}' is not a valid option " f"({valid})",
                        )
                    )

        # Inclusive item-count bounds on any multi-item field: a multichoice's
        # chosen options, or the lines of a filelist/authorlist/list-style
        # textarea (e.g. at least 4 recommended reviewers, at most N figures).
        if field.min_count is not None or field.max_count is not None:
            applied.add("counts")
            count = _count_items(field, raw)
            if field.min_count is not None and count < field.min_count:
                buckets["counts"].append(
                    Issue(
                        ERROR,
                        field.id,
                        f"{field.label}: provide at least {field.min_count} (got {count})",
                    )
                )
            if field.max_count is not None and count > field.max_count:
                buckets["counts"].append(
                    Issue(
                        ERROR,
                        field.id,
                        f"{field.label}: provide at most {field.max_count} (got {count})",
                    )
                )

        # Maximum word/character length on a text-bearing value (e.g. abstract).
        if field.word_count is not None or field.character_count is not None or field.min_character_count is not None:
            applied.add("lengths")
            buckets["lengths"].extend(_check_length(field, raw))

        # URL-format constraint on a text-bearing value (e.g. data availability).
        if field.require_url:
            applied.add("urls")
            buckets["urls"].extend(_check_url(field, raw))

        if field.type == "file":
            applied.add("uploads")
            buckets["uploads"].extend(_check_file_field(field, raw))
            length = _check_manuscript_length(field, raw, values)
            if any(limit is not None for limit in _manuscript_limits(field, values)):
                applied.add("manuscript_length")
            buckets["manuscript_length"].extend(length)

        if field.type == "filelist":
            applied.add("uploads")
            # Each line is 'path | ...'; only the first segment is the path.
            for line in (l.strip() for l in raw.splitlines()):
                if line:
                    path_part = line.split("|", 1)[0].strip()
                    buckets["uploads"].extend(_check_file_field(field, path_part))

        # A required confirmation (e.g. author consent, ``confirm: true``) must
        # read as yes. An informational yes/no question accepts either answer.
        # Skip the unparseable case, which the schema pass already flagged.
        if field.type == "boolean" and field.required and field.confirm and not _truthy_bool(raw) and _falsey_bool(raw):
            buckets["required"].append(Issue(ERROR, field.id, f"{field.label} must be confirmed (set to yes)"))

        if field.type == "authorlist":
            applied.add("authors")
            buckets["authors"].extend(_check_authors(field, raw))
        elif field.type == "textarea" and field.fields:
            # A pipe-delimited structured textarea (funding, suggested
            # reviewers, ...): enforce its required columns per line.
            applied.add("subfields")
            buckets["subfields"].extend(_check_subfields(field, raw))

    for field in venue.fields:
        try:
            check_field(field)
        except Exception as exc:  # noqa: BLE001 -- one bad value must not end the whole validation
            logger.warning("checking field %s failed: %s", field.id, exc)
            logger.debug("field %s traceback", field.id, exc_info=True)
            key = "uploads" if field.type in ("file", "filelist") else "required"
            applied.add(key)
            buckets[key].append(unchecked(field.id, f"{field.label} could not be checked ({type(exc).__name__}: {exc}); please report this"))

    form = "Submission form"
    titles = {
        "required": ("form.required", "Required fields are filled and confirmations given", form),
        "options": ("form.options", "Choices are valid options", form),
        "counts": ("form.counts", "Number of entries in list fields (keywords, authors, suggested reviewers, …) within the form's limits", form),
        "lengths": ("form.lengths", "Text within the form's word/character limits", form),
        "urls": ("form.urls", "Link fields hold http(s) URLs", form),
        "authors": ("form.authors", "Author list is complete (names, corresponding author, emails)", form),
        "subfields": ("form.subfields", "Structured entries (funding, reviewers, ...) are complete", form),
        "uploads": ("files.uploads", "Upload files exist and have accepted types and sizes", "Files"),
        "manuscript_length": ("files.manuscript_length", "Manuscript within the portal's word/page limits", "Files"),
    }
    for key, (check_id, title, category) in titles.items():
        if key in applied:
            checks.record(check_id, title, category, _status_for(buckets[key]), issues=buckets[key])
        else:
            checks.record(check_id, title, category, report.NOT_APPLICABLE)


def _author_name(author: dict) -> str:
    """A display name for one parsed author line.

    Most venues carry a single ``name`` column, but some split it into
    ``first_name``/``last_name`` (Nature's eJournalPress form has separate name
    boxes). This returns whichever the column set provides, so the author-list
    checks work regardless of which convention a venue declares.
    """
    if author.get("name"):
        return author["name"].strip()
    parts = [author.get("first_name", "").strip(), author.get("last_name", "").strip()]
    return " ".join(p for p in parts if p)


# Author columns covered by dedicated checks, so the generic per-column
# presence check below skips them: the name (handled by the
# name-or-OpenReview-ID check) and the ``corresponding`` flag (a yes/no marker
# whose empty value means "no", never "missing").
_AUTHOR_SPECIAL = {"name", "open_review_id", "corresponding"}


def _check_authors(field: Field, raw: str) -> list[Issue]:
    issues: list[Issue] = []
    authors = parse_authors(raw, field.fields)
    if not authors:
        issues.append(Issue(ERROR, field.id, "at least one author is required"))
        return issues
    specs = _subfield_specs(field.fields or DEFAULT_AUTHOR_FIELDS)
    # Most venues carry a "corresponding" (and "email") column, but some author
    # column sets do not -- AAAI 2027's OpenReview list is
    # ``open_review_id | name | email_suffixes | reciprocal_reviewer`` with no
    # corresponding author. Only apply the corresponding-author checks when the
    # column is actually present so those venues don't KeyError here.
    columns = [name for name, _ in specs]
    has_corresponding = "corresponding" in columns
    if has_corresponding:
        corresponding = [a for a in authors if a["corresponding"]]
        if len(corresponding) == 0:
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    "no corresponding author marked (set the last field to 'yes')",
                )
            )
        elif len(corresponding) > 1:
            names = ", ".join(_author_name(a) for a in corresponding)
            issues.append(
                Issue(
                    ERROR,
                    field.id,
                    f"{len(corresponding)} corresponding authors marked: {names} " "(mark exactly one)",
                )
            )
    # Columns required (unmarked, no ``?``) on every author line, minus the ones
    # with their own dedicated checks. When ``email`` is one of them, every
    # author needs an email; otherwise only the corresponding author does (the
    # historical rule), enforced in the fallback below.
    required_cols = [name for name, required in specs if required and name not in _AUTHOR_SPECIAL]
    email_required_all = "email" in required_cols
    for a in authors:
        # A name identifies the author, unless the column set offers an
        # OpenReview ID and this line supplies one instead.
        name_present = bool(_author_name(a)) or bool(a.get("open_review_id", "").strip())
        if not name_present:
            issues.append(Issue(ERROR, field.id, "an author line is missing a name"))
        who = _author_name(a) or "an author"
        # OpenReview venues (ICLR, AAAI): without an ID the portal finds the
        # author by a name search, which can match no profile or several.
        # Conflict lists are excluded -- a conflict with no profile is skipped.
        if "open_review_id" in columns and "author" in field.id.lower() and name_present and not a.get("open_review_id", "").strip():
            issues.append(Issue(WARNING, field.id, f"author '{who}' has no Open Review ID; every author needs an OpenReview profile, and without the ID the portal adds them by a name search that can match no profile or several (IDs look like ~Ada_Lovelace1)"))
        for col in required_cols:
            # A line with no name at all has been reported above, and an OpenReview ID stands in for a name.
            if col in ("first_name", "last_name") and (not _author_name(a) or a.get("open_review_id", "").strip()):
                continue
            if not str(a.get(col, "")).strip():
                issues.append(Issue(ERROR, field.id, f"author '{who}' is missing {col.replace('_', ' ')}"))
    if has_corresponding and not email_required_all and "email" in columns:
        for a in authors:
            if a["corresponding"] and not a.get("email"):
                issues.append(
                    Issue(
                        ERROR,
                        field.id,
                        f"corresponding author '{_author_name(a)}' has no email",
                    )
                )
    return issues


def _check_subfields(field: Field, raw: str) -> list[Issue]:
    """Presence check for the required columns of a pipe-delimited multi-item
    field (funding, suggested reviewers, ...).

    Each non-empty line is split on ``|`` into the columns named by
    ``field.fields``; a required (unmarked) column left blank is an error. This
    is the generic counterpart to :func:`_check_authors`, used for every
    structured field except ``authorlist`` (which has its own richer, author-
    specific checks). Only columns before the first optional-or-missing one
    matter to the portal, but we report each required column independently so
    the message names exactly what is missing.
    """
    specs = _subfield_specs(field.fields or [])
    required = [(pos, name) for pos, (name, req) in enumerate(specs) if req]
    if not required:
        return []
    issues: list[Issue] = []
    line_no = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        line_no += 1
        cells = [c.strip() for c in line.split("|")]
        for pos, name in required:
            value = cells[pos] if pos < len(cells) else ""
            if not value:
                issues.append(Issue(ERROR, field.id, f"{field.label}: line {line_no} is missing {name.replace('_', ' ')}"))
    return issues
