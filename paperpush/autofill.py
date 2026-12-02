"""Populate a ``.sub`` file from values extracted from a manuscript directory.

This module is the deterministic core shared by both autofill front-ends: the
``paperpush autofill`` command (which extracts values with an LLM API --
Anthropic, OpenAI, or Google) and the Claude Code skill (where Claude reads the files and supplies the
values). Neither front-end writes the ``.sub`` itself; both hand a set of
proposed ``{field id -> value}`` extractions to :func:`autofill`, which decides
what may be written and writes it surgically through the same
:mod:`paperpush.subfile` helpers a hand edit would use.

Two gates protect the file from a careless or over-reaching extractor:

* **Role gate.** Every field has an autofill *role* (``extract``, ``classify``,
  ``filemap``, or ``never``; see :func:`effective_role`). A ``never`` field --
  licenses, consent attestations, workflow flags -- is left at its template
  default and reported, never written. This is the single most important
  safety rule and it lives here in Python, not in any prompt.
* **Confidence gate.** Each proposal carries a confidence (``high`` / ``medium``
  / ``low``). Anything below ``min_confidence`` is skipped. A written value that
  is a ``classify`` field, or is below ``high`` confidence, is flagged for the
  author to review rather than presented as settled.

Re-running autofill on a ``.sub`` that is already filled (for example after the
manuscript changed) is an *update*: a proposal that matches what the file
already says is reported as unchanged and not rewritten, and every value that
replaces an earlier one carries that earlier value so the front-ends can show
the change. With ``keep_existing`` the file's existing values win outright: only
fields that are blank or still at their template default are written, and each
differing proposal is reported as kept rather than applied.

Every written field is run back through the form checks of
:func:`paperpush.validate.validate` (required fields, allowed options, file
existence, the author list) so an autofilled file carries the same form
guarantees as one filled in by hand. The manuscript, network, and
file-content checks are left to ``paperpush validate``, which runs next in
every flow that fills a ``.sub``: running them here would repeat them, make
network requests the user did not ask for, and present a partial pass (no AI
checks, no report) as if it were a validation.

The API extraction engine (``paperpush autofill --engine api``) lives in the
"API extraction engine" section at the bottom of this module: it reads the
manuscript files and asks an LLM API (Anthropic, OpenAI, or Google) to propose
values, returning the same :class:`Extraction` the manual engine produces so both
flow through the identical gates above. Each provider's SDK is an optional
dependency, imported lazily, so the deterministic core works without any of them.
"""

from __future__ import annotations

from collections.abc import Sequence

import base64
import json
import logging
import os
from dataclasses import dataclass
from dataclasses import field as _dc_field
from pathlib import Path

from .database import Field, Venue
from .subfile import _MULTILINE_TYPES, _format_default, is_attestation, parse, relativize_value, replace_block, replace_scalar, resolve_paths, resolve_relative_path
from .validate import Issue, _truthy_bool, validate

logger = logging.getLogger(__name__)

# Autofill roles. A field's role is read from its ``autofill`` attribute, or
# inferred from its ``type`` when that is blank (see :func:`effective_role`).
EXTRACT = "extract"
CLASSIFY = "classify"
FILEMAP = "filemap"
NEVER = "never"
_ROLES = {EXTRACT, CLASSIFY, FILEMAP, NEVER}

# Fallback role per field type when a field declares no explicit ``autofill``.
_ROLE_BY_TYPE = {
    "file": FILEMAP,
    "filelist": FILEMAP,
    "choice": CLASSIFY,
    "multichoice": CLASSIFY,
    "boolean": NEVER,
}

# Confidence levels, ordered low -> high.
_CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}
DEFAULT_CONFIDENCE = "medium"

# What autofill re-checks after writing: the form only (required fields,
# options, file existence, authors). Everything that reads the uploaded files or
# goes online is ``paperpush validate``'s job.
FORM_CHECKS_ONLY = dict(
    check_manuscript=False,
    check_sensitive=False,
    check_links=False,
    check_references=False,
    check_anonymous=False,
    check_hidden_text=False,
    check_openreview=False,
    network=False,
)

# What happened to each field, for the summary the front-ends print.
FILLED = "filled"  # written, high confidence, not a judgment call
REVIEW = "review"  # written but the author should confirm it
SKIPPED_POLICY = "skipped_policy"  # a ``never`` field; left at its default
SKIPPED_LOW = "skipped_low"  # below the confidence threshold; not written
SKIPPED_EMPTY = "skipped_empty"  # proposal had no value to write
UNKNOWN = "unknown"  # not a field in this venue's template
ATTESTED = "attested"  # a required confirmation set to yes by --confirm-attestations
ATTESTATION_KEPT = "attestation_kept"  # a confirmation the author answered otherwise; left as is
UNCHANGED = "unchanged"  # the .sub already holds the proposed (non-default) value; nothing written
KEPT = "kept"  # --keep-existing: the .sub already holds a different value; left as is


