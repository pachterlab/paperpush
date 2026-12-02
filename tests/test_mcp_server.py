"""Tests for the MCP server's tool functions.

The tools are plain functions (see :mod:`paperpush.mcp_server`), so these call
them directly -- no MCP client, and no ``mcp`` install needed for anything but
the one registration test at the bottom.

The autouse ``_isolate_user_state`` fixture in ``conftest`` already points
credential storage at ``tmp_path`` with the keyring disabled, so the login tests
here never touch the developer's real keychain.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from paperpush.subfile import load as subfile_load

from paperpush import credentials, mcp_server
from paperpush.database import get_venue, list_venues

VENUE = "biorxiv"
LOGINLESS_VENUE = "combinatorica"


# --- helpers ---------------------------------------------------------------


def test_resolve_leaves_absolute_paths_alone(tmp_path):
    assert mcp_server._resolve(str(tmp_path / "a.sub")) == tmp_path / "a.sub"


def test_resolve_uses_base_for_relative_paths(tmp_path):
    assert mcp_server._resolve("a.sub", str(tmp_path)) == tmp_path / "a.sub"


def test_slug_from_reference_accepts_slug_and_filename():
    assert mcp_server._slug_from_reference(VENUE) == VENUE
    assert mcp_server._slug_from_reference(f"{VENUE}.sub") == VENUE
    assert mcp_server._slug_from_reference(f"/tmp/nowhere/{VENUE}.sub") == VENUE


def test_slug_from_reference_prefers_the_venue_recorded_in_the_file(tmp_path):
    """The file is the authority on which venue it targets, not its name."""
    path = tmp_path / "renamed.sub"
    mcp_server.create_subfile(VENUE, str(path))
    assert mcp_server._slug_from_reference(str(path)) == VENUE


def test_slug_from_reference_rejects_blank():
    with pytest.raises(ValueError, match="required"):
        mcp_server._slug_from_reference("   ")


# --- venue catalogue -------------------------------------------------------


def test_list_supported_venues_matches_the_database():
    listed = mcp_server.list_supported_venues()
    assert [v["slug"] for v in listed] == [v.slug for v in list_venues()]
    assert all(v["field_count"] > 0 for v in listed)


def test_describe_venue_carries_fields_and_roles():
    described = mcp_server.describe_venue(VENUE)
    assert described["slug"] == VENUE
    assert described["default_subfile_name"] == f"{VENUE}.sub.txt"
    roles = {f["id"]: f["role"] for f in described["fields"]}
    assert roles["title"] == "extract"
    assert roles["manuscript_file"] == "filemap"
    assert roles["license"] == "never"


def test_unknown_venue_error_lists_the_supported_ones():
    with pytest.raises(ValueError, match="unknown venue 'nope'") as exc:
        mcp_server.describe_venue("nope")
    assert VENUE in str(exc.value)


def test_field_options_lists_a_flat_choice_field():
    result = mcp_server.field_options(VENUE, "license")
    assert result["hierarchical"] is False
    assert result["options"]


def test_field_options_rejects_an_unknown_field():
    with pytest.raises(ValueError, match="has no field 'nope'"):
        mcp_server.field_options(VENUE, "nope")


def test_field_options_rejects_a_path_on_a_flat_field():
    with pytest.raises(ValueError, match="does not take a path"):
        mcp_server.field_options(VENUE, "license", ["Biological sciences"])


# --- .sub files ------------------------------------------------------------


def test_create_subfile_writes_a_template(tmp_path):
    path = tmp_path / "out.sub"
    result = mcp_server.create_subfile(VENUE, str(path))
    assert result["path"] == str(path)
    assert result["venue"] == VENUE
    assert "title:" in path.read_text(encoding="utf-8")


def test_create_subfile_venue_order(tmp_path):
    from paperpush.subfile import render_template

    path = tmp_path / "out.sub"
    result = mcp_server.create_subfile(VENUE, str(path), fill_defaults=False, venue_order=True)
    assert result["venue_order"] is True
    assert path.read_text(encoding="utf-8") == render_template(get_venue(VENUE), venue_order=True)


def test_create_subfile_will_not_clobber_without_overwrite(tmp_path):
    path = tmp_path / "out.sub"
    mcp_server.create_subfile(VENUE, str(path))
    with pytest.raises(ValueError, match="already exists"):
        mcp_server.create_subfile(VENUE, str(path))
    # ...but says so, and obliges when asked explicitly.
    assert mcp_server.create_subfile(VENUE, str(path), overwrite=True)["path"] == str(path)


def test_read_subfile_reports_the_required_fields_still_empty(tmp_path):
    path = tmp_path / "out.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.read_subfile(str(path))
    assert result["venue"] == VENUE
    assert "title" in result["empty_required_fields"]


def test_read_subfile_resolves_relative_paths_against_the_manuscript_dir(tmp_path):
    """A relative path must not be read against the *server's* cwd."""
    mcp_server.create_subfile(VENUE, str(tmp_path / f"{VENUE}.sub"))
    result = mcp_server.read_subfile(f"{VENUE}.sub", manuscript_dir=str(tmp_path))
    assert result["path"] == str(tmp_path / f"{VENUE}.sub")


