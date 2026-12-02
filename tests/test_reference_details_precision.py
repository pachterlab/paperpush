"""False positives of the whole-record reference comparison found by a hand audit of accepted ICLR 2026 papers.

Each case is a reference the comparison misread, next to the true problem of the same shape it must
still report. The records are the registry's, inlined, so these run offline.
"""

from __future__ import annotations

import pytest

import paperpush.references as refs
from paperpush import reference_details as rd


def _people(*names):
    return [{"given": g, "family": f} for g, f in (n.split(" ", 1) for n in names)]


def _text(text: str, record: dict, doi: str = ""):
    return rd.detail_findings([rd.Matched("reference [1]", "paper.pdf", record, text=text, doi=doi, check_authors=False)])


def _messages(findings):
    return [f.detail for f in findings]


# --- ACM article numbers ------------------------------------------------------------------

ROUGHGARDEN = {
    "type": "journal-article",
    "DOI": "10.1145/3355900",
    "title": "Minimizing Regret with Multiple Reserves",
    "container-title": "ACM Transactions on Economics and Computation",
    "container-title-short": "ACM Trans. Econ. Comput.",
    "volume": "7",
    "issue": "3",
    "page": "1-18",
    "issued": {"date-parts": [[2019, 8, 31]]},
    "author": _people("Tim Roughgarden", "Joshua R. Wang"),
}
ROUGHGARDEN_TEXT = "Tim Roughgarden and Joshua R. Wang. Minimizing regret with multiple reserves. ACM Trans. Economics and Comput., {nums}, 2019. doi: 10.1145/3355900."


def test_acm_article_number_is_not_the_first_page():
    # "7(3):17:1-17:18" is article 17, pages 1-18.
    assert _text(ROUGHGARDEN_TEXT.format(nums="7(3):17:1-17:18"), ROUGHGARDEN, doi="10.1145/3355900") == []


def test_acm_article_number_matches_a_record_with_only_the_article_number():
    record = {**ROUGHGARDEN, "page": None, "article-number": "17"}
    assert _text(ROUGHGARDEN_TEXT.format(nums="7(3):17:1-17:18"), record, doi="10.1145/3355900") == []


def test_acm_pages_that_really_differ_are_still_reported():
    found = _messages(_text(ROUGHGARDEN_TEXT.format(nums="7(3):17:1-17:30"), ROUGHGARDEN, doi="10.1145/3355900"))
    assert any("pages end at 30" in f for f in found)
    record = {**ROUGHGARDEN, "page": None, "article-number": "17"}
    found = _messages(_text(ROUGHGARDEN_TEXT.format(nums="7(3):43:1-43:18"), record, doi="10.1145/3355900"))
    assert any("article number is 43 but the work is article 17" in f for f in found)


def test_a_plain_wrong_first_page_is_still_reported():
    found = _messages(_text(ROUGHGARDEN_TEXT.format(nums="7(3):17-34"), ROUGHGARDEN, doi="10.1145/3355900"))
    assert any("pages start at 17" in f for f in found)


def test_acm_article_pages_in_a_bib_entry():
    entry = refs.parse_bibtex(
        "@article{bates, author={Bates, Stephen and Angelopoulos, Anastasios}, title={Distribution-free, risk-controlling prediction sets}, "
        "journal={J. ACM}, volume={68}, number={6}, pages={43:1--43:34}, year={2021}}",
        "refs.bib",
    )[0]
    record = {
        "type": "journal-article",
        "title": "Distribution-free, Risk-controlling Prediction Sets",
        "container-title": "Journal of the ACM",
        "container-title-short": "J. ACM",
        "volume": "68",
        "issue": "6",
        "page": "1-34",
        "issued": {"date-parts": [[2021]]},
        "author": _people("Stephen Bates", "Anastasios Angelopoulos"),
    }
    assert rd.detail_findings([rd.Matched("bibliography entry 'bates'", "refs.bib", record, entry=entry, doi="10.1145/3478535", check_authors=False)]) == []


