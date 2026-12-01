"""Acronym check: false positives from a Nature Communications manuscript (varseek).

A schematic's labels in a PDF's page text read as a use before the Methods defined the term, an
acronym spelled out in square brackets inside a parenthesis was not seen as defined, a URL path
counted as the full term written out again, and file-format names (FASTQ, FASTA) were reported as
never spelled out.
"""

from __future__ import annotations

from paperpush import style_check as sc


def _names(hits: list[str]) -> list[str]:
    return [h.split("'")[1] for h in hits]


def test_square_bracket_definition_inside_a_parenthesis_counts():
    body = [
        "For transcriptome-derived variants, we use the cDNA position (with untranslated regions [UTRs]) rather than the coding sequence.",
        "Reads in the UTRs are kept, and UTR variants are scored separately.",
    ]
    found = sc.acronyms(body)
    assert found.undefined == [] and found.before_definition == []


def test_square_brackets_without_a_matching_term_are_not_a_definition():
    body = [
        "This is supported by earlier work [ABC], which reported the effect.",
        "The ABC result was later confirmed, and ABC remains the reference.",
    ]
    assert _names(sc.acronyms(body).undefined) == ["ABC"]


def test_figure_labels_in_page_text_are_not_prose():
    debris = (
        "…WT VCRS * … … * … … … * •Coincidence •Low complexity <k <k Flank cutoff and optimization …… "
        "Filter VCRSs with kmer overlap to WT Long flanks a b WT VCRS c VCRS * w WT, allele 1 WT, allele 2 * * "
        "•Low complexity (local) * WT, allele 2 * * WT, allele 1 k>w+1 k=w+1 X e * WT, allele 1"
    )
    assert not sc._counts(debris)
    body = [
        debris,
        "To ensure that sequences do not share k-mers with their wild-type (WT) counterparts, the flank is shortened.",
        "Sequences that share a k-mer with their WT counterpart are removed.",
    ]
    assert sc.acronyms(body).before_definition == []


def test_math_heavy_prose_still_counts():
    p = (
        "The lower bound on the Bayes risk gives the claimed upper bound on the excess risk uniformly in A. "
        "It therefore suffices to bound the Bayes risk of the estimator with prior variance 1 and posterior "
        "variance Var(S | X) = (1 + d)-1, where d is the signal strength and k the number of components, "
        "so the canonical correlation between S and the image is fixed by d alone."
    )
    assert sc._counts(p)


def test_full_term_in_a_url_is_not_written_out_again():
    body = [
        "COSMIC consists of multiple projects, including the Cancer Mutation Census (CMC), and others.",
        "We genotyped cells against the CMC.",
        "The CMC was downloaded from https://cancer.sanger.ac.uk/cosmic/download/cancer-mutation-census/v101/alldata-cmc.",
    ]
    assert sc.acronyms(body).expanded_after_definition == []


def test_file_format_names_need_no_definition():
    body = [
        "The screening step involves FASTQ preprocessing with fastp.",
        "Variants are supplied as a list or FASTA file, and FASTQ files are read from disk with the FASTA index.",
    ]
    assert sc.acronyms(body).undefined == []
