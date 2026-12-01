"""Nature Communications sign-in and dispatch."""

from unittest.mock import Mock

import pytest

from paperpush.database import get_venue
from paperpush.venues import get_runner, get_venue_impl, submission_base
from paperpush.venues.nature import main
from paperpush.venues.nature.nature_communications import PREVIOUS_INTERACTIONS

SLUG = "nature_communications"
PORTAL_URL = "https://mts-ncomms.nature.com/cgi-bin/main.plex"


def test_nature_communications_uses_its_own_sign_in():
    venue = get_venue(SLUG)
    impl = get_venue_impl(SLUG)
    assert venue.submission_url == impl.login_url == impl.variant.login_url == PORTAL_URL
    assert submission_base(SLUG) == SLUG
    assert impl.session_path() != get_venue_impl("nature").session_path()


def test_nature_communications_dispatches_to_shared_runner(monkeypatch):
    submit = Mock()
    monkeypatch.setattr(main, "submit_nature", submit)
    values = {"article_type": "Article"}
    get_runner(SLUG)(values, headless=True)
    assert submit.call_args.args == (values,)
    assert submit.call_args.kwargs["venue"] is get_venue_impl(SLUG)


def test_nature_communications_declarations_use_explicit_answers():
    page = Mock()
    get_venue_impl(SLUG).enter_declarations(
        page,
        {
            "research_square_dashboard": "yes",
            "transparent_peer_review": "yes",
            "clinical_trial": "yes",
            "clinical_trial_registered": "no",
            "in_review": "no",
            "previous_interactions": "Related content/promotion via a search engine (Google, Bing, Yahoo etc.), Other",
            "previous_interaction_details": "A fictional test interaction.",
            "apc_waiver": "yes",
        },
    )
    for selector in (
        "#clinical_trial_option_yes",
        "#clinical_trial_no",
        "input[name='research_square_in_review_ind'][value='0']",
        "#editorial_outreach_9",
        "#editorial_outreach_14",
        "#waiver_discount_ind",
        "#open_access_ind",
    ):
        page.locator.assert_any_call(selector)
    page.locator.return_value.fill.assert_called_with("A fictional test interaction.")


def test_nature_communications_form_matches_portal_options():
    fields = {field.id: field for field in get_venue(SLUG).fields}
    assert fields["previous_interactions"].options == list(PREVIOUS_INTERACTIONS)
    for field_id in ("authorship_confirmation", "research_square_dashboard", "transparent_peer_review"):
        assert fields[field_id].confirm
        assert fields[field_id].autofill == "never"


def test_nature_communications_requires_a_contributing_author_address():
    check_authors = get_venue_impl(SLUG).field_validators["authors"]
    with pytest.raises(ValueError, match="Author 1 needs an address"):
        check_authors("Dr | Jordan | Example | jordan@example.com | Example University | United States | Pasadena | no")


def test_nature_communications_pdf_review_enables_each_checkbox(monkeypatch):
    page = Mock()
    page.context.pages = [page]
    final_button = Mock()
    links = Mock()
    link = Mock()
    links.count.return_value = 1
    links.all.return_value = [link]
    box = Mock()
    page.locator.return_value.count.return_value = 1
    page.locator.return_value.all.return_value = [box]
    page.get_by_role.side_effect = lambda role, *, name, exact: final_button if name == main.BTN_FINAL_APPROVE else links
    actions = Mock()
    actions.attach_mock(link.click, "open_pdf")
    actions.attach_mock(box.check, "check_pdf")
    monkeypatch.setattr(main, "_wait_for_pdf_conversion", Mock())
    monkeypatch.setattr(main, "_click_button", Mock())

    main._advance_to_submission_review(page, get_venue_impl(SLUG).variant)

    assert [action[0] for action in actions.mock_calls] == ["open_pdf", "check_pdf"]
    final_button.wait_for.assert_called_once_with(state="visible")
    final_button.click.assert_not_called()
