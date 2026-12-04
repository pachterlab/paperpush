"""Guards for the project's internal building blocks (no command driven here).

Consolidates four sets of low-level checks that back the CLI commands but are
not commands themselves:

1. **venues.schema.json / submission_forms.schema.json** -- the generated
   schemas stay in sync with the dataclasses, the databases conform, and the
   schemas actually reject malformed entries.
2. **manuscript measures** (:mod:`paperpush.manuscript`) -- word/page counts
   stop at the reference list and unsupported formats report ``None``.
3. **conftest sample-file builders** -- the fixtures the rest of the suite relies
   on produce valid PDFs, DOCX, figures, and LaTeX source bundles, so a builder
   regression surfaces here rather than as a confusing downstream error.
4. **packaged agent docs** -- the copy of AGENTS.md that ships in the wheel stays
   in sync with the root file and is reachable via ``paperpush --agent-guide``.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from PIL import Image

from paperpush import manuscript as m
from paperpush.database import DATABASE_PATH, FORMS_PATH, Field
from paperpush.schema_models import build_forms_schema, build_schema
from paperpush.validate import _check_file_field

# Reuse the same low-level builders the sample fixtures use.
from tests.conftest import _build_docx, _build_pdf

# ===========================================================================
# venues.schema.json / submission_forms.schema.json
# ===========================================================================
#
# The schemas are built from the VenueInfo / SubmissionForm / Field
# dataclasses (see paperpush.schema_models), the single source of truth for
# the databases' shape. These tests check: no drift from the dataclasses, the
# databases conform, and the schemas bite (reject representative malformed
# entries and accept the valid shapes that are easy to get wrong).

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "paperpush" / "venues.schema.json"
FORMS_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "paperpush" / "submission_forms.schema.json"


def _validator() -> Draft202012Validator:
    """Validator for submission_forms.json, the schema with the most to get wrong."""
    return Draft202012Validator(json.loads(FORMS_SCHEMA_PATH.read_text(encoding="utf-8")))


def _info_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


@pytest.mark.parametrize("path,build", [(SCHEMA_PATH, build_schema), (FORMS_SCHEMA_PATH, build_forms_schema)], ids=["venues", "submission_forms"])
def test_schema_file_is_up_to_date(path, build):
    """The committed schema equals what the dataclasses generate (run
    scripts/gen_venues_schema.py to refresh)."""
    expected = json.dumps(build(), indent=2, ensure_ascii=False) + "\n"
    actual = path.read_text(encoding="utf-8")
    assert actual == expected, f"{path.name} is out of date; run " "`python scripts/gen_venues_schema.py`"


def test_schema_docs_pages_are_up_to_date():
    """The Markdown reference pages under docs/schemas equal what the schemas
    render to (run scripts/gen_schema_docs.py to refresh)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_schema_docs", Path(__file__).resolve().parent.parent / "scripts" / "gen_schema_docs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for path, render in module.PAGES:
        assert path.read_text(encoding="utf-8") == render(), f"{path.name} is out of date; run `python scripts/gen_schema_docs.py`"


@pytest.mark.parametrize("path", [SCHEMA_PATH, FORMS_SCHEMA_PATH], ids=["venues", "submission_forms"])
def test_schema_is_well_formed(path):
    Draft202012Validator.check_schema(json.loads(path.read_text()))


