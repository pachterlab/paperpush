"""Reference-age and citation-density measurements, with opt-in source reviews.

Age is a prompt to inspect the literature, not a verdict on a reference.
Citation density is reported as a measurement because fields and article types
have no universal healthy citations-per-word threshold.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from . import document
from .ai_validate import AiTask
from .bibliography_check import _YEAR, _numbers, _split, _unwrap, citation_groups, read_bibliography
from .database import Venue
from .validate import SUGGESTION, Checks, Issue, NotApplicable, Outcome, Unchecked


# Half or more of a reference list being old is worth a look; a few old sources are not.
OLD_SHARE_TO_REPORT = 0.5
_URL_OR_DOI = re.compile(r"https?://\S+|\b10\.\d{4,9}/\S+")
_PARENTHESIZED_YEAR = re.compile(r"\(\s*((?:19|20)\d{2})[a-z]?\s*\)")
# A year that is not one end of a page range ("2001-2010").
_LONE_YEAR = re.compile(r"(?<![\d\u2013-])\b((?:19|20)\d{2})[a-z]?\b(?!\s*[\u2013-]\s*\d)")


def _entry_year(text: str, current: int) -> int | None:
    """The publication year of a reference written as prose: the one in parentheses, else the last one (titles and pages come earlier)."""
    text = _URL_OR_DOI.sub(" ", text)
    for pattern in (_PARENTHESIZED_YEAR, _LONE_YEAR):
        years = [int(m.group(1)) for m in pattern.finditer(text) if int(m.group(1)) <= current]
        if years:
            return years[-1]
    return None


def _source(venue: Venue, values: dict[str, str]):
    from .requirements_check import manuscript_files

    files = manuscript_files(venue, values)
    if not files:
        raise NotApplicable("no manuscript file to read")
    field, path = files[0]
    bib = read_bibliography(path)
    if bib is None:
        raise Unchecked(f"could not find the reference list in {path.name}")
    return field, path, bib


def _printed_refs(bib):
    if bib.printed_only_cited and bib.cited is not None:
        return [r for r in bib.refs if r.key in bib.cited]
    return bib.refs


def _age(venue: Venue, values: dict[str, str]) -> Outcome:
    field, path, bib = _source(venue, values)
    refs = _printed_refs(bib)
    if not refs:
        raise NotApplicable(f"no references in {path.name}")
    current = date.today().year
    dated = []
    for ref in refs:
        match = _YEAR.search(ref.year) if ref.year else None
        year = (int(match.group(1)) if match else None) if ref.year else _entry_year(ref.authors, current)
        if year is not None and year <= current:
            dated.append((ref, current - year))
    if not dated:
        raise Unchecked(f"could not read publication years from {path.name}")
    older_10 = [(ref, years) for ref, years in dated if years > 10]
    older_15 = [(ref, years) for ref, years in dated if years > 15]
    detail = (f"{len(older_10)} of {len(dated)} dated references are over 10 years old; "
              f"{len(older_15)} are over 15 years old ({len(refs) - len(dated)} undated)")
    if len(older_10) < OLD_SHARE_TO_REPORT * len(dated):
        return Outcome([], detail)
    examples = ", ".join(f"{ref.label} ({years} years)" for ref, years in older_10[:8])
    if len(older_10) > 8:
        examples += f", and {len(older_10) - 8} more"
    return Outcome([Issue(SUGGESTION, field.id, f"{detail}: {examples}; check whether newer work should also be cited (age alone does not make a source unsuitable)")])


def _density(venue: Venue, values: dict[str, str]) -> Outcome:
    _, path, bib = _source(venue, values)
    doc = document.get(path)
    if doc.is_tex and doc.tex_source is not None:
        from .front_matter_check import TEX_CITE

        body = re.split(r"\\(?:begin\s*\{\s*thebibliography\s*\}|bibliography\s*\{)", doc.tex_source, maxsplit=1)[0]
        count = sum(len([k for k in m.group(1).split(",") if k.strip()]) for m in TEX_CITE.finditer(body))
        words = len(document.tokens(re.sub(r"\\[A-Za-z]+(?:\[[^]]*\])?", " ", body)))
    else:
        if doc.text is None:
            raise Unchecked(f"could not extract text from {path.name}")
        parts = _split(doc.text)
        if parts is None:
            raise Unchecked(f"could not separate the reference list from {path.name}")
        body = parts[0]
        words = len(document.tokens(body))
        if bib.mode == "numbered":
            count = sum(len(_numbers(group)) for group in citation_groups(body, max(int(r.key) for r in bib.refs)))
        elif bib.mode == "labels":
            keys = {r.key for r in bib.refs}
            count = sum(sum(k.strip() in keys for k in re.split(r"[,;]", group)) for group in re.findall(r"\[([^\[\]]{2,300})\]", body))
        elif bib.mode == "author-year":
            unwrapped = _unwrap(body)
            count = sum(len(re.findall(rf"(?<![A-Za-z]){re.escape(r.key.split()[0])}(?![a-z])[^;\n]{{0,80}}?\b{re.escape(r.year)}\b", unwrapped)) for r in bib.refs if r.year)
        else:
            raise Unchecked(f"could not count citation occurrences in {path.name}")
    if not words:
        raise Unchecked(f"could not count body words in {path.name}")
    return Outcome([], f"{count} citation occurrences in {words} words ({count / words * 1000:.1f} per 1,000 words); no universal density threshold applies")


def _reference_files(path: Path) -> list[str]:
    """The manuscript, and for LaTeX source the ``.bib`` files it names (its citations' keys resolve there)."""
    files = [str(path)]
    if path.suffix.lower() == ".tex":
        from .bibliography_check import _BIB_NAMES, _keys

        source = path.read_text(encoding="utf-8", errors="replace")
        for match in _BIB_NAMES.finditer(source):
            for name in _keys(match.group(1)):
                candidate = path.parent / (name if name.lower().endswith(".bib") else name + ".bib")
                if candidate.is_file():
                    files.append(str(candidate))
    return files


def _extended_tasks(checks: Checks, venue: Venue, values: dict[str, str]) -> None:
    try:
        _, path, bib = _source(venue, values)
    except (NotApplicable, Unchecked):
        return
    refs = _printed_refs(bib)
    files = _reference_files(path)
    for index, ref in enumerate(refs, 1):
        if bib.cited is not None and ref.key not in bib.cited:
            continue
        identity = f"{ref.label}: {ref.authors[:500]}"
        checks.needs_ai(AiTask(
            id=f"ai.reference_source.{index}", title=f"Source supports claims: {ref.label}", category="References",
            instructions=(f"Review reference {identity}. Find every claim in the manuscript that cites it, then read the source's abstract or full paper from a reliable link. "
                          "Report fail only for a specific unsupported or contradicted claim, naming its location and the source evidence. "
                          "Report pass only if you verified every claim. If the paper is inaccessible, the citation cannot be mapped, or support remains uncertain, report unclear. "
                          "Do not infer support from the title or journal alone."), files=files))
        checks.needs_ai(AiTask(
            id=f"ai.reference_primary.{index}", title=f"Original source of claims: {ref.label}", category="References",
            instructions=(f"Review reference {identity}. Find every claim in the manuscript that cites it, then read the source's full text to see where each claim originates. An abstract alone cannot settle this: without the full text report unclear. "
                          "Report fail only if the manuscript cites this source for a specific finding or number that the source presents as background and attributes to another work; name that work, quote the attributing passage, confirm that work actually says it, and phrase the finding as a suggestion to consider citing it directly (a reference limit or a later replication can make this source the better citation). "
                          "Follow the attribution one step only: do not trace the original work's own sources. "
                          "Report pass if the source produced the claim through its own data or analysis, or the claim is about its own synthesis, such as a review's conclusion or a meta-analysis estimate. "
                          "Report not_applicable if every citation is general background where citing a review is normal, or cites the source for a method, tool, or dataset it provides. "
                          "If the attribution is ambiguous, report unclear."), files=files))
        checks.needs_ai(AiTask(
            id=f"ai.reference_journal.{index}", title=f"Journal indexing: {ref.label}", category="References",
            instructions=(f"Review reference {identity}. If this is a journal article, verify the journal's identity and current indexing using an authoritative index or the index's own journal record. "
                          "Report fail if you confirm it is unindexed or misrepresented, with the index checked and the journal details; pass only if you confirm indexing. "
                          "For a book, preprint, thesis, proceedings, or other non-journal work report not_applicable. If the venue or index cannot be verified, report unclear. "
                          "An unindexed journal alone does not establish that the cited research is invalid."), files=files))


UNCITED_CLAIMS_ID = "ai.uncited_claims"
UNCITED_CLAIMS_TITLE = "Statistics, earlier studies, and other claims that need a source cite one"
_UNCITED_CLAIMS = (
    "Read the manuscript's text (not its reference list, abstract, figure legends, or tables) and find the statements that need a source but cite none. "
    "A statement needs a source when it reports something this manuscript did not show: a number or statistic about the world ('80% of hospitals ...', "
    "'students who used the tools scored 6.71 points lower'), an earlier study, survey, trial, report, or review it describes ('a study at the University "
    "of Bremen found ...', 'recent work has shown ...', 'systematic reviews report ...'), a direct quotation, a claim attributed to a person or "
    "organization, a specific or contested factual claim, and a dataset, model, or method named but not made by the authors that the work uses, compares with, or builds on. "
    "General-purpose software, frameworks, hardware, and commercial models or APIs named only as tools in the setup or implementation details (PyTorch, CUDA, scikit-learn, an A100 GPU, "
    "'we used GPT-4o to ...') are at most 'suggest' items: never report 'fail' for them alone. "
    "These do not need one: the manuscript's own methods, results, and reasoning; knowledge common to the field; and a statement whose citation comes "
    "later in the same sentence or in the next one when it clearly covers it. Report 'fail' listing each statement that needs a source (up to 15, the "
    "clearest first) as: the section or page, a short quote, and the kind of source it needs. If there are only borderline cases, report 'suggest' "
    "listing up to 10 the same way. Else report 'pass'; 'not_applicable' if the files hold no body text."
)


def uncited_claims_task(venue: Venue, values: dict[str, str]):
    """The AI task for what the citation counts cannot see: a claim that should cite a source and does not."""
    from .requirements_check import manuscript_files

    files = list(dict.fromkeys(str(p) for _, p in manuscript_files(venue, values)))
    if not files:
        return None
    return AiTask(id=UNCITED_CLAIMS_ID, title=UNCITED_CLAIMS_TITLE, category="References", instructions=_UNCITED_CLAIMS, files=files)


CITATION_TARGETS_ID = "ai.citation_targets"
# How a citation finds its entry, by the reference list's style.
_RESOLVE = {
    "numbered": "A citation is a number in brackets or superscript ('[12]', '[3-5]', '¹²'); it points to the entry with that number in the reference list.",
    "keys": "A citation is a \\cite-family command ('\\cite{smith2020}', '\\citep{a,b}'); each key points to the \\bibitem or .bib entry with that key (any .bib files the source names are attached).",
    "labels": "A citation is an alphabetic label in brackets ('[Smi20]', '[BMR+20]'); it points to the entry with that label in the reference list.",
    "author-year": "A citation names an author and year ('Smith et al., 2020', 'Smith and Lee (2020)'); it points to the entry with that first author and year.",
}
_CITATION_TARGETS = (
    "{resolve} Check that each citation points to the work the text means. Read the body text, figure legends, and tables (not the reference list itself), and for "
    "every citation whose sentence says something checkable about the cited work, look up the entry it points to and confirm that the entry is that work. "
    "Checkable means the sentence names the work's authors ('Smith et al. [12] showed', 'as Lee and Kim found [4]'), a named method, model, tool, dataset, "
    "database, or software ('BERT [12]', 'aligned with STAR [8]', 'the UK Biobank [3]'), a year ('a 2015 survey [7]'), a kind of work ('a meta-analysis [9]', "
    "'a recent review [5]'), or a specific finding or number plainly tied to one paper. A mismatch is an entry that is plainly a different work: other "
    "authors, another method or dataset, another year, a different kind of work, or a subject unrelated to what the sentence says it reports. "
    "It typically comes from a list renumbered after an entry was added or removed (often several citations in a row are off by one), or from a wrong .bib key. "
    "Report 'fail' listing each mismatch (up to 15, the clearest first) as: the section or page, a short quote with the citation, what the sentence names, "
    "and what the entry it points to actually is (for example: 'Methods: 'we fine-tuned BERT [12]' -- [12] is He et al. 2016, Deep residual learning'); "
    "when one entry nearby is plainly the intended work, name it. If several mismatches are off by the same amount, say so. "
    "Report 'suggest' only for borderline cases, where the entry's subject seems unrelated to the sentence but nothing named settles it. "
    "Do not report: a citation whose sentence names nothing checkable (a general claim followed by a citation); a citation of an entry that does not "
    "exist, or an entry never cited (bibliography.uncited reports those); whether the source supports the claim (ai.reference_source does that, with "
    "--reference-check-extended); or the format of the entries. Report 'pass' when you checked every citation with something checkable and found no "
    "mismatch, saying how many you checked; 'not_applicable' if the text cites nothing."
)


def citation_targets_task(venue: Venue, values: dict[str, str]):
    """The AI task for what matching numbers cannot show: a citation that points to the wrong entry."""
    from .requirements_check import manuscript_files

    files = manuscript_files(venue, values)
    if not files:
        return None
    _, path = files[0]
    bib = read_bibliography(path)
    if bib is None or not bib.refs:
        return None
    instructions = _CITATION_TARGETS.format(resolve=_RESOLVE.get(bib.mode, _RESOLVE["numbered"]))
    # Literal id and title: scripts/gen_validation_check_count.py reads them from the source.
    return AiTask(id="ai.citation_targets", title="Each citation points to the work its sentence names (right number, right key)", category="References", instructions=instructions, files=_reference_files(path))


def run_checks(checks: Checks, venue: Venue, values: dict[str, str]) -> None:
    checks.run("bibliography.age", "Share of references more than 10 years old", "References", _age, venue, values)
    checks.run("bibliography.density", "Citation density (citations per 1,000 words), reported for information", "References", _density, venue, values)
    if checks.options.get("reference_check_extended"):
        _extended_tasks(checks, venue, values)
    for task in (uncited_claims_task(venue, values), citation_targets_task(venue, values)):
        if task is not None:
            checks.needs_ai(task)
