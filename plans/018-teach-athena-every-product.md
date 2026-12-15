# Plan 018: One page to teach Athena every product, and a checklist that tells the truth

> **Executor instructions**: Read `plans/EXECUTOR.md` first. Follow this plan step by step and run each
> verification. If a STOP condition occurs, stop and report. When done, update this plan's row in `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- src/athena/overview.py src/athena/web/products.py src/athena/web/templates/product.html src/athena/web/templates/projects.html`

## Status

- **Priority**: P1
- **Effort**: M
- **Risk**: LOW (crawling already has page caps, robots handling and address checks)
- **Depends on**: 002 (both touch `src/athena/web/products.py`), 006 (crawls must not un-verify pages)
- **Category**: direction
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The live install has 13 products and not one knowledge entry, so no reply can be grounded in the company's own
documentation. Getting a product's website read needs no AI and no review step: add a source, the next pass crawls
it, pages are stored as verified and search uses them at once. But the form is on each product's own page, behind
a folded "Add a source" section, 13 times over, and the Admin's setup checklist says "Your first product is set
up" and "Proposed knowledge verified" as soon as a product exists with zero knowledge. Nobody was told this step
existed. This plan makes it one visible page and makes the checklist honest.

## Current state

```python
# src/athena/overview.py:327-349  checklist(athena, principal, *, proposed=None)   (abridged)
items.append({"key": "knowledge", "done": proposed == 0, "href": "/knowledge",
              "label": f"Verify {proposed} proposed ..." if proposed else "Proposed knowledge verified"})
if admin:
    ...
    has_products = bool(athena.products.all())
    items.append({"key": "project", "done": has_products, "href": "/products",
                  "label": "Your first product is set up" if has_products else "Add your first product"})
```

Each item is `{"key", "done", "href", "label"}`; the chat app shows this list on the Athena home and turns `href`
into a framed console page.

```python
# src/athena/web/products.py:194-207  add_source(p, payload, r)  -> athena.sources.add(p.id, kind=, url=, trust=, schedule=, settings=, actor=r.id)
# products.py:706-708
@app.get("/products", response_class=HTMLResponse, dependencies=[Depends(enabled)])
async def products_page(request, r=Depends(reviewer)): return list_page(request, r, "base.html")
# products.py:1086-1094  POST /ui/products/{product_id}/{verb}: check_csrf, p = visible(product_id, r), lead(r); verb "sources" -> add_source
```

- `enabled` is the `product_onboarding` feature (on in production). `visible(product_id, r)` and `lead(r)` are the
  scope and permission helpers in that file. `new_ctx` (`:712-716`) lists `PUBLIC_KINDS` and `EXTRA_KINDS`.
- `athena.sources.add(product_id, *, kind, url=None, ..., schedule="nightly", actor="")` (`src/athena/sources.py:92-100`)
  validates the kind against `SOURCE_KINDS` and raises `SourceError`.
- A source that has never synced is picked up by the next upkeep pass (`src/athena/upkeep.py:57-74`,
  `last_synced_at is None` → due); crawled pages are stored `status="verified"` (`sources.py:232-234`).
