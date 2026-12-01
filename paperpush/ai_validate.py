"""The validation checks only a reader can do, run by an LLM or an agent.

Some guideline rules cannot be measured from a file's bytes: how large the text
is inside a raster figure, whether its panels are lettered, whether a postal
address is on the title page, whether the abstract in the form says the same
as the one in the paper, or the dozens of free-text rules each venue's
guidelines carry (the ``notes`` in ``manuscript_requirements.json``). The
deterministic checks queue these as :class:`AiTask` objects; this module then
resolves them in one of three ways, chosen by :class:`AiOptions`:

* **API** (``paperpush validate --ai``): one request to an LLM provider --
  Anthropic, OpenAI, or Google, whichever key is set, through the same callers
  ``paperpush autofill --engine api`` uses -- with the manuscript, figures, and
  other files attached and every task listed; the model returns one verdict per
  task in a fixed JSON shape.
* **Agent results** (``--ai-results FILE``): an agent (Claude Code, Codex, ...)
  ran the tasks itself, from the task file ``--ai-tasks FILE`` writes (or the
  MCP ``validation_ai_tasks`` tool), and wrote its verdicts in that same shape.
  This uses the agent's own subscription; no API key is needed.
* **Neither**: each task is reported as *needs AI*, so the report says plainly
  what was not checked.

A verdict is ``pass``, ``fail``, ``suggest``, ``unclear``, or
``not_applicable``. A failed AI check is reported as a warning: it is a
reader's judgement, not a measurement, so it never blocks a submission on its
own. ``suggest`` is for a check that found nothing wrong, only points of style
an editor could leave as they are; it is reported as a suggestion.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

from .database import Venue

logger = logging.getLogger(__name__)

# AI tasks whose "fail" is reported as a likely error, not a warning: if the AI is
# right, the submission has a critical problem (a fabricated reference, a modified
# template, an unregistered clinical trial, human or animal research with no ethics
# approval, text that identifies the authors of a double-blind submission). Every other AI fail is a warning.
CRITICAL_AI_TASKS = frozenset({"ai.unverified_references", "ai.flagged_references", "ai.template", "ai.rigor.trial_registration", "ai.details.ethics", "ai.anonymity"})

VERDICTS = ("pass", "fail", "suggest", "unclear", "not_applicable")
CODE_FORMATTING_ID = "ai.code_formatting"

_SYSTEM = "You are a meticulous pre-submission checker for academic manuscripts. You are given " "the files of one submission and a list of checks. For each check, read the files it " "names and decide: 'pass' if the submission meets it, 'fail' if it does not, " "'suggest' if nothing is wrong but you have points of style the author could defensibly leave as they are, " "'not_applicable' if the check does not apply to this submission, or 'unclear' if the " "files do not let you decide. Judge only from the files; do not assume. For 'fail', " "'details' must say exactly what is wrong and where (file, page, figure, panel) so the " "author can fix it; when you find several separate problems, number them '1) ... 2) ...' " "so each is listed on its own line; for 'pass', say briefly what you verified. Quote short evidence."


@dataclass(frozen=True)
class AiTask:
    """One check for an LLM or agent: what to judge, and which files to read."""

    id: str
    title: str
    category: str
    instructions: str
    files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "category": self.category, "instructions": self.instructions, "files": list(self.files)}


@dataclass
class AiOptions:
    """How to resolve the AI checks: an API ``provider``/``model``, or a ``results`` file.

    ``mode`` is ``"api"`` or ``"results"``. ``error`` is set when the API call
    or results file fails, and is shown in the report.
    """

    mode: str
    provider: Optional[str] = None
    model: Optional[str] = None
    results: Optional[dict[str, dict]] = None
    results_path: str = ""
    error: str = ""
    description: str = ""
    # A key handed over directly (the website's visitors bring their own)
    # instead of read from the provider's environment variable.
    api_key: Optional[str] = field(default=None, repr=False)

    @classmethod
    def api(cls, provider: Optional[str] = None, model: Optional[str] = None, api_key: Optional[str] = None) -> "AiOptions":
        return cls(mode="api", provider=provider, model=model, api_key=api_key)

    @classmethod
    def from_results(cls, data: Any, path: str = "") -> "AiOptions":
        return cls(mode="results", results=parse_results(data), results_path=path, description=f"agent results from {path}" if path else "agent results")


def parse_results(data: Any) -> dict[str, dict]:
    """An agent's verdicts keyed by task id.

    Accepts ``{"results": [{"id", "status", "details"}, ...]}``, a bare list of
    such objects, or a mapping ``{task id: {"status", "details"}}``.
    """
    if isinstance(data, dict) and "results" in data:
        data = data["results"]
    out: dict[str, dict] = {}
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                raise ValueError(f"expected each result to be an object with an 'id' and a 'status', got {item!r}")
            out[str(item["id"])] = item
    elif isinstance(data, dict):
        for key, item in data.items():
            if isinstance(item, dict):
                out[str(key)] = {"id": key, **item}
            elif isinstance(item, str):
                out[str(key)] = {"id": key, "status": item}
            else:
                raise ValueError(f"result {key!r} should be an object with a 'status', got {item!r}")
    else:
        raise ValueError("expected a JSON object with a 'results' list")
    for task_id, item in out.items():
        status = str(item.get("status", "")).strip().lower().replace(" ", "_").replace("-", "_")
        status = {"passed": "pass", "ok": "pass", "failed": "fail", "warning": "fail", "suggestion": "suggest", "suggested": "suggest", "na": "not_applicable", "n/a": "not_applicable"}.get(status, status)
        if status not in VERDICTS:
            raise ValueError(f"result {task_id!r} has status {item.get('status')!r}; use one of {', '.join(VERDICTS)}")
        item["status"] = status
    return out


# "1) ...", "2. ...", "(3) ..." at the start of the details or after a space.
_NUMBERED = re.compile(r"(?:^|(?<=\s))\(?(\d{1,2})[.)]\s+")


def split_findings(details: Any) -> tuple[str, tuple[str, ...]]:
    """``(head, items)``: a verdict's ``details`` cut into the separate findings it lists.

    ``details`` may be a list of strings (one finding each) or a string that
    numbers its findings "1) ... 2) ...". The numbers must run 1, 2, 3, ... for
    the string to be split; otherwise (or with fewer than two findings) it
    comes back whole as the head. Each item loses its number and a closing
    period, so the report can show it as a sub-bullet (``Issue.items``).
    """
    if isinstance(details, (list, tuple)):
        items = tuple(_finding(str(d)) for d in details if str(d or "").strip())
        if len(items) == 1:
            return items[0], ()
        return "", items
    text = str(details or "").strip()
    marks = list(_NUMBERED.finditer(text))
    # Keep only the run 1, 2, 3, ...: a "3." inside a finding (a section number) is not a new one.
    run: list[re.Match] = []
    for m in marks:
        if int(m.group(1)) == len(run) + 1:
            run.append(m)
    if len(run) < 2:
        return text, ()
    head = text[: run[0].start()].strip().rstrip(":").strip()
    bounds = [m.end() for m in run] + [len(text)]
    starts = [m.start() for m in run[1:]] + [len(text)]
    items = tuple(_finding(text[bounds[i]:starts[i]]) for i in range(len(run)))
    return (head + ":" if head else ""), tuple(i for i in items if i)


def _finding(text: str) -> str:
    text = text.strip().rstrip(";").strip()
    if text.endswith(".") and not text.endswith(".."):
        text = text[:-1]
    return text


# --- tasks the guidelines themselves call for ----------------------------------

_NOTES_FILES = {
    "manuscript": ("manuscript",),
    "title_page": ("title_page", "manuscript"),
    "abstract": ("manuscript",),
    "keywords": ("manuscript",),
    "sections": ("manuscript",),
    "statements": ("manuscript",),
    "figures": ("manuscript", "figures"),
    "tables": ("manuscript", "tables"),
    "supplementary": ("supplementary",),
    "references": ("manuscript",),
    "cover_letter": ("cover_letter",),
    "upload": (),
    "revision": (),
}
_NOTES_TITLES = {
    "": "Follows the guidelines' other general rules (not checked automatically)",
    "manuscript": "Follows the guidelines' other manuscript rules (not checked automatically)",
    "title_page": "Follows the guidelines' other title-page rules (not checked automatically)",
    "abstract": "Follows the guidelines' other abstract rules (not checked automatically)",
    "keywords": "Follows the guidelines' other keyword rules (not checked automatically)",
    "sections": "Follows the guidelines' other section rules (not checked automatically)",
    "statements": "Follows the guidelines' other rules for statements and declarations (not checked automatically)",
    "figures": "Follows the guidelines' other figure rules (not checked automatically)",
    "tables": "Follows the guidelines' other table rules (not checked automatically)",
    "supplementary": "Follows the guidelines' other supplementary-material rules (not checked automatically)",
    "references": "Follows the guidelines' other reference rules (not checked automatically)",
    "cover_letter": "Follows the guidelines' other cover-letter rules (not checked automatically)",
    "upload": "Follows the guidelines' other upload rules (not checked automatically)",
}
# Free-text sub fields compared against the manuscript in the consistency task.
_CONSISTENCY_SKIP_TYPES = {"file", "filelist", "boolean"}
_MAX_VALUE_CHARS = 3000


def _role_paths(venue: Venue, values: dict[str, str], role: str) -> list[str]:
    from .requirements_check import _existing, _fields_for, _paths

    return [str(p) for f in _fields_for(venue, role) for p in _existing(_paths(f, values))]


def guideline_tasks(venue: Venue, values: dict[str, str]) -> list[AiTask]:
    """Tasks for the venue's free-text rules and the .sub-versus-manuscript comparison."""
    from .requirements import SECTION_TYPES, get_requirements, resolve
    from .validate import _iter_upload_paths

    manuscript = _role_paths(venue, values, "manuscript")
    tasks: list[AiTask] = []
    base = get_requirements(venue.slug)
    if base is not None:
        reqs = resolve(base, values)
        groups: list[tuple[str, list[str]]] = [("", list(reqs.notes))]
        groups += [(key, list(getattr(reqs, key).notes)) for key in SECTION_TYPES]
        for section, notes in groups:
            # Revision rules apply to a revised manuscript, which validate does
            # not check (paperpush-respond-to-reviewers reads them).
            if not notes or section == "revision":
                continue
            files: list[str] = [str(p) for p in _iter_upload_paths(venue, values)] if section == "upload" else []
            for role in _NOTES_FILES.get(section, ("manuscript",)):
                files += _role_paths(venue, values, role)
            if section in ("supplementary", "cover_letter", "upload") and not files:
                continue
            files = files or manuscript
            rules = "\n".join(f"  {i}. {note}" for i, note in enumerate(notes, start=1))
            tasks.append(
                AiTask(
                    id=f"ai.notes.{section or 'general'}",
                    title=_NOTES_TITLES.get(section, f"Follows the guidelines' other {section.replace('_', ' ')} rules (not checked automatically)"),
                    category="Guidelines",
                    instructions=(f"The author guidelines of {venue.full_name or venue.name} state these rules{f' about the {section.replace(chr(95), chr(32))}' if section else ''}:\n{rules}\n" "Check the submission files against every rule that can be judged from them. Rules about the portal, fees, or what happens after submission are not_applicable. " "Report 'fail' and list each rule (by number) the files break, or 'pass' if they meet all that apply."),
                    files=files,
                )
            )
        if reqs.tables.editable and any(Path(p).suffix.lower() == ".pdf" for p in manuscript):
            tasks.append(AiTask(id="ai.tables_editable", title="Tables are editable text, not images", category="Guidelines", instructions="The guidelines require tables to be editable text. Look at every table in the manuscript: report 'fail' naming each table that is a picture (a pasted screenshot or image) rather than typeset text, 'pass' if all are text, 'not_applicable' if there are no tables.", files=manuscript))
        refs = reqs.references
        if refs.style or refs.include_titles:
            wants = []
            if refs.style:
                wants.append(f"the reference style is: {refs.style}")
            if refs.include_titles:
                wants.append("every journal reference includes the article title")
            tasks.append(AiTask(id="ai.reference_format", title="Reference list follows the guidelines' style", category="Guidelines", instructions=f"Read the reference list. The guidelines say {'; and '.join(wants)}. Report 'fail' with examples of entries that do not follow it, else 'pass'.", files=manuscript))
    if manuscript:
        fields = []
        for f in venue.fields:
            value = values.get(f.id, "").strip()
            if not value or f.type in _CONSISTENCY_SKIP_TYPES or f.autofill == "never":
                continue
            # A double-blind manuscript must not name the authors the form lists.
            if venue.anonymous and f.type == "authorlist":
                continue
            # The title and abstract are compared word for word, so they stay whole.
            if len(value) > _MAX_VALUE_CHARS and f.id not in ("title", "abstract"):
                value = value[:_MAX_VALUE_CHARS] + " [...]"
            fields.append(f"--- {f.id} ({f.label}) ---\n{value}")
        if fields:
            files = manuscript + [p for f in venue.fields if "title_page" in f.id for p in _role_paths_for_field(f, values)]
            tasks.append(
                AiTask(
                    id="ai.consistency",
                    title="Every .sub field agrees with the manuscript",
                    category="Consistency",
                    instructions=("These are the values entered in the submission form. Compare each with what the manuscript says: the title and abstract must match it word for word; " "authors must be the same people in the same order, with the same affiliations, emails, and ORCID iDs where the manuscript gives them; keywords, statements " "(data/code availability, competing interests, funding, contributions), counts, and every other value must agree with the manuscript. Report 'fail' listing " "each field that differs and how, or 'pass'.\n\n" + "\n\n".join(fields)),
                    files=files,
                )
            )
    return tasks


