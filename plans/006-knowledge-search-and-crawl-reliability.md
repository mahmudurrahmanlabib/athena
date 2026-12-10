# Plan 006: Knowledge search finds the product's own pages, and a flaky crawl does not un-verify them

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/knowledge.py src/athena/crawl.py src/athena/sources.py src/athena/upkeep.py`

## Status

- **Priority**: P1 (must land before products are taught in plan 018)
- **Effort**: M
- **Risk**: LOW
- **Depends on**: none
- **Category**: bug
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

Production has no knowledge yet; 13 products are about to have their websites and docs crawled. Three defects
would make that knowledge unreliable from day one:

1. Search ranks the top 24 matches across **all** products and only then filters to the case's product, so one
   large site crowds out every other product's answers. Queries with no ASCII words (Bengali, accented text)
   return nothing.
2. A crawl that hits a rate limit or a brief outage reports itself complete; every page it did not reach is marked
   "gone", and those pages' verified entries leave search until a person re-verifies each one.
3. A source can stay "syncing" forever after a pause, a shutdown or an unexpected error, and is then re-crawled on
   every pass.

## Current state

```python
# src/athena/knowledge.py:30
_FTS_TOKEN = re.compile(r"[A-Za-z0-9_]{2,}")

# knowledge.py:279-312 (abridged)
statuses = ["verified", "proposed", "needs_review"] if include_proposed else ["verified"]
with self.db.session() as s:
    ids = self._fts_ids(s, query, limit * 4) if self.db.is_sqlite else None
    stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.status.in_(statuses), product_clause(product_id, products))
    ... customer and audience filters ...
    if ids is not None:
        if not ids: return []
        rows = {k.id: k for k in s.scalars(stmt.where(Knowledge.id.in_(ids)))}
        ordered = [rows[i] for i in ids if i in rows]

def _fts_ids(self, s, query, limit):
    terms = _FTS_TOKEN.findall(query)
    if not terms: return []
    match = " OR ".join(f'"{t}"' for t in terms[:12])
    rows = s.execute(text("SELECT kid FROM knowledge_fts WHERE knowledge_fts MATCH :q ORDER BY bm25(knowledge_fts) LIMIT :n"), {"q": match, "n": limit})
```

The FTS table is `knowledge_fts(kid UNINDEXED, title, body, tokenize='porter unicode61')` (`src/athena/db.py:387`);
`_index` (`knowledge.py:314-320`) rewrites a row on every save and never removes rows for rejected entries.

```python
# src/athena/crawl.py:176-200 (abridged): skipped pages do not make the crawl incomplete
try: got = await self._get(url, origin=start)
except CrawlError as e: result.skipped[url] = str(e); continue
if got.status != 200: result.skipped[url] = f"HTTP {got.status}"; continue
...
result.capped = bool(queue) and len(result.pages) >= self.limits.page_cap

# src/athena/sources.py:273
return docs, not result.capped, len(result.skipped)          # "complete" = not capped

# sources.py:243-250: when complete, every live page not seen is marked gone
if page.url not in seen:
    page.status, page.changed_at = "gone", now(); report.gone += 1
    if page.knowledge_id: report.gone_entries.append(page.knowledge_id)

# sources.py:219-222: an unchanged page only bumps last_seen; its entry stays needs_review if it was flagged
# src/athena/upkeep.py:144-152: flag() moves a verified entry to needs_review and opens a KnowledgeReview
```

```python
# sources.py:169-196: sync()
self._set(src.id, status="syncing")
try: ...
    self._set(src.id, status="ok", last_synced_at=now(), last_error="")
