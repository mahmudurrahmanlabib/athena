# Plan 028: Athena saves what it learns into the product's GitHub repository, as draft pull requests

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow the steps in order and run each step's
> verification before the next. This plan makes Athena write to an outside service: everything it adds stays behind
> a flag that is off, and nothing here merges a pull request. If a STOP condition occurs, stop and report. When
> done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/sources.py src/athena/connectors/github.py src/athena/docsgap.py src/athena/runtime.py src/athena/config.py`
> Plans 001, 006, 023 and 027 change some of these files first. Match the excerpts below by content.

## Status

- **Priority**: P2
- **Effort**: M–L
- **Risk**: MED (writes to GitHub; limited to draft pull requests on a branch Athena creates, flag off by default)
- **Depends on**: 027 (reads the repository, splits files, the GitHub errors), 001 and 023 (same files, earlier waves)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The owner asked for an option to store knowledge on GitHub, in a repository per product, the way the team already
keeps one product's support notes. Plan 027 makes Athena read such a repository. This plan is the other direction:
knowledge that is created inside Athena (an entry a Lead writes, a correction learned from an edited reply, a saved
reply, a resolution a reviewer verified) lives only in Athena's database today. If the repository is the team's
knowledge base, those entries should end up there too, where the team reviews, edits and versions them.

The team's repository has a rule in its own guide: nobody commits to the main branch; work goes on a branch and a
person merges. Athena already works that way for documentation drafts ("Athena never merges"). So: Athena puts
verified entries on a new branch and opens **one draft pull request**; a person reviews and merges it; the next sync
reads the merged files and ties each one to the entry it came from, so nothing is duplicated. From then on the file
is the entry's home: an edit made on GitHub updates the entry, and an edit made in Athena opens a new pull request.

## Current state

- `src/athena/connectors/github.py:172-194` `open_draft_pr(repo, *, path, content, title, body, branch)`: creates a
  branch from the default branch, writes **one** file through the Contents API (passing the file's `sha` when it
  exists), opens a draft pull request, returns its URL. Its only caller is `src/athena/docsgap.py:192`
  (`open_docs_pr`, an L2 tool, feature `docs_drafts`).
- `src/athena/connectors/github.py:50` `auth_headers()`: the team's token or GitHub App installation token.
- `src/athena/sources.py` after plan 027: `_from_github` lists and fetches a repository's doc files, `_sections`
  splits long Markdown files, `_store` (excerpt below, from `e867427`) keeps one `SourcePage(source_id, url)` per
  document with `knowledge_id` and `content_hash` (sha256 of the stored body), revises an entry in place when its
  page's hash changes, and marks unseen pages `gone` (after plan 006: only once `GONE_AFTER` = 2 complete syncs in a
  row have missed a page, counted in `settings["missing"]`; a page that comes back unchanged is trusted again).

  ```python
  with self.db.session() as s:
      page = s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.url == doc.url)).first()
      entry = s.get(Knowledge, page.knowledge_id) if page and page.knowledge_id else None
      if page is not None and entry is not None:
          page.last_seen, page.status = now(), "live"
          if page.content_hash == digest:
              report.unchanged += 1
              continue
          page.content_hash, page.changed_at, page.title = digest, now(), doc.title[:500]
          entry_id = entry.id
      else:
          entry_id = None
  if entry_id is not None:
      self.athena.knowledge.revise(entry_id, title=doc.title[:500], body=body, actor=f"source:{src.id}")
  ```
- `src/athena/db.py:243-266` `Knowledge`: `id` (`kb_…`), `title`, `body`, `kind`, `status`
  (`verified | proposed | needs_review | rejected | deprecated`; `needs_review` is set by `upkeep.py`), `customer_id` (None = not about one customer), `created_by`
  (entries made by a source have `source:<source id>`), `product_id`, `visibility` (`public | internal`).
- `src/athena/knowledge.py:103` `revise(entry_id, *, title, body, actor)` replaces text in place and keeps the old
  text as a version; `:116` `edit(...)` is a person's edit.
- `src/athena/redact.py:111` `redact_personal(value, *, names=())`: used before anything is written to a docs repo.
- Small state lives in kv: `athena.db.kv_get(namespace, key, default)` / `kv_set(namespace, key, value)`.
- The loop: `src/athena/runtime.py` `tick` runs `stats["source_syncs"] = self.upkeep.tick()` and then
  `stats["docs_gaps"] = len(self.docs_gaps.tick())`.
- Source actions for a Lead: `src/athena/web/knowledge.py:451-470` `source_action(source_id, verb)` handles
  `approve` and `sync`. The source form's GitHub block is in `src/athena/web/templates/knowledge.html`
  (`<div class="ev-how" data-how="github">`), and `add_source` builds `settings` for `how == "github"` (plan 027
  adds `exclude` there).
- Feature flags: `FEATURES` in `src/athena/config.py:152-183`; after plan 023 every flag also has a line in
  `FEATURE_NEEDS`.

## Scope

**In scope**: `src/athena/knowledge_repo.py` (create), `src/athena/connectors/github.py` (one new method;
`open_draft_pr` delegates to it), `src/athena/sources.py` (`_from_github`, `_store`, `_Doc`),
`src/athena/config.py` (the flag, off), the file where plan 023 put `FEATURE_NEEDS` (`src/athena/config.py` or
`src/athena/readiness.py`: one line), `src/athena/runtime.py` (construct the helper and one step in `tick`),
`src/athena/web/knowledge.py` (`add_source`, `source_action`, `sources_view`, and the settings route plan 027
added), `src/athena/web/templates/knowledge.html` (the checkbox, the row's settings form and one button), `tests/test_knowledge_repo.py` (create), `docs/PRODUCTS.md` (extend plan 027's section).

**Out of scope**: merging, closing or commenting on pull requests; committing to a default branch; deleting or
renaming files in the repository; `src/athena/docsgap.py` behavior (its test must pass unchanged); a webhook.

## Steps

### Step 1: The flag and the setting

- `FEATURES`: add `"knowledge_repo": "Verified knowledge added in Athena is saved to the product's GitHub repository as a draft pull request a person merges"`.
  Off by default. If `FEATURE_NEEDS` exists (plan 023 puts it in `config.py` or in a new `readiness.py`, and tests
  that both tables have the same keys), add `"knowledge_repo": ("connector:github",)` to it in the same commit.
- A GitHub knowledge source opts in with `settings["store"] = True` and `settings["store_folder"]` (default
  `"athena"`; letters, digits, `-`, `_`, `/` only; no leading slash, no `..`). In the source form's GitHub block
  add a checkbox `store`, label `Also save knowledge added in Athena to this repository`, hint
  `Athena opens a draft pull request with new and changed entries. A person reviews and merges it; Athena never merges.`
  Show the checkbox only when the flag is on. `add_source` sets the two settings when it is ticked.
- **Switching it on for a source that already exists** (the usual case: the source is added after plan 027, long
  before this flag is on). Extend plan 027's `POST /knowledge/sources/{source_id}/settings` route and the row's
  `<details>` form: when the flag is on, the form also has the `store` checkbox and a `store_folder` text field
  (default `athena`), and the route stores both. An Admin (`p.role == "admin"`, the check `require_owner` in
  `web/auth.py` makes; **not** `is_admin(p)` in `web/knowledge.py`, which is `sees_all` and so also true for Leads and
  Viewers) also sees and may set a checkbox `store_public`, label `This repository is public; save there anyway`;
  from anyone else the field is ignored.
- The files are written under the source's own folder: a source for `…/tree/main/support` with `store_folder`
  `athena` writes to `support/athena/…`, because the source reads only that folder and would never see files
  written elsewhere. A source whose URL names a branch other than the repository's default branch cannot store:
  pull requests target the default branch, so its merged files would never be read. `export` (Step 4) records
  that as a problem in words instead of opening a pull request.

**Verify**: `test_the_flag_is_off_by_default_and_nothing_is_written` (Step 6).

### Step 2: Several files in one draft pull request

In `GitHub`, add

```python
async def open_draft_pr_files(self, repo: str, *, files: dict[str, str], title: str, body: str, branch: str) -> str:
    """Commit several files to a new branch and open ONE draft pull request. Athena never merges: a person reviews it."""
