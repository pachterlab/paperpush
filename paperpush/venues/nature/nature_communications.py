"""Nature Communications on the shared Nature eJournalPress wizard."""

from ...validate import _multichoice_items
from ..recovery import step
from . import main

SEL_COLLECTION = "#special_section"
SEL_CLINICAL_TRIAL = "#clinical_trial_option_{answer}"
SEL_TRIAL_REGISTRATION = "#clinical_trial_{answer}"
SEL_IN_REVIEW = "input[name='research_square_in_review_ind'][value='{value}']"
SEL_PREVIOUS_INTERACTION = "#editorial_outreach_{code}"
SEL_INTERACTION_DETAILS = "#editorial_outreach_text"
SEL_HANDLING_EDITOR = "#editorial_outreach_ed_id"
SEL_APC_WAIVER = "#waiver_discount_ind"

PREVIOUS_INTERACTIONS = {
    "Interaction with a member of the editorial team during a site visit": 15,
    "Interaction with a member of the editorial team at a conference": 16,
    "Invitation from a member of the editorial team based on a preprint": 17,
    "Invitation from a member of the editorial team and not related to a preprint": 18,
    "Other interaction with a member of the editorial team not covered above": 19,
    "Submitted due to a webinar or other event held by the journal": 20,
    "Submitted due to a call for papers or as part of a collection": 21,
    "Content related to my submission was recently published by this journal": 8,
    "Related content/promotion via a search engine (Google, Bing, Yahoo etc.)": 9,
    "Related content/promotion on social media (Facebook, Twitter LinkedIn)": 10,
    "Related content/promotion on researcher networks (ResearchGate etc.)": 11,
    "Related content/promotion in an e-mail/e-alert": 12,
    "None of the above": 13,
    "Other": 14,
}


def _validate_authors(raw: str) -> str:
    for index, author in enumerate(main._parse_authors(raw, VENUE.variant), start=1):
        if author["corresponding"]:
            if not author["title"]:
                raise ValueError("The corresponding author needs a title.")
        elif not author["address_1"]:
            raise ValueError(f"Author {index} needs an address in address line 1.")
    return raw


FIELD_OPTION_LISTERS = main.FIELD_OPTION_LISTERS
FIELD_VALIDATORS = {**main.FIELD_VALIDATORS, "authors": _validate_authors}


class NatureCommunicationsVenue(main.EJPVenue):
    slug = "nature_communications"
    variant = main.Variant(
        slug,
        "Nature Communications",
        supp_label="Supplementary Info",
        has_external_consultation=False,
        submit_new_link="Submit Manuscript",
        validate_before_review=True,
        explicit_authorship_confirmation=True,
        pdf_review_enables_checkbox=True,
    )
    final_submit_names = (main.BTN_FINAL_APPROVE,)
    field_validators = FIELD_VALIDATORS

    def enter_subjects(self, page, values: dict) -> None:
        super().enter_subjects(page, values)
        collection = values.get("collection", "").strip()
        if collection:
            page.locator(SEL_COLLECTION).select_option(label=collection)

    def enter_declarations(self, page, values: dict) -> None:
        step("Declarations step")
        for field in ("research_square_dashboard", "transparent_peer_review"):
            if not main._is_yes(values.get(field, "")):
                raise ValueError(f"{field} must be yes before continuing.")
        page.locator(main.SEL_RESEARCH_SQUARE_DFA).check()
        main._enter_common_declarations(page, values)

        for field, selector in (
            ("clinical_trial", SEL_CLINICAL_TRIAL),
            ("clinical_trial_registered", SEL_TRIAL_REGISTRATION),
        ):
            answer = "yes" if main._is_yes(values.get(field, "")) else "no"
            page.locator(selector.format(answer=answer)).check()
        in_review = int(main._is_yes(values.get("in_review", "")))
        page.locator(SEL_IN_REVIEW.format(value=in_review)).check()

        field = next(field for field in self.variant.venue.fields if field.id == "previous_interactions")
        for label in _multichoice_items(field, values.get(field.id, "")):
            page.locator(SEL_PREVIOUS_INTERACTION.format(code=PREVIOUS_INTERACTIONS[label])).check()
        details = values.get("previous_interaction_details", "").strip()
        if details:
            page.locator(SEL_INTERACTION_DETAILS).fill(details)
        editor = values.get("previous_editor", "").strip()
        if editor:
            page.locator(SEL_HANDLING_EDITOR).select_option(label=editor)
        if main._is_yes(values.get("apc_waiver", "")):
            page.locator(SEL_APC_WAIVER).check()
        page.locator(main.SEL_OPEN_ACCESS).check()


VENUE = NatureCommunicationsVenue()
