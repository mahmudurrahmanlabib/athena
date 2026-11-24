# Plan 027: A product's knowledge can live in a GitHub repository, and Athena reads all of it

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. If a STOP condition occurs, stop and report. When done, update this plan's row in
> `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/sources.py src/athena/web/knowledge.py src/athena/web/templates/knowledge.html`
> Plan 006 (wave 1) also edits `src/athena/sources.py`. Match the excerpts below by content, not line number.

## Status

- **Priority**: P1
- **Effort**: S–M
- **Risk**: LOW (reads only; one source kind, behind the existing `product_onboarding` flag)
- **Depends on**: 006 (same file, earlier wave)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

On the live install no product has any knowledge, so no draft can be grounded. The team already keeps real support
knowledge for at least one product in a private GitHub repository of Markdown files: an architecture guide, a
known-issues file with 49 numbered issues, reply policies, release notes. The owner asked for an option to keep
knowledge on GitHub in repositories like that one, per product.

Athena can already import "a GitHub folder" as an internal source. On a repository like that one it does the job
badly in four ways:

1. A long file becomes **one** knowledge entry, cut at 100,000 characters. The known-issues file there is about
   135,000 characters: its last quarter is dropped without a word, and one entry holding 49 unrelated issues is
   poor for search and useless as a citation.
2. Files written for coding agents (`AGENTS.md`, `CLAUDE.md`) are imported as product knowledge. Their text is
   instructions to an agent, and it would be handed to the model as facts about the product.
3. A private repository the team's GitHub connection cannot read fails with a raw HTTP error, and a GitHub App
   connection is not used at all (only a static token is).
4. The form calls it "GitHub folder" and its error text says a folder URL is required, so nobody would guess a
   whole repository works.

## Current state

All in `src/athena/sources.py` unless noted.

- `:32-37`: constants.

  ```python
  GITHUB_API = "https://api.github.com"
  _GH_TREE = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.*?))?)?/?$")
  DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".txt", ".rst")
  ...
  MAX_ENTRY_CHARS = 100_000
  ```

  `_GH_TREE` already matches a bare repository URL (`https://github.com/acme/handbook`): branch and folder are optional.
- `:72-76` (after plan 006): a document is `_Doc(url, title, body)`.
- `:116-119` in `add`: an `internal_kb` source needs a GitHub URL or an MCP server; the error says
  `"internal_kb urls are GitHub folders, like https://github.com/acme/handbook/tree/main/support"`.
- `:218-290` `_store` (after plan 006): one knowledge entry per `_Doc`, keyed by `SourcePage(source_id, url)`;
  `body = doc.body[:MAX_ENTRY_CHARS]` cuts silently; a page is marked `gone` only after `GONE_AFTER` (2) complete syncs
  in a row did not see it (`settings["missing"]` counts them); an incomplete sync marks nothing gone.
- `:366-371` `_github_headers`: uses the first `github` connector **that has a `token` setting**. A connector set
  up as a GitHub App (`app_id`, `installation_id`, `private_key`) is skipped, so the request goes out with no
  authorization. The connector has the right method already: `src/athena/connectors/github.py:50`
  `async def auth_headers(self, user_token=None)` (static token or App installation token) and `:47` `uses_app`.
- `:373-399` `_from_github`: lists the tree (`git/trees/<ref>?recursive=1`), keeps blobs under the folder with a
  doc extension, fetches each file (`contents/<path>?ref=`, raw), returns one `_Doc` per file with URL
  `https://github.com/<owner>/<repo>/blob/<ref>/<path>` and the first heading as title. `r.raise_for_status()`
  on the repository and tree calls turns a 404 into `HTTPStatusError: Client error '404 Not Found' for url ...`.
  The cap is `settings.file_cap` (default 200, max 1000).
- Scheduled syncs: `src/athena/upkeep.py:57-74` `due_sources` (hourly, nightly, weekly), feature `product_onboarding`
  (on in production).
- The form: `src/athena/web/templates/knowledge.html:102-117` (radio "GitHub folder", one URL field) and
  `src/athena/web/knowledge.py:411-448` `add_source` (`how == "github"` → `kind="internal_kb"`, no settings).
  `src/athena/web/knowledge.py:301-336` `sources_view` labels such a source "GitHub folder" (line 318).
- A source's row and its buttons: `knowledge.html:264-270` (the "Sync now" form posts to
  `/knowledge/sources/<id>/sync`); the route is `web/knowledge.py:451-470` `source_action` (CSRF check, `lead(p)`,
  404 for a source of a product the person cannot see). **No route edits or removes a source**, and
  `Sources.add` refuses a second source with the same URL (`sources.py:126-131`).
