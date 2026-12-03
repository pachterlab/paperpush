"""Scientific Reports on Springer Nature Snapp."""

from __future__ import annotations

import re
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout

from ..recovery import step
from .main import SnappVenue, Variant, _add_affiliation, _is_yes, _resolve_country, _split_name

WITHDRAWN_REGISTRATION = "Withdrawn Registration"
ARTICLE_TYPES = ("Article", WITHDRAWN_REGISTRATION)
LEGACY_PORTAL = "https://author-welcome.nature.com/41598"
WIZARD_START = "Start a new submission"
FINAL_SUBMIT = "Submit manuscript"
SAVE_STATUS = "#save-status"
FIGURE_TABLE_UPLOADS = "details:not([open]) > summary[data-figures-and-tables-summary]"
ATTACHMENTS = {
    "figure_files": "#figure",
    "table_files": "#table",
    "supplementary_files": "#supplementary",
    "additional_files": "#related",
}
DECLARATIONS = {
    "competing_interests": ("No, I declare that the", "Yes, the authors have"),
    "dual_publication": ("No, the results/data/figures", "Yes, some portion"),
    "third_party_material": ("No, all of the material is", "Yes, the manuscript contains"),
    "data_used": ("No or not applicable. This", "Yes. I used or generated"),
    "research_funding": ("No, this research did", "Yes, this research did"),
}
TERMS = "By submitting my article I agree with the publishing terms and conditions."


def _save(page) -> None:
    page.locator(SAVE_STATUS).filter(has_text=re.compile(r"^\s*Saved\b")).wait_for(state="visible")


def _edit(page, label: str, action) -> None:
    """Wait for this edit's autosave instead of accepting an earlier Saved status."""
    endpoint = page.url.split("?", 1)[0]

    def save_edit(_page):
        with page.expect_response(lambda response: response.request.method == "POST" and response.url.split("?", 1)[0] == endpoint):
            action()
        _save(page)

    page.attempt(f"Save {label}", save_edit)


def _fill(page, textbox, value: str, label: str) -> None:
    def fill_and_leave():
        textbox.fill(value)
        textbox.blur()

    current = textbox.evaluate("(element) => element.isContentEditable ? element.innerText : element.value")
    if current.rstrip("\n") != value:
        _edit(page, label, fill_and_leave)


def _select(page, control, label: str, *, option_label: str | None = None, value: str | None = None) -> None:
    if option_label is not None:
        if control.locator("option:checked").text_content().strip() != option_label:
            _edit(page, label, lambda: control.select_option(label=option_label))
    elif control.input_value() != value:
        _edit(page, label, lambda: control.select_option(value=value))


def _choose(page, role: str, text: str) -> None:
    control = page.get_by_role(role, name=text)
    control.wait_for(state="attached")
    if not control.is_checked():
        _edit(page, text, lambda: page.get_by_text(text, exact=False).click())


def _upload(page, selector: str, paths: list[str]) -> None:
    page.locator(selector).set_input_files(paths)
    for path in paths:
        page.get_by_role("link", name=f"Download file {Path(path).name}", exact=True).first.wait_for(state="visible")
    _save(page)


def _file_paths(value: str) -> list[str]:
    return [path for line in value.splitlines() if (path := line.split("|", 1)[0].strip())]


def _affiliations(author: dict) -> list[tuple[str, str, str, str]]:
    return [
        (
            institution,
            author.get(f"{prefix}department", ""),
            author.get(f"{prefix}city", ""),
            author.get(f"{prefix}country", ""),
        )
        for prefix in ("", "other_")
        if (institution := author.get(f"{prefix}affiliation"))
    ]


def _affiliation_label(affiliation: tuple[str, str, str, str], countries: list[str]) -> str:
    institution, department, _, country = affiliation
    return ", ".join(part for part in (institution, _resolve_country(country, countries), department) if part)