def _role_paths_for_field(field, values: dict[str, str]) -> list[str]:
    from .requirements_check import _existing, _paths

    return [str(p) for p in _existing(_paths(field, values))]


def cover_letter_tasks(venue: Venue, values: dict[str, str]) -> list[AiTask]:
    """Compare the cover letter with the title and named authors in the .sub."""
    from .validate import _author_name, parse_authors

    files = list(dict.fromkeys(_role_paths(venue, values, "cover_letter")))
    if not files:
        return []
    tasks = []
    title = values.get("title", "").strip()
    if title:
        tasks.append(
            AiTask(
                id="ai.cover_letter_title",
                title="Manuscript title in the cover letter matches the .sub",
                category="Cover letter",
                instructions=(
                    "In each cover letter, identify every phrase explicitly presented as the title of the submitted manuscript. "
                    "Ignore titles of other works and descriptions of the manuscript's topic. Compare the title word for word "
                    "with the .sub value below, allowing typography, line wrapping, and surrounding quotation marks. "
                    "Report 'fail' for any mismatch and quote the differing text with its filename. "
                    "Report 'unclear' if a letter cannot be read or the title cannot be identified reliably, unless a mismatch is verified. "
                    "Return 'not_applicable' if no letter states the manuscript title. Otherwise return 'pass' for matching titles "
                    "and identify any letters that omit the title.\n\n"
                    f"--- Manuscript title in the .sub ---\n{title}"
                ),
                files=files,
            )
        )
    author_field = next((f for f in venue.fields if f.type == "authorlist" and values.get(f.id, "").strip()), None)
    if author_field is None:
        return tasks
    names = [_author_name(author) for author in parse_authors(values[author_field.id], author_field.fields)]
    if not names or not all(names):
        return tasks
    byline = "\n".join(names)
    tasks.append(
        AiTask(
            id="ai.cover_letter_authors",
            title="Manuscript author list in the cover letter matches the .sub",
            category="Cover letter",
            instructions=(
                "In each cover letter, identify any list presented as the full author list of the submitted manuscript. "
                "Ignore signatures, corresponding-author contact details, citations, and mentions that give only a subset of authors. "
                "Compare the people and their order with the .sub list below. Allow initials or other spelling variants only "
                "when the identity is clear. Report 'fail' for any missing, extra, different, or reordered authors in an explicit "
                "byline and cite the filename and evidence. Report 'unclear' if a letter cannot be read or the comparison is ambiguous, "
                "unless a mismatch is verified. Return 'not_applicable' if no letter presents the full author list. "
                "Otherwise return 'pass' for matching bylines and identify any letters that omit the byline.\n\n"
                f"--- Manuscript authors in the .sub, in order ---\n{byline}"
            ),
            files=files,
        )
    )
    return tasks