except (SourceError, CrawlError) as e: report.error = str(e)[:500]
except (httpx.HTTPError, RuntimeError, ValueError) as e: report.error = ...
finally: self._running.discard(src.id)
if report.error: self._set(src.id, status="failed", ...)
```

Cancellation (`asyncio.CancelledError`) and database errors bypass both `except` clauses, leaving `status="syncing"`.
Tests: `tests/test_knowledge_per_product.py`, `tests/test_knowledge_upkeep.py`, `tests/test_crawl.py`.

## Scope

**In scope**: `src/athena/knowledge.py`, `src/athena/crawl.py`, `src/athena/sources.py`, `src/athena/upkeep.py`, and
the three test files above.

**Out of scope**: `src/athena/hybrid.py` (vector search), the Postgres path's ranking (keep its `ilike` fallback
but give it the same tokenizer), `src/athena/onboarding.py`.

## Steps

### Step 1: Filter before ranking

Replace `_fts_ids` + the `Knowledge.id.in_(ids)` step with one statement that joins `knowledge_fts` to `knowledge`
on `knowledge.id = knowledge_fts.kid` and applies **all** filters (org, statuses, product clause, customer,
audience) in SQL before `ORDER BY bm25(knowledge_fts) LIMIT :limit`. Keep using bound parameters only. Build it
with SQLAlchemy `text()` for the FTS part plus the existing ORM filter as a subquery
(`Knowledge.id.in_(select(...))` is acceptable if the FTS query selects `kid` with the filter subquery inside its
`WHERE kid IN (...)`). The result order must be bm25 order.

**Verify**: new test in `tests/test_knowledge_per_product.py`:
`test_one_big_product_does_not_crowd_out_another` (product A has 60 entries containing "refund", product B has 1;
searching "refund" scoped to B returns B's entry).

### Step 2: Unicode terms and fewer junk terms

`_FTS_TOKEN = re.compile(r"\w{2,}", re.UNICODE)`; drop a short English stopword set (about 40 words: the, and, for,
with, that, this, have, from, your, you, not, are, was, can, how, what, when, why, please, thanks, hello, hi, ...)
before taking the first 12 terms; if every term was a stopword, fall back to the unfiltered list. Keep quoting each
term (`f'"{t}"'`) and strip any double quote from terms.

**Verify**: new tests `test_a_bengali_query_finds_a_bengali_entry`, `test_stopwords_do_not_drive_ranking`.

### Step 3: Entries that leave search leave the index

When an entry's status becomes `rejected` or `deprecated` (find the status setters with
`grep -n "status" src/athena/knowledge.py`), delete its `knowledge_fts` row; when it returns to a searchable
status, `_index` it again.

**Verify**: `$PY -m pytest -q -p no:cacheprovider tests/test_knowledge_and_redaction.py tests/test_knowledge_page.py` → pass.

### Step 4: A crawl with transient failures is incomplete

In `crawl.py`, add `result.transient: int` counting pages skipped for an exception or an HTTP status of 429 or
5xx (not 404/410, not robots, not non-HTML). In `sources.py` `_crawl`, return `complete = not result.capped and result.transient == 0`.
In `_store`, only mark a page "gone" when the crawl is complete **and** this is the second complete crawl in a
row that did not see it. `src.last_synced_at` is set on every sync, complete or not, so it cannot tell you that:
keep a per-page counter in the source's `settings` JSON (`settings["missing"] = {url: n}`), incremented on each
complete crawl that misses the page and removed when the page is seen; mark gone at 2.

**Verify**: new test in `tests/test_crawl.py` / `tests/test_knowledge_upkeep.py`:
`test_a_rate_limited_crawl_marks_nothing_gone` (the fake site answers 429 for half its pages → `report.gone == 0`,
every entry still `verified`).

### Step 5: A page that comes back unchanged is trusted again

In `_store`, when `page.content_hash == digest` and the entry's status is `needs_review` because of an open
`page_gone` review, set the entry back to `verified` and close that review (`status="done"`: the model's values are `open | done`,
`src/athena/db_sources.py:80`; the review has no note field, so set `outcome="verified"` and put "the page is back, unchanged" in the `knowledge.verified` audit record). Read `upkeep.py` `flag()` for
the review model's fields.

**Verify**: new test `test_a_page_that_returns_unchanged_is_verified_again`.

### Step 6: A source never stays "syncing"

Source statuses are `new | syncing | ok | failed` (`src/athena/db_sources.py:31`); there is no "paused". In
`sync()`, make sure the status never stays "syncing": on `asyncio.CancelledError` set the status back to what it
was before this sync started (remember it before `_set(..., status="syncing")`), set
`last_synced_at = now()` so the next pass does not immediately retry a source someone just paused, and re-raise;
on any other exception (catch `Exception` after the specific clauses) set `failed` with
`last_error = f"{type(e).__name__}: {e}"[:500]`.

**Verify**: new tests `test_a_cancelled_sync_is_not_left_syncing`, `test_an_unexpected_error_fails_the_source`.

## Done criteria

- [ ] The seven named tests exist and pass; full console suite passes; ruff clean
- [ ] `grep -n "limit \* 4" src/athena/knowledge.py` → no match
- [ ] `plans/README.md` row updated

## STOP conditions

- The FTS join cannot express `product_clause` (read its definition near the top of `knowledge.py`); do not drop a
  filter to make the query work.
- An entry status name used in step 3 (`rejected`, `deprecated`) does not exist: use the code's names and note it.

## Maintenance notes

If hybrid (vector) search is turned on for production, its candidate query needs the same filter-before-rank
treatment. Reviewers: confirm no query is built by string formatting from user text.