```

with the same sequence as `open_draft_pr` (default branch, its head sha, create the branch ref, then for each file
a Contents API `PUT` on that branch with the file's `sha` when it already exists, then one `POST /pulls` with
`"draft": True`). Reduce `open_draft_pr` to a one-line call of it with `{path: content}` so both share the code.
Refuse an empty `files`, more than 30 files, and any path that is absolute, contains `..` or a backslash, or does
not end in `.md`, `.mdx` or `.markdown` (`ValueError`). Those three are what `open_docs_pr` allows today
(`src/athena/docsgap.py:39` `_SAFE_PATH`); a narrower check here would break its `.mdx` pull requests.
`KnowledgeRepo` itself only ever writes `.md`.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_docs_releases.py` (the file that covers
`open_docs_pr`) → passes unchanged.

### Step 3: A file that came from Athena is tied to its entry

A file Athena writes ends with a marker line. Define in `src/athena/knowledge_repo.py`:

```python
MARKER = re.compile(r"^<!-- athena:(kb_[A-Za-z0-9]+) -->\s*$", re.M)

def render(entry: Knowledge) -> str:
    """The file for one entry: its title as the heading, its text, and the marker that ties the file to the entry."""
    return f"# {redact_personal(entry.title).strip()}\n\n{redact_personal(entry.body).strip()}\n\n<!-- athena:{entry.id} -->\n"

def parse(text: str) -> tuple[str, str, str] | None:
    """(entry id, title, body) of a file Athena wrote, or None for any other file."""
```