def code_formatting_task(venue: Venue, values: dict[str, str]) -> AiTask:
    return AiTask(
        id=CODE_FORMATTING_ID,
        title="Commands and function names are distinguishable and styled consistently",
        category="Prose",
        instructions=(
            "Read the manuscript prose with its typography or source markup intact. For PDFs inspect the rendered page or font spans; "
            "for Word inspect the original run and paragraph styles. Flattened text cannot show that a span is unformatted. "
            "Judge each manuscript version on its own and do not count the same finding twice.\n"
            "Find literal software commands, command invocations, and function or method names, including single mentions and names "
            "that are plain throughout. Use nearby wording and syntax to verify that each mention refers to code. Ignore package and "
            "tool names used only to name the software, ordinary words, mathematical functions, method names used only as names of "
            "algorithms, LaTeX markup used to typeset the manuscript, and incidental occurrences in URLs, paths, reference entries, "
            "or quoted external material.\n"
            "Suggest formatting clear, unmarked mentions as inline code, or using a code block for a standalone multi-line command "
            "or example. When comparable mentions of the same command or function use different styles (including plain text), "
            "suggest matching the established style. Accept consistently used quotes, bold, italics, or other clear styling. "
            "Using inline code in prose and a code block for a standalone example is consistent. Whole headings or paragraphs "
            "styled alike do not distinguish code.\n"
            "Report only high-confidence findings as 'suggest'. Group repeats, giving a filename, page or section, a short quote, "
            "and the change for each; cite two locations for an inconsistency. Never use 'fail'. Skip ambiguous mentions. "
            "Return 'unclear' when you cannot verify formatting and found no verified issue, 'not_applicable' if you can inspect "
            "the manuscript and it contains no literal commands or functions, or 'pass' if the relevant mentions are clearly styled consistently."
        ),
        files=list(dict.fromkeys(_role_paths(venue, values, "manuscript"))),
    )


