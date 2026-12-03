from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PWTimeout

from paperpush.database import get_venue
from paperpush.requirements import get_requirements
from paperpush.validate import parse_authors
from paperpush.venues import get_runner, get_venue_impl
from paperpush.venues.snapp import main, scientific_reports


@pytest.mark.parametrize(
    ("url", "signed_in"),
    [
        ("https://submission.springernature.com/new-submission/41598/3?from=login", True),
        ("https://submission.springernature.com/new-submission/44573/3", False),
        ("https://idp-personal-authenticator.springernature.com/gateway", False),
        ("https://orcid.org/oauth/authorize", False),
    ],
)
def test_login_requires_return_to_the_scientific_reports_wizard(url, signed_in):
    page = Mock()
    page.url = url

    def wait_for_url(matches, *, timeout):
        assert timeout == 1000
        if not matches.search(url):
            raise PWTimeout("Wizard did not load")

    page.wait_for_url.side_effect = wait_for_url
    assert get_venue_impl("scientific_reports").is_logged_in(page, timeout_ms=1000) is signed_in


def test_scientific_reports_dispatches_to_snapp(monkeypatch):
    run = Mock()
    monkeypatch.setattr(main, "_ENGINE_RUN", run)
    values = {"article_type": "Article", "title": "An example"}
    get_runner("scientific_reports")(values, headless=True)
    assert run.call_args.args == (values,)
    assert run.call_args.kwargs["headless"] is True
    assert run.call_args.kwargs["venue"] is scientific_reports.VENUE


def test_registered_report_remains_eligible_for_validation():
    venue = get_venue("scientific_reports")
    requirements = get_requirements(venue.slug)
    article_type = next(field for field in venue.fields if field.id == requirements.article_type_field)
    assert "Registered Report" in article_type.options
    assert "Registered Report" in requirements.article_types
    with pytest.raises(ValueError, match="separate submission system"):
        get_runner(venue.slug)({"article_type": "Registered Report"})


def test_optional_uploads_use_the_correct_snapp_input(monkeypatch):
    page = Mock()
    page.locator.return_value.is_visible.return_value = True
    upload = Mock()
    monkeypatch.setattr(scientific_reports, "_upload", upload)
    scientific_reports.VENUE.upload_files(
        page,
        {"manuscript_file": "test.docx", "figure_files": "fig.png | Figure 1\nfig2.tif", "table_files": "table.xlsx"},
    )
    assert [(call.args[1], call.args[2]) for call in upload.call_args_list] == [
        ("#manuscript", ["test.docx"]),
        ("#figure", ["fig.png", "fig2.tif"]),
        ("#table", ["table.xlsx"]),
    ]


def test_review_leaves_preprint_and_terms_blank_without_author_values():
    page = Mock()
    scientific_reports.VENUE.enter_review(page, {})
    page.get_by_text.assert_not_called()
    page.get_by_role.assert_called_once_with("button", name="Submit manuscript", exact=True)
    page.get_by_role.return_value.wait_for.assert_called_once_with(state="visible")
    page.get_by_role.return_value.click.assert_not_called()


def test_withdrawn_registration_skips_the_preprint_question(monkeypatch):
    choose = Mock()
    monkeypatch.setattr(scientific_reports, "_choose", choose)
    page = Mock()
    page.get_by_role.return_value.is_checked.return_value = False

    scientific_reports.VENUE.enter_review(page, {"article_type": "Withdrawn Registration", "share_preprint": "no", "agree_terms": "yes"})

    choose.assert_not_called()
    page.get_by_text.assert_called_once_with(scientific_reports.TERMS, exact=True)
    page.get_by_text.return_value.click.assert_called_once_with()
    page.expect_response.assert_not_called()
    page.get_by_role.return_value.click.assert_not_called()
    with pytest.raises(ValueError, match="preprint sharing"):
        get_runner("scientific_reports")({"article_type": "Withdrawn Registration", "share_preprint": "yes"})


def test_autosave_waits_for_the_current_page_post(monkeypatch):
    page = Mock()
    page.url = "https://submission.springernature.com/new/submission/test/details?mode=edit"
    calls = []

    @contextmanager
    def expect_response(matches):
        calls.append("watch")
        response = Mock(url=page.url)
        response.request.method = "POST"
        assert matches(response)
        response.request.method = "GET"
        assert not matches(response)
        response.request.method = "POST"
        response.url = page.url.replace("/details", "/authors")
        assert not matches(response)
        yield
        calls.append("response")

    page.expect_response.side_effect = expect_response
    page.attempt.side_effect = lambda _, action: action(page)
    monkeypatch.setattr(scientific_reports, "_save", lambda _: calls.append("saved"))

    scientific_reports._edit(page, "Abstract", lambda: calls.append("edit"))

    assert calls == ["watch", "edit", "response", "saved"]


def test_author_columns_preserve_existing_prefix_and_read_two_affiliations():
    field = next(field for field in get_venue("scientific_reports").fields if field.id == "authors")
    raw = "Alex Example | alex@example.com | University A |  | yes | Pasadena | USA | Math | University B | Oxford | United Kingdom"
    [author] = parse_authors(raw, field.fields)
    assert author["corresponding"] is True
    assert scientific_reports._affiliations(author) == [
        ("University A", "Math", "Pasadena", "USA"),
        ("University B", "", "Oxford", "United Kingdom"),
    ]