@pytest.mark.parametrize("path,schema", [(DATABASE_PATH, SCHEMA_PATH), (FORMS_PATH, FORMS_SCHEMA_PATH)], ids=["venues", "submission_forms"])
def test_database_validates_against_schema(path, schema):
    data = json.loads(path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")))
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    assert not errors, f"{path.name} violates its schema:\n" + "\n".join(f"  {'/'.join(map(str, e.path))}: {e.message}" for e in errors)


def test_every_form_and_requirements_entry_names_a_listed_venue():
    """The master list is the one place a venue exists; the other two databases only add to it."""
    from paperpush.requirements import REQUIREMENTS_PATH

    listed = set(json.loads(DATABASE_PATH.read_text(encoding="utf-8")))
    forms = set(json.loads(FORMS_PATH.read_text(encoding="utf-8")))
    rules = {k for k in json.loads(REQUIREMENTS_PATH.read_text(encoding="utf-8")) if not k.startswith("$")}
    assert forms - listed == set()
    assert rules - listed == set()


# Each entry is validated as the sole venue {"j": ...} (or with a "base" the
# inheriting cases derive from). ``reject`` is whether the schema should flag it.
_MALFORMED = [
    ("typo key", {"fields": [{"id": "x", "lable": "X", "type": "text"}]}),
    ("bad type enum", {"fields": [{"id": "x", "label": "X", "type": "nope"}]}),
    ("standalone missing type", {"fields": [{"id": "x", "label": "X"}]}),
    ("removed_fields on standalone", {"removed_fields": ["a"], "fields": []}),
    ("general metadata in a form", {"name": "J", "fields": []}),
    ("accept as string", {"fields": [{"id": "x", "label": "X", "type": "file", "accept": ".pdf"}]}),
]


@pytest.mark.parametrize("label,entry", _MALFORMED, ids=[case[0] for case in _MALFORMED])
def test_schema_rejects_malformed_entries(label, entry):
    assert list(_validator().iter_errors({"j": entry})), f"schema accepted a malformed entry: {label}"


def test_schema_accepts_omitted_name():
    # name is optional in the master list (defaults to the slug at load time).
    assert not list(_info_validator().iter_errors({"j": {}}))


def test_master_schema_rejects_form_keys():
    assert list(_info_validator().iter_errors({"j": {"name": "J", "fields": []}}))


def test_schema_accepts_inheriting_partial_override():
    doc = {
        "base": {"fields": [{"id": "x", "label": "X", "type": "text"}]},
        "j": {"inherits": "base", "fields": [{"id": "x", "default": "hi"}]},
    }
    assert not list(_validator().iter_errors(doc))


def test_schema_accepts_null_delete_in_override():
    # An inheriting override may null out an inherited key to drop it.
    doc = {
        "base": {"fields": [{"id": "x", "label": "X", "type": "text", "help": "h"}]},
        "j": {"inherits": "base", "fields": [{"id": "x", "help": None}]},
    }
    assert not list(_validator().iter_errors(doc))


# ===========================================================================
# manuscript measures (paperpush.manuscript)
# ===========================================================================
#
# These build genuine .tex, .docx, .pdf, and .zip manuscripts (the latter two
# via the conftest builders) and check that the word/page counts stop at the
# reference list and that unsupported formats report None rather than a
# misleading count.

# --- reference truncation (format-agnostic) --------------------------------


@pytest.mark.parametrize(
    "heading",
    [
        "References",
        "REFERENCES",
        "Bibliography",
        "Literature Cited",
        "References and Notes",
        "1. References",
    ],
)
def test_truncate_at_references_cuts_known_headings(heading):
    text = f"Body word one two.\n{heading}\nSmith 2020 ignored ignored."
    assert m.truncate_at_references(text).strip() == "Body word one two."


def test_truncate_keeps_text_when_no_references():
    text = "Just body text with no reference section at all."
    assert m.truncate_at_references(text) == text


def test_passing_mention_of_references_is_not_a_heading():
    # "references" inside a sentence must not be treated as the heading.
    text = "We compare our references to prior work here."
    assert m.truncate_at_references(text) == text


# --- main_text_end_headings ------------------------------------------------
#
# A venue may exclude more than the reference list from its before-refs limits
# (ICLR excludes the ethics / reproducibility / AI-use statements, the
# acknowledgements, and the appendix). Those headings come from the venue field
# and are matched alongside the built-in references headings.

_ICLR_HEADINGS = ("Ethics Statement", "Acknowledgements", "Appendix")


@pytest.mark.parametrize("heading", ["Ethics Statement", "ETHICS STATEMENT", "Acknowledgements", "Appendix", "A Appendix", "Appendix A", "3. Ethics Statement"])
def test_extra_headings_end_the_main_text(heading):
    text = f"Body word one two.\n{heading}\nExcluded excluded excluded."
    assert m.truncate_at_references(text, _ICLR_HEADINGS).strip() == "Body word one two."


def test_extra_headings_do_not_apply_when_not_requested():
    text = "Body word one two.\nAppendix\nStill counted."
    assert m.truncate_at_references(text) == text


def test_earliest_main_text_end_wins():
    # The appendix comes first here, so it -- not the reference list -- ends the
    # main text.
    text = "Body one.\nAppendix\nExtra results.\nReferences\nSmith 2020."
    assert m.truncate_at_references(text, _ICLR_HEADINGS).strip() == "Body one."


def test_passing_mention_of_an_extra_heading_is_not_a_heading():
    text = "We defer the proofs to the appendix of this paper."
    assert m.truncate_at_references(text, _ICLR_HEADINGS) == text


def test_extra_heading_mid_page_counts_that_page(tmp_path):
    path = tmp_path / "ms.pdf"
    # Page 3 holds a paragraph of main text and only then the excluded section,
    # so it counts.
    body = "We conclude by noting that the proposed estimator remains stable across every " "setting we examined, and that the remaining gap is small."
    path.write_bytes(_build_pdf(pages=4, title="Doc", page_lines={2: [body, "Ethics Statement", "excluded"]}))
    assert m.pages_before_references(path, _ICLR_HEADINGS) == 3


def test_extra_heading_starting_a_page_does_not_count_that_page(tmp_path):
    path = tmp_path / "ms.pdf"
    # Page 3 opens with the excluded section -- only the running head precedes
    # it -- so the main text ended on page 2. This is the case a hard page limit
    # turns on: a paper whose main text exactly fills its allowance.
    path.write_bytes(_build_pdf(pages=4, title="Doc", page_lines={2: ["Ethics Statement", "excluded excluded"]}))
    assert m.pages_before_references(path, _ICLR_HEADINGS) == 2


def test_page_count_without_extra_headings_still_includes_the_heading_page(tmp_path):
    # Regression guard: venues that name no extra headings keep the original
    # "up to and including the page the references start on" count.
    path = tmp_path / "ms.pdf"
    path.write_bytes(_build_pdf(pages=4, title="Doc", page_lines={2: ["References", "Smith 2020"]}))
    assert m.pages_before_references(path) == 3


def test_words_before_references_honours_extra_headings(tmp_path):
    path = tmp_path / "ms.pdf"
    path.write_bytes(_build_pdf(pages=1, title="Doc", body_lines=["alpha beta", "Appendix", "excluded excluded excluded"]))
    with_headings = m.words_before_references(path, _ICLR_HEADINGS)
    without = m.words_before_references(path)
    assert with_headings is not None and without is not None
    assert with_headings < without


# --- LaTeX -----------------------------------------------------------------


def _tex(body: str, tmp_path: Path, name: str = "main.tex") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def test_tex_counts_words_before_bibliography(tmp_path):
    tex = _tex(
        r"""
\documentclass{article}
\begin{document}
\section{Intro}
one two three four five
\begin{thebibliography}{9}
\bibitem{a} ignored ignored ignored ignored ignored
\end{thebibliography}
\end{document}
""",
        tmp_path,
    )
    # "Intro" + the five body words = 6 words; bibitem text excluded.
    assert m.words_before_references(tex) == 6


def test_tex_strips_comments(tmp_path):
    tex = _tex("alpha beta % gamma delta should be ignored\nepsilon\n", tmp_path)
    assert m.words_before_references(tex) == 3


def test_tex_cuts_at_references_section(tmp_path):
    tex = _tex("body one two\n\\section*{References}\nignored ignored ignored\n", tmp_path)
    assert m.words_before_references(tex) == 3


def test_tex_has_no_page_count_without_a_toolchain(tmp_path, monkeypatch):
    # A page count of LaTeX source needs a render; with no TeX toolchain the
    # measure is unavailable rather than guessed.
    monkeypatch.setattr(m, "tex_toolchain", lambda: None)
    tex = _tex("body text\n", tmp_path)
    assert m.pages_before_references(tex) is None


_HAS_TEX = m.tex_toolchain() is not None


@pytest.mark.skipif(not _HAS_TEX, reason="needs latexmk or pdflatex")
def test_tex_is_rendered_for_a_page_count(tmp_path):
    """With a TeX toolchain, a .tex manuscript is compiled to a scratch PDF and
    its pages counted -- both before the references and in total -- without
    writing anything next to the source."""
    tex = tmp_path / "main.tex"
    tex.write_text("\\documentclass{article}\n\\begin{document}\n" + "Body text. " * 40 + "\n\\newpage More body.\n\\newpage\n\\section*{References}\n[1] A ref.\n\\end{document}\n", encoding="utf-8")
    before = {p.name for p in tmp_path.iterdir()}
    assert m.total_pages(tex) == 3
    assert m.pages_before_references(tex) == 3
    assert {p.name for p in tmp_path.iterdir()} == before, "the build must not write into the source directory"
    built = m.build_pdf(tex)
    assert built is not None and built.suffix == ".pdf" and built.is_file()
    assert m.build_pdf(tex) is built, "a second measure reuses the cached build"


@pytest.mark.skipif(not _HAS_TEX, reason="needs latexmk or pdflatex")
def test_zip_bundle_is_rendered_for_a_page_count(samples):
    bundle = samples.latex_bundle()
    assert m.total_pages(bundle) is not None and m.total_pages(bundle) >= 1


def test_unbuildable_tex_has_no_page_count(tmp_path, monkeypatch):
    # A source that fails to compile (or a broken toolchain) yields no count
    # rather than an exception, so validate can warn that the limit went unchecked.
    monkeypatch.setattr(m, "_compile", lambda main, outdir: None)
    tex = _tex("\\documentclass{article}\n\\begin{document}x\\end{document}\n", tmp_path)
    assert m.total_pages(tex) is None


# --- TeX engine ------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "engine"),
    [
        ("\\documentclass{article}\n\\begin{document}x\\end{document}\n", "pdflatex"),
        ("\\documentclass{article}\n\\usepackage{unicode-math}\n\\begin{document}x\\end{document}\n", "lualatex"),
        ("\\documentclass{article}\n\\usepackage[no-math]{fontspec}\n\\begin{document}x\\end{document}\n", "lualatex"),
        ("\\documentclass{article}\n\\usepackage{amsmath,lualineno}\n\\begin{document}x\\end{document}\n", "lualatex"),
        ("\\DocumentMetadata{tagging=on}\n\\documentclass{article}\n\\begin{document}x\\end{document}\n", "pdflatex"),
        ("% !TEX program = xelatex\n\\documentclass{article}\n\\usepackage{fontspec}\n\\begin{document}x\\end{document}\n", "xelatex"),
        ("%!TEX TS-program = LuaLaTeX\n\\documentclass{article}\n\\begin{document}x\\end{document}\n", "lualatex"),
        ("\\documentclass{article}\n% \\usepackage{fontspec}\n\\begin{document}x\\end{document}\n", "pdflatex"),
        ("\\documentclass{article}\n\\begin{document}\\verb|\\usepackage{fontspec}|\\end{document}\n", "pdflatex"),
    ],
)
def test_tex_engine_follows_the_source(tmp_path, source, engine):
    tex = tmp_path / "main.tex"
    tex.write_text(source, encoding="utf-8")
    assert m.tex_engine(tex) == engine