def effective_role(field: Field) -> str:
    """Return the autofill role for ``field``.

    Uses the field's explicit ``autofill`` value when set and recognized,
    otherwise infers a role from its ``type`` (files map, choices classify,
    booleans are never touched, everything else is extracted).
    """
    if field.autofill in _ROLES:
        return field.autofill
    if field.autofill:
        logger.warning("Field %r has unknown autofill role %r; inferring from " "type %r", field.id, field.autofill, field.type)
    return _ROLE_BY_TYPE.get(field.type, EXTRACT)


def field_schema(venue: Venue) -> list[dict]:
    """Return each field's id, role, and constraints as plain dicts.

    This is the authoritative description an extractor (the API engine or the
    Claude skill) needs to know what to fill and how: which fields to extract
    versus classify versus map to files versus leave alone, plus the closed
    option sets and accepted file types. Built straight from the venue
    definition so the roles never drift from ``submission_forms.json``.
    """
    out: list[dict] = []
    for f in venue.fields:
        out.append(
            {
                "id": f.id,
                "label": f.label,
                "type": f.type,
                "role": effective_role(f),
                "required": f.required,
                "help": f.help,
                "options": f.options,
                "type_options": f.type_options,
                "accept": f.accept,
                "min_count": f.min_count,
                "max_count": f.max_count,
                "word_count": f.word_count,
                "character_count": f.character_count,
                "min_character_count": f.min_character_count,
            }
        )
    return out


@dataclass(frozen=True)
class Proposal:
    """One extracted value an engine proposes for a field."""

    id: str
    value: str
    confidence: str = DEFAULT_CONFIDENCE
    source: str = ""


@dataclass(frozen=True)
class Extraction:
    """The full set of proposals an engine produced for a manuscript."""

    fields: list[Proposal] = _dc_field(default_factory=list)
    # Fields the engine deliberately left for the author, with a reason.
    unfilled: list[tuple[str, str]] = _dc_field(default_factory=list)


@dataclass(frozen=True)
class Outcome:
    """What :func:`autofill` decided to do with one field."""

    id: str
    label: str
    action: str  # one of FILLED / REVIEW / SKIPPED_* / UNKNOWN
    value: str = ""
    confidence: str = ""
    source: str = ""
    note: str = ""
    # The value the .sub held before this run, when it held one other than the
    # template default (set on written, unchanged, and kept outcomes).
    previous: str = ""


@dataclass(frozen=True)
class AutofillResult:
    """The rewritten ``.sub`` text plus a record of every decision."""

    text: str
    outcomes: list[Outcome]
    issues: list[Issue]

    def _by_action(self, *actions: str) -> list[Outcome]:
        wanted = set(actions)
        return [o for o in self.outcomes if o.action in wanted]

    @property
    def filled(self) -> list[Outcome]:
        return self._by_action(FILLED)

    @property
    def review(self) -> list[Outcome]:
        return self._by_action(REVIEW)

    @property
    def skipped(self) -> list[Outcome]:
        return self._by_action(SKIPPED_POLICY, SKIPPED_LOW, SKIPPED_EMPTY, UNKNOWN)

    @property
    def unchanged(self) -> list[Outcome]:
        """Fields whose proposed value the .sub already held; not rewritten."""
        return self._by_action(UNCHANGED)

    @property
    def kept(self) -> list[Outcome]:
        """Fields --keep-existing left at the value the .sub already held."""
        return self._by_action(KEPT)

    @property
    def changed(self) -> list[Outcome]:
        """Written fields that replaced an earlier (non-default) value."""
        return [o for o in self._by_action(FILLED, REVIEW) if o.previous]

    @property
    def attested(self) -> list[Outcome]:
        """Required confirmations that --confirm-attestations set (or found) to yes."""
        return self._by_action(ATTESTED)

    @property
    def attestations_kept(self) -> list[Outcome]:
        """Required confirmations --confirm-attestations left alone because the author answered otherwise."""
        return self._by_action(ATTESTATION_KEPT)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.is_error]

    @property
    def likely_errors(self) -> list[Issue]:
        return [i for i in self.issues if i.is_likely_error and not i.unchecked]

    @property
    def similarities(self) -> list[Issue]:
        return [i for i in self.issues if i.is_similarity and not i.unchecked]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if not i.is_error and not i.is_suggestion and not ((i.is_likely_error or i.is_similarity) and not i.unchecked)]

    @property
    def suggestions(self) -> list[Issue]:
        return [i for i in self.issues if i.is_suggestion]


