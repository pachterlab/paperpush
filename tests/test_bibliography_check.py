"""paperpush.bibliography_check: every reference cited, and how many are self-citations."""

from __future__ import annotations

import zipfile
from pathlib import Path

from paperpush import bibliography_check as bc
from paperpush import report
from paperpush.manuscript import docx_to_text
from paperpush.database import Field, Venue
from paperpush.validate import Checks
from tests.conftest import _build_docx

MANUSCRIPT = Field(id="manuscript_file", label="Manuscript", type="file")
AUTHORS = Field(id="authors", label="Authors", type="authorlist")
VENUE = Venue(slug="testj", name="Test Venue", fields=[MANUSCRIPT, AUTHORS])
AUTHOR_LINES = "Jane Doe | jane@uni.edu | Uni | | yes\nJohn Q. Roe | | Uni | | no"


def _run(path: Path, authors: str = AUTHOR_LINES) -> dict[str, tuple[str, str, str]]:
    checks = Checks()
    bc.run_checks(checks, VENUE, {"manuscript_file": str(path), "authors": authors})
    return {res.id: (res.status, " | ".join(i.message for i in res.issues), res.detail) for res in checks.results}


def _md(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ms.md"
    path.write_text(text, encoding="utf-8")
    return path


NUMBERED = """Title

Introduction

Cells grow [1, 2]. Models fail [3-4]. See also [9].

References

1. Doe, J. & Roe, J. Growth of cells. Nature 1, 2 (2019).
2. Doe, J. Other growth. Cell 3, 4 (2020).
3. Smith, A. Models. Science 5, 6 (2021).
2017.
4. Lee, B. Failing models. PNAS 7, 8 (2022).
5. Roe, J. Q. An uncited thing. eLife 9, 10 (2023).
"""


def test_numbered_uncited_and_undefined(tmp_path):
    status, message, _ = _run(_md(tmp_path, NUMBERED))["bibliography.uncited"]
    assert status == report.WARNING
    assert "1 of 5 references in the reference list of ms.md is never cited in the text: [5]" in message
    assert "cites 1 reference(s) that is not in its reference list: [9]" in message


def test_numbered_all_cited(tmp_path):
    text = NUMBERED.replace("See also [9].", "And [5].")
    status, _, detail = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.PASSED and detail == "all 5 references cited"


def test_citations_in_legends_after_references_count(tmp_path):
    text = NUMBERED.replace("See also [9].", "") + "\nFigure 1. Growth, as in [5].\n"
    status, _, _ = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.PASSED


def test_bracket_labels_mid_line(tmp_path):
    text = "Body [1] and [2].\n\nReferences\n\n[1] Doe, J. A thing. arXiv, 2017. [2] Lee, B. Another thing. In ICLR,\n2017. [3] Kim, C. Third thing. 2018.\n"
    status, message, _ = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.WARNING and message.endswith(': [3] "Kim, C. Third thing. 2018."')


def test_alpha_labels(tmp_path):
    text = "Body [BMR+20, Cra17].\n\nReferences\n\n[BMR+20] Brown, T. GPT-3. 2020.\n[Cra17] Crawford, K. Bias. 2017.\n[ZHB+19] Zellers, R. Hellaswag. 2019.\n"
    status, message, _ = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.WARNING and "[ZHB+19]" in message and "Cra17" not in message


def test_author_year(tmp_path):
    text = """Body text (Smith et al., 2020) and Lee and Kim (2019a).

References

Smith, A., Jones, B. (2020). A study of things. Journal 1, 2.
Lee, C., Kim, D. (2019a). Another study. Journal 3, 4.
Lee, C. (2019b). Not cited at all. Journal 5, 6.
"""
    status, message, _ = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.WARNING
    assert "Lee (2019b)" in message and "Smith" not in message and "2019a" not in message


def test_superscript_citations_in_docx(tmp_path):
    path = tmp_path / "ms.docx"
    _build_docx(path, ["Cells grow.", "References", "1. Doe, J. Growth. Nature 1 (2019).", "2. Lee, B. Other. Cell 2 (2020)."])
    xml_sup = '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>1</w:t></w:r>'
    import zipfile

    with zipfile.ZipFile(path) as z:
        members = {n: z.read(n) for n in z.namelist()}
    members["word/document.xml"] = members["word/document.xml"].replace(b"Cells grow.</w:t></w:r>", b"Cells grow.</w:t></w:r>" + xml_sup.encode())
    with zipfile.ZipFile(path, "w") as z:
        for n, data in members.items():
            z.writestr(n, data)
    status, message, _ = _run(path)["bibliography.uncited"]
    assert status == report.WARNING and message.endswith('(superscript citations): [2] "Lee, B. Other. Cell 2 (2020)."')


def test_superscripts_unreadable_in_text(tmp_path):
    text = "Cells grow1,2.\n\nReferences\n\n1. Doe, J. Growth. 2019.\n2. Lee, B. Other. 2020.\n"
    status, _, _ = _run(_md(tmp_path, text))["bibliography.uncited"]
    assert status == report.UNCHECKED


def test_tex_bibitems(tmp_path):
    tex = tmp_path / "ms.tex"
    tex.write_text("Body \\cite{a,b} \\citep{zz}.\n\\begin{thebibliography}{9}\\bibitem{a} Doe, J. X.\\bibitem{b} Lee. Y.\\bibitem{c} Roe, J. Z.\\end{thebibliography}")
    status, message, _ = _run(tex)["bibliography.uncited"]
    assert status == report.WARNING
    assert "never cited in the text: c" in message and "not in its reference list: zz" in message


def test_tex_bib_only_cited_entries_print(tmp_path):
    tex = tmp_path / "ms.tex"
    tex.write_text("Body \\cite{a}.\n\\bibliography{refs}")
    (tmp_path / "refs.bib").write_text("@article{a, author={Doe, Jane}, title={X}, year={2020}}\n@article{b, author={Lee, B}, title={Y}, year={2021}}\n")
    status, _, detail = _run(tex)["bibliography.uncited"]
    assert status == report.PASSED and "BibTeX prints only cited entries" in detail
    tex.write_text("Body \\cite{a}.\\nocite{*}\n\\bibliography{refs}")
    status, message, _ = _run(tex)["bibliography.uncited"]
    assert status == report.WARNING and "(\\nocite{*} prints every .bib entry): b" in message


# --- self-citations ---------------------------------------------------------------------------


def test_is_self_citation():
    authors = [("Jane Doe", "Doe", "J"), ("John Q. Roe", "Roe", "J")]
    ref = lambda text: bc.Ref("1", "[1]", text)  # noqa: E731
    assert bc.is_self_citation(ref("Doe, J. & Lee, B. Growth. Nature (2019)."), authors)
    assert bc.is_self_citation(ref("Lee B, Doe J. Growth. Nature (2019)."), authors)
    assert bc.is_self_citation(ref("Jane Doe and Bo Lee. Growth. In ICLR, 2019."), authors)
    assert bc.is_self_citation(ref("J. Q. Roe. A thing. 2019."), authors)
    assert not bc.is_self_citation(ref("Doe, A. Someone else. 2019."), authors)
    assert not bc.is_self_citation(ref("Smith, A. The Doe family. 2019."), authors)


def test_self_citation_share(tmp_path):
    status, _, detail = _run(_md(tmp_path, NUMBERED))["bibliography.self_citations"]
    assert status == report.PASSED and detail.startswith("3 of 5 references (60%)")
    many = NUMBERED.replace("3. Smith, A.", "3. Doe, J.").replace("4. Lee, B.", "4. Roe, J.")
    status, message, _ = _run(_md(tmp_path, many))["bibliography.self_citations"]
    assert status == report.SUGGESTION and "5 of 5 references (100%)" in message and "more than 80% of the list" in message


def test_self_citation_count(tmp_path):
    refs = "\n".join(f"{i}. Doe, J. Paper {i}. Journal (2020)." for i in range(1, 17))
    refs += "\n" + "\n".join(f"{i}. Lee, B. Paper {i}. Journal (2020)." for i in range(17, 41))
    text = "Body [" + ",".join(str(i) for i in range(1, 41)) + "].\n\nReferences\n\n" + refs + "\n"
    status, message, _ = _run(_md(tmp_path, text))["bibliography.self_citations"]
    assert status == report.SUGGESTION and "16 of 40" in message and "more than 15" in message


def test_self_citations_need_authors(tmp_path):
    status, _, _ = _run(_md(tmp_path, NUMBERED), authors="")["bibliography.self_citations"]
    assert status == report.NOT_APPLICABLE


_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_NUMBERING = (
    f'<?xml version="1.0"?><w:numbering {_W}>'
    '<w:abstractNum w:abstractNumId="7"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl></w:abstractNum>'
    '<w:abstractNum w:abstractNumId="8"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="o"/></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="7"/></w:num><w:num w:numId="2"><w:abstractNumId w:val="8"/></w:num>'
    "</w:numbering>"
)


def _para(text: str, num_id: str | None = None) -> str:
    ppr = f'<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num_id}"/></w:numPr></w:pPr>' if num_id else ""
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


def _numbered_docx(path: Path, body: str, numbering: str | None = _NUMBERING) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {_W}><w:body>{body}</w:body></w:document>')
        if numbering:
            z.writestr("word/numbering.xml", numbering)
    return path


def test_docx_numbered_list_keeps_its_numbers(tmp_path):
    """A reference list typed as a Word numbered list is read as numbered references."""
    refs = [f"Author{i} A, Other B, et al. A title {i}. J Test 2024;{i}:1-2." for i in range(1, 8)]
    body = _para("Intro cites [1-3] and [4], [5, 6], then [7].") + _para("References") + "".join(_para(r, "1") for r in refs) + _para("a bullet", "2")
    path = _numbered_docx(tmp_path / "m.docx", body)
    text = docx_to_text(path)
    assert "1. Author1 A" in text and "7. Author7 A" in text
    assert ". a bullet" not in text and "o a bullet" not in text
    bib = bc.read_bibliography(path)
    assert bib.mode == "numbered" and len(bib.refs) == 7 and bib.cited == {str(i) for i in range(1, 8)}


def test_docx_without_numbering_part_is_unchanged(tmp_path):
    path = _numbered_docx(tmp_path / "m.docx", _para("Hello", "1"), numbering=None)
    assert docx_to_text(path).strip() == "Hello"


AUTHOR_YEAR_CITED_NUMBERED_LIST = """Title

Introduction

Cells grow (Doe et al., 2019). Models fail (Smith, 2021). Others (Lee and Roe, 2022). More (Doe, 2020).

References

1. Doe, J. & Roe, J. Growth of cells. Nature 1, 2 (2019).
2. Doe, J. Other growth. Cell 3, 4 (2020).
3. Smith, A. Models. Science 5, 6 (2021).
4. Lee, B. Failing models. PNAS 7, 8 (2022).
"""

NUMBER_CITED_AUTHOR_YEAR_LIST = """Title

Introduction

Cells grow [1]. Models fail [2, 3]. Others [4].

References

Doe, J. & Roe, J. (2019). Growth of cells. Nature 1, 2.
Doe, J. (2020). Other growth. Cell 3, 4.
Lee, B. (2022). Failing models. PNAS 7, 8.
Smith, A. (2021). Models. Science 5, 6.
"""


def test_citation_style_author_year_against_numbered_list(tmp_path):
    status, message, _ = _run(_md(tmp_path, AUTHOR_YEAR_CITED_NUMBERED_LIST))["bibliography.citation_style"]
    assert status == report.WARNING
    assert "cites author-year style (4 citations" in message and "reference list is numbered" in message


def test_citation_style_numbers_against_author_year_list(tmp_path):
    status, message, _ = _run(_md(tmp_path, NUMBER_CITED_AUTHOR_YEAR_LIST))["bibliography.citation_style"]
    assert status == report.WARNING
    assert "cites numbered style (3 citations" in message and "reference list is author-year" in message


def test_citation_style_matches(tmp_path):
    status, _, detail = _run(_md(tmp_path, NUMBERED))["bibliography.citation_style"]
    assert status == report.PASSED and "5 numbered references (4 cited in that style)" in detail
    text = NUMBER_CITED_AUTHOR_YEAR_LIST.replace("[1]", "(Doe and Roe, 2019)").replace("[2, 3]", "(Doe, 2020; Lee, 2022)").replace("[4]", "(Smith, 2021)")
    status, _, _ = _run(_md(tmp_path, text))["bibliography.citation_style"]
    assert status == report.PASSED


def test_citation_style_prose_mention_beside_numbered_citations(tmp_path):
    # "as Smith (2021) showed [3]" names a work in prose; the numbered citations still win.
    text = NUMBERED.replace("Models fail [3-4].", "As Smith (2021) and Lee et al. (2022) and Doe (2019) showed, models fail [3-4].")
    status, _, _ = _run(_md(tmp_path, text))["bibliography.citation_style"]
    assert status == report.PASSED


# --- bibliography.numbering -----------------------------------------------------------------


def _numbered(tmp_path: Path, numbers: list[int], marker: str = "{n}.") -> tuple[str, str, str]:
    entries = "\n".join(f"{marker.format(n=n)} Doe, J. Thing number {n}. Nature {n}, 1 (2019)." for n in numbers)
    text = f"Title\n\nIntroduction\n\nCells grow [1-9]. More [10-20].\n\nReferences\n\n{entries}\n"
    return _run(_md(tmp_path, text))["bibliography.numbering"]


def test_numbering_runs_one_to_n(tmp_path):
    status, _, detail = _numbered(tmp_path, [1, 2, 3, 4, 5])
    assert status == report.PASSED and detail == "5 references numbered 1 to 5, with no gaps or repeats"


def test_numbering_gap(tmp_path):
    status, message, _ = _numbered(tmp_path, [1, 2, 4, 5])
    assert status == report.WARNING and "skips 1 number(s): [3]" in message


def test_numbering_long_gap_is_one_range(tmp_path):
    status, message, _ = _numbered(tmp_path, list(range(1, 11)) + list(range(16, 21)), "[{n}]")
    assert status == report.WARNING and "skips 5 number(s): [11]-[15]" in message


def test_numbering_first_entry_not_one(tmp_path):
    status, message, _ = _numbered(tmp_path, [2, 3, 4])
    assert status == report.WARNING and "skips 1 number(s): [1]" in message


def test_numbering_repeat(tmp_path):
    status, message, _ = _numbered(tmp_path, [1, 2, 2, 3, 4])
    assert status == report.WARNING and "same number to more than one entry: [2]" in message
    assert "skips" not in message


def test_numbering_out_of_sequence(tmp_path):
    status, message, _ = _numbered(tmp_path, [1, 2, 4, 3, 5])
    assert status == report.WARNING and "1 entry out of sequence: [3] (after [4])" in message
    assert "skips" not in message


def test_numbering_ignores_a_year_opening_a_line(tmp_path):
    # NUMBERED has "2017." on a line of its own inside entry 3.
    status, _, _ = _run(_md(tmp_path, NUMBERED))["bibliography.numbering"]
    assert status == report.PASSED


def test_numbering_not_applicable_to_author_year_or_tex(tmp_path):
    author_year = "Body (Doe, 2019).\n\nReferences\n\nDoe, J. (2019). A thing. Nature, 1, 2.\nLee, B. (2020). Another. Cell, 3, 4.\n"
    assert _run(_md(tmp_path, author_year))["bibliography.numbering"][0] == report.NOT_APPLICABLE
    tex = tmp_path / "ms.tex"
    tex.write_text("\\documentclass{article}\\begin{document}A \\cite{a}.\\begin{thebibliography}{9}\\bibitem{a} Doe. A.\\end{thebibliography}\\end{document}\n", encoding="utf-8")
    assert _run(tex)["bibliography.numbering"][0] == report.NOT_APPLICABLE


def test_numbering_ignores_a_wrapped_doi_prefix(tmp_path):
    # Springer's kerned DOIs wrap as "10. 1007/ ..." at the start of a line.
    entries = "\n".join(f"{n}. Doe, J. Thing number {n}. Pediatr Radiol {n}:1 (2021). https:// doi. org/" + ("\n10. 1007/ s00247- 021- 05195-5" if n == 7 else "") for n in range(1, 13))
    text = f"Title\n\nIntroduction\n\nCells grow [1-12].\n\nReferences\n\n{entries}\n"
    results = _run(_md(tmp_path, text))
    assert results["bibliography.numbering"][0] == report.PASSED
    assert results["bibliography.uncited"][0] == report.PASSED