def _record_runs(monkeypatch, available):
    calls = []
    monkeypatch.setattr(m.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in available else None)
    monkeypatch.setattr(m, "_run", lambda cmd, cwd, env, timeout: calls.append(cmd) or True)
    return calls


def test_latexmk_runs_the_engine_the_document_needs(tmp_path, monkeypatch):
    calls = _record_runs(monkeypatch, {"latexmk"})
    tex = tmp_path / "main.tex"
    tex.write_text("\\documentclass{article}\n\\usepackage{unicode-math}\n\\begin{document}x\\end{document}\n", encoding="utf-8")
    m._compile(tex, tmp_path / "out")
    assert calls[0][:2] == ["latexmk", "-lualatex"]
    tex.write_text("\\documentclass{article}\n\\begin{document}x\\end{document}\n", encoding="utf-8")
    calls.clear()
    m._compile(tex, tmp_path / "out")
    assert calls[0][:2] == ["latexmk", "-pdf"]


def test_latexmkrc_that_sets_pdf_mode_chooses_the_engine(tmp_path, monkeypatch):
    # latexmk applies command-line options after its rc files, so -pdf would undo
    # a project's $pdf_mode = 4 (LuaLaTeX); such a file is left to decide.
    calls = _record_runs(monkeypatch, {"latexmk"})
    tex = tmp_path / "main.tex"
    tex.write_text("\\documentclass{article}\n\\begin{document}x\\end{document}\n", encoding="utf-8")
    (tmp_path / "latexmkrc").write_text("# use LuaLaTeX\n$pdf_mode = 4;\n", encoding="utf-8")
    m._compile(tex, tmp_path / "out")
    assert not any(flag in calls[0] for flag in ("-pdf", "-lualatex", "-xelatex"))
    (tmp_path / "latexmkrc").write_text("# $pdf_mode = 4;\n$bibtex_use = 2;\n", encoding="utf-8")
    calls.clear()
    m._compile(tex, tmp_path / "out")
    assert "-pdf" in calls[0]