def all_tasks(checks, venue: Venue, values: dict[str, str]) -> list[AiTask]:
    """Every AI task for this submission, including the ones the manuscript stages queued."""
    tasks = [*checks.ai_tasks, *guideline_tasks(venue, values), *cover_letter_tasks(venue, values)]
    formatting = code_formatting_task(venue, values)
    if formatting.files:
        tasks.append(formatting)
    seen: dict[str, AiTask] = {}
    for task in tasks:
        if task.id in seen:
            # Two checks queued the same task id: merge their files.
            old = seen[task.id]
            seen[task.id] = AiTask(old.id, old.title, old.category, old.instructions, list(dict.fromkeys(old.files + task.files)))
        else:
            seen[task.id] = task
    return list(seen.values())


# --- resolving the tasks --------------------------------------------------------


def resolve(checks, venue: Venue, values: dict[str, str], ai: Optional[AiOptions]) -> list[AiTask]:
    """Record a result for every AI task in ``checks``, according to ``ai``; return the tasks."""
    from . import report

    tasks = []
    for task in all_tasks(checks, venue, values):
        # Every AI check reads the submission's files; with none attached there is nothing to judge.
        if checks.disabled_by(task.id):
            checks.record(task.id, task.title, task.category, report.UNCHECKED)
        elif task.files:
            tasks.append(task)
        else:
            checks.record(task.id, task.title, task.category, report.NOT_APPLICABLE, detail="no files attached")
    if not tasks:
        if ai is not None and ai.mode == "api" and not ai.description:
            ai.description = "not needed (no AI checks apply to this submission)"
        return tasks
    verdicts: dict[str, dict] = {}
    reason = "run with --ai (needs an API key) or have an agent do it with the paperpush-validate skill"
    if ai is not None and ai.mode == "results":
        verdicts = ai.results or {}
        reason = "the AI results file has no verdict for this check"
    elif ai is not None and ai.mode == "api":
        try:
            verdicts = run_api(tasks, venue, ai)
            reason = "the AI's answer had no verdict for this check"
        except Exception as exc:  # noqa: BLE001 -- report it; the deterministic checks stand
            message = str(exc)
            if ai.api_key:
                # A provider may echo the key back; keep it out of the report and the log.
                message = message.replace(ai.api_key, "[API key]")
            ai.error = message
            logger.warning("AI checks could not run: %s", message)
            reason = f"the AI request failed: {message}"
    # Kept whole: a verdict can carry more than its status (ai.flagged_references names the flags it clears).
    if hasattr(checks, "ai_verdicts"):
        checks.ai_verdicts = {t.id: verdicts[t.id] for t in tasks if t.id in verdicts}
    for task in tasks:
        verdict = verdicts.get(task.id)
        if verdict is None:
            checks.record(task.id, task.title, task.category, report.NEEDS_AI, detail=reason)
            continue
        head, items = split_findings(verdict.get("details"))
        evidence = str(verdict.get("evidence", "") or "").strip()
        details = " ".join(p for p in (head, "; ".join(items)) if p)
        message = details + (f" (evidence: {evidence})" if evidence else "")
        status = verdict["status"]
        if task.id == CODE_FORMATTING_ID and status == "fail":
            status = "suggest"
        if status == "pass":
            checks.record(task.id, task.title, task.category, report.PASSED, detail=message, source="ai")
        elif status == "fail":
            from .validate import LIKELY_ERROR, WARNING, Issue

            # An AI verdict is never certain, so it never blocks; on the tasks where a real
            # failure is critical it is a likely error, and elsewhere a warning.
            likely = task.id in CRITICAL_AI_TASKS
            level, st = (LIKELY_ERROR, report.LIKELY_ERROR) if likely else (WARNING, report.WARNING)
            checks.record(task.id, task.title, task.category, st, issues=[Issue(level, "", message or "the AI check failed (no details given)", items=items)], source="ai")
        elif status == "suggest":
            from .validate import SUGGESTION, Issue

            if message:
                checks.record(task.id, task.title, task.category, report.SUGGESTION, issues=[Issue(SUGGESTION, "", message, items=items)], source="ai")
            else:
                checks.record(task.id, task.title, task.category, report.PASSED, detail="no problems; the AI suggested changes of style but gave none", source="ai")
        elif status == "not_applicable":
            checks.record(task.id, task.title, task.category, report.NOT_APPLICABLE, detail=message, source="ai")
        else:
            checks.record(task.id, task.title, task.category, report.UNCHECKED, detail=f"the AI could not decide: {message}" if message else "the AI could not decide", source="ai")
    return tasks