- Two tests assert the words `GitHub folders` in the `add` error: `tests/test_onboarding.py:124` and
  `tests/test_knowledge_page.py:275`.
- Existing test to model after: `tests/test_onboarding.py:202-217` `test_github_docs_folder_import` (a `Web` fake
  keyed by full URL, `athena.sources._http = web.client`).
- An internal source's entries are `visibility: internal`: the team reads them, Athena uses them to reason, and
  they are never quoted to customers. That stays.

## Scope

**In scope**: `src/athena/sources.py`, `src/athena/web/knowledge.py` (`add_source`, `sources_view`, one new route),
`src/athena/web/templates/knowledge.html` (the GitHub part of the source form and of a source's row),
`tests/test_github_knowledge_repo.py` (create), `docs/PRODUCTS.md` (one section).

**Out of scope**: writing anything to GitHub (plan 028); a push webhook; public ("official") GitHub sources;
`src/athena/crawl.py`; `src/athena/onboarding.py`; `src/athena/connectors/github.py`.

## Steps

### Step 1: Choose which files are knowledge

Add near the constants:

```python
# Files written for coding agents or for the repository itself: instructions and housekeeping, not product knowledge.
SKIP_NAMES = ("agents.md", "claude.md", "gemini.md", "copilot-instructions.md", "license.md", "code_of_conduct.md",
              "contributing.md", "security.md")
SPLIT_OVER = 12_000  # characters: a longer Markdown file becomes one entry per "## " section
```

Add a module function `_wanted(path: str, folder: str, settings: dict[str, Any]) -> bool` and use it in
`_from_github` in place of the inline condition:

- the path is under `folder` (when one is set) and ends with a `DOC_EXTENSIONS` suffix (as today);
- no path segment starts with `.` (`.github/…`);
- the file name, lower-cased, is not in `SKIP_NAMES`;
- it matches none of `settings["exclude"]`: a list of patterns tested with `fnmatch.fnmatchcase` (case-sensitive
  on every platform) against the path from the repository root. `*` also crosses `/`, so `drafts/*` leaves out
  everything under `drafts/`;
- when `settings["include"]` is a non-empty list, it matches at least one of its patterns.

Count as skipped the doc-extension files **inside the source's folder** (the whole repository when there is none)
that were refused for their name, a dot-folder, `exclude` or `include`, and add that to the number `_from_github`
returns. Files outside the folder are not counted.

**Verify**: `test_agent_instruction_files_and_excluded_folders_are_not_imported` (Step 6).

### Step 2: One entry per section for long Markdown files

Add `_sections(text: str, title: str) -> list[tuple[str, str, str]]` returning `(anchor, title, body)`:

- Text of `SPLIT_OVER` characters or fewer, or with no `## ` heading: `[("", title, text)]`.
- Otherwise split at lines that start with `## ` **outside fenced code blocks**. Track fences: a line whose
  stripped form starts with ```` ``` ```` or `~~~` toggles "inside a fence"; headings inside a fence are text.
  (Shell and configuration blocks in such a repository contain lines that start with `#`; a `## ` line inside one
  must not start a section.)
- The text before the first `## ` heading is a section with anchor `""` and the file's title, kept only when it
  has at least 200 non-space characters.
- Each `## Heading` section: body is the heading line and everything up to the next `## `; title is
  `f"{title}: {heading}"` cut to 300 characters; anchor is the heading as GitHub slugs it: lower-case, drop every
  character that is not a letter, digit, space, hyphen or underscore, turn spaces into hyphens. A repeated anchor
  gets `-1`, `-2`, … in order, as GitHub does.

In `_from_github`, only for `.md`, `.mdx` and `.markdown` files, emit one `_Doc` per section with URL
`<blob url>#<anchor>` (the bare blob URL when the anchor is empty). Other extensions stay one document per file.

In `_store`, stop cutting silently: count the documents whose body is longer than `MAX_ENTRY_CHARS` and, when the
count is not zero, append to `report.note` (joined with `"; "` when a note exists):
`f"{n} over {MAX_ENTRY_CHARS:,} characters, cut"`.

**Verify**: `test_a_long_file_becomes_one_entry_per_section_with_stable_ids` and
`test_headings_inside_code_blocks_do_not_split` (Step 6).

### Step 3: Use the team's GitHub connection properly, and say what is wrong in words