def test_without_latexmk_the_engine_runs_with_biber(tmp_path, monkeypatch):
    calls = _record_runs(monkeypatch, {"pdflatex", "lualatex", "biber", "bibtex"})
    tex = tmp_path / "main.tex"
    tex.write_text("\\documentclass{article}\n\\usepackage{unicode-math}\n\\begin{document}x\\end{document}\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "main.bcf").write_text("", encoding="utf-8")
    m._compile(tex, out)
    assert [c[0] for c in calls] == ["lualatex", "biber", "lualatex", "lualatex"]


def test_without_latexmk_a_missing_engine_falls_back(tmp_path, monkeypatch):
    calls = _record_runs(monkeypatch, {"pdflatex"})
    tex = tmp_path / "main.tex"
    tex.write_text("\\documentclass{article}\n\\usepackage{fontspec}\n\\begin{document}x\\end{document}\n", encoding="utf-8")
    m._compile(tex, tmp_path)
    assert calls and all(c[0] == "pdflatex" for c in calls)


# --- DOCX ------------------------------------------------------------------


def test_docx_counts_words_before_references(tmp_path):
    path = tmp_path / "ms.docx"
    _build_docx(
        path,
        [
            "Title heading here",
            "one two three four",
            "References",
            "Smith ignored ignored ignored ignored",
        ],
    )
    # "Title heading here" (3) + "one two three four" (4) = 7.
    assert m.words_before_references(path) == 7


def test_docx_without_references_counts_all(tmp_path):
    path = tmp_path / "ms.docx"
    _build_docx(path, ["alpha beta", "gamma delta"])
    assert m.words_before_references(path) == 4


def test_docx_has_no_page_count(tmp_path):
    path = tmp_path / "ms.docx"
    _build_docx(path, ["body"])
    assert m.pages_before_references(path) is None


# --- PDF -------------------------------------------------------------------


def test_pdf_words_before_references(tmp_path):
    path = tmp_path / "ms.pdf"
    path.write_bytes(
        _build_pdf(
            pages=1,
            title="Body",
            body_lines=["alpha beta gamma", "References", "ignored ignored ignored"],
        )
    )
    text = m.manuscript_text(path)
    assert text is not None and "alpha beta gamma" in text
    # Everything from the "References" line on is dropped.
    assert "ignored" not in m.truncate_at_references(text)


def test_pdf_page_count_before_references(tmp_path):
    path = tmp_path / "ms.pdf"
    # References heading lands on the second page.
    body = ["main text only here"]
    pdf = _build_pdf(pages=3, title="Doc", body_lines=body)
    path.write_bytes(pdf)
    # No references anywhere -> full page count.
    assert m.pages_before_references(path) == 3


def test_pdf_page_count_stops_at_references(tmp_path):
    path = tmp_path / "ms.pdf"
    path.write_bytes(_build_pdf(pages=2, title="Doc", body_lines=["alpha", "References"]))
    # "References" appears on page 1, so one page precedes/contains the refs.
    assert m.pages_before_references(path) == 1


def test_non_pdf_returns_none_pages_even_if_supported_for_words(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "tex_toolchain", lambda: None)
    tex = _tex("body\n", tmp_path)
    assert m.words_before_references(tex) is not None
    assert m.pages_before_references(tex) is None


# --- ZIP LaTeX bundle ------------------------------------------------------


def test_zip_latex_bundle_word_count(tmp_path):
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("main.tex", "alpha beta gamma\n\\bibliography{ref}\nignored ignored\n")
        zf.writestr("ref.bib", "@article{x, title={ignored ignored ignored}}")
    assert m.words_before_references(path) == 3


def test_zip_without_tex_is_unsupported(tmp_path):
    path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("data.csv", "a,b,c\n")
    assert m.words_before_references(path) is None


# --- whole-document measures -----------------------------------------------


def test_total_words_includes_references(tmp_path):
    tex = _tex("alpha beta gamma\n\\bibliography{ref}\ndelta\n", tmp_path)
    # words_before_references stops at the bibliography; total_words does not.
    assert m.words_before_references(tex) == 3
    assert m.total_words(tex) == 4  # text after the bibliography marker counts too


def test_total_words_counts_full_pdf(tmp_path):
    path = tmp_path / "ms.pdf"
    path.write_bytes(_build_pdf(pages=1, title="Doc", body_lines=["alpha beta", "References", "gamma delta"]))
    before = m.words_before_references(path)
    total = m.total_words(path)
    assert total is not None and before is not None
    # The post-references words count toward the total but not the before-refs count.
    assert total > before


def test_total_pages_counts_full_pdf(tmp_path):
    path = tmp_path / "ms.pdf"
    path.write_bytes(_build_pdf(pages=3, title="Doc", body_lines=["alpha", "References"]))
    # References land on page 1, but the whole document is 3 pages.
    assert m.pages_before_references(path) == 1
    assert m.total_pages(path) == 3


def test_total_pages_uses_docx_cached_count(tmp_path):
    from tests.conftest import _CONTENT_TYPES, _RELS

    path = tmp_path / "ms.docx"
    app_xml = '<?xml version="1.0"?><Properties><Pages>5</Pages></Properties>'
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/document.xml", "<w:document/>")
        z.writestr("docProps/app.xml", app_xml)
    assert m.total_pages(path) == 5


def test_total_pages_docx_without_cached_count_is_none(tmp_path):
    # _build_docx writes no docProps/app.xml, so there is no cached page count.
    path = tmp_path / "ms.docx"
    _build_docx(path, ["body"])
    assert m.total_pages(path) is None


def test_total_pages_unsupported_format_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "tex_toolchain", lambda: None)
    tex = _tex("body\n", tmp_path)
    assert m.total_pages(tex) is None
    assert m.total_pages(tmp_path / "x.doc") is None