# --- journal names written another way ------------------------------------------------------

EJS = {
    "type": "journal-article",
    "title": "Finite-sample analysis of M-estimators using self-concordance",
    "container-title": ["Electronic Journal of Statistics"],
    "volume": "15",
    "issue": "1",
    "page": "326-391",
    "issued": {"date-parts": [[2021]]},
    "author": _people("Dmitrii M. Ostrovskii", "Francis Bach"),
}
WIRES = {
    "type": "journal-article",
    "title": "Principal component analysis",
    "container-title": ["WIREs Computational Statistics"],
    "short-container-title": ["WIREs Computational Stats"],
    "volume": "2",
    "issue": "4",
    "page": "433-459",
    "issued": {"date-parts": [[2010, 7]]},
    "author": _people("Hervé Abdi", "Lynne J. Williams"),
}


def test_run_together_journal_abbreviation_names_the_journal():
    text = "Dmitrii M. Ostrovskii and Francis Bach. Finite-sample analysis of m-estimators using self-concordance. EJSTAT, 15:326–391, 2021."
    assert _text(text, EJS) == []


def test_journal_long_name_names_its_short_brand():
    text = "Hervé Abdi and Lynne J Williams. Principal component analysis. Wiley interdisciplinary reviews: computational statistics, 2(4):433-459, 2010."
    assert _text(text, WIRES) == []


@pytest.mark.parametrize("cited", ["EJSTAT", "EJS", "Electron. J. Stat."])
def test_bib_journal_abbreviations(cited):
    assert rd.same_journal(cited, EJS) is True


@pytest.mark.parametrize("cited", ["Journal of Statistical Software", "Annals of Statistics", "JSS", "CoRR"])
def test_another_journal_is_still_another_journal(cited):
    assert rd.same_journal(cited, EJS) is False


def test_a_reference_naming_another_journal_is_still_reported():
    # Bölcskei et al. cite the arXiv version ("CoRR") of the SIAM paper.
    record = {**EJS, "container-title": ["SIAM Journal on Mathematics of Data Science"], "page": "8-45", "volume": "1"}
    text = "Helmut Bölcskei, Philipp Grohs, Gitta Kutyniok, and Philipp Petersen. Optimal approximation with sparsely connected deep neural networks. CoRR, abs/1705.01714, 2019."
    assert any("does not name the work's journal" in f for f in _messages(_text(text, record)))


def test_squash_needs_every_word_and_a_long_piece():
    assert rd._squashes("ejstat", ["electronic", "journal", "statistics"])
    assert rd._squashes("wires", ["wiley", "interdisciplinary", "reviews"])
    assert not rd._squashes("ejs", ["electronic", "journal", "statistics"])  # an acronym, tested exactly elsewhere
    assert not rd._squashes("jstat", ["electronic", "journal", "statistics"])


# --- book chapters ------------------------------------------------------------------------

ECCV = {
    "type": "book-chapter",
    "title": ["Reinforcement Learning Friendly Vision-Language Model for Minecraft"],
    "container-title": ["Lecture Notes in Computer Science", "Computer Vision – ECCV 2024"],
    "page": "1-17",
    "publisher": "Springer Nature Switzerland",
    "issued": {"date-parts": [[2024, 11, 21]]},
    "author": _people("Haobin Jiang", "Junpeng Yue", "Hao Luo", "Ziluo Ding", "Zongqing Lu"),
}
ICANN = {
    "type": "book-chapter",
    "title": ["Neural QSLIM for Mesh Autoencoders"],
    "container-title": ["Lecture Notes in Computer Science", "Artificial Neural Networks and Machine Learning – ICANN 2025"],
    "page": "51-65",
    "publisher": "Springer Nature Switzerland",
    "issued": {"date-parts": [[2025]]},
    "author": _people("Haoliang Zhang", "Xintong Li", "Jonghoon Kim", "Samuel Cheng", "Christian El Amm"),
}