- Make `_github_headers` async. Pick the first connector with `c.type == "github"` and (`c.setting("token")` or
  `c.uses_app`), and return `await c.auth_headers()`; with no such connector, return the two version headers only
  (public repositories still work). Update its one caller.
- In `_from_github`, replace the two `r.raise_for_status()` calls with a check that raises `SourceError`:
  - 404: `f"GitHub can't find {owner}/{repo}, or the team's GitHub connection can't read it. Give that connection read access to the repository (Contents: Read), then Sync again."`
  - 401 or 403: `f"GitHub refused the team's GitHub connection for {owner}/{repo} ({r.status_code}). Check its token in Settings → Connections."`
  - any other status ≥ 400: `f"GitHub answered {r.status_code} for {owner}/{repo}."`
- A file fetch that is not 200 is skipped today without a trace: count it into the skipped number **and return
  `complete = False`**. Otherwise one failed or rate-limited fetch makes `_store` mark that file's entries gone
  and sends them to review.
- In `add`, change the error text to
  `"internal_kb urls are GitHub repositories or GitHub folders, like https://github.com/acme/handbook or https://github.com/acme/handbook/tree/main/support"`.
  It must keep the words `GitHub folders`: the two existing tests named under "Current state" look for them and
  are not in scope.

Never put the token or an `Authorization` header in an error, a log line or a test assertion message.

**Verify**: `test_a_repository_the_connection_cannot_read_says_so_in_words` and
`test_a_github_app_connection_is_used` (Step 6).

### Step 4: The form says "GitHub repository"

- `knowledge.html`: the radio label becomes `GitHub repository`; the field label `GitHub repository or folder URL`;
  placeholder `https://github.com/acme/handbook`; hint:
  `A whole repository or one folder of it, read through your team's GitHub connection. Markdown, MDX, text and reStructuredText files; a long file becomes one entry per section. Files for coding agents (AGENTS.md, CLAUDE.md) are left out. Always internal: never quoted to customers.`
  Add one optional text field named `exclude`, label `Leave out (optional)`, placeholder `drafts/*, scripts/*`,
  hint `Folders or files Athena should not read, separated by commas.` It belongs inside the same
  `<div class="ev-how" data-how="github">` block. Use the `ui.field` macro as the neighbours do.
- `web/knowledge.py` `add_source`, branch `how == "github"`: build
  `settings = {"exclude": [...]}` from the `exclude` field (split on commas, strip, drop empties, at most 20
  patterns of at most 200 characters; more or longer is a `ValueError("too many or too long 'leave out' patterns")`),
  only when the list is not empty.
- `sources_view`: the fallback name `"GitHub folder"` becomes `"GitHub repository"`, and each GitHub source's row
  carries its current `exclude` patterns joined with `", "`.
- **Changing it later.** Add `POST /knowledge/sources/{source_id}/settings` beside `source_action` (register it before
  `source_action`: that route's `/knowledge/sources/{source_id}/{verb}` would otherwise take the request and answer 404), with the same
  guards (CSRF, `lead(p)`, 404 for a source the person cannot see, 404 for a source that is not a GitHub
  `internal_kb` source). It reads the `exclude` field with the same parsing and limits as `add_source`, stores the
  list (or removes the key when empty) in the source's `settings`, audits `source.settings_changed`, starts a sync
  as the Sync button does, and redirects back to the Sources tab. In the row markup (`knowledge.html:264-270`),
  for a Lead and a GitHub source, add a small form inside a `<details>` labelled `Leave out…` with that one
  field, pre-filled. Plan 028 adds its own fields to this route and form.
- The form has two inputs named `url` (the website block and the GitHub block). Before you finish, read how the
  page keeps the hidden block's input from being posted (look for script that disables inputs inside a hidden
  `.ev-how`). If nothing does, do not fix it here: record it under "Noticed, not fixed" in your report.

**Verify**: `test_the_form_adds_a_repository_with_leave_out_patterns` and
`test_a_lead_changes_the_leave_out_patterns_later_and_a_viewer_cannot` (Step 6).

### Step 5: Document it

**Merge note**: plan 018 (same wave) also adds a section to `docs/PRODUCTS.md`. They are separate sections; on a
conflict keep both.