def test_read_subfile_rejects_a_missing_file(tmp_path):
    with pytest.raises(ValueError, match="no .sub file at"):
        mcp_server.read_subfile(str(tmp_path / "absent.sub"))


def test_validate_subfile_flags_an_unfilled_template(tmp_path):
    path = tmp_path / "out.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.validate_subfile(str(path), check_links=False, check_sensitive=False)
    assert result["ok"] is False
    assert any(issue["field"] == "title" for issue in result["errors"])


def test_validate_subfile_resolves_relative_paths_against_the_sub_folder(tmp_path, monkeypatch, manuscript_pdf):
    import shutil

    ms = tmp_path / "ms"
    ms.mkdir()
    shutil.copy(manuscript_pdf, ms / "main.pdf")
    path = ms / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    text = path.read_text(encoding="utf-8").replace("manuscript_file:", "manuscript_file: main.pdf", 1)
    path.write_text(text, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    result = mcp_server.validate_subfile(str(path), check_links=False, check_sensitive=False)
    assert not [i for i in result["errors"] if i["field"] == "manuscript_file" and "not found" in i["message"]]


# --- autofill --------------------------------------------------------------


def _values(**fields) -> dict:
    return {"fields": [{"id": k, "value": v, "confidence": "high", "source": "test"} for k, v in fields.items()]}


def test_autofill_writes_extracted_values(tmp_path, manuscript_pdf):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.autofill_subfile(
        subfile=str(path),
        manuscript_dir=str(tmp_path),
        values=_values(title="A Study of Studies"),
    )
    assert result["written"] is True
    assert [o["id"] for o in result["filled"]] == ["title"]
    assert "A Study of Studies" in path.read_text(encoding="utf-8")


def test_autofill_resolves_file_paths_against_the_manuscript_dir(tmp_path, manuscript_pdf):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.autofill_subfile(
        subfile=str(path),
        manuscript_dir=str(tmp_path),
        values=_values(manuscript_file=manuscript_pdf.name),
    )
    written = next(o for o in result["filled"] + result["needs_review"] if o["id"] == "manuscript_file")
    # The file sits beside the .sub, so the .sub names it relative to its own folder.
    assert written["value"] == manuscript_pdf.name
    assert subfile_load(path).values["manuscript_file"] == str(manuscript_pdf)


def test_autofill_never_touches_a_policy_field(tmp_path, manuscript_pdf):
    """`never`-role fields are the author's to set; the gate is not overridable."""
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.autofill_subfile(
        subfile=str(path),
        manuscript_dir=str(tmp_path),
        values=_values(license="CC0 1.0 Universal (CC0 1.0) Public Domain Dedication"),
    )
    assert result["filled"] == []
    assert [o["id"] for o in result["skipped"]] == ["license"]


def test_autofill_respects_the_confidence_floor(tmp_path, manuscript_pdf):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    result = mcp_server.autofill_subfile(
        subfile=str(path),
        manuscript_dir=str(tmp_path),
        values={"fields": [{"id": "title", "value": "Maybe", "confidence": "low"}]},
        min_confidence="high",
    )
    assert result["filled"] == []
    assert [o["id"] for o in result["skipped"]] == ["title"]
    assert "Maybe" not in path.read_text(encoding="utf-8")


def test_autofill_dry_run_leaves_the_file_alone(tmp_path, manuscript_pdf):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    before = path.read_text(encoding="utf-8")
    result = mcp_server.autofill_subfile(
        subfile=str(path),
        manuscript_dir=str(tmp_path),
        values=_values(title="Not Written"),
        dry_run=True,
    )
    assert result["written"] is False
    assert path.read_text(encoding="utf-8") == before


def test_autofill_starts_from_a_fresh_template_when_the_sub_is_missing(tmp_path, manuscript_pdf):
    result = mcp_server.autofill_subfile(
        subfile=f"{VENUE}.sub",  # relative -> resolved against manuscript_dir
        manuscript_dir=str(tmp_path),
        values=_values(title="Brand New"),
    )
    assert result["started_from_fresh_template"] is True
    assert (tmp_path / f"{VENUE}.sub").exists()


def test_autofill_rejects_a_missing_manuscript_dir(tmp_path):
    with pytest.raises(ValueError, match="manuscript directory not found"):
        mcp_server.autofill_subfile(subfile=f"{VENUE}.sub", manuscript_dir=str(tmp_path / "absent"), values=_values(title="x"))


# --- credentials -----------------------------------------------------------


def test_login_status_reports_nothing_stored():
    assert mcp_server.login_status()["logged_in_venues"] == []


def test_login_status_lists_a_stored_login():
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    status = mcp_server.login_status()
    assert VENUE in status["logged_in_venues"]
    assert status["logins"][0]["identity"] == "ada@example.com"


def test_login_status_never_returns_the_password():
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    assert "hunter2" not in repr(mcp_server.login_status())
    assert "hunter2" not in repr(mcp_server.login_status(VENUE))


def test_login_status_for_one_venue_gives_the_command_when_signed_out():
    status = mcp_server.login_status(VENUE)
    assert status["logged_in"] is False
    assert status["login_command"] == f"paperpush login {VENUE}"


def test_login_status_for_one_venue_when_signed_in():
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    status = mcp_server.login_status(VENUE)
    assert status["logged_in"] is True
    assert status["identity"] == "ada@example.com"


class _CheckRun:
    """A stand-in for subprocess.run that records the argv and fakes `login --check`."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self


def test_login_status_check_needs_a_venue():
    with pytest.raises(ValueError, match="needs a venue"):
        mcp_server.login_status(check=True)


def test_login_status_does_not_sign_in_without_check(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    monkeypatch.setattr(mcp_server.subprocess, "run", lambda *a, **k: pytest.fail("status must not shell out"))
    assert "check" not in mcp_server.login_status(VENUE)


def test_login_status_check_runs_login_check(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    run = _CheckRun(stdout="Sign-in confirmed: the stored login works.")
    monkeypatch.setattr(mcp_server.subprocess, "run", run)
    status = mcp_server.login_status(VENUE, check=True)
    assert status["check"]["status"] == "ok"
    assert status["logged_in"] is True
    command, kwargs = run.calls[0]
    assert command[-3:] == ["login", VENUE, "--check"]
    assert kwargs["stdin"] is mcp_server.subprocess.DEVNULL


def test_login_status_check_reports_a_failed_sign_in(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    monkeypatch.setattr(mcp_server.subprocess, "run", _CheckRun(returncode=1, stderr="error: the stored login did not work"))
    status = mcp_server.login_status(VENUE, check=True)
    assert status["check"]["status"] == "failed"
    assert status["logged_in"] is False
    assert status["login_command"] == f"paperpush login {VENUE}"
    assert "hunter2" not in repr(status)


def test_login_status_check_venue_that_cannot_be_checked(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    monkeypatch.setattr(mcp_server.subprocess, "run", _CheckRun(stdout="Credentials are stored, but they could not be checked: no automated sign-in"))
    status = mcp_server.login_status(VENUE, check=True)
    assert status["check"]["status"] == "unchecked"
    assert status["logged_in"] is True


def test_login_status_check_timeout(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")

    def _timeout(command, **kwargs):
        raise mcp_server.subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(mcp_server.subprocess, "run", _timeout)
    status = mcp_server.login_status(VENUE, check=True)
    assert status["check"]["status"] == "timed_out"
    assert status["logged_in"] is False


def test_login_status_check_skips_sign_in_when_not_logged_in(monkeypatch):
    monkeypatch.setattr(mcp_server.subprocess, "run", lambda *a, **k: pytest.fail("nothing stored: must not shell out"))
    status = mcp_server.login_status(VENUE, check=True)
    assert status["logged_in"] is False
    assert "check" not in status


def test_login_status_reports_when_login_is_not_required():
    status = mcp_server.login_status(LOGINLESS_VENUE)
    assert status["login_required"] is False
    assert status["logged_in"] is True
    assert "login_command" not in status


def test_login_status_accepts_a_subfile_reference(tmp_path):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))
    assert mcp_server.login_status(str(path))["venue"] == VENUE


def test_login_short_circuits_when_already_logged_in(monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")

    def _fail(*a, **k):  # pragma: no cover - must not be reached
        raise AssertionError("login must not shell out when credentials exist")

    monkeypatch.setattr(mcp_server.subprocess, "run", _fail)
    result = mcp_server.login(VENUE)
    assert result["status"] == "already_logged_in"
    assert result["identity"] == "ada@example.com"


def test_login_hands_back_the_command_when_it_cannot_prompt(monkeypatch):
    """With no credentials in the environment there is nothing to prompt on."""
    monkeypatch.delenv("PAPERPUSH_USERNAME", raising=False)
    monkeypatch.delenv("PAPERPUSH_PASSWORD", raising=False)

    def _fail(*a, **k):  # pragma: no cover - must not be reached
        raise AssertionError("login must not shell out without credentials to use")

    monkeypatch.setattr(mcp_server.subprocess, "run", _fail)
    result = mcp_server.login(VENUE)
    assert result["status"] == "action_required"
    assert result["command"] == f"paperpush login {VENUE}"


def test_login_short_circuits_when_not_required(monkeypatch):
    monkeypatch.setattr(mcp_server.subprocess, "run", lambda *a, **k: pytest.fail("login must not shell out"))
    result = mcp_server.login(LOGINLESS_VENUE)
    assert result["status"] == "not_required"


def test_login_takes_no_password_argument():
    """A credential passed as a tool argument would land in the transcript."""
    import inspect

    params = set(inspect.signature(mcp_server.login).parameters)
    assert not params & {"username", "password", "user", "secret"}


@pytest.mark.parametrize("method", ["orcid", "github"])
def test_login_hands_back_the_selected_provider_command(monkeypatch, method):
    monkeypatch.delenv("PAPERPUSH_USERNAME", raising=False)
    monkeypatch.delenv("PAPERPUSH_PASSWORD", raising=False)
    result = mcp_server.login("zenodo", method=method)
    assert result["status"] == "action_required"
    assert result["command"] == f"paperpush login zenodo --{method}"


def test_login_switches_provider_instead_of_reusing_a_different_login(monkeypatch):
    monkeypatch.delenv("PAPERPUSH_USERNAME", raising=False)
    monkeypatch.delenv("PAPERPUSH_PASSWORD", raising=False)
    credentials.save_credential("zenodo", "author@example.org", "test-password")
    assert mcp_server.login("zenodo", method="github")["status"] == "action_required"


def test_login_refuses_github_where_it_is_not_implemented():
    with pytest.raises(ValueError, match="GitHub sign-in is not implemented"):
        mcp_server.login(VENUE, method="github")


def test_login_runs_the_cli_when_the_environment_supplies_credentials(monkeypatch):
    monkeypatch.setenv("PAPERPUSH_USERNAME", "ada@example.com")
    monkeypatch.setenv("PAPERPUSH_PASSWORD", "hunter2")
    calls = []

    class _Completed:
        returncode = 0
        stdout = "Stored credentials for biorxiv."
        stderr = ""

    def _run(command, **kwargs):
        calls.append((command, kwargs))
        # Stand in for the real sign-in having stored something.
        credentials.save_credential(VENUE, "ada@example.com", "hunter2")
        return _Completed()

    monkeypatch.setattr(mcp_server.subprocess, "run", _run)
    result = mcp_server.login(VENUE, verify=False)
    assert result["status"] == "logged_in"
    command, kwargs = calls[0]
    assert command[:4] == [mcp_server.sys.executable, "-m", "paperpush", "login"]
    assert "--no-verify" in command
    # No terminal to prompt on: an unexpected prompt must EOF, not hang.
    assert kwargs["stdin"] is mcp_server.subprocess.DEVNULL


def test_login_reports_a_timeout_as_a_run_it_yourself(monkeypatch):
    monkeypatch.setenv("PAPERPUSH_USERNAME", "ada@example.com")
    monkeypatch.setenv("PAPERPUSH_PASSWORD", "hunter2")

    def _timeout(command, **kwargs):
        raise mcp_server.subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(mcp_server.subprocess, "run", _timeout)
    result = mcp_server.login(VENUE, timeout_seconds=1)
    assert result["status"] == "timed_out"
    assert result["command"].startswith("paperpush login")


def test_login_reports_a_failed_sign_in(monkeypatch):
    monkeypatch.setenv("PAPERPUSH_USERNAME", "ada@example.com")
    monkeypatch.setenv("PAPERPUSH_PASSWORD", "wrong")

    class _Completed:
        returncode = 1
        stdout = ""
        stderr = "error: sign-in check failed"

    monkeypatch.setattr(mcp_server.subprocess, "run", lambda *a, **k: _Completed())
    result = mcp_server.login(VENUE)
    assert result["status"] == "failed"
    assert "sign-in check failed" in result["output"]


# --- submitting ------------------------------------------------------------

# A committed, fully-filled sample that passes validation, so the submit tests
# exercise the launch path rather than tripping the preflight.
VALID_SUB = Path(__file__).resolve().parent / "sub_files" / VENUE / f"{VENUE}.sub.txt"
LOGINLESS_SUB = Path(__file__).resolve().parent / "sub_files" / LOGINLESS_VENUE / f"{LOGINLESS_VENUE}.sub.txt"


class FakePopen:
    """Stand-in for a launched `paperpush submit`, recording how it was started."""

    instances: list["FakePopen"] = []

    def __init__(self, command, **kwargs):
        self.command = command
        self.kwargs = kwargs
        self.pid = 4242 + len(FakePopen.instances)
        self.stdin = None
        self.terminated = False
        self.killed = False
        self._exit_code = None
        FakePopen.instances.append(self)

    def poll(self):
        return self._exit_code

    def terminate(self):
        self.terminated = True
        self._exit_code = -15

    def kill(self):  # pragma: no cover - only on a stuck child
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout=None):
        return self._exit_code


@pytest.fixture
def fake_launch(monkeypatch):
    """Patch out the real Popen and keep the run registry clean."""
    FakePopen.instances = []
    monkeypatch.setattr(mcp_server.subprocess, "Popen", FakePopen)
    mcp_server._RUNS.clear()
    yield FakePopen
    mcp_server._RUNS.clear()


@pytest.fixture
def no_launch(monkeypatch):
    """Assert nothing is launched at all."""

    def _fail(*a, **k):  # pragma: no cover - must not be reached
        raise AssertionError("submit must not open a browser on the preflight path")

    monkeypatch.setattr(mcp_server.subprocess, "Popen", _fail)
    mcp_server._RUNS.clear()
    yield
    mcp_server._RUNS.clear()


def test_submit_refuses_a_subfile_that_does_not_validate(tmp_path, no_launch):
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))  # a blank template: required fields empty
    result = mcp_server.submit(str(path))
    assert result["status"] == "blocked"
    assert result["errors"]


def test_submit_skip_validate_launches_an_invalid_subfile(tmp_path, fake_launch):
    """The author asked to skip validation: no preflight block, and the child skips it too."""
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    path = tmp_path / f"{VENUE}.sub"
    mcp_server.create_subfile(VENUE, str(path))  # a blank template: required fields empty
    result = mcp_server.submit(str(path), skip_validate=True)
    assert result["status"] == "running"
    assert "--skip-validate" in fake_launch.instances[0].command


def test_submit_validates_the_child_by_default(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    assert "--skip-validate" not in fake_launch.instances[0].command


def test_submit_tells_the_child_what_the_preflight_was_told(fake_launch):
    """The child validates again: without the same flags it would block on what the preflight let through."""
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB), disable=["prose", "bibliography.age"], network_checks=True, initial_submission=True, anonymous=False, cover_letter_max_age_days=30)
    command = fake_launch.instances[0].command
    for flag in ("--disable-prose", "--disable-bibliography.age", "--enable-network-checks", "--initial-submission", "--disable-integrity.anonymity"):
        assert flag in command
    assert command[command.index("--cover-letter-max-age") + 1] == "30"


def test_submit_preflight_is_offline_unless_asked(fake_launch, monkeypatch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    seen = []
    real = mcp_server.validate_subfile
    monkeypatch.setattr(mcp_server, "validate_subfile", lambda *a, **k: seen.append(k) or real(*a, **{**k, "check_links": False, "check_references": False, "check_openreview": False}))
    mcp_server.submit(str(VALID_SUB))
    mcp_server.submit(str(VALID_SUB), network_checks=True)
    assert [k["check_links"] for k in seen] == [False, True]
    assert all(k["check_sensitive"] is False for k in seen)


def test_submit_refuses_without_a_stored_login(no_launch):
    """Launching would stall on a password prompt with no terminal to answer it."""
    result = mcp_server.submit(str(VALID_SUB))
    assert result["status"] == "action_required"
    assert result["command"] == f"paperpush login {VENUE}"


def test_submit_manual_login_launches_without_a_stored_login(fake_launch):
    """The author signs in in the browser window instead of through 'paperpush login'."""
    result = mcp_server.submit(str(VALID_SUB), manual_login=True)
    assert result["status"] == "running"
    command = fake_launch.instances[0].command
    assert "--manual-login" in command
    assert "--sign-in-signal" in command


def test_submit_manual_login_refuses_a_headless_browser(no_launch):
    with pytest.raises(ValueError, match="visible browser"):
        mcp_server.submit(str(VALID_SUB), manual_login=True, headless=True)


def test_submit_headed_runs_can_always_fall_back_to_a_watched_sign_in(fake_launch):
    """Stored credentials that stop working must not leave the child blocked on a stdin nobody writes to."""
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    assert "--sign-in-signal" in fake_launch.instances[0].command
    assert "--manual-login" not in fake_launch.instances[0].command
    mcp_server.submit(str(VALID_SUB), headless=True)
    assert "--sign-in-signal" not in fake_launch.instances[1].command


def test_submit_status_says_awaiting_sign_in_until_the_sign_in_finishes(fake_launch):
    from paperpush.venues.common import AWAITING_SIGN_IN_BANNER, SIGN_IN_DONE_BANNER

    result = mcp_server.submit(str(VALID_SUB), manual_login=True)
    log = Path(result["log_path"])
    log.write_text(f"Opening biorxiv…\n\n{AWAITING_SIGN_IN_BANNER}\nSign in to bioRxiv there.\n", encoding="utf-8")
    status = mcp_server.submit_status(result["pid"])
    assert status["state"] == "awaiting_sign_in"
    assert "sign in" in status["next_step"]
    log.write_text(log.read_text(encoding="utf-8") + f"{SIGN_IN_DONE_BANNER}\nStep 2 of 7\n", encoding="utf-8")
    assert mcp_server.submit_status(result["pid"])["state"] == "filling"


def test_submit_signed_in_creates_the_signal_file(fake_launch):
    result = mcp_server.submit(str(VALID_SUB), manual_login=True)
    command = fake_launch.instances[0].command
    signal = Path(command[command.index("--sign-in-signal") + 1])
    assert not signal.exists()
    assert mcp_server.submit_signed_in(result["pid"])["status"] == "signalled"
    assert signal.exists()


def test_submit_signed_in_rejects_a_run_that_does_not_sign_in_by_hand(fake_launch):
    pid = mcp_server.submit(str(LOGINLESS_SUB))["pid"]
    with pytest.raises(ValueError, match="does not sign in by hand"):
        mcp_server.submit_signed_in(pid)
    with pytest.raises(ValueError, match="no submission with pid 999"):
        mcp_server.submit_signed_in(999)


def test_submit_launches_and_returns_a_handle(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    assert result["status"] == "running"
    assert result["pid"] in mcp_server._RUNS
    assert Path(result["log_path"]).exists()
    command = fake_launch.instances[0].command
    assert command[:4] == [mcp_server.sys.executable, "-m", "paperpush", "submit"]
    assert command[4] == str(VALID_SUB)


def test_submit_launches_loginless_venue_without_credentials(fake_launch):
    result = mcp_server.submit(str(LOGINLESS_SUB))
    assert result["status"] == "running"
    command = fake_launch.instances[0].command
    assert command[4] == str(LOGINLESS_SUB)


def test_submit_holds_the_childs_stdin_open(fake_launch):
    """The whole design hinges on this.

    stdin cannot be inherited (this process's stdin is the client's JSON-RPC
    stream) and cannot be DEVNULL (hold_open's `input()` would EOF, the process
    would exit, and Playwright would close the browser). It must be a pipe.
    """
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    kwargs = fake_launch.instances[0].kwargs
    assert kwargs["stdin"] is mcp_server.subprocess.PIPE
    assert kwargs["stdin"] is not mcp_server.subprocess.DEVNULL


def test_submit_detaches_from_the_servers_process_group(fake_launch):
    """Quitting the client must not take the author's browser down mid-review."""
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    assert fake_launch.instances[0].kwargs["start_new_session"] is True


def test_submit_passes_the_optional_flags_through(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB), headless=True, new_session=True, close_on_failure=True)
    command = fake_launch.instances[0].command
    assert {"--headless", "--new-session", "--close-on-failure"} <= set(command)