def parse_extraction(data: dict) -> Extraction:
    """Build an :class:`Extraction` from the shared JSON schema.

    The schema is::

        {"fields":   [{"id", "value", "confidence"?, "source"?}, ...],
         "unfilled": [{"id", "reason"?}, ...]}

    Both front-ends emit this shape, so the same loader serves the API engine
    and the skill's ``--values`` file.
    """
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object with 'fields' and 'unfilled' lists, got {type(data).__name__}")
    unknown = sorted(set(data) - {"fields", "unfilled"})
    if unknown:
        hint = ' (put each value in \'fields\' as {"id": ..., "value": ...})' if "fields" not in data else ""
        raise ValueError(f"unexpected top-level key(s) {', '.join(map(repr, unknown[:5]))}; the values file holds only 'fields' and 'unfilled'{hint}")
    for key in ("fields", "unfilled"):
        if not isinstance(data.get(key) or [], list) or any(not isinstance(item, dict) or "id" not in item for item in data.get(key) or []):
            raise ValueError(f"'{key}' must be a list of objects, each with an 'id'")
    proposals: list[Proposal] = []
    for item in data.get("fields", []) or []:
        proposals.append(
            Proposal(
                id=str(item["id"]),
                value="" if item.get("value") is None else str(item.get("value")),
                confidence=str(item.get("confidence") or DEFAULT_CONFIDENCE).lower(),
                source=str(item.get("source") or ""),
            )
        )
    unfilled = [(str(u["id"]), str(u.get("reason") or "")) for u in (data.get("unfilled", []) or [])]
    return Extraction(fields=proposals, unfilled=unfilled)


def _resolve_one_path(path_str: str, search_dirs: list[Path]) -> str:
    """Point a single file path at the file the engine meant.

    If the path as given does not exist but the same name does inside one of
    ``search_dirs`` (tried in order), rewrite it to that location. Otherwise
    the value is left untouched for validation to flag. Relative paths left
    in the ``.sub`` are later resolved by :func:`paperpush.subfile.load`
    against the ``.sub`` file's folder first, then the working directory.
    """
    path_str = path_str.strip()
    if not path_str or not search_dirs:
        return path_str

    def exists(p: Path) -> bool:
        try:
            return p.expanduser().exists()
        except OSError:  # a name too long, or otherwise not a path
            return False

    if exists(Path(path_str)):
        return path_str
    for base in search_dirs:
        candidate = base / path_str
        if exists(candidate):
            return str(candidate)
    # Also try just the basename, in case the engine quoted a longer path.
    for base in search_dirs:
        candidate = base / Path(path_str).name
        if exists(candidate):
            return str(candidate)
    return path_str


_MAIN_DOCUMENT_SUFFIXES = (".pdf", ".docx", ".tex", ".doc", ".odt", ".rtf", ".md")


def _pick_single_file(field: Field, value: str) -> str:
    """One path for a single-file field the engine gave several paths for.

    Keeps the first path whose type the field accepts, preferring a main
    document (PDF, Word, LaTeX) over figures and bibliographies; the rest are
    dropped with a warning instead of being written as one long "path".
    """
    lines = [line.split("|")[0].strip() for line in value.splitlines() if line.strip()]
    if len(lines) <= 1:
        return value
    accept = [a.lower() for a in (field.accept or [])] if isinstance(field.accept, (list, tuple)) else [a.strip().lower() for a in str(field.accept or "").split(",") if a.strip()]
    ok = [p for p in lines if not accept or Path(p).suffix.lower() in accept]
    docs = [p for p in ok if Path(p).suffix.lower() in _MAIN_DOCUMENT_SUFFIXES]
    chosen = (docs or ok or lines)[0]
    logger.warning("%s takes one file but %d were proposed; kept %s", field.id, len(lines), chosen)
    return chosen


def _resolve_filemap(field: Field, value: str, search_dirs: list[Path]) -> str:
    """Resolve the file path(s) in a ``filemap`` field's value.

    For a ``file`` field the whole value is a path. For a ``filelist`` each
    non-blank line is ``path | extra | ...``; only the leading path segment is
    resolved, the remaining ``| ...`` columns (label, type, link text) are
    preserved as written.
    """
    if field.type == "file":
        return _resolve_one_path(_pick_single_file(field, value), search_dirs)

    out_lines: list[str] = []
    for line in value.splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        parts[0] = _resolve_one_path(parts[0], search_dirs)
        out_lines.append(" | ".join(parts) if len(parts) > 1 else parts[0])
    return "\n".join(out_lines)


def attestation_fields(venue: Venue) -> list[Field]:
    """The venue's attestations: required yes/no confirmations whose only acceptable answer is yes.

    These are the boolean fields marked ``confirm: true`` and required in
    ``submission_forms.json`` (author consent, terms of submission, a code of
    ethics). A required yes/no *question*, where either answer is valid, is not
    one of them.
    """
    return [f for f in venue.fields if is_attestation(f)]


def _confirm_attestations(text: str, venue: Venue) -> tuple[str, list[Outcome]]:
    """Set each blank attestation to yes; report the ones already answered."""
    values = parse(text).values
    outcomes: list[Outcome] = []
    for field in attestation_fields(venue):
        raw = values.get(field.id, "").strip()
        if not raw:
            text = _write_field(text, field, "yes")
            outcomes.append(Outcome(field.id, field.label, ATTESTED, value="yes", source="--confirm-attestations", note="set to yes"))
        elif _truthy_bool(raw):
            outcomes.append(Outcome(field.id, field.label, ATTESTED, value=raw, source="--confirm-attestations", note="already yes"))
        else:
            outcomes.append(Outcome(field.id, field.label, ATTESTATION_KEPT, value=raw, source="--confirm-attestations", note=f"answered {raw!r} in the .sub -- left as written; the venue requires yes to submit"))
    return text, outcomes