# Tasks whose verdict also lists the ids of the flags it clears.
_CLEARING_TASKS = frozenset({"ai.flagged_references"})


def _schema(task_ids: list[str]) -> dict:
    properties = {
        "id": {"type": "string", "enum": task_ids},
        "status": {"type": "string", "enum": list(VERDICTS)},
        "details": {"type": "string"},
        "evidence": {"type": "string"},
    }
    required = ["id", "status", "details", "evidence"]
    if _CLEARING_TASKS & set(task_ids):
        # Strict structured output needs every property required, so the other tasks return [].
        properties["cleared"] = {"type": "array", "items": {"type": "string"}, "description": "ids of the flags verified to be false positives; [] for tasks that list no flag ids"}
        required.append("cleared")
    return {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    }


def _task_text(tasks: list[AiTask], labels: dict[str, str]) -> str:
    parts = []
    for task in tasks:
        files = ", ".join(labels.get(f, Path(f).name) for f in task.files) or "all attached files"
        parts.append(f"### {task.id}: {task.title}\nFiles: {files}\n{task.instructions}")
    return "Run each of these checks and return one result per check id.\n\n" + "\n\n".join(parts)


# Formats that would reach the model as undecoded bytes.
_ARCHIVE_SUFFIXES = {".zip", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z", ".rar"}


def _model_can_read(path: str) -> bool:
    """Whether the API callers can send ``path`` as a PDF, an image, or real text."""
    from .autofill import IMAGE_SUFFIXES

    file = Path(path)
    suffix = file.suffix.lower()
    if suffix in _ARCHIVE_SUFFIXES:
        return False
    if suffix in (".pdf", ".docx") or suffix in IMAGE_SUFFIXES:
        return True
    try:
        with file.open("rb") as fh:
            return b"\0" not in fh.read(8192)
    except OSError:
        return False


def run_api(tasks: list[AiTask], venue: Venue, ai: AiOptions, max_tokens: int = 16000) -> dict[str, dict]:
    """Ask an LLM API to run ``tasks``; return its verdicts keyed by task id."""
    import importlib

    # The package exports an ``autofill`` function that shadows the module name.
    autofill = importlib.import_module("paperpush.autofill")

    provider = autofill.resolve_provider(ai.provider, alternative="run the checks with an agent: --ai-tasks / --ai-results", api_key=ai.api_key)
    model = ai.model or autofill.DEFAULT_MODELS[provider]
    ai.description = f"{provider} {model}"
    verdicts: dict[str, dict] = {}
    sendable: list[AiTask] = []
    for task in tasks:
        kept = []
        omissions = []
        for path in task.files:
            name = Path(path).name
            if task.id == CODE_FORMATTING_ID and Path(path).suffix.lower() == ".docx":
                omissions.append(f"{name} (the API receives Word as plain text; use an agent to inspect the original formatting or supply a PDF)")
            elif not _model_can_read(path):
                omissions.append(f"{name} (an archive or binary format)")
            else:
                kept.append(path)
        if omissions and not kept:
            verdicts[task.id] = {"id": task.id, "status": "unclear", "details": "cannot inspect " + ", ".join(omissions)}
        elif omissions:
            sendable.append(replace(task, files=kept, instructions=f"{task.instructions}\nUnavailable for this check: {', '.join(omissions)}. Report 'unclear' if you cannot reach a verdict from the remaining files."))
        else:
            sendable.append(task)
    if not sendable:
        return verdicts
    tasks = sendable
    paths: list[str] = list(dict.fromkeys(f for task in tasks for f in task.files))
    documents = []
    labels: dict[str, str] = {}
    for number, path in enumerate(paths, start=1):
        label = f"file {number}: {Path(path).name}"
        labels[path] = label
        documents.append(autofill.DocumentInput(label=label, path=Path(path)))
    instructions = f"Venue: {venue.full_name or venue.name} ({venue.slug}).\n\n" + _task_text(tasks, labels)
    logger.info("validate ai: calling %s %s for %s (%d file(s), %d check(s))", provider, model, venue.slug, len(documents), len(tasks))
    text = autofill._CALLERS[provider](model, documents, instructions, _schema([t.id for t in tasks]), max_tokens, system=_SYSTEM, **autofill._client_kwargs(ai.api_key))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise autofill.AutofillApiError(f"the model returned output that was not valid JSON: {exc}") from exc
    verdicts.update(parse_results(data))
    return verdicts


def tasks_payload(tasks: list[AiTask], venue: Venue, subfile: str = "", command: str = "") -> dict[str, Any]:
    """The task file for an agent (``paperpush validate --ai-tasks``).

    ``command`` is the ``paperpush validate ...`` command to merge the verdicts
    with (``--ai-results`` is appended); by default, validate ``subfile``.
    """
    command = command or f"paperpush validate {subfile or '<venue>.sub.txt'}"
    return {
        "venue": venue.slug,
        "subfile": subfile,
        "instructions": ("For each task, read the files it lists and judge it as the task says. " 'Write {"results": [{"id": <task id>, "status": "pass" | "fail" | "suggest" | "unclear" | "not_applicable", ' '"details": <what you found; a list of strings, one per finding, when there are several>, "evidence": <a short quote or location>}]} to a JSON file, then run ' f"`{command} --ai-results <that file>` to merge the verdicts into the report."),
        "system": _SYSTEM,
        "tasks": [t.to_dict() for t in tasks],
    }