def _funding_rows(values: dict) -> list[tuple[str, str, int]]:
    rows = []
    author_count = sum(bool(line.strip()) for line in values.get("authors", "").splitlines())
    for line in values.get("funding", "").splitlines():
        if not line.strip():
            continue
        funder, grant, number, *_ = [part.strip() for part in line.split("|")] + ["", ""]
        if number and (not number.isdecimal() or not 1 <= int(number) <= author_count):
            raise ValueError("Each Scientific Reports funding author number must identify an author row.")
        rows.append((funder, grant, int(number or "1") - 1))
    return rows


class ScientificReportsVenue(SnappVenue):
    slug = "scientific_reports"
    variant = Variant(slug, "Scientific Reports", "41598")
    logged_in_role = "heading"
    logged_in_names = (WIZARD_START,)
    logged_in_present_means_in = True
    default_article_type = "Article"
    final_submit_names = (FINAL_SUBMIT,)

    def is_logged_in(self, page, *, timeout_ms: int | None = None) -> bool:
        # A portal error or an ORCID consent screen can also omit the sign-in inputs.
        if page.url.split("?", 1)[0] != self.variant.new_submission_url:
            try:
                page.wait_for_url(re.compile(rf"^{re.escape(self.variant.new_submission_url)}(?:\?|$)"), timeout=timeout_ms or self.logged_in_timeout_ms)
            except PWTimeout:
                return False
        return super().is_logged_in(page, timeout_ms=timeout_ms)

    def check_submission_values(self, values: dict, article_type: str) -> None:
        if article_type not in ARTICLE_TYPES:
            raise ValueError(f"Scientific Reports routes {article_type} through a separate submission system. Open {LEGACY_PORTAL} to select it.")
        if article_type == WITHDRAWN_REGISTRATION and _is_yes(values.get("share_preprint", "")):
            raise ValueError("Scientific Reports offers Research Square preprint sharing for research articles only.")
        _funding_rows(values)

    @staticmethod
    def start_submission(page, article_type: str) -> None:
        page.get_by_label("Article type:", exact=True).select_option(label=article_type)
        page.get_by_role("button", name="Start submission", exact=True).click()
        page.get_by_role("heading", name="Files", level=1, exact=True).wait_for(state="visible")

    @staticmethod
    def upload_files(page, values: dict) -> None:
        if manuscript := values.get("manuscript_file", "").strip():
            _upload(page, "#manuscript", [manuscript])
        for field, selector in ATTACHMENTS.items():
            if paths := _file_paths(values.get(field, "")):
                step(f"Files page: {field.replace('_', ' ')}")
                if field in ("figure_files", "table_files") and page.locator(FIGURE_TABLE_UPLOADS).is_visible():
                    page.locator(FIGURE_TABLE_UPLOADS).click()
                _upload(page, selector, paths)

    @staticmethod
    def enter_details(page, values: dict) -> None:
        if collection := values.get("collection", "").strip():
            _select(page, page.get_by_label("Collection", exact=True), "Collection", option_label=collection)
        for field, label in (("title", "Title"), ("abstract", "Abstract")):
            if value := values.get(field, ""):
                _fill(page, page.get_by_role("textbox", name=label, exact=True), value, label)
        if cover_letter := values.get("cover_letter", "").strip():
            _upload(page, "#cover_letter", [cover_letter])

    @staticmethod
    def enter_authors(page, authors: list[dict], contributions: str, countries: list[str]) -> None:
        affiliations = [_affiliations(author) for author in authors]
        for institution in dict.fromkeys(affiliation for pair in affiliations for affiliation in pair):
            _add_affiliation(page, *institution, countries)

        # Snapp may have extracted author rows from the uploaded manuscript. Reuse
        # each existing row by position and remove any surplus from this new draft.
        rows = page.locator('#author-editor [data-test="author"]')
        rows.first.wait_for(state="visible")
        existing = rows.count()
        for index in range(existing - 1, len(authors) - 1, -1):
            remove = page.get_by_test_id(f"author-{index}").get_by_role("button", name="remove author", exact=True)
            _edit(page, "author removal", remove.click)

        for index, (author, addresses) in enumerate(zip(authors, affiliations)):
            step(f"Authors page: author {index + 1}")
            if index >= existing:
                _edit(page, "new author row", page.get_by_role("button", name="Add another author", exact=True).click)
            row = page.get_by_test_id(f"author-{index}")
            given, family = _split_name(author["name"])
            for label, value in (("Given names", given), ("Family name", family), ("Email (Institutional email if you have one)", author["email"])):
                _fill(page, row.get_by_role("textbox", name=label, exact=True), value, label)
            primary = _affiliation_label(addresses[0], countries) if addresses else "No affiliation"
            _select(page, row.get_by_label("Primary affiliation", exact=True), "Primary affiliation", option_label=primary)
            other = row.get_by_label("Other affiliation (optional)", exact=True)
            if len(addresses) == 2:
                _select(page, other, "Other affiliation", option_label=_affiliation_label(addresses[1], countries))
            else:
                _select(page, other, "Other affiliation", value="")

        if authors:
            corresponding = next((i for i, author in enumerate(authors) if author["corresponding"]), 0)
            _select(page, page.locator("#primary-corresponding-author"), "Responsible corresponding author", value=str(corresponding))
            for index, author in enumerate(authors):
                if index == corresponding or not (value := author.get("also_corresponding", "")):
                    continue
                field_id = f"other-corresponding-authors-{index}"
                if page.locator(f"#{field_id}").is_checked() != _is_yes(value):
                    _edit(page, f"Other corresponding author {index + 1}", page.locator(f'label[for="{field_id}"]').click)
        if contributions:
            _fill(page, page.get_by_role("textbox", name="Author Contributions Statement", exact=True), contributions, "Author contributions")

    @staticmethod
    def enter_declarations(page, values: dict) -> None:
        if _is_yes(values.get("agree_apc", "")):
            _choose(page, "checkbox", "By submitting my article I agree to pay the APC")
        for field, (no, yes) in DECLARATIONS.items():
            if value := values.get(field, "").strip():
                _choose(page, "radio", yes if _is_yes(value) else no)
            if field == "dual_publication" and _is_yes(values.get("author_consent", "")):
                _choose(page, "checkbox", "I confirm the corresponding author has read the journal policies")
        for trigger, field, label in (
            ("competing_interests", "competing_interests_statement", "Specify your competing interests"),
            ("dual_publication", "dual_publication_statement", "Identify results/data/figures taken"),
            ("data_used", "data_availability_statement", "The statement added here will replace"),
        ):
            if _is_yes(values.get(trigger, "")) and (value := values.get(field, "")):
                _fill(page, page.get_by_role("textbox", name=label), value, field.replace("_", " "))
        if acknowledgements := values.get("acknowledgements", ""):
            _fill(page, page.get_by_role("textbox", name="Acknowledgements (optional)", exact=True), acknowledgements, "Acknowledgements")
        if _is_yes(values.get("research_funding", "")):
            for funder, grant_id, author_index in _funding_rows(values):
                page.get_by_label("Author with funding", exact=True).select_option(str(author_index))
                page.get_by_role("textbox", name="Funder name (E.g. UK Space Agency)", exact=True).fill(funder)
                if grant_id:
                    page.get_by_role("textbox", name="Grant ID (optional)", exact=True).fill(grant_id)
                _edit(page, "funding row", page.get_by_test_id("save-add-funding-button").click)

    @staticmethod
    def enter_review(page, values: dict) -> None:
        preprint = values.get("share_preprint", "").strip()
        if preprint and values.get("article_type", "").strip() != WITHDRAWN_REGISTRATION:
            name = "Yes, all authors agree to post this work" if _is_yes(preprint) else "No, we don’t want to post our work"
            _choose(page, "radio", name)
        if _is_yes(values.get("agree_terms", "")):
            # Verify the final form's checkbox directly. Some review paths
            # update it before an autosave response is available.
            terms = page.get_by_role("checkbox", name=TERMS, exact=True)
            terms.wait_for(state="attached")
            if not terms.is_checked():
                page.get_by_text(TERMS, exact=True).click()
        page.get_by_role("button", name=FINAL_SUBMIT, exact=True).wait_for(state="visible")


VENUE = ScientificReportsVenue()