- Per-product source list and form: `src/athena/web/templates/product.html:55-85` (the empty state reads "No
  sources yet … Add the product's website, docs or internal notes so Athena has something to learn from.").
- Case volume per product: cases have `product_id`; production's busiest are four products with 49–98 cases each.
- Models: `ProductSource` (product_id, kind, url, status `ok|syncing|failed`, last_synced_at, last_error),
  `SourcePage`, `Knowledge` (product_id, status) in `src/athena/db_sources.py` / `db.py`.
- Template conventions: pages extend the layout via `layout_ctx(request, setup)`; UI macros are in
  `src/athena/web/templates/_ui.html` (`ui.field`, `ui.pill`, `ui.empty`, `ui.icon`); forms post a hidden
  `token` field with `{{ csrf }}`. Model the new template on `projects.html` (the list page).

## Scope

**In scope**: `src/athena/overview.py` (`checklist` only), `src/athena/web/products.py` (two new routes and one
helper), `src/athena/web/templates/products_teach.html` (create), `src/athena/web/templates/projects.html` (one
link), `src/athena/products.py` or a new `src/athena/knowledge_coverage.py` (one read-only helper),
`tests/test_teach_products.py` (create), `docs/PRODUCTS.md` (one section).

**Out of scope**: the crawler, `src/athena/onboarding.py` (the AI "learning" flow), the chat app's JS (the
checklist item's `href` is enough to reach the page from the chat app).

## Steps

### Step 1: Knowledge coverage per product

Add `coverage(athena, scope) -> list[dict]`: for each product the person may see, in one or two grouped queries:
`{"id", "name", "cases_30d", "sources", "sources_failed", "pages", "verified_entries", "last_synced_at",
"state"}` where `state` is `"none"` (no sources), `"reading"` (a source is syncing or never synced),
`"failed"` (every source failed), or `"ok"`. Sort by `state` (none first), then `cases_30d` descending.

**Verify**: unit tests for the four states.

### Step 2: An honest checklist

In `checklist`:

- Replace the `project` item for people with the `products` permission: when products exist, the item is
  `{"key": "teach", "done": <no product is in state "none">, "href": "/products/teach",
  "label": "Athena knows every product" if done else f"Teach Athena {n} of {total} products (start with {busiest name})"}`.
  Keep "Add your first product" when there are none.
- The `knowledge` item: `done` only when there are no proposed entries **and** at least one verified entry exists;
  with zero knowledge its label is "Athena has no knowledge yet" and `href` is `/products/teach`.

**Verify**: new tests `test_the_checklist_is_not_done_with_products_but_no_knowledge`,
`test_the_checklist_names_the_busiest_untaught_product`; existing overview tests updated only where they asserted
the old labels.

### Step 3: The "Teach Athena your products" page

`GET /products/teach` (same guards as the list page plus `lead(r)`). Register it **above**
`GET /products/{product_id}` (`src/athena/web/products.py:1062`), or "teach" is read as a product id: a table from `coverage(...)`, one row per
product: name, cases in the last 30 days, a state pill, and two address fields, **Website** and **Docs / help
center**, prefilled from existing sources of those kinds. One **Save** button for the whole table. Under the table,
one sentence: "Athena reads each site tonight and again every night. Pages are used in drafts as soon as they are
read. Nothing is sent to customers from here."

`POST /ui/products/teach`: check the CSRF token and `lead(r)`; for each product the person may see
(`visible(...)`), for each non-empty field whose address is not already a source of that product, call
`add_source(p, {"kind": <the website or docs kind from PUBLIC_KINDS>, "url": value, "schedule": "nightly"}, r)`.
Collect per-row errors (`HTTPException` detail from `add_source`) and re-render with them next to the field; rows
without errors are saved. Then start the reading without waiting for the nightly pass: call the same thing the
per-product **sync** verb calls (`athena.sources.sync_product(p.id, actor=r.id)`) as background tasks, at most
three products at a time (use an `asyncio.Semaphore`), and redirect to `/products/teach?saved=N`.

Never accept an address without `http://` or `https://`; add `https://` when the person typed a bare domain.

Add a link "Teach Athena your products" at the top of `projects.html` (the list page) for leads.

**Verify**: new tests `test_one_save_adds_sources_for_several_products`,
`test_a_bad_address_is_reported_on_its_row_and_the_rest_are_saved`,
`test_an_engineer_cannot_open_the_teach_page`, `test_saving_twice_does_not_duplicate_sources`,
`test_products_i_cannot_see_are_not_changed`.

### Step 4: Show progress

On the same page, each row shows what happened: "Reading… 34 pages so far", "212 pages · read 2 h ago",
"Couldn't read: <last_error>" (from the product's sources and `SourcePage` counts). Add
`<meta http-equiv="refresh" content="20">` only while any row is in state `reading`.

**Verify**: new test `test_the_page_shows_pages_read_and_failures`.

### Step 5: Document it

`docs/PRODUCTS.md`: a short section "Teach Athena your products in one sitting" with the page's path and what
happens after Save.

## Done criteria

- [ ] `tests/test_teach_products.py` has the named tests and they pass; full console suite passes; ruff clean
- [ ] `GET /products/teach` renders with 0 products, 1 product and 13 products in the tests
- [ ] `plans/README.md` row updated

## STOP conditions

- `PUBLIC_KINDS` has no distinct "website" and "docs" kinds (read it; use the two kinds a product's own page
  offers first and name the columns after their labels).
- `sync_product` blocks until the crawl finishes and cannot be run as a background task without a new session
  pattern (then only add the sources and let the nightly pass read them; say so on the page).

## Deploy notes

After deploy, a Lead opens Athena → the checklist item "Teach Athena N of 13 products", types the website and docs
addresses for the four busiest products, and saves. Within an hour those products have verified pages and
**Draft a reply** (plan 017) starts citing them.

## Maintenance notes

The page deliberately avoids the AI "learning" flow (briefs, FAQs, proposed settings), which needs a model and a
review step; it can be offered per product later. If crawl volume becomes a concern, the page cap is
`crawl.limits.page_cap`.