def test_submit_defaults_to_a_visible_browser_it_leaves_open(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    command = fake_launch.instances[0].command
    assert "--headless" not in command
    assert "--close-on-failure" not in command


def test_submit_status_reports_a_running_submission(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    status = mcp_server.submit_status(pid)
    assert status["running"] is True
    assert status["exit_code"] is None
    assert status["venue"] == VENUE


def test_submit_status_surfaces_the_log_tail(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    Path(result["log_path"]).write_text("Opening biorxiv…\nStep 3 of 7\n", encoding="utf-8")
    assert mcp_server.submit_status(result["pid"])["log_tail"] == ["Opening biorxiv…", "Step 3 of 7"]


def test_submit_status_with_no_pid_lists_every_run(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    mcp_server.submit(str(VALID_SUB))
    assert len(mcp_server.submit_status()["submissions"]) == 2


def test_submit_status_says_filling_until_the_wizard_parks(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    Path(result["log_path"]).write_text("Opening biorxiv…\nStep 3 of 7\n", encoding="utf-8")
    status = mcp_server.submit_status(result["pid"])
    assert status["state"] == "filling"
    assert "next_step" not in status


def test_submit_status_says_ready_for_review_once_the_wizard_parks(fake_launch):
    """The process stays alive to hold the browser; `state` must still say it is done, so agents stop polling."""
    from paperpush.venues.common import HOLD_OPEN_FINISHED_BANNER

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    Path(result["log_path"]).write_text(f"Step 7 of 7\n\n{HOLD_OPEN_FINISHED_BANNER}\nPress Ctrl+C here (or close this terminal) to close the browser.\n", encoding="utf-8")
    status = mcp_server.submit_status(result["pid"])
    assert status["running"] is True
    assert status["state"] == "ready_for_review"
    assert "stop polling" in status["next_step"]


def test_submit_status_says_stopped_on_error_when_a_failed_run_holds_open(fake_launch):
    from paperpush.venues.common import HOLD_OPEN_FAILED_BANNER

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    Path(result["log_path"]).write_text(f"\nThe run failed: TimeoutError: Next\n{HOLD_OPEN_FAILED_BANNER}\n", encoding="utf-8")
    status = mcp_server.submit_status(result["pid"])
    assert status["state"] == "stopped_on_error"
    assert "portal-debug" in status["next_step"]


def test_submit_status_says_exited_once_the_process_ends(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    fake_launch.instances[0]._exit_code = 1
    assert mcp_server.submit_status(pid)["state"] == "exited"


def test_submit_runs_the_child_unbuffered(fake_launch):
    """Otherwise log_tail stays empty while the wizard fills."""
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    mcp_server.submit(str(VALID_SUB))
    assert fake_launch.instances[0].kwargs["env"]["PYTHONUNBUFFERED"] == "1"


def test_submit_status_rejects_an_unknown_pid(fake_launch):
    with pytest.raises(ValueError, match="no submission with pid 999"):
        mcp_server.submit_status(999)


def test_submit_close_ends_the_run(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    result = mcp_server.submit_close(pid)
    assert result["status"] == "closed"
    assert fake_launch.instances[0].terminated is True
    assert pid not in mcp_server._RUNS


def test_submit_close_is_honest_about_an_already_finished_run(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    fake_launch.instances[0]._exit_code = 1  # the run fell over on its own
    result = mcp_server.submit_close(pid)
    assert result["status"] == "already_finished"
    assert result["exit_code"] == 1
    assert fake_launch.instances[0].terminated is False


def test_submit_close_rejects_an_unknown_pid(fake_launch):
    with pytest.raises(ValueError, match="no submission with pid 999"):
        mcp_server.submit_close(999)


# --- resources and server assembly ------------------------------------------


def test_resources_are_json():
    import json

    assert isinstance(json.loads(mcp_server.venues_resource()), list)
    assert json.loads(mcp_server.venue_resource(VENUE))["slug"] == VENUE


def _registered_tools():
    """The built server's tool list, across both MCP SDK generations.

    ``list_tools`` is a coroutine on MCP SDK 1.x and a plain method on 2.0.
    """
    pytest.importorskip("mcp", reason="the MCP server needs the optional 'mcp' package")
    import inspect

    import anyio

    server = mcp_server.build_server()
    if inspect.iscoroutinefunction(server.list_tools):
        return anyio.run(server.list_tools)
    return server.list_tools()


def test_build_server_registers_every_tool():
    assert {tool.name for tool in _registered_tools()} == {fn.__name__ for fn in mcp_server.TOOLS}


def test_build_server_describes_every_tool():
    """The SDK derives a tool's description from its docstring -- so it needs one."""
    for tool in _registered_tools():
        assert tool.description, f"{tool.name} has no description"


def test_build_server_exposes_typed_arguments():
    """A tool the model can call correctly needs a real input schema."""
    by_name = {tool.name: tool for tool in _registered_tools()}
    tool = by_name["validate_subfile"]
    # Renamed from inputSchema to input_schema in MCP SDK 2.0.
    schema = getattr(tool, "input_schema", None) or tool.inputSchema
    assert set(schema["properties"]) == {"subfile", "manuscript_dir", "venue", "manuscript", "title_page", "cover_letter", "figures", "tables", "supplement", "check_links", "check_sensitive", "check_references", "reference_check_extended", "reproduce_figures", "reproduce_minutes", "reproduce_download_gb", "references_alphabetical", "references_citation_order", "check_manuscript", "anonymous", "check_hidden_text", "check_openreview", "disable_network_checks", "ai_results", "output", "colorblind", "dark", "initial_submission", "strict_style", "ai_only", "cover_letter_max_age_days", "publisher", "issn", "journal", "disable", "enable", "plagiarism", "plagiarism_provider", "plagiarism_accept", "plagiarism_threshold", "ai_detection", "ai_detection_threshold"}
    # Files can be named instead of a .sub, so nothing is required.
    assert not schema.get("required")


# --- recovering a paused submission ------------------------------------------


def test_submit_turns_on_agent_recovery_for_a_venue_that_supports_it(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB))
    command = fake_launch.instances[0].command
    assert command[command.index("--recover") + 1] == "agent"
    recover_dir = Path(command[command.index("--recover-dir") + 1])
    assert recover_dir.is_dir()
    assert result["recovery"] is True
    assert "--cdp-port" not in command
    status = mcp_server.submit_status(result["pid"])
    assert status["recovery"] == {"enabled": True, "directory": str(recover_dir), "paused": None, "resolved_so_far": []}


def test_submit_can_leave_recovery_off(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB), recover=False)
    assert "--recover" not in fake_launch.instances[0].command
    assert result["recovery"] is False
    with pytest.raises(ValueError, match="without recovery"):
        mcp_server.submit_page(result["pid"])


def test_submit_skips_recovery_for_an_unconverted_runner(fake_launch, monkeypatch):
    impl = mcp_server.venues_pkg.get_venue_impl(LOGINLESS_VENUE)
    monkeypatch.setattr(type(impl), "supports_recovery", False)
    result = mcp_server.submit(str(LOGINLESS_SUB))
    assert "--recover" not in fake_launch.instances[0].command
    assert result["recovery"] is False


def test_submit_exposes_cdp_only_when_asked(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    result = mcp_server.submit(str(VALID_SUB), expose_cdp=True)
    command = fake_launch.instances[0].command
    port = int(command[command.index("--cdp-port") + 1])
    assert result["cdp_endpoint"] == f"http://127.0.0.1:{port}"
    assert mcp_server.submit_status(result["pid"])["cdp_endpoint"] == result["cdp_endpoint"]


def test_status_reports_a_pause_and_the_tools_reach_the_run(fake_launch, monkeypatch):
    from paperpush.venues import recovery_channel

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    recover_dir = mcp_server._RUNS[pid].recover_dir
    (recover_dir / recovery_channel.PAUSED_FILE).write_text(json.dumps({"summary": "click() failed during 'Authors page'"}))

    status = mcp_server.submit_status(pid)
    assert status["recovery"]["paused"] == {"summary": "click() failed during 'Authors page'"}
    assert status["state"] == "paused"
    assert "submit_page" in status["next_step"]

    sent = []

    def fake_send(directory, command, **kw):
        sent.append(command)
        return {"ok": True}

    monkeypatch.setattr(recovery_channel, "send_command", fake_send)
    mcp_server.submit_page(pid)
    mcp_server.submit_act(pid, "click", {"role": "button", "name": "Next"})
    mcp_server.submit_act(pid, "wait", value="500")
    assert mcp_server.submit_resume(pid, "resolved", "renamed")["ok"] is True
    assert sent == [
        {"op": "snapshot"},
        {"op": "click", "target": {"role": "button", "name": "Next"}},
        {"op": "wait", "value": "500"},
        {"op": "resume", "resolution": "resolved", "note": "renamed"},
    ]
    with pytest.raises(ValueError, match="needs a target"):
        mcp_server.submit_act(pid, "click")


def test_recovery_tools_refuse_a_run_that_is_not_paused(fake_launch):
    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    with pytest.raises(ValueError, match="not paused"):
        mcp_server.submit_page(pid)
    fake_launch.instances[0]._exit_code = 1
    with pytest.raises(ValueError, match="already exited"):
        mcp_server.submit_resume(pid, "abort")


def test_a_run_that_needed_recovery_offers_a_report(fake_launch):
    from paperpush.venues import recovery_channel

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    pid = mcp_server.submit(str(VALID_SUB))["pid"]
    recover_dir = mcp_server._RUNS[pid].recover_dir
    assert "report" not in mcp_server.submit_status(pid)["recovery"]
    entry = {"action": "click()", "target": "get_by_role('button', name='Next')", "step": "Authors page", "url": "https://portal/x?token=abc", "error": "TimeoutError: x", "resolution": "retry", "agent_actions": [{"op": "wait", "value": 500}], "note": "slow page", "handler": "agent"}
    (recover_dir / recovery_channel.LOG_FILE).write_text(json.dumps(entry) + "\n")

    assert "recovery_report" in mcp_server.submit_status(pid)["recovery"]["report"]
    draft = mcp_server.recovery_report(pid)
    assert draft["entries"] == 1 and draft["issue_url"].startswith("https://github.com/")
    assert "token=abc" not in draft["body"] and "slow page" in draft["body"]

    # Still reachable by pid once the run is closed, and by directory.
    mcp_server.submit_close(pid)
    assert mcp_server.recovery_report(pid)["title"] == draft["title"]
    assert mcp_server.recovery_report(directory=str(recover_dir))["title"] == draft["title"]


def test_recovery_report_errors(fake_launch, tmp_path):
    with pytest.raises(ValueError, match="no submission with pid"):
        mcp_server.recovery_report(424242)
    with pytest.raises(ValueError, match="no recoveries were logged"):
        mcp_server.recovery_report(directory=str(tmp_path))


def test_submit_asks_before_submitting_a_revision(tmp_path, no_launch):
    import shutil

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    folder = tmp_path / "revision1"
    shutil.copytree(VALID_SUB.parent, folder)
    result = mcp_server.submit(str(folder / VALID_SUB.name))
    assert result["status"] == "confirmation_required"
    assert any("revision1" in s for s in result["signals"])


def test_submit_confirmed_new_submission_passes_yes(tmp_path, fake_launch):
    import shutil

    credentials.save_credential(VENUE, "ada@example.com", "hunter2")
    folder = tmp_path / "revision1"
    shutil.copytree(VALID_SUB.parent, folder)
    result = mcp_server.submit(str(folder / VALID_SUB.name), confirm_new_submission=True, skip_validate=True)
    assert result["status"] == "running"
    assert "--yes" in fake_launch.instances[0].command
