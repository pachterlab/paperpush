"""citations.duplicate_captions, citations.panels, and bibliography.uncited false alarms from the
precision audit of validate findings on accepted ICLR 2026 papers, mirrored with short synthetic text:

- duplicate captions: a citation that wraps to the start of a line ("illustrated in Figure 1 and" /
  "Figure 2. For all b > 0") read as a second caption, and a long table's "(Continued)" caption read
  as a second item with the same number;
- panels: "Fig. 1(a) and (b)" not read as citing (b); "Liu et al. (2020), Figure 2(a)" read as Liu's
  figure; a roman sub-panel "Fig. 5(i)" read as panel i; a legend that ran into the body text taking
  in another figure's panels ("Figure 5(a)") and the next page's sub-captions;
- uncited: a citation split by a page break with a table between the halves ("(Seed" ... "et al.,
  2025)", "(Mi-" ... "haylov et al., 2018)"); "Umut ¸ Sim¸ sekli" (a cedilla set apart by extraction)
  glued into "UmutŞimşekli"; yearless citations "(Google DeepMind)" and "Ju et al."; "Yu. A. Malkov"
  read as the surname "Yu".

The audit's correct findings of each kind must still fire.
"""

from pathlib import Path

from paperpush import bibliography_check as B
from paperpush import citation_check as C

# Full-measure prose lines, so the lines under test stand out as short or long.
FILLER = "\n".join(["This is a full line of ordinary body text that runs to the right margin of the page here."] * 12)


def _captions(text: str) -> list[C.Caption]:
    return [C.Caption(m.series, m.number, body) for m, _, body in C._caption_blocks(text)]


# --- duplicate captions -------------------------------------------------------------------------


def test_citation_wrapped_after_a_preposition_or_conjunction_is_no_caption():
    text = (
        FILLER + "\n"
        "Figure 1: Relationship between phi and theta in the model.\n"
        "Figure 2: Relationship between the coefficient and phi.\n"
        + FILLER + "\n"
        "the coefficient are illustrated in Figure 1 and\n"
        "Figure 2. For all b > 0, the coefficient reaches its maximum with theta = 1.\n"
        "Meta-evaluation results across all model combinations are summarized in\n"
        "Fig. 2. The barplots indicate that performance differences are minimal.\n"
    )
    found = C.mentions(text)
    assert [(m.number, m.caption) for m in found if m.series == "figure"] == [(1, True), (2, True), (1, False), (2, False), (2, False)]
    assert C.duplicate_caption_problems(_captions(text)) == []


def test_two_real_captions_with_one_number_still_reported():
    text = FILLER + "\nFigure 2: Encoder variants for image reconstruction.\n" + FILLER + "\nFigure 2: Feature map visualizations of three encoders.\n" + FILLER
    assert C.duplicate_caption_problems(_captions(text)) == ["2 different captions are numbered Figure 2; give each item its own number"]


def test_a_continued_table_is_one_item():
    found = [
        C.Caption("table", 11, "Table 11: Examples of models failures on the MCIF benchmark (non-exhaustive). # Model Task Output 1 Ola REC"),
        C.Caption("table", 11, "Table 11: Examples of models failures on the MCIF benchmark (non-exhaustive). (Continued) 3 Gemini 2.5 Flash TRANS"),
    ]
    assert C.duplicate_caption_problems(found) == []
    # Two different tables under one number are still reported, "continued" in one of them or not.
    found[1] = C.Caption("table", 11, "Table 11: Results of the second run, which continued for ten more epochs.")
    assert C.duplicate_caption_problems(found) == ["2 different captions are numbered Table 11; give each item its own number"]


def test_identical_captions_of_two_items_still_reported():
    found = [C.Caption("figure", 4, "Figure 4: Comparison of estimated kernels from different Blind-SR methods."), C.Caption("figure", 8, "Figure 8: Comparison of estimated kernels from different Blind-SR methods.")]
    assert len(C.duplicate_caption_problems(found)) == 1


