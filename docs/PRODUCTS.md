# Products and onboarding

Athena learns a product from its sources, writes a brief she can cite, and proposes how to support it. A lead approves the proposal before anything changes. This is PRD R5 and R6, behind a feature flag:

```yaml
products: [Klasio, Dokan]
features:
  product_onboarding: true
```

## Sources

Each product has sources. A source has a kind, a trust level (`official` or `internal`), a schedule, and optional settings.

| Kind | What Athena does with it |
|---|---|
| `website`, `docs`, `changelog`, `status`, `pricing` | Crawls it into verified knowledge for the product |
| `internal_kb` | Imports internal documents from a GitHub repository (or one folder of it) or an MCP server's read tool. Always `trust: internal` |
| `github_repo` | Routes engineering issues for the product (Phase 2 §4) |
| `marketplace` | Polled by the marketplace connector (Phase 2 §3) |

Add a source from the product page, the API, or the CLI:

```bash
athena product add-source klasio --kind docs --url https://docs.klasio.com/docs/
athena product add-source klasio --kind status --url https://status.klasio.com/
athena product add-source klasio --kind internal_kb --url https://github.com/acme/handbook/tree/main/support
athena product add-source klasio --kind internal_kb --mcp-server notion --tool search --settings '{"arguments": {"query": "klasio"}}'
athena product import klasio playbooks/*.md          # uploads: internal unless --public
athena product sync klasio
```