def _normalize(value: str) -> str:
    """Compare values the way the .sub stores them: per line, ignoring indentation and blank lines."""
    return "\n".join(line.strip() for line in value.strip().splitlines() if line.strip())


def _existing_value(values: dict[str, str], field: Field) -> str:
    """The value ``field`` holds in the .sub, or "" when it is blank or still the template default."""
    raw = _normalize(values.get(field.id, ""))
    if not raw or raw == _normalize(_format_default(field)):
        return ""
    return raw


def _same_files(previous: str, value: str, field: Field, sub_dir: str | Path) -> bool:
    """Whether ``previous`` (as the .sub holds it) names the same files as ``value``, in another form."""
    base = Path(sub_dir).expanduser().resolve()
    lines = []
    for line in previous.splitlines():
        head, sep, rest = line.partition("|")
        lines.append(resolve_relative_path(head, base) + (" " + sep + rest if sep else ""))
    return _normalize(relativize_value(field.type, "\n".join(lines), sub_dir)) == _normalize(value)


def _write_field(text: str, field: Field, value: str) -> str:
    """Write ``value`` into ``field`` using the right surgical helper."""
    if field.type in _MULTILINE_TYPES:
        return replace_block(text, field.id, value)
    return replace_scalar(text, field.id, value)


def autofill(
    text: str,
    venue: Venue,
    extraction: Extraction,
    manuscript_dir: str | Path | Sequence[str | Path] | None = None,
    min_confidence: str = "low",
    confirm_attestations: bool = False,
    keep_existing: bool = False,
    sub_dir: str | Path | None = None,
) -> AutofillResult:
    """Apply ``extraction`` to the ``.sub`` ``text`` for ``venue``.

    Returns an :class:`AutofillResult` holding the rewritten text and an
    :class:`Outcome` for every proposed field. The original ``text`` is never
    mutated; fields that are skipped keep whatever value they already carried
    (typically the template default).

    ``min_confidence`` is the floor below which a proposal is not written at all
    (``"low"`` writes everything proposed; ``"high"`` writes only sure things).
    ``manuscript_dir`` is used to resolve relative file paths in ``filemap``
    fields against the directory the files actually live in. It may be a
    single directory or a sequence of them, searched in order.

    ``confirm_attestations`` sets every attestation (see :func:`attestation_fields`)
    that is blank to ``yes``. It is the author's opt-in (``paperpush autofill
    --confirm-attestations``) and is never applied to an extraction on its own:
    an agent passes it only when the user asked for it. A confirmation the
    author already answered with something other than yes is left as written
    and reported, never overwritten.

    A proposal equal to the value the file already holds is reported as
    ``UNCHANGED`` and not rewritten. ``keep_existing`` also leaves every field
    that already holds a value (other than its template default) as it is,
    reporting the differing proposal as ``KEPT``: use it to update a ``.sub``
    the author has edited by hand without losing those edits.

    ``sub_dir`` is the folder the ``.sub`` is written to. With it, every file
    path written is stored relative to that folder when the file is inside it
    (absolute otherwise), so the ``.sub`` survives being moved, copied, or
    shared; a path already in the file that names the same file in the other
    form counts as unchanged and is rewritten in the relative form. Without
    it, paths are written as resolved.
    """
    by_id = {f.id: f for f in venue.fields}
    floor = _CONFIDENCE_ORDER.get(min_confidence.lower(), 0)
    if manuscript_dir is None:
        search_dirs: list[Path] = []
    elif isinstance(manuscript_dir, (str, Path)):
        search_dirs = [Path(manuscript_dir).expanduser()]
    else:
        search_dirs = [Path(d).expanduser() for d in manuscript_dir]

    result = text
    outcomes: list[Outcome] = []
    current = parse(text).values

    for prop in extraction.fields:
        field = by_id.get(prop.id)
        if field is None:
            outcomes.append(Outcome(prop.id, prop.id, UNKNOWN, value=prop.value, confidence=prop.confidence, source=prop.source, note=f"not a field in the {venue.slug} template"))
            continue

        role = effective_role(field)
        if role == NEVER:
            outcomes.append(Outcome(field.id, field.label, SKIPPED_POLICY, source=prop.source, note="policy/consent field -- left at its default for you to set"))
            continue

        confidence = prop.confidence if prop.confidence in _CONFIDENCE_ORDER else DEFAULT_CONFIDENCE

        value = prop.value
        if role == FILEMAP:
            value = _resolve_filemap(field, value, search_dirs)
            if sub_dir is not None:
                value = relativize_value(field.type, value, sub_dir)

        if not value.strip():
            outcomes.append(Outcome(field.id, field.label, SKIPPED_EMPTY, confidence=confidence, source=prop.source, note="no value to write"))
            continue

        if _CONFIDENCE_ORDER[confidence] < floor:
            outcomes.append(Outcome(field.id, field.label, SKIPPED_LOW, value=value, confidence=confidence, source=prop.source, note=f"{confidence} confidence is below the {min_confidence} " "threshold"))
            continue

        previous = _existing_value(current, field)
        if previous and role == FILEMAP and sub_dir is not None and previous != _normalize(value) and _same_files(previous, value, field, sub_dir):
            # The same file(s), written in the other form: store the relative form.
            result = _write_field(result, field, value)
            outcomes.append(Outcome(field.id, field.label, UNCHANGED, value=value, confidence=confidence, source=prop.source, note="already in the .sub (path now stored relative to the .sub)", previous=previous))
            continue
        if previous and _normalize(value) == previous:
            outcomes.append(Outcome(field.id, field.label, UNCHANGED, value=value, confidence=confidence, source=prop.source, note="already in the .sub", previous=previous))
            continue
        if keep_existing and previous:
            outcomes.append(Outcome(field.id, field.label, KEPT, value=value, confidence=confidence, source=prop.source, note="the .sub already has a value -- kept it (--keep-existing)", previous=previous))
            continue

        result = _write_field(result, field, value)

        needs_review = role == CLASSIFY or confidence != "high"
        if role == CLASSIFY:
            note = "classified from the manuscript -- confirm it is correct"
        elif confidence != "high":
            note = f"{confidence} confidence -- please verify"
        else:
            note = ""
        outcomes.append(Outcome(field.id, field.label, REVIEW if needs_review else FILLED, value=value, confidence=confidence, source=prop.source, note=note, previous=previous))

    if confirm_attestations:
        result, attest_outcomes = _confirm_attestations(result, venue)
        outcomes.extend(attest_outcomes)

    parsed = parse(result)
    if sub_dir is not None:
        # Relative paths in the .sub are relative to its folder, not the working directory.
        parsed = resolve_paths(parsed, sub_dir)
    issues = validate(parsed, venue, **FORM_CHECKS_ONLY)
    logger.info("autofill %s: %d filled, %d to review, %d unchanged, %d kept, %d skipped, %d " "validation issue(s)", venue.slug, sum(1 for o in outcomes if o.action == FILLED), sum(1 for o in outcomes if o.action == REVIEW), sum(1 for o in outcomes if o.action == UNCHANGED), sum(1 for o in outcomes if o.action == KEPT), sum(1 for o in outcomes if o.action.startswith("skipped") or o.action == UNKNOWN), len(issues))
    return AutofillResult(text=result, outcomes=outcomes, issues=issues)