def test_a_legend_ends_where_the_body_text_resumes():
    text = (
        FILLER + "\n"
        "Figure 4: Training loss and cosine similarity between the value matrix of the transformer and the teacher CNN.\n"
        "truth value matrix of the teacher model. Furthermore, Figure 5(a) provides the heatmap and Figure 5(b) and\n"
        "Figure 5(c) respectively present heatmaps of attention scores at convergence for the transformers here.\n"
        "8\n"
        "Published as a conference paper at ICLR 2026\n"
        "(a) teacher CNN (b) ReLU result (c) Leaky ReLU result (d) Example image regions\n"
        "Figure 5: Heatmaps of attention scores.\n"
        + FILLER + "\nPublished as a conference paper at ICLR 2026\n" + FILLER + "\nPublished as a conference paper at ICLR 2026\n"
    )
    legend = dict((n, l) for n, _, l in C.legends(text))[4]
    assert legend.endswith("teacher CNN.")
    assert C.caption_panels(legend) == []
    # A panel label or a lowercase statistic opening the next line is the legend going on.
    text = FILLER + "\nFigure 1: a, Overview of the pipeline used for all of the experiments in this study here.\nb, Detail of the encoder. c, Decoder.\n" + FILLER
    assert C.caption_panels(dict((n, l) for n, _, l in C.legends(text))[1]) == ["a", "b", "c"]


# --- panels ---------------------------------------------------------------------------------------


def test_parenthesized_panel_after_and_is_cited():
    text = "We visualize the matrices. Fig. 1(a) and (b) demonstrate the distributions. From Fig. 1(c) and (d), it is evident that the error grows."
    assert [(c.number, c.letter) for c in C.panel_mentions(text)] == [(1, "a"), (1, "b"), (1, "c"), (1, "d")]
    assert C.uncited_panel_problems(C.panel_mentions(text), {1: ["a", "b", "c", "d"]}) == []
    # Still forward only: "(a)" after "Fig. 2(b) and" is no panel of Figure 2.
    assert [c.letter for c in C.panel_mentions("Fig. 2(b) and (a) the baseline.")] == ["b"]


def test_figure_after_a_narrative_citation_and_comma_is_the_papers_own():
    text = "Inspired by the analysis in Liu et al. (2020), Figure 2(a) displays the softmax probability distributions, while Figure 2(b) shows the logits."
    assert [c.letter for c in C.panel_mentions(text)] == ["a", "b"]
    # Another paper's figure is still left out.
    assert C.panel_mentions("as reported by Smith et al. (2020) Fig. 3b and (Lee et al., Fig. 2a)") == []


def test_roman_sub_panels_are_not_panel_i():
    text = "Fig. 5(i) shows a Bitcoin subgraph. Fig. 5(ii) presents three subgraphs. Then Fig. 5(b)(i) shows an attack and Fig. 5(b)(ii) its explanation."
    cites = C.panel_mentions(text)
    assert [c.letter for c in cites] == ["b", "b"]
    assert C.panel_order_problems(cites)[0] == []
    # Without roman numerals beside it, "(i)" is a panel.
    assert [c.letter for c in C.panel_mentions("Panels Fig. 5(h) and Fig. 5(i) show it.")] == ["h", "i"]


def test_a_panel_cited_by_number_in_a_legend_is_not_the_legends_own():
    assert C.caption_panels("Figure 4: Training loss. Furthermore, Figure 5(a) provides the heatmap; Figure 5(b) and 5(c) the rest.") == []
    assert C.caption_panels("Figure 2: (a) Softmax probabilities and (b) raw logits on CIFAR-10 (c) and ImageNet.") == ["a", "b", "c"]


def test_panel_cited_out_of_order_still_reported():
    text = "as shown in Figure 4b, the method works. Later, as shown in Figure 4a, the accuracy is 37.7%."
    assert C.panel_order_problems(C.panel_mentions(text))[0] == ["Fig. 4b is first cited before Fig. 4a; panels are usually lettered in the order the text first cites them (citing an earlier panel again later is fine)"]


# --- uncited references ---------------------------------------------------------------------------


class _Doc:
    page_texts = None
    is_docx = False
    is_tex = False
    tex_source = None

    def __init__(self, text: str):
        self.text = text


def _uncited(body: str, tail: str) -> list[str]:
    bib = B._text_bibliography(_Doc(body + "\nREFERENCES\n" + tail), Path("x.pdf"))
    return [r.label for r in bib.refs if r.key not in bib.cited]


TAIL_PAD = "Alice Smith and Bob Jones. A paper about things. In Proceedings of a Conference, 2020.\n"