Settings for crawled sources: `page_cap` (default 300 for docs, 100 for a website, 20 for a changelog, 3 for pricing, 1 for a status page), `delay_seconds` (default 1, raised by robots.txt `Crawl-delay`), `path_prefix` (default: the URL's folder), and `allow_query`.

### Teach Athena your products in one sitting

**Products → Teach Athena your products** (`/products/teach`) lists every product you can see, the ones Athena knows nothing about first and the busiest of those first (cases in the last 30 days). Each row has two addresses, **Website** and **Docs / help center**, filled in from the product's existing sources. Type the addresses (a bare `klasio.com` becomes `https://klasio.com`) and press **Save** once for the whole table. Leads and Admins (whoever has "Adds and edits products") use it; it needs `product_onboarding`.

After Save:

- Each new address becomes a `website` or `docs` source of its product, read again every night. An address the product already has is skipped, so saving twice adds nothing. An address that isn't `http://` or `https://` is reported next to its field, and the other rows are saved.
- Athena starts reading the products whose sources you added right away, three products at a time, without waiting for the nightly pass. Pages are stored as verified knowledge, so drafts can use them as soon as they are read. Nothing is sent to customers from this page, and no model is involved.
- Each row shows how it went: "Reading… 34 pages so far", "212 pages · read 2 h ago", or "Couldn't read: " and the reason. While a product is being read the page refreshes itself every 20 seconds.

The home's **Make Athena better** checklist points here: "Teach Athena 9 of 13 products (start with Dokan)" until every product has a source, and "Athena has no knowledge yet" until at least one entry is verified.

### The crawler

- It reads the sitemap first (from robots.txt, or `/sitemap.xml`), then follows links on the same site and under the path prefix.
- It obeys robots.txt for the `Athena-Support` user agent. As RFC 9309 says, a robots.txt that answers with a server error, or doesn't answer, means nothing is crawled. It also honours `<meta name="robots" content="noindex, nofollow">`.
- Every request and every redirect hop goes through the same SSRF guard as `run_diagnostic`. Hosts that resolve to private, loopback, link-local or reserved addresses are refused, unless `diagnostics_allow_private_targets: true`. Redirects that leave the site aren't followed.
- Responses are capped at 2 MB. HTML becomes markdown of the main content: navigation, headers, footers, sidebars, cookie banners and scripts are dropped.
- Each page is stored as `kind: doc`, `status: verified`, scoped to the product, with its URL as the source. A re-sync keeps the entry's id when the text changes, so citations stay valid. It marks pages that disappeared as gone. Phase 2 §2 adds review tasks for what depended on them.

Page text is untrusted. Athena treats it as information only, and says so in the prompt.

### Internal knowledge

Internal entries (`visibility: internal`) help the team and Athena understand a problem. They are never quoted to customers:

- `search_knowledge` returns them marked internal, with a note.
- Voice answers (`search_product_knowledge`) leave them out.
- `draft_reply` and `draft_resolution` refuse a draft that repeats 12 or more consecutive words of an internal entry. A link the entry also has is left out of the draft's count, so a reply that links the same public doc as a ticket note is not refused for the link (issue #88). Any other link in the draft counts as words, so internal text can't hide in an address. In the entry, every link breaks the run: two short phrases around different links don't join into one quote. Athena reads the draft and the entry as written, tags and all. With `internal_quote_lists` on it also reads both as an HTML channel shows them (tags read as spaces, entities such as `&nbsp;`, `&#160;` and `&lt;` decoded) and as a plain-text channel shows them, each time with unicode spaces read as a space and invisible characters (zero-width, soft hyphen, direction marks) taken out, and refuses when any reading repeats the entry. What the readings cover: tags between words, entities (a numeric one with more digits than any character has, such as `&#99999999999;`, is left as written), unicode spaces, and zero-width, soft-hyphen and direction characters around or inside words. What they don't cover yet (Athena's guard on main misses these too): an empty tag or a comment inside a word (`clus<b></b>ter`, `cluster<!--x-->`), a tag with attributes inside a word, a tag split over a line (`<b\n>`), the characters U+FE0F, U+034F, U+3164 and NUL inside a word, and `<b>x</b>` mixed with a placeholder such as `<word>` in one draft. A person still reads every draft these could matter for: they don't change who approves. These readings only add refusals. With the flag off a draft dressed that way is checked as written, as before the flag: that is unchanged, not a new gap. A reply a person edits is checked again (see below).
  Three more things don't count as a quote, each only for the words it covers (the rest of the draft is still checked):
  - words an **earlier reply on the same case** already sent to this customer, when Athena has that reply's text. The
    helpdesk isn't asked (issue #179). This one has no flag: the customer already has those words from the team;
  - with `product_reply_rules` on, wording inside a ``` code block of the **reply rules of the case's product**
    (below). Another product's rules exempt nothing, and rule text outside a code block exempts nothing (issue #177). A
    fence is ``` alone on its line (up to three spaces before it; a word such as `text` may follow the opening one). If
    any other line of the rules has three backticks in a row, the rules hold `~~~` anywhere or anything that opens an
    HTML block in Markdown (`<!--`, `<?`, `<!DOCTYPE`, `<![CDATA[` or a `<pre>` or `<code>` tag anywhere; a block tag
    such as `<div>`, `<details>` or `<center>` at the start of a line, or any tag alone on its line, such as `<span>`;
    a placeholder such as `<preferred date>`, or a tag name inside a sentence such as "the customer's <address>", is
    fine), a block is left open, or CommonMark would pair the fences differently, Athena can't tell for sure where the
    blocks are,
    and then no wording in those rules is approved until someone fixes them;
  - with `internal_quote_lists` on, a **short list of labels**, such as the field names of a settings form in the order
    the panel shows them (issue #179). Athena takes the whole run of words the draft and the entry share, as far as it
    goes both ways, and lets it through only when all of it lies inside one list of the entry. How the draft lays the
    labels out doesn't matter (commas, "and", bullets, backticks, bold, HTML). The exception is judged in each reading
    on its own, and the extra readings only ever add refusals: a draft that repeats the entry outside a list in any
    reading is refused. In the entry, a list is items split by exactly one comma, semicolon or pipe, or by a line break
    and a bullet (`- `, `* `, `+ `, `•`, nested or not), so the cells of a one-row table count too. Sentence
    punctuation, a bare line break or a table row edge ends it. After the last separator one "and" or "or" may join a
    final item; a second one ends the list, so "a, b and c" is a list and "a, b and c and d" runs past it. A list has
    at most 12 items; a longer one is read as the entry's prose. Every item is at most three words (prose may come
    before the first item or after the last, but the label words next to the list must be three at most: a longer
    clause there is prose, never cut down to a label), with no article, pronoun, auxiliary or
    negation ("the worker", "we restarted", "do not"), no digit, and none of password, passwd, pass, passphrase,
    passcode, pwd, pin, token, secret, key, login, credential, auth, bearer or otp (or their plurals), alone or as part
    of an underscored name (`db_password`, `api_key`); no camelCase part password, passwd, passphrase, passcode, pwd,
    token, secret, credential, bearer or otp, plural or not (`dbPassword`); and no name run together that ends in
    password, passwd, passphrase, passcode, secret, token, apikey or credential, plural or not (`PGPASSWORD`, `apiKey`).
    Each underscored part of a name is read on its own in all three ways (`db_PasswordHash`, `pgpassword_host`), so
    `db_PassThrough` is fine. `upload_max_filesize`, `maxUploadSize`, `PassThrough` and `HotKeys` are fine, and so, as
    a known gap, are `privateKey`, `sshKey`, `userPin` and `basicAuth`: key, pass, pin, login and auth don't count as a
    camelCase part.
    A run that reaches one word past the list
    into the entry's prose is refused. Such a reply **always waits for a person**, whatever the policy (audited as
    `draft.needs_person`, reason `internal_list`), auto-send never sends it, and every approval card shows "Repeats a
    list from an internal note: <entry title> (<every label>)" (the title on one line, at most 80 characters). The
    approver sees every label the reply repeats: a reply that would need more than 20 labels (the labels every reading
    finds, counted together), or a label longer than 80 characters, is refused instead. A chat card that can't show
    the whole line and the whole reply (Slack, Mattermost and Telegram cut long messages) has no Approve button and
    says to approve in the console, where nothing is cut. With `helpdesk_drafts` on it isn't saved as a FreeScout
    draft, where someone could send it without that line.
- **A person's edit is checked again** (with `internal_quote_lists` on), for every kind of draft that goes to a
  customer, follow-ups and holding replies included. The new words get the list line when they
  pass through a list and lose it when they don't. An edit that repeats an internal note word for word is kept, since
  a person wrote it, but it can't go out without a person either: it waits for approval whatever the policy, and every
  card shows "Repeats an internal note word for word: <every entry title it repeats>", with the advice to take that
  out or approve only if the note may reach the customer (a list line asks instead to check the labels against the
  customer's own screen).
- The refusal names the entry and says how the draft repeats it (word for word, as a list that runs on into the note's
  own words, or as a list whose items hold numbers or credential words). It shows the draft's words, never the note's. With both flags off it reads as it did before them.

MCP imports only call tools their server marks `readOnlyHint`. For a tool that isn't marked, a lead must check it and set `settings.read_only_confirmed: true`. The tool's answer can be a JSON list of documents (`title`, and one of `body`, `content`, `text` or `markdown`, plus `url` or `id`), or a single text.

PDF uploads need `pip install 'athena-support[pdf]'`.

### Knowledge in a GitHub repository

A product's support knowledge can live in a GitHub repository of Markdown files. Add it under Knowledge → Sources → Add a source → GitHub repository.

- **The URL.** A whole repository (`https://github.com/acme/handbook`, read from its default branch) or one folder of a branch (`https://github.com/acme/handbook/tree/main/support`).
- **Which files.** Markdown, MDX, text and reStructuredText files (`.md`, `.mdx`, `.markdown`, `.txt`, `.rst`), up to 200 a sync (`settings.file_cap`, at most 1000).
- **Which are left out.** Files for coding agents or for the repository itself (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `copilot-instructions.md`, `LICENSE.md`, `CODE_OF_CONDUCT.md`, `CONTRIBUTING.md`, `SECURITY.md`), anything in a folder whose name starts with a dot (`.github/`), and whatever matches the source's **Leave out** patterns. Patterns are matched against the path from the repository root, and `*` also crosses folders, so `drafts/*` leaves out everything under `drafts/`. `settings.include`, when set, keeps only the paths that match one of its patterns. The sync report counts left-out files as skipped.
- **Long files.** A Markdown file over 12,000 characters becomes one entry per `## ` section, cited as `…/file.md#heading` (the anchor GitHub gives that heading). A `## ` line inside a fenced code block doesn't start a section. Opening text before the first section is its own entry when it has 200 or more characters. Each section keeps its entry id as long as its heading stays the same; renaming a heading makes a new entry, and the old one is marked gone after two syncs that miss it.
- **Always internal.** The team reads these entries and Athena reasons with them; they are never quoted to customers.
- **How often.** On the source's schedule (hourly, nightly or weekly), or when a lead presses **Sync now**. A lead changes the Leave out patterns later from the source's row (**Leave out…**), which syncs again at once.
- **Access.** Athena reads through the team's GitHub connection (Settings → Connections → GitHub): a token, or a GitHub App installation. For a private repository it needs read access to the repository's contents (Contents: Read), nothing more. Without a connection, only public repositories can be read. When GitHub refuses, the source's row says so in words.
- **A file that fails to download** (a rate limit or an outage) is skipped for that sync, and the sync marks nothing gone.

#### Saving Athena's knowledge to the repository

Behind `features: {knowledge_repo: true}` (off by default). Knowledge can also go the other way: what the team writes in Athena ends up in the repository, where they review, edit and version it.

- **Switching it on.** On the GitHub source's row (Knowledge → Sources → **Settings…**), tick **Also save knowledge added in Athena to this repository**, or tick it when adding the source. **Folder for saved knowledge** defaults to `athena` (letters, digits, `-`, `_` and `/` only).
- **What is saved.** Verified entries of that product that are not about one customer, not internal notes, and were written in Athena (a lead's entry, a correction, a saved reply, a verified resolution). Entries a source imported, the team's own files and every section of a long one, are never written back. The file holds the entry with personal details redacted (email addresses, phone numbers, IP addresses, secrets); Athena keeps its own unredacted text.
- **Where.** `<source folder>/<folder for saved knowledge>/<kind>/<title>-<entry id>.md`, inside the source's own folder so the next sync reads it: a source for `…/tree/main/support` writes to `support/athena/…`. Each file ends with a marker line, `<!-- athena:kb_… -->`, that ties it to its entry.
- **How it arrives.** As **one draft pull request** on a new branch (`athena/knowledge-<date>-<random>`), at most 20 entries in it, with a line per entry. A person reviews and merges it: Athena never merges, never commits to the default branch, and never deletes a file. The loop opens at most one pull request per source a day, and only when something is new or changed; a lead can press **Send to GitHub** on the source's row to send now. The row shows the last result: the pull request, or what went wrong in words. A failure or a refusal is tried again the next day.
- **No duplicates.** While a pull request waits, the same text isn't sent again. Once it is merged, the next sync ties each file to the entry its marker names instead of importing it. A pull request closed without merging is offered again after 14 days. A marker naming an entry of another product, or one that doesn't exist, isn't trusted: that file is imported like any other.
- **Then the file is the entry's home.** An edit on GitHub updates the entry in place (its old text is kept as an earlier version, and it stays verified: the merge was the review). An edit in Athena opens a new pull request at the file's path, wherever a person moved it. When both sides changed between syncs, the repository's text wins and Athena's is kept as an earlier version. Moving or renaming a file keeps its entry out of review; deleting it sends the entry to review like any page that is gone.
- **Access.** The team's GitHub connection needs Contents and Pull requests, read and write, on that repository.
- **Only private repositories,** unless an Admin ticks **This repository is public; save there anyway** in the source's settings (`settings.store_public`). A source that reads a branch other than the repository's default branch can't save: pull requests go to the default branch, so it would never read what was merged. The row says so.

### Knowledge learned from support work

With `features: {knowledge_candidates: true}`, what the team approves becomes proposed knowledge (`knowledge_candidates.py`):

| What happened | Proposed as |
|---|---|
| A reply or a community answer (AppSumo, WordPress.org) was approved and sent | `answer`: the customer's question and the answer |
| A reviewer changed a number, a version or a link before sending it | `correction`, with what changed as a note for whoever verifies it. It takes the place of the correction `edit_learning` proposes. A change of style stays in the product's style profile |
| A ticket was resolved with evidence | `solved`. A resolution the customer was sent is public; one only recorded on the case is internal |

- **A person verifies each one** on the Knowledge page, like any proposal. Until then nothing answers from it.
- **Scrubbed.** Secrets, emails, phone numbers, IP addresses and the customer's name are taken out first. Read an entry before you verify it: a site's address or a detail only that customer has can still be in it.
- **Each entry stays where it belongs.** It goes to the case's product (a case with no product proposes nothing). When the customer has entries of their own, the proposal is theirs too, and is never found for anyone else.
- **No repeats.** The same question with nearly the same answer is proposed once, even after a rejection.

With `features: {knowledge_answers: true}` and `jev_triage: on`, a verified answer is reused (`knowledge_answers.py`). When Jev
has ruled out spam and a security or data risk, `knowledge.best_verified_answer()` looks for a verified, public entry of
the case's product whose question matches the customer's (at least 75% of the telling words in common, no opposite
such as add and remove, the same numbers). The draft model then adapts that one entry in a single call with no tools,
instead of a full run. If it says the entry doesn't fit, or anything fails, the full run happens as before. The draft
names the entry as its evidence and **waits for a person like every other draft**; auto-send never takes it.

`knowledge_answers.answered_from_kb(db, since=...)` gives the share of answered cases that were answered this way, overall
and per product.

## Keeping knowledge current

The proactive loop re-syncs each source on its schedule: `hourly`, `nightly` (the default, 24 hours after the last sync), or `weekly`. A `manual` source syncs only when asked. Syncs run in the background, so the loop never waits on a crawl. A source left `syncing` for two hours, for example after a crash, is retried.

Each sync compares pages by content hash:

- **A page changed.** Its own entry is updated in place, since it is the new official text. Knowledge extracted from it (onboarding's FAQs, limits and known issues, linked by `derived_from`) goes to `needs_review`.
- **A page disappeared.** Its entry, and everything extracted from it, goes to `needs_review`.

`needs_review` entries leave ordinary search results, so Athena stops relying on them. They are still returned when proposals are included, clearly labelled. Each one gets a review task (`knowledge_reviews`) assigned to the product lead: `settings.lead` on the product, or else the first lead listed in athena.yaml. The task also becomes a quest on the lead's day, in `quest_log`. The team gets one notice per sync that flags anything. The Knowledge page lists these entries under **Needs review**, with **Still right** and **Deprecate** buttons. Deciding either way closes the task and the quest.

A `web.changed` event (from `webwatch`, or posted to `/api/events`) for a URL a source holds re-crawls that one page right away, with the same review step.

## Onboarding

`athena product onboard klasio`, **Onboard** on the product page, or `POST /api/products/{id}/onboard` (runs in the background):

1. Syncs every source.
2. Asks the model, in one run, for three things:
   - FAQs, limits and known issues, each citing the entries it came from. These become **proposed** knowledge that a reviewer verifies on the Knowledge page. Items that cite nothing real are dropped.
   - A brief in a fixed template (what it is, who it's for, plans and limits, how it works, common questions, known issues, where answers live). Every line must cite an entry id that exists for this product. Code drops any line that doesn't, and records what was dropped.
   - Suggestions for the description, tone, signature, triage categories, and acknowledgment template.
3. Proposes settings. Code computes defaults (SLAs from your policy, watched pages and monitors from the sources) and adds the model's suggestions that validate. An acknowledgment template may only use `{customer_name}`, `{case_id}`, `{team_name}` and `{product_name}`.
4. Files the proposal as an **L4 action draft**. Approving it needs a lead and goes through the Dispatcher like any other approval: the approval binds to the exact settings, and a stale or edited proposal can't be applied. A lead can edit the proposal on the product page, which supersedes the old draft.
5. On approval, Athena applies the settings to the product and tells the team: "I now own support for Klasio."

Without model access, onboarding still syncs the sources and proposes the computed defaults.

What uses the applied settings today:

| Setting | Used by |
|---|---|
| Acknowledgment template | That product's auto-acknowledgments |
| Tone, signature, brief, reply rules | Every run that may draft for one of the product's cases (see below) |
| Brief, categories, tone, signature | The `get_product` tool, for a question about the product itself |
| SLAs | Stored for the per-product SLAs in Phase 4 |
| Watched pages, monitors | Stored for `webwatch` and monitoring setup in Phase 3 |
| Routing | Stored for Phase 1 chat routing |

### A product's voice in drafts

A product's tone, signature and brief go to the model with the case, so FlyWP replies and Klasio replies do not read
alike. This needs no feature flag, and it does not need `get_product` or a learned style profile.

- **Background work, "Draft a reply", and background drafts on an owner's own AI** get them in the case task, as a
  `<product_voice>` block of its own. It says these are the team's settings, not the customer's words.
- **Chats and MCP clients** get them from `get_case`, as the record's `product_voice`.
- **Nothing set, nothing said.** A case with no product, or a product with no tone, signature or brief, is worked as
  before, with the team-wide sign-off (`policy.team_name`), unless its helpdesk signs (next point). A setting left
  empty is left out.
- **The sign-off follows the channel.** Where the helpdesk adds its own signature below every reply (FreeScout),
  the draft ends with its closing line ("Best regards,") and no name after it, so the customer does not read two
  signatures. This holds on every case on that channel, with or without a product voice, and it wins over
  `policy.team_name`. On other channels (Crisp, email) the draft is signed with the product's signature. A connector's
  `adds_signature: true` or `false` overrides its kind, for a FreeScout mailbox with no signature of its own.
- A brief longer than 6,000 characters is cut at a line, and the model is told to search the knowledge for the rest.
- Nothing is appended to a draft by code: the draft a person approves is the text that goes out.

### Reply rules

A product's reply rules are the team's standing instructions for every reply on it: no apologies, how an update request
is worded, the closing policy. They are behind `features: {product_reply_rules: true}`. With it on, the product's page
opens with `product_onboarding` off too, with its rules, tone, logo and access, and without sources, the brief and
learning. With it off, Athena behaves as before reply rules existed: the page, its link and the rules and voice API
routes answer 404, `athena product rules` says reply rules are off, and saved rules reach no prompt, no claim check and
no quote guard (they stay in the database).

- **Who writes them.** A Lead or Admin who can see the product, directly: on its page (Reply rules), with
  `PUT /api/products/{id}/rules`, or with `athena product rules <slug> --file rules.md` (`-` reads standard input;
  `--as <id or email>` names who made the change, who must be a Lead or Admin who can see the product; else the audit
  says `cli`). The API refuses a body without `rules` as text (`""` clears them). Anyone who can see the product reads them
  (`GET /api/products/{id}/rules`, the page, `athena product rules <slug>`). A Lead narrowed to some products can't
  read or change another's.
- **Up to 8,000 characters.** Every save is audited (`product.rules_changed`) and the text it replaces is kept: the
  last 10 versions, with who saved them and when. Put one back on the page, or with `--previous` and
  `--restore N --hash H` (`--previous` prints each version's hash). The restore names the version by its hash too, and
  is refused when the list has moved on since you looked, so it never puts back a different version. A rules file
  that isn't UTF-8 is refused with a message, not a stack trace.
- **Learning never changes them.** An onboarding proposal has no reply rules, and approving one leaves them as they are.
- **How Athena reads them.** They go into the `<product_voice>` block of every run that may draft for the product's
  cases, and into `get_case`'s `product_voice.rules`, as the team's instructions that come before the learned style.
- **Approved wording.** Text inside ``` code blocks in the rules is wording the team approved for customers. The
  internal-quote guard lets a draft on that product repeat it, even when an internal note says the same. Put ``` alone
  on the lines before and after each block and nowhere else, and use no `~~~`, `<!--` comments, `<pre>` or `<code>`,
  and no HTML tag at the start of a line or alone on one (`<div>`, `<details>`, `<span>` and the like). When a block can't be read for certain, the rules still save, but no wording in them is approved: the
  save says so (the page notice, `warning` in the API's answer, a line on the command line), and the product page
  shows a warning until the rules are fixed.
- **The claim check reads them** (with `draft_verification` on): broken rules are listed apart from the claims, as
  `rule_violations`, with the rule, the words that break it and a note. The reviewer sees them on every card. A broken
  rule never blocks a person's approval and doesn't lower the confidence, but it keeps the draft from going out on its
  own (auto-send), and so does a check that didn't read the rules. The check keeps a fingerprint of the rules it read:
  if they change before the draft would go out, cleared included, it waits for a person, and the card shows "Rules
  changed since this check" instead of "Reply rules kept".
- A product with no rules is worked exactly as before.

### Tone and sign-off

A Lead or Admin can also change a product's tone and sign-off directly, on its page (Tone and sign-off) or with
`PUT /api/products/{id}/voice` (`{tone?, signature?}`; a field left out stays as it is). It is saved at once and audited
(`product.voice_changed`, with the earlier values), with no approval draft and no "I now own support" notice, and
nothing else about the product changes. Tone holds up to 1,000 characters, the sign-off 300; a proposal's tone may now
be as long.

## API

All endpoints need the feature flag (`product_onboarding`), except reply rules and voice, which need `product_reply_rules`. Reading needs a reviewer who can see the product. Changes need a lead (L4).

| Method | Path | |
|---|---|---|
| GET | `/api/products` | Products you can see, with knowledge counts and onboarding status |
| GET | `/api/products/{id}` | Sources, page counts, the brief, the pending proposal |
| POST | `/api/products/{id}/sources` | `{kind, url?, mcp_server?, trust?, schedule?, settings?}` |
| POST | `/api/products/{id}/sync` | Sync every source now |
| POST | `/api/products/{id}/onboard` | 202; poll the product for `onboarding.status` |
| POST | `/api/products/{id}/proposal` | `{settings}`: a lead's edit, which replaces the pending proposal |
| POST | `/api/products/{id}/knowledge/upload` | multipart `file`, `visibility=internal\|public` |
| GET | `/api/products/{id}/progress` | How far learning is: stage, pages read and skipped, sources, recent activity, flags |
| GET | `/api/products/{id}/rules` | The reply rules, who saved them, and earlier versions |
| PUT | `/api/products/{id}/rules` | Leads: `{rules}`, saved at once and audited |
| PUT | `/api/products/{id}/voice` | Leads: `{tone?, signature?}`, saved at once and audited |
| PUT | `/api/products/{id}/project` | Admins: `{auto_send?, slack_channel?, brand_guidelines_url?}` |
| POST | `/api/projects/logo/find` | Leads: `{url, skip?}`, the logo on a brand page as a preview (nothing is stored) |

Approve the proposal with the existing draft endpoints (`/api/drafts/{draft_id}/approve`), or on its page at `/drafts/{draft_id}`.

## Projects in the console

A project is a product. Settings → Projects (`/settings/projects`, Admins and Leads; `/products` for everyone) shows
each one with its logo, inboxes, people, Slack channel, knowledge, how much Athena may send on her own, and where it
stands: not learned yet, learning, waiting for your review, or live.

- **Add a product** (`/projects/new`; the admin setup's step 6 is `/projects/new?setup=1`): name, logo (an upload, or
  the logo Athena finds on your brand page), public and internal sources, uploads, settings to start from another
  project (response targets, categories, who's paged, first reply), and, for Admins, its inboxes, people and channel.
  Starting creates the product and an onboarding run.
- **Learning** (`/products/{id}/learning`): the run's real record. Pages read and skipped per source (the crawler reports
  each page as it goes), the stage, what she's doing now, and a rough time left once enough pages are in. Pause stops
  the run; resuming reads the sources again (pages keep their knowledge ids). A run that died with a restart says so.
- **Review & go live** (`/products/{id}/review`): the brief with its citations, the FAQs, limits and known issues to
  verify or reject, the proposed settings (copied, changed or new when it started from another project), editing them
  as a new version, asking Athena for changes (she rewrites the proposal from what she already read, following your
  note; needs a model), and the L4 approval of exactly that version.
- **Instruction-like text**: pages that talk to an AI ("ignore your previous instructions…") are flagged on the learning
  and review pages with what they try to do. They stay information; reject the page to stop Athena citing it.

Project settings (`products.settings`): `logo` (a file under the data dir, `product_logos/`, served at
`/products/{id}/logo`; PNG, JPEG, WebP or SVG up to 1 MB, with SVGs rebuilt from an allowlist), `logo_source`,
`brand_guidelines_url`, `auto_send` (`off` | `routine` | `all`, the most a person may opt in to), `slack_channel` (set
from the approved case-thread channel too), and `start_from` (`{product_id, copy}`).

## Docs gaps and draft docs PRs

With `features: {docs_drafts: true}`, Athena looks for gaps in the docs once a day:

- **A recurring problem with no docs.** At least 3 customer cases resolved in the last 30 days share a category or a root cause, and none of them cited a knowledge entry. "Cited" means a `kb_…` id appears in the case's resolution, its drafts, or its internal notes; on a case with a product, only an entry of that product counts (knowledge is per product).
- **A stale docs page.** A doc entry is in `needs_review` because its source page changed or disappeared.

Each gap opens one internal case. It holds a markdown docs draft built in code from the cases' symptoms, causes and fixes, with customer details scrubbed. A gap isn't reopened while its case is under 30 days old.

`open_docs_pr` (L2) commits one markdown page to a new `athena/docs-…` branch of the product's docs repo and opens a **draft** pull request. The docs repo is a `github_repo` source with settings `{"docs": true, "docs_path": "docs"}`, or `docs_repo` in the product's settings. The page is scrubbed of personal data first. Athena never merges: a person reviews and merges the PR.

## Releases

With `features: {release_followups: true}`, every `release.published` event is matched against what Athena knows. The event comes from the GitHub connector, or from `/api/events`. Matching is done in code:

- **Issues:** the issues the notes reference, directly (`#12`, `acme/klasio#14`, full URLs) or through a pull request that says it fixes them (`fixes #15`). Linked engineering issues move to `released`.
- **Cases:** open cases linked to those issues are noted as affected.
- **Known issues:** known-issue entries naming those issues go to `needs_review`, since the release says they're fixed.
- **Docs:** the release case gets a note listing what to update in the docs.

**Follow-ups wait for deploy.** A published fix isn't a fix the customer has yet. Mark the release **deployed**, on the Releases page or with `POST /api/releases/{id}/deployed`. Athena then drafts a follow-up (L3) for each affected case, and moves the issues to `deployed`.

Each release has a **readiness checklist**:

- known issues documented
- KB updated
- saved replies updated
- team briefed
- follow-ups sent

Code checks "KB updated" (nothing it flagged is still in review) and "follow-ups sent" (deployed, with every follow-up decided). People check the rest. Unchecked items appear in the daily briefing. They are also quests for the product lead, refreshed hourly.

## Learning from edits

With `features: {edit_learning: true}`, Athena learns from what reviewers change before they approve:

- **Every edit is kept.** When a customer-facing draft is sent, its text is compared with Athena's original, found by following the `edited_from` chain that editing leaves. If they differ, both texts are stored in `draft_edits`, along with the product and the editor. Emails, phone numbers, IP addresses, secrets and the customer's name are scrubbed first.
- **Tags.** Heuristics in code tag each edit:
  - `factual`: numbers, versions or links changed
  - `policy`: refunds, terms, credits and the like changed
  - `length`: a third longer or shorter
  - `structure`: paragraphs, lists or headings changed
  - `saved_reply`: the result matches a saved reply
  - `tone`: whatever is left
- **Factual edits become proposed corrections** (kind `correction`), sourced to the case, for a reviewer to verify.
- **A style profile per product, weekly.** Once a product has at least 3 edits in a week, Athena proposes a profile: length, greeting, sign-off, phrases reviewers add, phrases they remove, and what they change most. A lead approves it as an L4 action. From then on, every time Athena works one of that product's cases, the profile is added to the task as the customer-care hat's style.
- **Saved replies.** An answer sent on 3 or more cases with nearly the same text (85% similar) becomes a proposed `saved_reply` entry. Once verified, drafts can cite it.
- **Metric.** `/api/metrics` gains `drafts_accepted_unedited`: the share of Athena's customer drafts that went out exactly as she wrote them, overall, per product, and per reviewer. It is the number behind the pilot's "60% accepted unedited" gate.