In `docs/PRODUCTS.md`, under "Sources", add a section "Knowledge in a GitHub repository" (plain sentences, at most 25 lines):
what to put in the URL, which files are read and which are left out, how long files are split and that each
section keeps its entry id while its heading stays the same, that it is always internal, how often it is read
(the source's schedule: hourly, nightly, weekly, or the Sync button), and what access the team's GitHub connection
needs (read access to the repository's contents; nothing more for this plan).

### Step 6: Tests

Create `tests/test_github_knowledge_repo.py`. Reuse the `Web` fake pattern from `tests/test_onboarding.py:35-43`
(copy the small class; do not import from another test file) and build Athena as `klasio(tmp_path)` does there
(`make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True})`, `FakeClient([])`).

- `test_a_whole_repository_url_is_accepted_and_read_from_its_default_branch`
- `test_agent_instruction_files_and_excluded_folders_are_not_imported`: tree with `AGENTS.md`, `CLAUDE.md`,
  `.github/x.md`, `drafts/a.md` (excluded by setting), `01-core.md`; only `01-core.md` becomes an entry; the report's
  skipped count is 4.
- `test_a_long_file_becomes_one_entry_per_section_with_stable_ids`: a 30,000-character file with three `## `
  sections; three entries with URLs ending `#first-heading` etc. and titles `"<file title>: <heading>"`; change one
  section's text and sync again: that entry is revised under the same id, the other two are unchanged.
- `test_headings_inside_code_blocks_do_not_split`
- `test_a_short_file_stays_one_entry`
- `test_a_repository_the_connection_cannot_read_says_so_in_words`: 404 on the repository call; `report.error`
  contains `can't read it` and not `HTTPStatusError`.
- `test_a_github_app_connection_is_used`: a `github` connector whose `uses_app` is true and whose `auth_headers`
  is a stub returning a fake bearer; the fake web sees that header.
- `test_the_form_adds_a_repository_with_leave_out_patterns`: a Lead posts the form (model the client and CSRF on
  `tests/test_knowledge_page.py:250` `test_sources_with_trust_labels_proposed_then_approved`); the stored source
  has `settings["exclude"] == ["drafts/*", "scripts/*"]`. **Copy that file's `syncs` fixture** (`:44-52`, it replaces
  `athena.sources.sync` with a recorder): without it a Lead's post starts a real sync against api.github.com.
- `test_a_lead_changes_the_leave_out_patterns_later_and_a_viewer_cannot` (same fixture; the Viewer gets 403).
- `test_a_failed_file_fetch_does_not_mark_its_entries_gone`: sync once, then serve 500 for one file; after the
  second sync that file's page is still `live` and the report's gone count is 0.

No test may reach the real GitHub: every HTTP call goes through the fake.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_github_knowledge_repo.py tests/test_onboarding.py tests/test_knowledge_page.py tests/test_knowledge_upkeep.py` → all pass.

## Done criteria

- [ ] The ten tests in `tests/test_github_knowledge_repo.py` pass
- [ ] `tests/test_onboarding.py::test_github_docs_folder_import` still passes unchanged
- [ ] `grep -n "raise_for_status" src/athena/sources.py` shows none inside `_from_github`
- [ ] Full console suite passes; `$PY -m ruff check src tests` clean; `plans/README.md` row updated

## STOP conditions

- `_from_github` or `_store` no longer exist in `src/athena/sources.py` in a recognisable form after plan 006.
- Making `_github_headers` async would require changing a file outside the scope.

## Deploy notes

After this is live, an Admin or Lead does this once per product that has such a repository (Knowledge → Sources →
Add a source → GitHub repository):

1. Make sure the team's GitHub connection (Settings → Connections → GitHub) can read the repository. For a private
   repository that means a token or App installation with read access to its contents.
2. Paste the repository URL, pick the product, leave out folders that are not knowledge (for example `drafts/*`
   and `scripts/*`), choose "hourly" or "nightly", and add it.
3. Open Knowledge for that product and check the entry count and two or three entries; then ask Athena a question
   the repository answers.

## Maintenance notes

- Each sync fetches every file again (one request per file). With a token GitHub allows 5,000 requests an hour, so
  a repository of a few hundred files on an hourly schedule is fine. If a team adds a very large repository,
  compare each blob's `sha` from the tree with the last one seen and fetch only what changed.
- A source added before this plan whose long file is now split: the entry at the bare file URL is revised to the
  file's opening text and keeps its id; if the file has no opening text, that entry is marked gone (after plan
  006: on the second complete sync in a row that misses it) and its dependents go to review, once.
- A source cannot be removed in the console, only its `exclude` patterns changed (Step 4).
- Plan 028 builds on `_from_github`, `_sections` and `_store` to save Athena's own knowledge into the same repository.
- A push webhook that syncs at once was left out: the schedule and the Sync button are enough at this size.