def test_citation_split_by_a_page_break_and_a_table():
    body = (
        "We analyze the response lengths of the thinking model ( Seed\n"
        "4\n"
        "Published as a conference paper at ICLR 2026\n"
        "Table 1: Datasets.\n"
        "Source Samples Source Samples\n"
        "GeoQA (Chen\n"
        "et al., 2021) 5K UniGeo 16K\n"
        "IconQA 107K\n"
        "et al. , 2025) on these samples. Then OpenBookQA (Mi-\n"
        "6\n"
        "Published as a conference paper at ICLR 2026\n"
        "Table 2: Performance.\n"
        "Dense 84.5 30.4\n"
        "haylov et al., 2018), and the ARC tasks (Smith & Jones, 2020).\n"
    )
    tail = (
        "Wei Chen, Bo Li, and Ann Wu. Geoqa: a benchmark. In Proceedings of ACL, 2021.\n"
        "Todor Mihaylov, Peter Clark, and Tushar Khot. Can a suit of armor conduct electricity? In EMNLP, 2018.\n"
        "ByteDance Seed, Jiaze Chen, and Tiantian Fan. Seed1.5-thinking: Advancing reasoning models. arXiv preprint, 2025.\n"
        + TAIL_PAD
    )
    assert _uncited(body, tail) == []
    assert B._citations_split_by_floats(body) == ["(Seed et al. , 2025) on these samples. Then OpenBookQA (Mi-", "(Mihaylov et al., 2018), and the ARC tasks (Smith & Jones, 2020)."]


def test_split_accent_opening_a_word():
    assert B.join_split_accents("Umut ¸ Sim¸ sekli, Ozan Sener") == "Umut Şimşekli, Ozan Sener"
    assert B.join_split_accents("((Camuto et al., 2021), (¸ Sim¸ sekli et al., 2021))") == "((Camuto et al., 2021), (Şimşekli et al., 2021))"
    assert B.join_split_accents("Stefan Schl ¨uter and Piotr Doll ´ar") == "Stefan Schlüter and Piotr Dollár"
    body = "related to fractal geometry ((Camuto et al., 2021), (¸ Sim¸ sekli et al., 2021)) and (Smith & Jones, 2020)."
    tail = "Alexander Camuto and George Deligiannidis. Fractal structure. In NeurIPS, 2021.\nUmut ¸ Sim¸ sekli, Ozan Sener, and Murat A Erdogdu. Hausdorff dimension, heavy tails, and generalization. In NeurIPS, 2021.\n" + TAIL_PAD
    assert _uncited(body, tail) == []


def test_yearless_citations_of_an_organization_and_of_a_yearless_entry():
    body = (
        "a reasoning model Gemini-2.5-Pro (Google\nDeepMind) and others (Smith & Jones, 2020). Recent spoken dialogue generation (Nari Labs, 2025; Ju et al.; Zhu et al., 2025) "
        "and web video datasets (Ju et al., 2024)."
    )
    tail = (
        "Google DeepMind. Gemini 2.5 pro. https://deepmind.google/technologies/gemini/pro/, 2025.\n"
        "Xuan Ju, Yiming Gao, and Ying Shan. Miradata: A large-scale video dataset. In NeurIPS, 2024.\n"
        "Zeqian Ju, Dongchao Yang, and Kai Shen. Mooncast: High-quality zero-shot podcast generation. In The Thirty-ninth Annual Conference on Neural Information Processing Systems. "
        "Taekyung Ki and Dongchan Min. Float: Generative motion latent flow matching. In ICCV, 2025.\n"
        "Nari Labs. Dia. https://github.com/nari-labs/dia, 2025.\n"
        "Wei Zhu and Bo Li. Zipvoice-dialog. arXiv preprint, 2025.\n"
        + TAIL_PAD
    )
    assert _uncited(body, tail) == []
    # Without the yearless "Ju et al.", the yearless entry is reported.
    assert _uncited(body.replace(" Ju et al.;", ""), tail) == ["Ju (2025)"]


def test_two_letter_given_name_abbreviation_is_not_the_surname():
    body = "approximate nearest-neighbor search (HNSW; (Malkov and Yashunin, 2020)) and (Smith & Jones, 2020)."
    tail = "Yu. A. Malkov and D. A. Yashunin. Efficient and robust approximate nearest neighbor search. IEEE TPAMI, 42(4):824-836, 2020.\n" + TAIL_PAD
    assert _uncited(body, tail) == []
    assert B._surname_candidates("Yu. A. Malkov and D. A. Yashunin. Efficient search. IEEE TPAMI, 2020.") == ["Yu", "Malkov"]


def test_reference_list_only_entry_still_reported():
    body = "Prior work (Smith & Jones, 2020) and (Chen et al., 2021)."
    tail = "Wei Chen, Bo Li, and Ann Wu. Geoqa. In ACL, 2021.\nSteven M Peterson, Satpreet H Singh, and Benjamin Dichter. AJILE12: Long-term naturalistic human intracranial neural recordings. Scientific Data, 2022.\n" + TAIL_PAD
    assert _uncited(body, tail) == ["Peterson (2022)"]
