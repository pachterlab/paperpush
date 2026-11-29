"""Regression tests for prose.spelling, prose.repeated_words, and prose.significant false alarms found in a
hand audit of validate's findings on accepted ICLR 2026 papers (validated as bare PDFs). Each test mirrors
one pattern with short synthetic text; the true positives the audit confirmed must keep firing."""

from __future__ import annotations

from pathlib import Path

import pytest

from paperpush import prose_check as pc
from paperpush import report
from paperpush import usage_check as u
from paperpush.database import Field, Venue
from paperpush.prose_check import repeated_words, run_checks
from paperpush.validate import Checks

needs_codespell = pytest.mark.skipif(pc.misspellings() is None, reason="needs codespell")

# A page whose PDF extraction runs inline math symbols into the words before them, as pypdf does.
_GLUED_PAGE = ("Inside the module for conceptck, the generators produce embeddings for each ofck sub-concepts. "
               "The probability ofci is calculated as a weighted mixture, whereg is the coupling part, and a predictorf "
               "gives the label. Here k is the number of concepts, t a timestep, h a function, and d the width of x.\n")


# --- spelling: a word run into an inline math symbol --------------------------------------------


@needs_codespell
def test_a_word_run_into_a_math_symbol_on_a_glued_page_is_not_a_typo():
    table = pc.misspellings()
    for text in ("before making a task prediction, allk mixed concept embeddings are concatenated",
                 "we analyze the error within a single step and drop the time indext in the following discussion",
                 "H is the operator corresponding to the zero-sum\nparth, and F is the operator",
                 "where N is the sequence length andd\nis the embedding dimension"):
        assert pc.spelling(_GLUED_PAGE + text, table) == [], text


@needs_codespell
def test_a_doubled_letter_typo_in_plain_prose_still_fires():
    table = pc.misspellings()
    # No other glued symbols on the page: "andd" is the author's typo.
    assert pc.spelling("We compare the baseline andd the proposed method on every dataset.", table) == ["'andd' (did you mean 'and'?)"]
    # A glued page does not hide typos that are not a word plus one letter.
    found = pc.spelling(_GLUED_PAGE + "to seperate whether models are better, we do not devide the advantage", table)
    assert [f.split("'")[1] for f in found] == ["seperate", "devide"]


@needs_codespell
def test_the_tail_of_a_name_split_at_its_accent_is_not_a_typo():
    table = pc.misspellings()
    # pdftotext gives "Körding" as "K¨ording"; "ording" is on codespell's list.
    assert pc.spelling("sensory stimuli from different sources (K¨ording et al., 2007). Using public data", table) == []
    assert pc.spelling("a dataset by K̈ording and colleagues", table) == []
    assert pc.spelling("The ording of the layers matters.", table) == ["'ording' (did you mean 'ordering'?)"]


# --- doubled words ---------------------------------------------------------------------------------


def test_figure_labels_on_lines_of_their_own_are_not_repeats():
    page = ("Published as a conference paper at ICLR 2026\nSMM\nnoise noise\nt RDMRESIDUAL DIRECTION\nRes\ndenoise\n"
            "guidance guidance\nRDM\nRes\nGate\nconv\ndenoise\nprior\nprior\n(a) Overall Architecture (b)Illustration of Residual-Guided Diffusion\n"
            "diffusion steps\nCondition t\nFigure 2: SRGDiff overview.")
    assert repeated_words(page, pdf=True) == []
    bars = "Counter Bicycle Garden Room\n3DGS 3DGS  w/o sorting\nFPS\nms\nms\nms\nms\nFigure 2:Sorting as the primary bottleneck."
    assert repeated_words(bars, pdf=True) == []
    assert repeated_words("training weight\nobjective function \nquery \nquery \nFigure 3: Overview of the algorithm.", pdf=True) == []


def test_an_algorithm_box_closing_into_body_text_is_not_a_repeat():
    text = "10:Update features (SBM Loss).\n11:end for\nfor representation learning than direct MSE minimization, which is justified."
    assert repeated_words(text, pdf=True) == []
    assert repeated_words("end while while the loss decreases we keep training", pdf=True) == []


def test_an_acronym_followed_by_the_same_word_in_lower_case_is_not_a_repeat():
    assert repeated_words("where X-axis denotes the input vector norm and Y-axis\ndenotes OF of this question.", pdf=True) == []
    assert repeated_words("Y-axis denotes OF of this question.") == []


