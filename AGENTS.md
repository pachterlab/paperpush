# AGENTS.md

Guidance for any AI agent (Codex, Claude, or otherwise) that decides to use
`paperpush` to submit a manuscript to a venue - a journal, preprint server, or conference -
on a user's behalf.

## tl;dr

paperpush builds the manuscript metadata (`.sub`) file, validates the files and
metadata against the venue's author guidelines, and fills in the venue's
submission portal. Match the user's request to one of these entry points:

| The user wants to... | Skill to run |
| --- | --- |
| find venues that fit a manuscript, or hasn't decided where to submit | `paperpush-pick-venue` |
| prepare and submit a manuscript to a **supported** venue (collect metadata, run checks tailored to the venue, fill in the portal) | `paperpush-prepare-submission` |
| prepare a manuscript for a venue paperpush **does not support** yet (collect metadata, check it against that venue's guidelines; no portal filling) | `paperpush-prepare-submission` (validation builds a temporary venue entry through `paperpush-add-venue-validate`) |
| check a manuscript with no particular venue in mind | `paperpush-validate` (CLI: `paperpush validate --manuscript FILE ...`) |
| move a manuscript from one venue to another | `paperpush-transfer` |
| convert a manuscript between Markdown, Word, and LaTeX | `paperpush convert --manuscript FILE --to docx\|tex` (MCP: `convert_manuscript`) |
| respond to reviewers | `paperpush-respond-to-reviewers` |
| sign in to a venue (store, check, or remove a login) | `paperpush-login` |

The same flow through the CLI, step by step:

```
paperpush subfile <venue>                # create <venue>.sub.txt
                                         # fill it in (skill: paperpush-autofill)
paperpush validate <venue>.sub.txt       # skill: paperpush-validate
paperpush login <venue> --browser        # skill: paperpush-login; the user types the password into a local page
paperpush submit <venue>.sub.txt         # skill: paperpush-submit; stops before the final submit
```

- `login` and `submit` only work for venues that have a submission runner.
  `paperpush venues` marks the validate-only ones.
- **`submit` is for initial submissions only.** A revision is uploaded through
  the "submit revision" link the venue gives for the existing manuscript.
  Prepare the revision with `paperpush-respond-to-reviewers`, and don't run
  `submit` for it.
- To share a `.sub` with co-authors, send them the file: it is plain text. They
  can also open it in a form with `paperpush web <venue>.sub.txt` (the user
  runs this, see below) or by uploading it to
  [paperpush.onrender.com](https://paperpush.onrender.com).
- Users who want no install can do all of this on the website,
  [paperpush.onrender.com](https://paperpush.onrender.com): pick the venue (or
  "General" for checks with no venue), upload the files, then Validate, Share,
  and, when the venue supports it, fill in the portal automatically.

The rest of this file covers each step in detail.

## Skills: which one to use, and when

paperpush ships its workflows as agent skills (`skills/<name>/SKILL.md`). If
yours are installed, use the matching skill instead of working from this file
alone: it holds the same contract, step by step. If you can't load skills,
open the `SKILL.md` and follow it as written.

| Skill | What it does | Call it when the user... |
| --- | --- | --- |
| `paperpush-prepare-submission` | The whole flow: checks the login, finds or creates the `.sub`, runs autofill, runs validate (stopping on errors or more than 5 warnings, suggestions on style not counted, and offering `paperpush-fix`), then hands off to `paperpush-submit`. | asks to prepare, get ready, or submit a manuscript to a venue, and has not named a single step. **Start here when in doubt.** |
| `paperpush-pick-venue` | Reads the manuscript, runs `paperpush pick-venue` (journals and conferences that published similar work, from OpenAlex, with conference ranks, deadlines, and archival status, and the supported venues ranked on subject), corrects the subjects, then checks each candidate against the author's constraints (open access, APC budget, venues already tried) and, for supported venues, against `paperpush requirements` (word, display-item, and reference limits, article types). Reports a short list with the reasons, OpenAlex's 2-year mean citedness and h-index (never called an impact factor, and not used to rank), and paperpush's support for each, then hands the chosen venue to `prepare-submission` (or `transfer`). | asks where to submit, which journals fit a manuscript, or wants to prepare a submission without having chosen a venue. |
| `paperpush-autofill` | Reads the manuscript directory, writes `values.json`, and applies it with `paperpush autofill --engine manual`. Leaves `never` fields for the author. Re-checks only the form fields (no manuscript, network, or AI checks), so `validate` comes next. On an already-filled `.sub` it updates instead: takes the venue and file paths from the file, previews with `--keep-existing`, and asks before replacing any value the new draft contradicts. | wants a `.sub` filled from their files, or refreshed after the manuscript changed, and nothing else yet. |
| `paperpush-validate` | Runs `paperpush validate`, then does the checks that need a reader (lettering in raster figures, panel labels, figure and panel content vs. legends and text, free-text guideline rules, `.sub` vs manuscript) through `--ai-tasks` / `--ai-results`. Optionally saves the report. For a venue paperpush does not support yet, builds a temporary entry with `paperpush-add-venue-validate` (temporary mode) and validates against it. | asks whether a manuscript or `.sub` is ready, meets a venue's guidelines, or passes validation, or wants the AI checks or a saved report. |
| `paperpush-fix` | Backs up the files, runs `paperpush validate --json`, finds the editable source behind each file (the `.tex`/`.docx` behind a PDF), fixes the mechanical issues and trims text over a limit by at most 100 words and 50% of the limit, rebuilds the PDF, and validates again, for up to three rounds. For page-layout issues it offers `paperpush format` first (the venue's template, applied to a new copy), and for a file type the venue does not accept it offers `paperpush convert`. Reports what it fixed, what needs the author's decision, and what it can't fix. Never ticks a confirmation or invents content. | asks to fix what validate found, to make a `.sub` pass validation, or to clean up the errors and warnings. |
| `paperpush-transfer` | Moves a manuscript prepared for one venue to another: copies the files into `<source-dir>/<venue>/` (never touching the originals), creates the new `.sub`, runs `autofill` reusing the values in earlier `.sub` files, converts the manuscript copy with `paperpush convert` when the new venue does not accept its file type, reformats it for the new venue with `paperpush format` (its template when one is found, else its layout rules), runs `validate` (offering `fix`) and saves its report in the new directory, and writes `transfer.txt` listing every change. For a venue paperpush does not support yet, builds a draft entry with `paperpush-add-venue-validate` (temporary mode), kept in the transfer's `venue_draft/`, and never submits. | wants to transfer, resubmit, or move a manuscript from one venue to another, e.g. after a rejection. |
| `paperpush-respond-to-reviewers` | Two phases. Phase 1: makes `<manuscript-dir>/revisionN/` (N = one more than the existing revisions), copies the manuscript files and the reviews into it, drafts the response document (comments verbatim in italics, responses in plain text), and proposes a plan per comment, then stops for the author. Phase 2, once approved: revises the copy, writes the responses, builds the marked manuscript (`revision.marked_manuscript` from the venue's guidelines unless the user overrides it; default red text; or highlight, Word Track Changes, or none), and runs `validate`. Never touches the originals or submits. | has received reviews or a decision letter and wants a revision, a response to reviewers, or a rebuttal letter. |
| `paperpush-login` | Gets a working, stored login for one venue without the password passing through the chat: runs `paperpush login <venue> --browser` in the background, which opens a one-time sign-in page on 127.0.0.1 where the author types their credentials; paperpush checks them against the venue and stores them in the OS keyring. Also reports (`--status`), re-checks (`--check`), and removes (`--logout`) a login. | wants to sign in to a venue, store or switch a login, or check one still works, with or without a submission to follow. `paperpush-submit` and `prepare-submission` call it for a missing login. |
| `paperpush-submit` | Takes a filled `.sub` to the portal: re-checks the login (`paperpush login <venue> --check`, signing in through `paperpush-login` when it fails), confirms with the user, runs `submit` (or `submit(skip_validate=true)` when asked to skip validation), and follows the run, handing a failed step to `paperpush-portal-debug`. Stops before the final submit. | has a `.sub` ready and wants the portal filled in, e.g. "fill out the submission portal to nature", optionally "skip validation". |
| `paperpush-portal-debug` | Gets a stalled `paperpush submit` run past the failing step on the live page (`submit_page` / `submit_act` / `submit_resume`), logs every runner change it needs, and puts those changes into the runner with a test when working in a source checkout. Never sends the submission. | reports that `submit` is stuck, failed at a step, or hit a portal that changed. Also use it yourself whenever `submit_status` shows `recovery.paused`. |
| `paperpush-add-venue-validate` | Reads a venue's author guidelines (from its web pages, or from guideline files the user provides) and records them in `manuscript_requirements.json`, and its basic submission fields in `submission_forms.json`, through a venue file and `paperpush add-venue`. For an existing venue, re-reads the pages and updates what changed. Temporary mode writes a draft entry outside paperpush's databases instead (no clone needed). Suggests a pull request for a new venue. | wants a venue that `validate` can check against, or wants a venue's guidelines, limits, or rules added or refreshed. *Contributor skill: needs a clone of the repo.* |
| `paperpush-add-venue` | Full `submit` support: a `Venue` class with Playwright `login()` / `submit()`, the portal's fields, a sample `.sub` with generated documents, unit tests, and a live run that stops before the final submit. For an existing runner, runs its tests and fixes what fails. Has the user create an account and sign in on the `paperpush login --browser` page rather than handing over a password. | wants to submit to a venue paperpush can't submit to yet, or reports that a venue's runner or tests are broken. Runs `paperpush-add-venue-validate` first if the venue has no guidelines entry yet. *Contributor skill: needs a clone of the repo.* |

The skills call each other where the steps overlap: `pick-venue` hands the chosen venue to `prepare-submission` or `transfer`, and `prepare-submission` runs `pick-venue` when no venue was given; `prepare-submission` runs
`autofill`, `validate`, and `submit`, and offers `fix` when validate stops it;
`transfer` runs `autofill` and `validate`, and offers `fix`; `respond-to-reviewers` runs `validate` (and `autofill` for a new `.sub`), and offers `fix`; `validate`, `prepare-submission`, and `transfer` run `add-venue-validate` in temporary mode for a venue paperpush does not support; `fix` uses `validate`'s AI-check steps
in its first and last rounds; `prepare-submission` and `submit` use `login` for a missing login, and
`add-venue` uses it to store the login its live run needs; `submit` uses
`portal-debug` for a step that fails; `add-venue` runs `add-venue-validate`, and uses
`portal-debug` for a live step that stalls. Don't run the same step twice.

### Installing the skills

- **Claude Code**: `/plugin marketplace add pachterlab/paperpush`, then
  `/plugin install paperpush@paperpush`. Or, with paperpush installed,
  `paperpush install-skills` (`--all` adds the contributor skills,
  `--project .` installs into the current project only).
- **Codex**: `codex plugin marketplace add pachterlab/paperpush`, then
  `codex plugin add paperpush@paperpush`. Or `paperpush install-skills --agent codex`.
- **Any other agent**: `paperpush install-skills --dest <that agent's skills
  directory>`, or point it at `skills/<name>/SKILL.md`.
- **In a clone of this repo**, add the clone as a marketplace:
  `/plugin marketplace add .`, then `/plugin install paperpush@paperpush`.
  The plugin reads `skills/` in place, so edits take effect without reinstalling.

## The one rule: you are the extractor

`paperpush` splits submission into two layers:

- **You (the agent) propose values.** You read the manuscript files and decide
  what each submission field should contain.
- **The `paperpush` CLI writes and validates.** A deterministic core does
  all the writing, policy gating, path resolution, and validation, so you cannot
  overwrite a policy field or produce an invalid file.

**Do your own autofilling.** Read the manuscript yourself and hand the CLI a
`values.json`. Do **not** reach for `paperpush autofill --engine api` — that
path calls an LLM API (Anthropic, OpenAI, or Google) and needs that provider's
API key (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`). You already have
the manuscript in front of you; extract from it directly. Use `--engine api`
only if the user has explicitly set an API key and asked for it.

**Don't add `--confirm-attestations` yourself.** `paperpush autofill
--confirm-attestations` sets every blank attestation to `yes`. An attestation is
a required yes/no confirmation whose only accepted answer is yes, such as author
consent, the submission terms, or a code of ethics (`confirm: true` in
`submission_forms.json`; the `.sub` marks each one "must be yes to submit").
Passing it agrees to them on behalf of every author. Use it only when the user
asks you to confirm the attestations, and never to clear a validation error.
When you do use it, show the user the full sentences the command printed under
"Confirmed with --confirm-attestations". It leaves an attestation the author
answered `no` as written. The MCP `autofill_subfile` tool has no equivalent.

**Updating a filled `.sub`: keep the author's edits.** When the manuscript
changes after the `.sub` was filled, rerun autofill on the same file rather
than starting over. Preview with `--keep-existing --dry-run`: it writes only
blank or template-default fields and lists every field where the manuscript now
differs from the file ("Kept your existing value", both versions shown). Ask
the user about those before replacing them, since some are hand edits. The MCP
`autofill_subfile` tool takes `keep_existing` and returns them as `kept`.

**Don't run `--web` or `paperpush web` yourself.** They serve a page in the
user's browser and keep running until Ctrl-C, so your command never returns.
Suggest them to a user who wants to fill in or review a `.sub` in a form, and
let the user run them in their own terminal.

## Before anything else: check the user is logged in

The pipeline ends in a real browser sign-in. You cannot type the user's
password for them, and it must never pass through the conversation, but you
can start the sign-in for them. Check the login **first**, before you read a
single manuscript file, so the user signs in while you work instead of
discovering the blocker at the end:

```
paperpush login --list
```

It prints `Not logged in to any venues.` or a `Logged in to:` block with one
`<venue>: <who>` line per stored credential. If the target venue is not in that
list, start the sign-in right away (skill: `paperpush-login`), **in the
background**:

```
paperpush login <venue> --browser
```

It needs no keyboard input. It serves a one-time sign-in page on 127.0.0.1
(at a random, unguessable path; it opens a browser tab on it and prints the
URL), where the user types their username and password, or picks ORCID or
GitHub when the venue offers them. paperpush checks the details against the
venue's real sign-in (a CAPTCHA or two-factor step is finished by hand in the
window that opens), stores them in the OS keyring, prints who the login
belongs to (never the password), and exits 0. It exits 1 after 5 failed tries
or 15 minutes with no sign-in. In your next message, tell the user to sign in
on that page, **not in the chat**, and that you will keep going in the
meantime. Over SSH, the command prints an `ssh -L` line for opening the page
from their own machine (`--port` fixes the port).

Never ask for a password, never pass `--password` or set `PAPERPUSH_PASSWORD`,
and never fill in the sign-in page yourself (with Playwright, a browser tool,
or `curl`): the page is for the user's hands only. Running `paperpush login
<venue>` without `--browser` prompts in a terminal, which you don't have; a
user who prefers that form runs it in their own terminal. Don't treat a
missing login as a reason to skip the extraction work: do the `.sub`
creation, autofill, and validation regardless, then run `paperpush login
<venue> --check` before the submit step. `--check` signs in headless with the
stored credentials, so it also catches a password changed since login;
`--list` and `--status` only show that something is stored. On exit 1, open
the sign-in page again.

Some public submission systems do not have author accounts. If the target is
absent from `--list`, check it with `paperpush login <venue> --status` before
asking the user to sign in. A loginless venue reports that it does not require
login and exits successfully; proceed without credentials in that case.

(For a single venue, `paperpush login <venue> --status` gives the same answer;
`--list` is the one call that covers "am I logged in anywhere yet".)

**Connected over MCP instead of a shell?** `login_status` is this check, and
`login_status(venue=...)` is the per-venue form — it returns the exact
`login_command` to pass along when the venue is not signed in. Before
`submit`, call `login_status(venue=..., check=true)`, the MCP form of
`--check`: a `check.status` of `failed` or `timed_out` sets `logged_in` to false
and gives the `login_command`. To sign the user in, call
`login(venue=..., browser=true)`: it starts `paperpush login <venue> --browser`
and returns `awaiting_sign_in` with the page's `url`. Tell the user to sign in
there, then poll `login_status(venue=...)` until `logged_in` is true;
`login_progress` reports the page's state (`waiting`, `finished`, `failed`).
Without `browser=true` the `login` tool is a guard: it reports an existing
login, and otherwise hands back the command (and `browser_command`) for the
user to run, so the user's password never passes through the conversation.
(It does run the terminal login itself when `PAPERPUSH_USERNAME` and
`PAPERPUSH_PASSWORD` are already set in the server's environment.) Everything else in this document maps to a tool too —
`list_supported_venues`, `pick_venue` (find journals and conferences for a
manuscript: by default any journal or conference, from OpenAlex, with the ones
paperpush supports marked by slug and conferences carrying rank, deadlines, and
archival status; `venue_type` narrows it, and `archival` lists archival conferences (default), non-archival ones only, or all; with
`paperpush_supported_only` it ranks only the supported venues, and
then you should read the manuscript yourself and pass the subjects you judge it
covers as `keywords`), `find_reviewers` (suggest reviewers from OpenAlex with
co-authors and colleagues screened out; OpenAlex has no e-mail addresses, so
the author adds those), `describe_venue` for the schema, `field_options`,
`create_subfile`, `read_subfile`, `autofill_subfile` (same `values.json` shape,
passed as the `values` argument), `validate_subfile`, `format_manuscript`
(reformat a .docx or LaTeX manuscript for the venue: its own template when one
is found on its guideline pages, else its layout rules; the original is never
changed, and `left_to_author` lists what the author still has to do),
`convert_manuscript` (move a manuscript between Markdown, Word, and LaTeX; pass
`embed_source=false` for a .docx that goes to a journal), `submit`, `submit_status`,
`submit_page`, `submit_act`, `submit_resume`, `submit_signed_in`, and `submit_close`. Pass **absolute paths**: the server has its own working
directory, so a relative path means something different to it than it does to
you.

`submit` is the one tool that does not finish its work before returning. The
wizard fills the form and then parks holding the browser open for the author, so
the tool hands back a `pid` as soon as the run has started: poll `submit_status`
while its `state` is `filling`. At `ready_for_review` the process keeps running
on purpose to hold the browser open, so stop polling there: tell the user to
review and send the form themselves, end your turn, and call `submit_close`
when they say they are done. It refuses to open a browser at all
unless the `.sub` validates and, when the portal requires authentication, the
venue already has a stored login — so run the login check above first.

**Signing in by hand instead.** If the author would rather sign in in the
browser window than run `paperpush login`, pass `manual_login=true` to
`submit` (CLI: `paperpush submit --manual-login`). The run opens the portal's
sign-in page and `submit_status` reports `state: awaiting_sign_in`. Ask the
author to sign in there (never ask for their password in the chat). The run
notices the sign-in by itself and goes back to `filling`. If it is still
`awaiting_sign_in` after they say they are signed in, call
`submit_signed_in(pid)`. The wait gives up after 30 minutes. A headed run whose
stored credentials stop working falls back to the same wait.

**When a step fails, the run pauses for you instead of failing** (on every venue
with a submission runner; sign-in is never part of it). `submit_status` then
reports `recovery.paused` with what the script was trying to do, the step
it was on, and the error. Then:

1. `submit_page(pid)`: the page's accessibility snapshot plus a screenshot path.
2. `submit_act(pid, action, target, value)`: click, fill, select, check,
   upload, and so on, to make the page look the way the failed step should have
   left it. Target elements by role and name (`{"role": "button", "name":
   "Next"}`), by label, by text, or by CSS.
3. `submit_resume(pid, "resolved" | "retry" | "abort", note)`. `resolved`
   means the step is done and the script moves on to its next line, `retry`
   runs the step again, and `abort` fails the run. Say in `note` what had
   changed, because it is logged so the venue script can be fixed.

If a similar step already failed earlier in the run (upload row 2 after row
1), `recovery.paused` and `submit_page` include `earlier_fix`: the actions that
worked last time and the note. Adapt it (index, values) rather than copying it.
An identical failure that was fixed only by waiting or clicking a named button
is repeated by the run itself, without pausing.

**Never fix a run by editing paperpush's installed code.** A user who installed
with `pip` would lose the change on the next upgrade, and no one else would get it.
Fix the live page with the tools above. When steps needed recovery,
`submit_status` says so (`recovery.report`): once the author is done, call
`recovery_report(pid)` and show them the redacted draft (`title`, `body`).
Give them `issue_url` to file it themselves if they want the venue fixed for
everyone. Never open or submit it for them.

You cannot send the submission this way: clicks on `Submit` / `Approve`
controls, Enter key presses, and uploads of files the `.sub` does not name are
refused. A paused run you never resume gives up after 30 minutes. Pass
`expose_cdp=True` to `submit` only if you need to drive the browser with
another tool (`playwright-cli attach --cdp=<cdp_endpoint>`). That endpoint
bypasses these guardrails, so never use it to send the submission.

Don't add `paperpush submit --ai` yourself. It pays for an LLM API to do the
recovery that you can do through the tools above, so use it only if the user has
an API key set and asked for it, the same rule as `autofill --engine api`.

## Run the full pipeline, autofilling yourself

The whole flow — create the `.sub`, fill it from your values, validate, log in,
submit — runs from `scripts/paperpush_pipeline.py`. The autofill step
defaults to `--engine manual`, which applies the `values.json` **you** wrote. So
"run the full pipeline but do your own autofilling" is:

1. **Learn the fields.** Get the schema (roles + constraints) without needing a
   `.sub` to exist yet:

   ```
   paperpush schema <venue>
   ```

   Each field carries a `role`:
   - `extract`  — copy a value verbatim from the manuscript (title, abstract,
     author list, competing-interest / funding / data-availability statements,
     page/figure/table counts, a repo URL or accession printed in the paper).
   - `classify` — choose exactly one of the field's `options`, or answer
     `yes`/`no` for a boolean declaration. Use `medium` confidence at best so the
     value is flagged for the author.
   - `filemap`  — assign a file (or files) from the directory to the field.
   - `never`    — **do not fill.** Consent/attestations, license and payment
     choices, suggested/opposed reviewers, identifiers you'd have to invent
     (DOIs, manuscript IDs), and workflow flags. List these in `unfilled` with a
     one-line reason and move on.

2. **Read the files and write `values.json`.** Read the user-identified files
   directly (convert `.docx`/`.tex` to text first). Prefer a title page or
   LaTeX/Word source over a flattened PDF for author metadata. Then write:

   ```json
   {
     "fields": [
       {"id": "title", "value": "...", "confidence": "high", "source": "manuscript.pdf p.1"},
       {"id": "authors",
        "value": "Ada Lovelace | ada@example.edu | Example University |  | yes",
        "confidence": "medium", "source": "title_page.pdf"},
       {"id": "subject_category", "value": "Bioinformatics",
        "confidence": "medium", "source": "classified from abstract"},
       {"id": "manuscript_file", "value": "/abs/path/manuscript.pdf",
        "confidence": "high", "source": "directory"},
       {"id": "figure_files",
        "value": "/abs/path/figures/fig1.png | Figure 1\n/abs/path/figures/fig2.png | Figure 2",
        "confidence": "high", "source": "figures/"}
     ],
     "unfilled": [
       {"id": "license", "reason": "license is the author's policy choice"},
       {"id": "author_consent", "reason": "all authors must consent -- confirm yourself"}
     ]
   }
   ```

   Rules for the values:
   - `authors`: one line per author in the venue's column order, given in that
     field's `help` — usually `Name | email | affiliation | ORCID |
     corresponding` with exactly one corresponding author marked `yes`, but some
     venues reorder the columns and some (arXiv) take the name alone. Leave a
     subfield blank (keep the `|`) rather than inventing an email or ORCID.
   - `filemap`: use **absolute paths**; only the leading path segment is
     resolved, so extra columns (`| label`, or bioRxiv `| type | linktext`) are
     preserved as written. The core then stores each path relative to the
     `.sub`'s folder when the file is inside it (absolute otherwise), so a
     `.sub` that is moved, copied, or shared keeps naming the right files.
   - `confidence`: `high` = copied verbatim / unambiguous file match; `medium` =
     inferred, reformatted, or a classification; `low` = a genuine guess. When
     unsure, lower the confidence rather than guessing high.
   - Never put a `never`-role field in `fields`; put it in `unfilled`.

3. **Run the pipeline** with your values (use absolute paths throughout):

   ```
   python scripts/paperpush_pipeline.py <venue> \
       -p /abs/path/to/manuscript-dir \
       --values /abs/path/to/values.json
   ```

   This runs `subfile` → `autofill --engine manual` (applying your values) →
   `validate` → `login` → `submit`, stopping at the first failure. The `login`
   step prompts in a terminal, so if the pre-flight check above showed the
   user logged out, have them sign in first (`paperpush login <venue>
   --browser`, see above) before you kick off the pipeline. The submit
   step opens the portal headed and stops before the final click so the user can
   review. Add `--headless`, `--force`, etc. as the user needs (see `--help`).
   `--orcid` signs in with the user's ORCID iD and ORCID password instead of a
   venue account — offer it only if the user says that is how they sign in. It
   works for bioRxiv, medRxiv, arXiv, the Editorial Manager journals (Cell
   family and PLOS Computational Biology), BMC Bioinformatics, and Genome
   Biology; other venues report that the flow is not recorded yet, and
   conference portals refuse it.

If you prefer to drive the steps yourself instead of the pipeline script, the
autofill step alone is:

```
paperpush autofill <venue>.sub.txt -p <manuscript-dir> --engine manual --values values.json
```

(Add `--dry-run` to preview without writing. `-p` accepts several directories
and/or documents -- `.tex`, `.doc`, `.docx`, `.odt`, `.rtf`, `.txt`, `.md`, `.rst`,
`.pdf` -- e.g. `-p ms/ figures/ cover_letter.docx`; it stops at the next flag or
the first `.sub` file, and may be repeated.)

## The manuscript itself is checked too

`validate` (and the pipeline's validate step) measures the uploaded files
against the venue's author guidelines -- word/page limits for the selected
article type, required sections and statements, title-page items, figure
resolution and dimensions, reference count, file formats and sizes. A LaTeX
manuscript is compiled with `latexmk` (or the bare engine) when a toolchain is installed, using the engine
the source needs (a `% !TEX program =` comment, else LuaLaTeX for `fontspec`/`unicode-math`, else pdfLaTeX;
a `latexmkrc` beside it that sets `$pdf_mode` decides instead),
both for its page count and to report whether it compiles (`details.latex_compiles`). To see the rules before you fill anything, run
`paperpush requirements <venue>` (or read `manuscript_requirements` in the
MCP `describe_venue` result), and pick the article type in `values.json`
accordingly, since it selects which limits apply. Where the venue's own
guidelines are silent, its publisher's house rules apply (`*` in
`paperpush requirements`, `from_publisher` in the JSON); what they catch is a
warning marked "house rule", never an error, so tell the user to confirm it
against the journal's guidelines rather than "fixing" it unasked. For a
journal paperpush does not list, `paperpush validate --issn ISSN` (or
`--publisher NAME`, `--journal TITLE`; MCP `validate_subfile` takes the same
as `issn` / `publisher` / `journal`) checks it against its publisher's house
rules when `paperpush publishers` (MCP `list_publishers`) shows them. The same pass checks the page
layout (template, margins, font, spacing, line/page numbers, spelling variant),
and, for AI conferences, suggests where pages are half empty or the main text
stops short of the page limit, and where the introduction, related work,
conclusion, figures, or equations take an unusual share of the space;
the figures (resolution, lettering size and typeface, panel labels -- attached
files, or the figures embedded in the manuscript when none are attached), that
figures, tables, and figure panels are cited in order, and that the title, abstract, authors,
keywords, and statements in the `.sub` match the manuscript; that the abstract
cites no references (and is structured when the venue asks), the manuscript
gives a contact e-mail, every reference is cited, a numbered reference list
runs 1 to n with no gaps or repeats, and self-citations are not excessive
(and queues `ai.citation_targets`, whether each citation points to the work
its sentence names); and proofreads the prose mechanically (double spaces, doubled
words, punctuation spacing, unbalanced brackets and quotes, common
misspellings, repetitive word choice, numbers of 10 or more in digits,
abbreviations written one way, acronyms spelled out at first use and their
full terms not written out before or after it, the serial comma used one
way, hyphens and dashes, P values, units, and spacing around `=` written one
way, agreement slips such as "these data is", "significant" used to mean
large or important rather than statistically significant, contractions, sentences over
50 words, and American and British spelling mixed or opposite to the
corresponding author's country), queuing
spelling, grammar, and tense as the AI check `ai.prose`. Warnings from this
pass are heuristics over extracted text and images: relay them to the user as
things to confirm, not as blockers. `--disable-manuscript` skips the pass.
`--disable-network-checks` (MCP: `disable_network_checks=true`; on the web page,
the *disable network checks* box) makes validate send no network request: the
link, DOI, reference, OpenReview, registry, and repository lookups and the
anonymity check's fetches are reported as not checked. Use it when the user
asks for an offline run, not to hide what a lookup found.

Files can be validated without a `.sub`: `paperpush validate --manuscript FILE
[--title-page FILE] [--cover-letter FILE] [--figures FILE ...] [--tables FILE
...] [--supplement FILE ...] [--venue VENUE]` (MCP: the same names as arguments
to `validate_subfile` and `validation_ai_tasks`, with `subfile` left out).
With `--venue` the files are checked against its author guidelines; without
it only the general checks run (links, references, hidden text, citation
order, prose, ...). The form checks are reported as not applicable either way,
so this is a check of the files, not a verdict on the submission. With a
`.sub`, a file flag replaces that file's path. See `paperpush.file_inputs`.

For an author who has not chosen a venue, `paperpush subfile general` (MCP:
`create_subfile` with `venue="general"`) writes a `.sub` tied to no venue,
with only what every venue asks for (title, abstract, keywords, authors,
manuscript, title page, figures, tables, supplements, cover letter). Autofill
and validate treat it like any other `.sub` (validate runs only the general
checks); `login` and `submit` refuse it. Once a venue is chosen, move it over
with `paperpush-transfer`.

## The report, and the checks you run yourself

`validate` reports every check as passed, failed, warning, suggestion,
incomplete, could not run, needs AI, not implemented, or not applicable (MCP:
`checks` in the `validate_subfile` result). **Incomplete** (grey) means part of
the check was not done because a registry or web service did not answer (or a
lookup limit was reached): some references were not looked up, some links got
no answer, a linked repository was not fetched. It is not a pass, and not a
problem with the manuscript: tell the user which lookups were not made and
suggest running validate again later. A check that found something and also
left lookups unmade keeps its finding's status and is listed under Incomplete
too (`incomplete` in the JSON names every such check; each such issue carries
`"incomplete": true`). A **suggestion** is a point of style an editor
could leave as it is (repetitive word choice, a spelled-out number, a form or
heading style used two ways, double spaces): mention how many there are, but
never count them as warnings, stop on them, or rewrite the prose for them
unasked. The terminal only counts them unless `--suggestions` is given; the
JSON (`suggestions`) and a saved report list them. `--strict-style` (MCP:
`strict_style=true`) reports them as warnings, for an author or venue that
wants the house style enforced. The report is saved by default as `<sub stem>_validation.pdf` next to the
`.sub` (or the first file named); `-o PATH` saves it elsewhere
(`.html`/`.md`/`.txt` by extension), and `-o none` or `--no-report` saves
nothing; `--colorblind` is the color-blind-friendly palette, and `--dark` swaps the
PDF or HTML report's white background and black text for a dark view.
When the venue lets the initial submission be in any format
(`manuscript.initial_submission_any_format`), the report opens with that rule
(MCP: `initial_submission_rule`); `--initial-submission` (MCP:
`initial_submission=true`) reports every formatting error and formatting
likely error (a modified template) as a warning for a first submission; checks
that are not about format (identity leaks, hidden prompts, fabricated
references, plagiarism, an AI tool as author, a missing supplement, trial
registration, ethics approval) keep their level. Use it only when the author says this is an initial submission.
`--plagiarism` (MCP: `plagiarism=true`) scans the manuscript's text with
Winston AI (the default) or Originality.ai (`WINSTON_API_KEY` / `ORIGINALITY_API_KEY`) and
reports check `integrity.plagiarism`: the score and every matching source,
and a similarity finding at `--plagiarism-threshold` (default 20%). It sends the
unpublished text to a third party and costs the author credits, so run it only
when the author asks. `--plagiarism-accept URL` (MCP: `plagiarism_accept`)
names sources that may match, such as the author's preprint.
`--ai-detection` (MCP: `ai_detection=true`) sends the same text to Pangram
(`PANGRAM_API_KEY`) and reports check `integrity.ai_text`: the shares of
AI-generated, AI-assisted, and human text, and a similarity finding when the
AI-generated share reaches `--ai-detection-threshold` (default 20%), saying
whether the manuscript has a statement on AI use. The same rules apply: run it
only when the author asks. A detector's score is an estimate, not proof, and it
misjudges some human writing, so relay it as such. **Never rewrite the
manuscript to lower an AI-detection score**, and don't let `paperpush-fix` do
it. If AI tools helped write the text, the remedy is the disclosure the venue's
guidelines ask for, which the author writes.

Checks that need a reader's judgment -- lettering in raster figures, whether
each figure and panel shows what its legend and the text say, a postal
address on the title page, tables pasted as images, the venue's free-text
guideline rules, whether each `.sub` field means what the manuscript says --
come back as **needs AI**. Do them yourself rather than asking the user for an
API key:

1. `paperpush validate <abs .sub> --ai-tasks <scratch>/tasks.json` (MCP:
   `validation_ai_tasks`). Each task has an `id`, `instructions`, and the
   `files` to read.
2. Read the files and judge each task: `pass`, `fail` (say exactly what and
   where), `suggest` (nothing wrong, only points of style; reported as a
   suggestion), `unclear`, or `not_applicable`. Figure tasks give the minimum
   lettering size as a fraction of the image width; measure against it.
3. Write `{"results": [{"id", "status", "details", "evidence"}]}` (give
   `details` as a list of strings when there are several findings, so the
   report lists each on its own bullet) and run
   `paperpush validate <abs .sub> --ai-results <that file>` (MCP:
   `validate_subfile(ai_results=[...])`). Add `--ai-only` (MCP:
   `ai_only=True`) to report just the AI checks, e.g. when re-checking them.

An AI `fail` never blocks: on the tasks where a real failure is critical
(`ai.unverified_references`, `ai.flagged_references`, `ai.template`,
`ai.rigor.trial_registration`, `ai.details.ethics`, `ai.anonymity`) it is a
likely error, and elsewhere a warning. Do not mark a task `pass` you could not
verify.

`ai.flagged_references` is the second opinion on the reference likely errors
the registry lookups raised (a DOI registered to a different title, a `.bib`
entry that matches no work, an author list that is not the work's, an ISBN that
Open Library files under another book), which rest on string matching. Look each flag up;
add `"cleared": ["ref-…"]` to the result with the ids of the flags you verified
as false positives (the work exists and the entry describes it). Those are
lowered to warnings on the next full `validate --ai-results` run (not
`--ai-only`).

Validate reports three levels of problem, plus one for the outside scans. An **error** is certain and blocks
(`ok` is false). A **likely error** (`likely_error`, shown in orange) would be
critical if real but cannot be confirmed by the check: an author's name in the
text of a double-blind submission, a reference that matches no registered work,
a DOI registered to a different paper, a modified template, a credential in the
files. It does not block, but relay each one as something the author must
confirm before submitting. A **similarity** finding (`similarity`, shown in
pink) is kept for the plagiarism and AI-text scans: their score reached its
threshold. It never blocks and is not counted with the warnings; relay it as
matches for the author to review, with the score and what was matched. A **warning** is worth a second look. With an API key, `paperpush validate --ai` does the same
through the provider's API. The Claude skill `paperpush-validate` walks
through these steps.

## Double-blind venues are checked for identifying information

Venues marked `"anonymous": true` in `venues.json` (ICLR, AAAI) get an
anonymity pass on every `validate`; `paperpush validate --anonymous` (MCP:
`validate_subfile(anonymous=true)`) runs it for any other venue. It searches the
attached files and the `.sub`'s text fields for the authors' names, emails,
ORCID/OpenReview IDs and affiliations (from the author list), author metadata
(PDF, Office, EXIF), home-directory paths, an acknowledgments section, and
camera-ready LaTeX switches, and for an author's handle or surname in any
link outside the reference list (`huggingface.co/<handle>`, `wandb.ai/<handle>`,
`<surname>lab.org`, a `~user` page). It fetches every linked
anonymous.4open.science repository and scans that too, including an expired or
missing mirror. It also opens what the other links lead to: the creators of a
linked Zenodo, Figshare, or OSF record and of any other DOI, the README and
LICENSE of a linked GitHub or Hugging Face repository (and the Zenodo or
Figshare record's), a GitHub account's display name, and a page the text
presents as the authors' own ("Project page: ..."). Warnings start with
`anonymity:`; relay each one to the user, since a leak can get a paper
desk-rejected.

The same pass queues the AI check `ai.anonymity`, for what a keyword scan
cannot see: the authors' earlier work claimed in the first person in any
wording ("as we showed in [5]", "our ICML paper"), a third-person citation the
text then reveals as their own, "our lab" or "our hospital's cohort", and
in-house resources only their group has. Do it yourself like the other AI
checks. The task lists the authors (for your judgment only) and the findings
the keyword scan already reported; don't report those again, and don't flag
self-citations written in the third person, which is what double-blind
venues ask for.

## Other desk-reject checks validate runs

- **Hidden text / prompt injection** (every venue; `--disable-integrity.hidden_text`
  skips it). White, invisible, microscopic, or off-page text in the PDF,
  LaTeX, or Word uploads. Hidden text that instructs an AI reviewer is an
  **error**. Tell the user exactly what was found and where, and never add such
  text yourself. Reading PDFs needs the optional `validate` extra. If validate warns
  "PDF checks skipped … need pdfminer.six", tell the user to run
  `pip install 'paperpush[validate]'`, because the checks did not run.
- **Uncleaned arXiv LaTeX source** (arXiv and venues that submit through it;
  part of the sensitive-info scan). If validate warns that the source still has
  comments or unneeded files, offer the `paperpush-fix` skill, which applies
  `arxiv_latex_cleaner` after reviewing its output. `validate` never changes
  files: with `pip install 'paperpush[validate]'` its `integrity.latex_cleaner`
  check runs the cleaner on a temporary copy of the LaTeX uploads (any venue)
  and reports what would change. Review that list rather than applying it
  blindly: the cleaner can drop a file whose path a macro builds.
- **Text left over from a chatbot** (every venue;
  `--disable-integrity.chatbot_residue` skips it). A chatbot's own words in
  the manuscript, title page, cover letter, or `.sub` text fields: "As an AI
  language model", "Regenerate response", "Certainly, here is a possible
  introduction for your topic", a knowledge cutoff, a refusal. Quoted text,
  code/quote/table environments, the appendix, and the supplement are not
  read, so a paper about language models can quote their output. Each find is
  a likely error: show the user the passage and let them delete it. Don't
  rewrite the surrounding prose; if AI helped write the text, the remedy is
  the disclosure the venue asks for.
- **PDF out of date with its source** (every venue;
  `--disable-integrity.stale_pdf` skips it). For each uploaded PDF with a
  same-named `.tex`, `.docx`, `.md`, `.Rmd`, or `.qmd` beside it, checks
  whether the source's prose sentences all appear in the PDF (math and markup
  skipped, nothing compiled) and whether the source, or a file it `\input`s,
  was saved after the PDF. A warning quotes the sentences missing from the
  PDF. Tell the user to rebuild the PDF; `paperpush-fix` can rebuild it from
  LaTeX.
- **Modified template** (venues whose `manuscript_requirements.json` entry has
  `manuscript.template_layout`, e.g. ICLR). The manuscript PDF's margins, body
  font, line spacing, running head, and review line numbers are measured
  against the official template, and attached LaTeX source is read for
  `geometry`, `\linespread`, text-block `\setlength`s, and heavy negative
  `\vspace`. Warnings start with `template:`. Changing the paper's layout is the
  author's call: report these to the user rather than editing their source.
- **OpenReview profiles** (OpenReview venues: ICLR, AAAI;
  `--disable-integrity.openreview` skips it). Each author is looked up
  through the OpenReview API using the stored `paperpush login`. Reported:
  a missing Open Review ID (always a warning, even when the name matches one
  profile), missing, ambiguous, or inactive profiles, name or email-suffix mismatches, no
  current position, and reviewers without DBLP or expertise. Messages start
  with `openreview:`. Without a stored login the check is skipped with a note;
  that is another reason to have the user log in first. Profile fixes happen on
  openreview.net and are the user's to make.

## After it runs, tell the user what's left

`paperpush` deliberately leaves the `never` fields blank. Spell out for the
user exactly what remains: the `never` fields (each with its `unfilled` reason),
any review-flagged values to confirm, and any remaining validation errors (the
file will not submit until those are resolved). If attestations are among the
`never` fields, tell the user they can set them to `yes` in the `.sub` or ask
you to rerun autofill with `--confirm-attestations`.

## Claude Code note

If you are Claude Code, use the skills in
[Skills: which one to use, and when](#skills-which-one-to-use-and-when) above.
They hold this same contract.