def _incomplete(findings):
    return [f for f in findings if f.category == rd.INCOMPLETE]


def test_proceedings_named_without_its_series_is_complete():
    text = "Haobin Jiang, Junpeng Yue, Hao Luo, Ziluo Ding, and Zongqing Lu. Reinforcement learning friendly vision-language model for minecraft. InEuropean Conference on Computer Vision, 2024."
    assert _incomplete(_text(text, ECCV)) == []


def test_naming_the_book_or_the_series_is_enough():
    base = "Haobin Jiang, Junpeng Yue, Hao Luo, Ziluo Ding, and Zongqing Lu. Reinforcement learning friendly vision-language model for minecraft. In {book}, pp. 1-17. Springer, 2024."
    for book in ("Computer Vision – ECCV 2024", "European Conference on Computer Vision (ECCV)", "Lecture Notes in Computer Science"):
        assert _incomplete(_text(base.format(book=book), ECCV)) == [], book


def test_a_conference_name_short_of_the_book_title_is_still_incomplete():
    # The book is "Artificial Neural Networks and Machine Learning – ICANN 2025"; the entry leaves out half of it.
    text = "Haoliang Zhang, Xintong Li, Jonghoon Kim, Samuel Cheng, and Christian El Amm. Neural qslim for mesh autoencoders. InInternational Conference on Artificial Neural Networks, pp. 51–65. Springer, 2025a."
    found = _incomplete(_text(text, ICANN))
    assert len(found) == 1
    assert "Artificial Neural Networks and Machine Learning – ICANN 2025 (Lecture Notes in Computer Science)" in found[0].detail


def test_a_chapter_with_no_book_at_all_is_still_incomplete():
    text = "Haobin Jiang, Junpeng Yue, Hao Luo, Ziluo Ding, and Zongqing Lu. Reinforcement learning friendly vision-language model for minecraft. Springer, 2024."
    assert len(_incomplete(_text(text, ECCV))) == 1


ENCYCLOPEDIA = {
    "type": "book-chapter",
    "title": ["Neuro-Dynamic Programming"],
    "container-title": ["Encyclopedia of Optimization"],
    "page": "1-6",
    "publisher": "Springer Nature Switzerland",
    "issued": {"date-parts": [[2025]]},
    "author": _people("Dimitri P. Bertsekas"),
}


def test_a_book_is_not_a_later_same_titled_chapter():
    text = "Dimitri Bertsekas and John N Tsitsiklis. Neuro-Dynamic Programming. Athena Scientific, 1996."
    assert _text(text, ENCYCLOPEDIA) == []


def test_a_chapter_cited_in_its_own_year_without_its_book_is_still_incomplete():
    text = "Dimitri P. Bertsekas. Neuro-Dynamic Programming. Springer, 2025."
    assert len(_incomplete(_text(text, ENCYCLOPEDIA))) == 1


# --- Crossref's deleted-DOI placeholder ---------------------------------------------------

DELETED = {
    "type": "journal-article",
    "DOI": "10.1162/153244303321897735",
    "title": "10.1162/153244303321897735",
    "container-title": "CrossRef Listing of Deleted DOIs",
    "volume": "1",
    "publisher": "Unmaintained records",
    "issued": {"date-parts": [[2000]]},
    "source": "Crossref",
}


def test_deleted_doi_placeholder_is_not_compared_as_the_work():
    text = "Alexander Strehl and Joydeep Ghosh. Cluster ensembles — a knowledge reuse framework for combining multiple partitions. J. Mach. Learn. Res., 3:583–617, March 2003. doi: 10.1162/153244303321897735."
    found = _text(text, DELETED, doi="10.1162/153244303321897735")
    assert len(found) == 1
    message = found[0].detail
    assert "lists as deleted" in message and "10.1162/153244303321897735" in message
    # Not the placeholder's year or "journal".
    assert "2000" not in message and "does not name the work's journal" not in message