# ---------------------------------------------------------------------------
# API extraction engine (``paperpush autofill --engine api``)
#
# The second autofill front-end (the Claude Code skill is the first): it reads
# the manuscript files and asks an LLM API -- Anthropic, OpenAI, or Google -- to
# propose field values, returning the same ``Extraction`` the manual engine
# produces so both flow through the deterministic gates above. Every provider
# gets the same prompt and the same JSON schema; only the request/response
# plumbing differs. Each SDK is an optional dependency
# (``pip install paperpush[ai-<provider>]``, or ``paperpush[ai]``
# for all three), imported lazily below.
# ---------------------------------------------------------------------------


PROVIDERS = ("anthropic", "openai", "google")

# Default model per provider; ``--model`` overrides it.
DEFAULT_MODELS = {
    "anthropic": "claude-opus-5-5",
    "openai": "gpt-6-astra",
    "google": "gemini-3.8-flash",
}
DEFAULT_MODEL = DEFAULT_MODELS["anthropic"]

# Environment variables each provider's SDK reads its key from. With no
# explicit provider, :func:`detect_provider` picks the first provider (in
# ``PROVIDERS`` order) that has one of these set.
API_KEY_ENV = {
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}

# The PyPI package each provider's SDK comes from (for install hints).
_SDK_PACKAGES = {"anthropic": "anthropic", "openai": "openai", "google": "google-genai"}


class AutofillApiError(RuntimeError):
    """A problem preparing or running the API extraction (not a model refusal)."""


@dataclass(frozen=True)
class DocumentInput:
    """One manuscript document to show the model, with a role label."""

    label: str  # e.g. "manuscript", "title_page", "supplement"
    path: Path


def _docx_text(path: Path) -> str:
    """Extract visible paragraph text from a ``.docx``, raising on failure.

    Delegates to the standard-library extractor in :mod:`paperpush.manuscript`
    (the single implementation, which also handles tabs and XML entities) and
    turns its ``None`` failure into an :class:`AutofillApiError` so the API engine
    surfaces an unreadable document instead of sending the model empty text.
    """
    from .manuscript import docx_to_text

    text = docx_to_text(path)
    if text is None:
        raise AutofillApiError(f"could not read {path.name}")
    return text.strip()


def _read_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        return _docx_text(path)
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise AutofillApiError(f"could not read {path.name}: {exc}") from exc