def test_doubled_words_in_running_prose_still_fire():
    for text in ("we gradually lower the bit-width as memory memory becomes saturated; (2) we",
                 "(b) highly controllable, with with strong text-following abilities",
                 "pre-define a difficulty metric for queries, and and schedule them from easy to hard to improve",
                 "To evaluate the effectiveness of each approach, we use the the KL divergence (if the",
                 "we empirically investigate the\nthe effect of learning rate annealing on the final loss of the model",
                 "we use a for for loop here"):
        assert len(repeated_words(text, pdf=True)) == 1, text
    assert len(repeated_words("The the effect is large.")) == 1


# --- "significant": only say the paper reports tests when it does ------------------------------------

MANUSCRIPT = Field(id="manuscript_file", label="Manuscript", type="file")
VENUE = Venue(slug="testj", name="Test Venue", fields=[MANUSCRIPT])


def _significant(tmp_path: Path, body: str):
    doc = tmp_path / "ms.md"
    doc.write_text("# Title\n\n## Introduction\n\n" + body + "\n")
    checks = Checks()
    run_checks(checks, VENUE, {"manuscript_file": str(doc)})
    [result] = [r for r in checks.results if r.id == "prose.significant"]
    return result


def test_statistics_words_radii_and_norms_are_not_reported_tests():
    for text in ("We leverage user engagement statistics and dataset statistics in the Appendix.",
                 "The perturbation radius is ϵ p = 0.01 and the bound holds for ∥z∥ p = 0.5.",
                 "The best performance is achieved when p = 3, while p = 4 is worse.",
                 "Results are mean ± std over five seeds (0.81 ± 0.02).",
                 "We model intra-class statistical properties via a statistically grounded rule.",
                 "Two-sided markets and a two-sided matching are studied with Kruskal's algorithm."):
        assert not u.reports_statistics([text]), text


def test_named_tests_p_values_and_confidence_intervals_are_reported_tests():
    for text in ("All degradations are statistically significant, with 95% confidence intervals excluding zero.",
                 "Figures 6 and 7 provide the Friedman test results; Nemenyi test results agree.",
                 "Mutants grew faster (P < 0.05, t-test).",
                 "We used a paired Wilcoxon signed-rank test (p = 0.003).",
                 "The difference is significant (p<.01, two-sided Mann-Whitney U test)."):
        assert u.reports_statistics([text]), text


def test_plain_significant_without_tests_says_why_it_still_matters(tmp_path):
    result = _significant(tmp_path, "Despite significant progress, the benchmark is small. We report dataset statistics and ϵ p = 0.01.")
    assert result.status == report.WARNING
    message = result.issues[0].message
    assert "Despite »significant« progress" in message
    assert "reports statistical tests" not in message and "can take it as statistical significance" in message


def test_plain_significant_with_tests_keeps_the_stronger_message(tmp_path):
    result = _significant(tmp_path, "While significant progress is needed, the gap is clear.\n\nAll differences are statistically significant (p < 0.001, t-test).")
    assert result.status == report.WARNING
    assert "the manuscript reports statistical tests, so a reader may take it as one" in result.issues[0].message


# --- acronyms: a diagram's lettering run into a paragraph -------------------------------------------


def test_acronym_in_diagram_lettering_is_not_a_first_use():
    from paperpush import style_check as sc

    body = ["Noisy Points (n, d) Input Projection (n, 1, e) Layer Norm (n, 1, e) Embed (n, 1, e) Embed (n, 1, e) MH Self-Attention "
            "(n, 1, e) Layer Norm (n, 1, e) (n, 2, e) MH Cross-Attention (n, 1, e) PW Feedforward (n, 1, e) Output Projection (n, d) "
            "Timestep t (n, 1) Condition C (n, m) Noise (n, d) DiT Block (n, d) Layer Norm (n, 1, e) Output (n, d) "
            "where the simplex is standard and the optimal weights define the solution of the problem.",
            "We compare against Multi-Head Models (MH) and use the MH baseline throughout the experiments.",
            "The MH baseline is strong."]
    found = sc.acronyms(body)
    assert found.before_definition == []
    # The same acronym used bare in running prose before its definition still fires.
    body[0] = "We first run the MH baseline on every task, and then we turn to the other models in the study."
    assert [h.split("'")[1] for h in sc.acronyms(body).before_definition] == ["MH"]


def test_sampling_and_rl_values_are_not_p_values():
    assert not u.reports_statistics(["We sample with a temperature of 1.0 and a top-p value of 0.99.", "A Q-value ranking guides search; q-values are learned."])