`parse` returns None unless the marker is on the last non-empty line; the title is the first line when it starts
with `# ` (else the empty string), and the body is what lies between, stripped. `parse(render(e))` must give back
`(e.id, title, body)` with the same title and body `render` wrote.

`knowledge_repo.py` must not import anything from `sources.py` at module level (`sources.py` imports it; a cycle
would depend on import order). Where it needs `_GH_TREE`, `GITHUB_API` or `SourceError`, import inside the function.

Note what `render` does to the text: `redact_personal` replaces email addresses, IP addresses, phone-like numbers
and `token: x` values. The file therefore holds the **redacted** copy, and every comparison between an entry and
its file below is made against `redact_personal(entry.body).strip()` and the redacted title, never the raw entry.

In `sources.py`:

- `_Doc` gains `entry_id: str | None = None`.
- `_from_github`: for a Markdown file, call `knowledge_repo.parse(text)`. When it returns a value, emit **one**
  `_Doc(blob url, title, body, entry_id=<id>)` and do not split the file (a file from Athena is one entry however
  long it is).
- `_store`: when a document has `entry_id`, no `SourcePage` exists yet for its URL, and an entry with that id
  exists **in the same product**: create the `SourcePage` pointing at that entry (hash of the document's body). If
  the file's body equals `redact_personal(entry.body).strip()` and its title equals the redacted title, the file
  is Athena's own copy: leave the entry as it is (its unredacted text stays in Athena) and count `unchanged`.
  Otherwise a person changed the file before merging: call `knowledge.revise(...)` with the file's text and count
  `changed`. Never count it as `added`. A marker naming an entry of another
  product, or one that does not exist, is treated as an ordinary file (a new entry), because the id cannot be trusted.

After this, the existing `_store` logic does the rest: a later edit on GitHub changes the file's hash and revises
the entry in place. The entry keeps its status: for a file in the repository, the merge on GitHub is the review.

One more change in `_store`, where pages not seen in a complete sync are marked gone: when a page being marked
gone points at an entry that **another live page of the same source** also points at (a person moved or renamed
the file), still mark the old page gone but do not add the entry to `report.gone_entries`. Otherwise moving a
file sends its entry to review.

**Verify**: `test_a_merged_file_is_tied_to_its_entry_not_imported_twice`,
`test_an_edit_on_github_updates_the_entry`, `test_a_marker_for_another_products_entry_is_not_trusted`,
`test_a_moved_file_keeps_its_entry_out_of_review` (Step 6).

### Step 4: Decide what to send, and send it

In `src/athena/knowledge_repo.py`, a class `KnowledgeRepo(athena)` with:

- `enabled`: the flag is on and a `github` connector exists.
- `stores() -> list[ProductSource]`: `internal_kb` sources with a GitHub URL, `settings.store` true and no
  `pending_approval`.
- `due(src) -> list[tuple[Knowledge, str]]` (entry, path): entries of the source's product that are
  - `status == "verified"`, `customer_id is None`, `kind != "note"`, either visibility (the repository is private),
  - **not made by a source**: `not created_by.startswith("source:")`. That is the whole rule. Entries a source
    imported (the team's own files, including every `…#section` page) are never written back; entries tied by
    Step 3 were made in Athena, so this rule already includes them,
  - whose redacted body is at most `MAX_ENTRY_CHARS` characters (a longer one could never match its page; count
    it in `last.skipped` instead),
  - and whose text differs from what the repository has: no **live** `SourcePage` of this source points at the
    entry, or that page's `content_hash` differs from `sha256(redact_personal(entry.body).strip())` or its `title`
    differs from the redacted title,
  - and for which no pull request with this same text is already waiting (kv, below).

  The path is the live tied page's path when there is one (a person may have moved the file; keep their place),
  else `f"{folder}{store_folder}/{kind}/{slug}-{entry.id}.md"`, where `folder` is the source URL's folder plus `/`
  (empty for a whole repository) and `slug` is the title lower-cased, non-alphanumerics turned into `-`, trimmed,
  at most 60 characters.
- `async export(src, *, actor) -> str | None`:
  1. `GET /repos/<owner>/<repo>` with the connector's `auth_headers()`. If `"private"` is not true and
     `settings.store_public` is not true, record the problem (below) and return None: internal knowledge is not
     written to a public repository by accident. If the source URL names a branch and it is not the answer's
     `default_branch`, record `"this source reads the branch <ref>, but pull requests go to <default>: point the source at the default branch to save knowledge there"` and return None.
  2. Take at most 20 due entries (oldest `updated_at` first). None: return None.
  3. `open_draft_pr_files(repo, files={path: render(entry)}, branch=f"athena/knowledge-{YYYYMMDD}-{secrets.token_hex(3)}",
     title=f"Knowledge from Athena: {n} entr{'y' if n == 1 else 'ies'} for {product.name}",
     body=<one line per entry: title, kind, and who wrote it (`created_by`; the table has no "verified by" column)> + "\n\n_Opened by Athena as a draft. Review and merge it yourself; Athena never merges._")`.
  4. Remember it in kv: namespace `knowledge_repo`, key = the source id, **one** value of this shape (`kv_set`
     replaces the whole value, so read it, change it, write it back):
     `{"last": {"at": iso, "pr": url, "count": n, "skipped": n, "error": ""}, "waiting": {<entry id>: {"hash": <sha256 of the redacted body>, "title": <redacted title>, "pr": url, "at": iso}}}`.
     An entry leaves `waiting` when a sync ties its file with that same hash (compare in `due`), when its text
     changes again, or when its record is older than 14 days (a pull request closed without merging: the entry is
     offered again in the next one).
  5. `athena.db.audit(org_id, actor, "knowledge.repo_pr", source_id=src.id, product_id=src.product_id, url=url, entries=n)`
     and one `notify_team(f"{n} knowledge entr… for {product.name} are waiting in a draft pull request: {url}", kind="notice")`.
  6. On `httpx.HTTPError`, `ValueError` or `RuntimeError`: store `last.error` in words (403/404 →
     `"the team's GitHub connection can't write to <owner>/<repo>: it needs Contents and Pull requests write access"`),
     audit `knowledge.repo_failed`, return None. Never raise into the loop; never put a token in the error.
     **Every outcome sets `last.at`**, a failure and a refusal (steps 1 and 6) included: the loop then tries that
     source again tomorrow, not every minute.
- `async tick() -> int`: when `enabled`, for each store whose `last.at` is not today (UTC) and that has due
  entries, `export(src, actor="athena:knowledge_repo")`; returns how many pull requests were opened. At most one
  export per source per day from the loop.

In `runtime.py`: build `self.knowledge_repo = KnowledgeRepo(self)` next to `self.upkeep = Upkeep(self)`, and in `tick`
add one step after the `source_syncs` step: `stats["knowledge_repo"] = await self.knowledge_repo.tick()`. Plan 005
wraps each tick step so that one failing step is recorded under its own name and the rest still run: give this
step its own guard in exactly that style, named `knowledge_repo` (do not put it inside the `source_syncs` guard).
In the code that style is `Athena._step(name, run)`, and `source_syncs` is the first entry of a tuple of
`(key, step)` pairs that one loop runs through `_step`: add `("knowledge_repo", self.knowledge_repo.tick)` as the
entry right after it.

**Merge note**: several plans edit `Athena.tick` (005, 012, 013, 017, 024, 026). This plan adds exactly one step
after the `source_syncs` one; on a conflict keep every plan's step.

**Verify**: `test_verified_entries_go_into_one_draft_pull_request`,
`test_customer_specific_proposed_and_source_made_entries_are_not_sent`,
`test_personal_details_are_redacted_in_the_file`, `test_the_same_text_is_not_sent_twice_while_its_pull_request_waits`,
`test_a_public_repository_is_refused_unless_allowed`, `test_a_write_failure_is_recorded_in_words_and_does_not_break_the_tick` (Step 6).

### Step 5: A Lead can send now, and sees what happened

- `source_action`: accept the verb `export` (Lead only, CSRF as the others, 404 unless the flag is on and the
  source stores): run `export(src, actor=p.id)` and redirect with
  `"Opened a draft pull request with N entries: <url>"`, `"Nothing new to send."` or the recorded error.
- `sources_view`: for a storing source, add to its row the last result from kv (`"Saved to GitHub <ago>: N entries (pull request)"`
  with the link, or `"Couldn't save to GitHub: <error>"`) and a **Send to GitHub** button posting the verb. Follow
  the row's existing markup and the Sync button's form (`knowledge.html:264-270`). `last.at` is stored as an ISO
  string: turn it into a datetime before giving it to the page's `ago()` helper.

**Verify**: `test_a_lead_sends_now_and_a_viewer_cannot` (Step 6).

### Step 6: Tests

Create `tests/test_knowledge_repo.py`. Fake GitHub with an `httpx.MockTransport` that records requests and serves
`/repos/acme/handbook` (`{"default_branch": "main", "private": true}`), `git/ref/heads/main`, `git/refs`,
`contents/...`, `pulls`, and the tree and raw-file calls a sync needs. Give the test config a `github` connector
with an obviously fake token (`"test-token-not-real"`). Put the fake client on **both** `athena.sources._http`
(as `tests/test_onboarding.py:210` does) and the connector's `_http` (as `tests/test_docs_releases.py:57` does);
no test may reach the real GitHub. Tests, named as above:

1. `test_the_flag_is_off_by_default_and_nothing_is_written`
2. `test_verified_entries_go_into_one_draft_pull_request` (one branch, N `PUT`s, one `POST /pulls` with `draft: true`, never a merge call)
3. `test_customer_specific_proposed_and_source_made_entries_are_not_sent`
4. `test_personal_details_are_redacted_in_the_file` (an email address in the body is not in the `PUT` content)
5. `test_the_same_text_is_not_sent_twice_while_its_pull_request_waits`
6. `test_a_merged_file_is_tied_to_its_entry_not_imported_twice` (after a sync that serves the rendered file: the entry count is unchanged and `due` is empty)
7. `test_an_edit_on_github_updates_the_entry` (same id, new text, an earlier version kept)
8. `test_an_edit_in_athena_opens_a_new_pull_request_at_the_same_path`
9. `test_a_marker_for_another_products_entry_is_not_trusted`
10. `test_a_public_repository_is_refused_unless_allowed`
11. `test_a_write_failure_is_recorded_in_words_and_does_not_break_the_tick`
12. `test_a_lead_sends_now_and_a_viewer_cannot`
13. `test_render_and_parse_round_trip`
14. `test_a_moved_file_keeps_its_entry_out_of_review`
15. `test_files_the_team_wrote_are_never_written_back` (a synced repository with ordinary files and one long split file: `due` is empty)
16. `test_a_merged_redacted_copy_does_not_overwrite_the_entry` (an entry containing an email address: after the merge and a sync the entry still has it, and `due` is empty)
17. `test_files_go_under_the_sources_folder_and_a_non_default_branch_is_refused`
18. `test_a_failure_is_retried_tomorrow_not_every_tick`
19. `test_a_lead_switches_saving_on_for_an_existing_source_and_only_an_admin_allows_a_public_repository`

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_knowledge_repo.py tests/test_github_knowledge_repo.py tests/test_onboarding.py tests/test_knowledge_page.py` → all pass.

### Step 7: Document it

Extend the "Knowledge in a GitHub repository" section of `docs/PRODUCTS.md`: what is saved (verified entries that
are not about one customer), where (`<folder>/<kind>/<title>-<id>.md`), that it arrives as a draft pull request a
person merges, that the file then becomes the entry's home (edit either side), what happens when both sides change
between syncs (the repository's text wins and Athena's text is kept as an earlier version), the access the GitHub
connection needs (Contents and Pull requests: read and write on that repository), and that public repositories are
refused unless an Admin sets `store_public`.

## Done criteria

- [ ] The nineteen tests in `tests/test_knowledge_repo.py` pass
- [ ] `grep -rn "merge" src/athena/knowledge_repo.py` shows no API call that merges (comments and messages only)
- [ ] `grep -rn "knowledge_repo" src/athena/example_config.yaml deploy/` → not enabled anywhere
- [ ] `tests/test_docs_releases.py` passes unchanged
- [ ] Full console suite passes; `$PY -m ruff check src tests` clean; `plans/README.md` row updated

## STOP conditions

- Plan 027 is not merged (`_sections` or `SKIP_NAMES` missing from `src/athena/sources.py`, or no
  `/knowledge/sources/{source_id}/settings` route in `src/athena/web/knowledge.py`).
- Tying a file to an entry (Step 3) cannot be done without changing how `SourcePage` rows are keyed.
- Anything would require Athena to commit to a default branch, merge, or delete a file.

## Deploy notes

The flag stays off at deploy. To switch it on for one product: give the team's GitHub connection write access to
that repository's contents and pull requests; set `features: {knowledge_repo: true}`; on the product's GitHub
source (Knowledge → Sources), open its settings and tick "Also save knowledge added in Athena"; press
**Send to GitHub** once and review the pull request it opens
before merging. Tell the team that merging is theirs: Athena opens at most one pull request per product per day.

## Maintenance notes

- The repository's own contribution rules (branch names, no direct commits) are the team's; this plan satisfies
  the common one (a branch and a pull request). If a repository requires a branch-name pattern, make the prefix
  `athena/knowledge-` a source setting.
- Files Athena wrote are never deleted by Athena. If a person deletes one, its page is marked gone (after plan
  006: on the second complete sync in a row that misses it) and the entry goes to review like any vanished page.
- Athena keeps the unredacted text of an entry it wrote; the repository holds the redacted copy. Once a person
  edits the file on GitHub, the entry takes the file's text, redactions included.
- Plan 024's weekly message could count "entries saved to GitHub" from the `knowledge.repo_pr` audit rows.