# Raster formats sent to the model as images (``paperpush validate --ai``
# shows it the figures). Anything the providers do not take natively (TIFF,
# BMP) or that is too large is converted to a PNG at most IMAGE_MAX_PX on a side.
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
_NATIVE_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
IMAGE_MAX_PX = 2000
_IMAGE_MAX_BYTES = 4_500_000


def _image_data(path: Path) -> tuple[str, str]:
    """``(media type, base64 data)`` for an image, converted and shrunk as needed."""
    import io

    from PIL import Image

    raw = path.read_bytes()
    media = _NATIVE_IMAGE_TYPES.get(path.suffix.lower())
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if media and len(raw) <= _IMAGE_MAX_BYTES and max(img.size) <= IMAGE_MAX_PX:
                return media, base64.standard_b64encode(raw).decode("ascii")
            img = img.convert("RGB") if img.mode not in ("RGB", "L") else img.copy()
            img.thumbnail((IMAGE_MAX_PX, IMAGE_MAX_PX))
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
    except Exception as exc:  # noqa: BLE001 -- any unreadable image
        raise AutofillApiError(f"could not read the image {path.name}: {exc}") from exc
    return "image/png", base64.standard_b64encode(out.getvalue()).decode("ascii")


def _read_documents(documents: list[DocumentInput]) -> list[tuple[DocumentInput, str, str]]:
    """Read each document once, as ``(doc, kind, data)``.

    A PDF comes back as ``kind="pdf"`` with base64 ``data`` (every provider reads
    PDFs natively); a raster image as ``kind="image"`` with ``data`` of
    ``"<media type>;<base64>"``; any other format is extracted to text and
    comes back as ``kind="text"`` with a labelled header, ready to send as a
    text block.
    """
    read: list[tuple[DocumentInput, str, str]] = []
    for doc in documents:
        if not doc.path.is_file():
            raise AutofillApiError(f"{doc.label} file not found: {doc.path}")
        if doc.path.suffix.lower() == ".pdf":
            data = base64.standard_b64encode(doc.path.read_bytes()).decode("ascii")
            read.append((doc, "pdf", data))
        elif doc.path.suffix.lower() in IMAGE_SUFFIXES:
            media, data = _image_data(doc.path)
            read.append((doc, "image", f"{media};{data}"))
        else:
            read.append((doc, "text", f"=== {doc.label} ({doc.path.name}) ===\n{_read_text(doc.path)}"))
    return read


def _document_blocks(documents: list[DocumentInput]) -> list[dict]:
    """Build the Anthropic user-content blocks for the manuscript documents.

    PDFs become base64 ``document`` blocks; other formats are extracted to text
    and wrapped in a labelled text block.
    """
    blocks: list[dict] = []
    for doc, kind, data in _read_documents(documents):
        if kind == "pdf":
            blocks.append(
                {
                    "type": "document",
                    "title": f"{doc.label}: {doc.path.name}",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": data,
                    },
                }
            )
        elif kind == "image":
            media, b64 = data.split(";", 1)
            blocks.append({"type": "text", "text": f"=== {doc.label} ({doc.path.name}) ==="})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}})
        else:
            blocks.append({"type": "text", "text": data})
    return blocks


def _openai_content(documents: list[DocumentInput], instructions: str) -> list[dict]:
    """The OpenAI Responses API user content: ``input_file`` PDFs, then text."""
    content: list[dict] = []
    for doc, kind, data in _read_documents(documents):
        if kind == "pdf":
            content.append({"type": "input_file", "filename": doc.path.name, "file_data": f"data:application/pdf;base64,{data}"})
        elif kind == "image":
            media, b64 = data.split(";", 1)
            content.append({"type": "input_text", "text": f"=== {doc.label} ({doc.path.name}) ==="})
            content.append({"type": "input_image", "image_url": f"data:{media};base64,{b64}"})
        else:
            content.append({"type": "input_text", "text": data})
    content.append({"type": "input_text", "text": instructions})
    return content


def _google_content(documents: list[DocumentInput], instructions: str) -> list[dict]:
    """The Gemini Interactions API input: ``document`` PDFs, then text."""
    content: list[dict] = []
    for doc, kind, data in _read_documents(documents):
        if kind == "pdf":
            content.append({"type": "text", "text": f"=== {doc.label} ({doc.path.name}) ==="})
            content.append({"type": "document", "data": data, "mime_type": "application/pdf"})
        elif kind == "image":
            media, b64 = data.split(";", 1)
            content.append({"type": "text", "text": f"=== {doc.label} ({doc.path.name}) ==="})
            content.append({"type": "image", "data": b64, "mime_type": media})
        else:
            content.append({"type": "text", "text": data})
    content.append({"type": "text", "text": instructions})
    return content


def _extraction_schema(field_ids: list[str]) -> dict:
    """JSON schema forcing the model's output into the shared extraction shape."""
    return {
        "type": "object",
        "properties": {
            "fields": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "enum": field_ids},
                        "value": {"type": "string"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "source": {"type": "string"},
                    },
                    "required": ["id", "value", "confidence", "source"],
                    "additionalProperties": False,
                },
            },
            "unfilled": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "enum": field_ids},
                        "reason": {"type": "string"},
                    },
                    "required": ["id", "reason"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["fields", "unfilled"],
        "additionalProperties": False,
    }