# --- unsupported formats ---------------------------------------------------


def test_unsupported_extension_returns_none(tmp_path):
    path = tmp_path / "ms.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0 legacy word binary")
    assert m.manuscript_text(path) is None
    assert m.words_before_references(path) is None
    assert m.pages_before_references(path) is None
    assert m.total_words(path) is None
    assert m.total_pages(path) is None


# ===========================================================================
# conftest sample-file builders
# ===========================================================================
#
# Sanity checks that the conftest sample-file builders produce valid files, so a
# builder regression surfaces here rather than as a confusing error downstream.


def test_manuscript_pdf_passes_pdf_checks(manuscript_pdf):
    data = manuscript_pdf.read_bytes()
    assert data.startswith(b"%PDF-")
    assert len(data) > 1024
    assert b"/Type /Page" in data

    # The validator's own PDF sanity check should report no issues.
    field = Field(id="manuscript_file", label="Manuscript", type="file", accept=[".pdf"])
    issues = _check_file_field(field, str(manuscript_pdf))
    assert issues == []


@pytest.mark.parametrize("ext", [".pdf", ".docx"])
def test_documents_build_for_each_extension(samples, ext):
    ms = samples.manuscript(ext)
    supp = samples.supplement(ext)
    assert ms.exists() and supp.exists()
    assert ms.suffix == ext and supp.suffix == ext
    if ext == ".docx":
        # A .docx is a zip with the core OOXML parts.
        with zipfile.ZipFile(ms) as z:
            names = set(z.namelist())
        assert {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= names


@pytest.mark.parametrize("ext", [".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pdf", ".svg"])
def test_figures_build_for_each_extension(samples, ext):
    fig = samples.figure("fig1", ext)
    assert fig.exists()
    assert fig.stat().st_size > 0
    if ext == ".svg":
        assert fig.read_text().lstrip().startswith("<?xml")
    elif ext != ".pdf":
        # Raster formats open as images of the requested size.
        with Image.open(fig) as img:
            assert img.size == (1200, 900)


def test_named_figure_fixtures(fig1_png, fig2_png):
    assert fig1_png.name == "fig1.png"
    assert fig2_png.name == "fig2.png"
    for fig in (fig1_png, fig2_png):
        with Image.open(fig) as img:
            assert img.format == "PNG"


def test_latex_bundle_is_valid_zip_of_sources(samples):
    bundle = samples.latex_bundle("manuscript_tex_bundle")
    assert bundle.name == "manuscript_tex_bundle.zip"

    with zipfile.ZipFile(bundle) as z:
        assert z.testzip() is None  # every member's CRC checks out
        names = set(z.namelist())
        main_tex = z.read("main.tex").decode("utf-8")
    # The bundle carries the LaTeX-like source files plus the figures it cites.
    assert {"main.tex", "ref.bib", "paperpush.cls", "paperpush.bst", "main.bbl", "figures/fig1.png", "figures/fig2.png"} <= names
    # main.tex is internally consistent with the other bundled files.
    assert "\\documentclass{paperpush}" in main_tex
    assert "\\bibliographystyle{paperpush}" in main_tex
    assert "\\bibliography{ref}" in main_tex
    assert "{figures/fig1.png}" in main_tex


def test_latex_bundle_is_deterministic(samples, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    first = samples.latex_bundle("a").read_bytes()
    # Build a second bundle from a fresh factory of the same type (avoid the
    # ambiguous 'import conftest' -- several conftest.py modules share that name).
    second = type(samples)(other).latex_bundle("b").read_bytes()
    # Same inputs -> byte-identical archive (fixed timestamps, sorted members).
    assert first == second


# ===========================================================================
# packaged agent docs
# ===========================================================================
#
# AGENTS.md lives at the repo root (where agent tooling looks for it), but a
# pip install only ships what is under paperpush/. scripts/sync_agent_docs.py
# mirrors it into paperpush/_docs/ so `paperpush --agent-guide` can serve it
# offline. These guard the two ways that can silently break: the copy drifting
# from the root file, and the copy not being packaged at all.

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_packaged_agent_guide_matches_root_agents_md():
    from scripts.sync_agent_docs import main as sync_main

    # --check writes nothing; it exits 1 when the packaged copy is stale.
    assert sync_main(["--check"]) == 0, "paperpush/_docs is stale -- run: python scripts/sync_agent_docs.py"

    packaged = (REPO_ROOT / "paperpush" / "_docs" / "agents.md").read_text(encoding="utf-8")
    # The body is carried verbatim; only a generated-file header is prepended.
    assert (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8") in packaged


def test_packaged_agent_guide_is_declared_as_package_data():
    # A wheel-only failure otherwise: the file imports fine from an editable
    # checkout but is absent from a pip install if the glob does not cover it.
    # Sliced out of the raw text rather than parsed -- tomllib is 3.11+ and this
    # project supports 3.10.
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = text.split("[tool.setuptools.package-data]", 1)[1].split("\n[", 1)[0]
    assert "_docs/*.md" in section


def test_agent_guide_flag_prints_the_guide(capsys):
    from paperpush.cli import main

    assert main(["--agent-guide"]) == 0
    out = capsys.readouterr().out
    # The contract an agent is meant to find, not just any output.
    assert "you are the extractor" in out
    assert "paperpush login --list" in out


def test_help_points_agents_at_the_guide(capsys):
    from paperpush.cli import build_parser

    build_parser().print_help()
    out = capsys.readouterr().out
    # --help is the discovery path an agent actually takes.
    assert "paperpush --agent-guide" in out
    assert "github.com/pachterlab/paperpush" in out