def _field_brief(venue: Venue) -> tuple[list[dict], list[str]]:
    """The requested (non-``never``) fields as a brief, plus their ids."""
    brief: list[dict] = []
    for f in field_schema(venue):
        if f["role"] == NEVER:
            continue
        entry = {k: f[k] for k in ("id", "label", "type", "role", "required", "help")}
        if f["options"]:
            entry["options"] = f["options"]
        if f["type_options"]:
            entry["file_types"] = f["type_options"]
        if f["accept"]:
            entry["accepts"] = f["accept"]
        for key in ("min_count", "max_count", "word_count", "character_count", "min_character_count"):
            if f.get(key) is not None:
                entry[key] = f[key]
        brief.append(entry)
    return brief, [e["id"] for e in brief]


_SYSTEM = "You prepare academic venue submissions. Read the attached manuscript " "documents and propose values for the listed submission fields. Rules: " "(1) Extract values that appear in the text verbatim where possible. " "(2) For a 'classify' field, choose exactly one of its options. " "(3) For a 'filemap' field, assign one or more file paths from the directory " "listing, given relative to the manuscript directory; one per line, using " "the column format described in the field's help. " "(4) Never invent emails, ORCID iDs, DOIs, funders, or licenses that are not " "present in the documents -- leave a subfield blank instead. " "(5) Set confidence honestly: 'high' only for verbatim copies or unambiguous " "file matches, 'medium' for inference or classification, 'low' for guesses. " "(6) Put any field you cannot fill in 'unfilled' with a brief reason. " "Authors go one per line in the exact pipe-delimited column format the " "authors field's help gives -- usually " "'Name | email | affiliation | ORCID | corresponding' with exactly one " "corresponding author marked 'yes', but some venues order the columns " "differently or take the name alone; follow the help, not this example."


def _instructions(venue: Venue, file_listing: list[str]) -> tuple[str, dict]:
    """The task text that follows the documents, plus the output JSON schema."""
    brief, field_ids = _field_brief(venue)
    instructions = f"Target venue: {venue.full_name or venue.name} " f"(slug: {venue.slug}).\n\n" "Files available in the manuscript directory (use these relative paths " "for 'filemap' fields):\n" + "\n".join(f"  {p}" for p in file_listing) + "\n\nFields to fill (JSON):\n" + json.dumps(brief, indent=2) + "\n\nReturn the extraction now."
    return instructions, _extraction_schema(field_ids)


def detect_provider() -> str | None:
    """The first provider (in ``PROVIDERS`` order) whose API key is set, if any."""
    for provider in PROVIDERS:
        if any(os.environ.get(var) for var in API_KEY_ENV[provider]):
            return provider
    return None


def guess_provider(api_key: str) -> str | None:
    """The provider an API key belongs to, from its prefix, or None if it is not recognisable."""
    key = api_key.strip()
    if key.startswith("sk-ant-"):
        return "anthropic"
    if key.startswith("AIza"):
        return "google"
    if key.startswith("sk-"):
        return "openai"
    return None


def resolve_provider(provider: str | None, alternative: str = "use '--engine manual' with the Claude skill", api_key: str | None = None) -> str:
    """The provider to call: ``provider`` checked, or the first with an API key set.

    With ``api_key`` (a key handed over directly, as the website does, instead
    of read from the environment) the provider is ``provider`` or the one the
    key's prefix names.

    Raises :class:`AutofillApiError` naming the environment variables to set
    (and ``alternative``, the way to go on without a key) when none is usable.
    """
    if api_key:
        provider = provider or guess_provider(api_key)
        if provider is None:
            raise AutofillApiError(f"cannot tell which provider this API key is for; choose one of {', '.join(PROVIDERS)}.")
        if provider not in PROVIDERS:
            raise AutofillApiError(f"unknown provider {provider!r}; choose from {', '.join(PROVIDERS)}.")
        return provider
    if provider is None:
        provider = detect_provider()
        if provider is None:
            names = ", ".join(v for p in PROVIDERS for v in API_KEY_ENV[p])
            raise AutofillApiError(f"no API key found; set one of {names} (or {alternative}).")
    elif provider not in PROVIDERS:
        raise AutofillApiError(f"unknown provider {provider!r}; choose from {', '.join(PROVIDERS)}.")
    elif not any(os.environ.get(var) for var in API_KEY_ENV[provider]):
        raise AutofillApiError(f"no API key found for {provider}; set {' or '.join(API_KEY_ENV[provider])} (or {alternative}).")
    return provider


def _missing_sdk(provider: str) -> AutofillApiError:
    return AutofillApiError(f"the 'api' engine with --provider {provider} needs the {_SDK_PACKAGES[provider]} package; " f"install it with 'pip install paperpush[ai-{provider}]'.")


def _client_kwargs(api_key: str | None) -> dict[str, str]:
    """``api_key=`` for an SDK client when a key was handed over; otherwise the SDK reads its environment variable."""
    return {"api_key": api_key} if api_key else {}


def _call_anthropic(model: str, documents: list[DocumentInput], instructions: str, schema: dict, max_tokens: int, system: str = _SYSTEM, api_key: str | None = None) -> str:
    try:
        import anthropic
    except ImportError as exc:
        raise _missing_sdk("anthropic") from exc

    content = _document_blocks(documents) + [{"type": "text", "text": instructions}]
    client = anthropic.Anthropic(**_client_kwargs(api_key))
    try:
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.APIError as exc:
        raise AutofillApiError(f"the API request failed: {exc}") from exc

    if response.stop_reason == "refusal":
        raise AutofillApiError("the model declined to process this request " f"({getattr(response.stop_details, 'category', None) or 'refusal'}).")
    logger.info("autofill api: anthropic usage: %s in / %s out", response.usage.input_tokens, response.usage.output_tokens)
    return next((b.text for b in response.content if b.type == "text"), "")


def _call_openai(model: str, documents: list[DocumentInput], instructions: str, schema: dict, max_tokens: int, system: str = _SYSTEM, api_key: str | None = None) -> str:
    try:
        import openai
    except ImportError as exc:
        raise _missing_sdk("openai") from exc

    content = _openai_content(documents, instructions)
    client = openai.OpenAI(**_client_kwargs(api_key))
    try:
        response = client.responses.create(
            model=model,
            instructions=system,
            input=[{"role": "user", "content": content}],
            text={"format": {"type": "json_schema", "name": "extraction", "schema": schema, "strict": True}},
            max_output_tokens=max_tokens,
        )
    except openai.APIError as exc:
        raise AutofillApiError(f"the API request failed: {exc}") from exc

    for item in response.output:
        if item.type != "message":
            continue
        for part in item.content:
            if part.type == "refusal":
                raise AutofillApiError(f"the model declined to process this request ({part.refusal}).")
    if response.status != "completed":
        reason = getattr(response.incomplete_details, "reason", None) or response.status
        raise AutofillApiError(f"the model did not finish the extraction ({reason}).")
    logger.info("autofill api: openai usage: %s in / %s out", response.usage.input_tokens, response.usage.output_tokens)
    return response.output_text


def _call_google(model: str, documents: list[DocumentInput], instructions: str, schema: dict, max_tokens: int, system: str = _SYSTEM, api_key: str | None = None) -> str:
    # max_tokens is not passed: the Interactions API caps output per model, and
    # an extraction is far below that cap.
    try:
        from google import genai
        from google.genai import errors as genai_errors
    except ImportError as exc:
        raise _missing_sdk("google") from exc

    content = _google_content(documents, instructions)
    client = genai.Client(**_client_kwargs(api_key))
    try:
        interaction = client.interactions.create(
            model=model,
            system_instruction=system,
            input=content,
            response_format={"type": "text", "mime_type": "application/json", "schema": schema},
            store=False,
        )
    except genai_errors.APIError as exc:
        raise AutofillApiError(f"the API request failed: {exc}") from exc

    if interaction.status != "completed":
        raise AutofillApiError(f"the model did not finish the extraction ({interaction.status}).")
    text = interaction.output_text
    if not text:
        # A safety block completes with no output rather than a refusal field.
        raise AutofillApiError("the model returned no output (it may have declined to process this request).")
    return text


_CALLERS = {"anthropic": _call_anthropic, "openai": _call_openai, "google": _call_google}


def extract_via_api(
    venue: Venue,
    documents: list[DocumentInput],
    file_listing: list[str],
    model: str | None = None,
    provider: str | None = None,
    max_tokens: int = 16000,
    api_key: str | None = None,
) -> Extraction:
    """Ask an LLM API to propose field values; return an Extraction.

    ``provider`` is one of ``PROVIDERS``; when omitted it is detected from which
    API key is set (see :func:`detect_provider`). ``model`` defaults to the
    provider's entry in ``DEFAULT_MODELS``. ``api_key`` is used instead of the
    provider's environment variable when given.

    Raises :class:`AutofillApiError` for setup problems (missing dependency, no
    API key, unreadable file) and for a model refusal.
    """
    provider = resolve_provider(provider, api_key=api_key)
    model = model or DEFAULT_MODELS[provider]

    instructions, schema = _instructions(venue, file_listing)
    logger.info("autofill api: calling %s %s for %s (%d document(s), %d field(s))", provider, model, venue.slug, len(documents), len(schema["properties"]["fields"]["items"]["properties"]["id"]["enum"]))

    text = _CALLERS[provider](model, documents, instructions, schema, max_tokens, **_client_kwargs(api_key))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AutofillApiError(f"the model returned output that was not valid JSON: {exc}") from exc

    logger.info("autofill api: %s proposed %d field(s), %d unfilled", venue.slug, len(data.get("fields", [])), len(data.get("unfilled", [])))
    return parse_extraction(data)
