# The basics

## What Athena is

Athena is your support desk's AI teammate. It reads what customers send, opens a case for each conversation, works out what's wrong and drafts the reply. People on the team check its work and approve what goes out.

- **What goes to a customer waits for a person**, except what your team lets go on its own: templated messages such as the "we got your message" acknowledgment, which goes when a ticket reaches its target and nobody has replied yet (off unless your team turns it on), and auto-send for safe, routine replies (off unless your team turns it on).
- **Athena works from evidence.** It cites the knowledge entries it relies on (ids like `kb_3f9a…`) and keeps confirmed findings apart from guesses.
- **It leaves a trail.** Every case keeps a summary, notes and the next step, so anyone can pick it up.

## How work flows

```flow
Customer | A customer writes | An email lands in a FreeScout mailbox. Each mailbox is mapped to a product.
Athena | A case opens | In that product. Later messages from the customer join the same case.
Athena | Triage | Category and severity (sev1 to sev4), duplicates, linked incidents and risk flags.
Athena | Athena drafts | A reply or an action, citing knowledge, with a note for the reviewer.
You | A person approves | At the right level. Or edits it first, or sends it back with a note.
Athena | Back to FreeScout | The approved reply goes out on the same conversation.
Athena | Follow-ups | After the fix, Athena checks in with the customer, then closes the case.
```

- **Drafting on its own needs the team AI.** Athena drafts without being asked when an Admin has set up a team AI (Settings → Background). Without one, the clocks, follow-ups and alerts keep running and the case waits for a person, who can ask Athena in chat.
- **Risk flags** (when your team has them on): VIP, At risk, Refund, Angry and Legal badges, each with the evidence behind it. A flag sends the case to the product's lead, or to whoever is on call outside hours. It never changes what is sent.
- **Incidents.** Alerts from your monitors that share one cause become one incident, and customer cases can be linked to it.
- **A newer message wins.** When the customer writes again, drafts written before their message are replaced, so nobody approves an outdated reply.
- **Sending.** With FreeScout's API module the reply is posted on the conversation. Through freescout-mcp it's saved as a FreeScout draft for an agent to send, unless your Admin has turned on sending.
- **Follow-ups.** A case is resolved only with evidence, such as the customer confirming or a passing check. Then two follow-ups go out, by default 24 and 72 hours later, and wait for approval unless your team changed that. With no answer, the case closes 48 hours after the last one. A reply reopens it.

## Products and knowledge

Everything in Athena belongs to a **product**. Each product has its own:

- **cases**, from the mailboxes mapped to it,
- **knowledge**, which Athena searches and cites only on that product's cases and chats,
- **people**: the Engineers an Admin or Lead gave it, and its lead,
- goals, routines and watched pages.

The **product picker** (in the sidebar, and the chip in the message box) chooses the product you're working in. *All products* widens What needs you and the Athena tab's views. A new chat always belongs to one product, and your chats are grouped by product in the sidebar.

**Knowledge** is what Athena cites. Entries are **verified** (Athena may cite them), **proposed** (waiting for a Lead or Admin) or **needs review** (its source changed, so Athena stops relying on it until someone checks). Athena proposes entries from resolved cases and changed pages. **Internal** entries help the team understand a problem and are never quoted to customers.

## Approval levels

Every step Athena takes has a level. The level decides who has to say yes.

| Level | In plain words | Who says yes |
|---|---|---|
| L0 | Look things up: read cases, search knowledge | Nobody: runs on its own |
| L1 | Work things out and write them down: checks, internal notes, drafts | Nobody: runs on its own |
| L2 | Routine steps: templated acknowledgments, engineering tickets, team notices | Runs on its own, by your team's policy |
| L3 | Talk to one customer: replies, follow-ups, community replies | One person cleared for L3 |
| L4 | Change production: restarts, config changes, a product's proposed settings | One person cleared for L4 |
| L5 | Destroy or rotate: deleting data, rotating credentials, destructive restores | Two different people, neither of them the author |

- **Your role caps your level** by default: Engineers L3, Leads L4, Admins L5. An Admin or Lead can set yours lower on a product.
- **Checked in code**, when Athena acts and again when something is sent. No prompt can get around it.
- **You approve exactly what you read.** If the draft changes after you open it, you're told, and you approve the new revision.

## What needs you and the bell

- **What needs you** (further down the [home](#/)) lists your work, most urgent first: open incidents, then anything with a deadline, then the rest. That means drafts you may approve, cases where a customer is waiting on you, incidents on your products and knowledge to verify. Each item says why it's there and has *Ask Athena*; the heading gives a rough total time.
- **The tiles** right under the message box count drafts waiting, cases and incidents that need you, follow-ups due, new tickets, live chats and queries today, and quests left.
- **Athena already did** sums up what Athena did since your last shift.
- **The bell** (top right) lists what changed for you: drafts waiting for you, new tickets and chats, cases assigned to you where the customer waits, incidents, failed sends, auto-sends under your name, knowledge to verify, and changes to your own role or level, as far as each applies to your role. *Mark all read* clears the count.

## Goals, routines and watched pages

- **Goals**: targets per product, such as first response time, resolution time or reopened cases. Each is counted from the records over a week, month or quarter. Admins and Leads set them.
- **Quests**: your short list for today, made from real work: drafts to approve, first responses due, follow-ups going out, knowledge to verify. A quest is done when the record says so. Points come only from outcomes the records prove.
- **Routines**: everything Athena does on its own, per product: follow-ups, first-response nudges, the daily briefing, re-reading a product's sources, and more. Admins and Leads switch them per product.
- **Watched pages**: pricing, changelog, docs and status pages Athena checks for changes. Only changes that matter reach a person.

## Chatting with Athena

Your chats with Athena run on **your own** Claude Code (your Claude plan) or Codex (your ChatGPT plan). Connect one in [Connect your AI](#/athena/settings?p=/account/ai), also under your account menu → *Your accounts*. An Admin decides which of the two people may connect.

- **Only yours.** Your connection runs your chats and nothing else: never anyone else's, never background work.
- **Your access.** Athena sees what you may see, and in a chat about a product it searches only that product's knowledge.
- **Nothing happens behind your back.** A reply or an action Athena prepares in chat becomes a draft in [Approvals](#/athena/approvals). It hasn't happened until someone approves it. Settings are changed on their pages in the Athena tab.

**Slash commands.** Type `/` in the message box. Athena answers these straight from the records, so `/inbox`, `/approvals`, `/case` and `/briefing` work even before you connect your AI.

| Command | What it does |
|---|---|
| `/inbox` | Open cases and incidents that need attention |
| `/approvals` | Drafts waiting for approval |
| `/approve <draft> <revision> <hash>` | Approve the draft `/approvals` showed you |
| `/reject <draft> <note>` | Send a draft back with a note; Athena reworks it |
| `/case <id>` | Show a case record |
| `/work <id>` | Have Athena work a case now (uses the team AI) |
| `/briefing` | Today's briefing, counted from the records |
| `/status` | Whether Athena is on duty and, with alone mode on, who is on shift for each product |
| `/tick` | Run one round of Athena's background cycle now |
| `/monitor [name]` | Uptime Kuma: every monitor up or down, response time, uptime; a name narrows it (`/monitor flywp`) |

Viewers can't use `/approve`, `/reject`, `/work` or `/tick`.

## Roles

Four roles. Access is divided by product. These are the defaults; an Admin can change what each role may do in Settings → Roles & permissions.

| Role | Approves | Sees and does |
|---|---|---|
| **Admin** | up to L5 | Everything: every product and inbox, People, Settings, connections and Health |
| **Lead** | up to L4 | Everything an Admin can, except Admin accounts: can't change an Admin or make anyone an Admin |
| **Engineer** | up to L3 | Only the products (and inboxes) an Admin or Lead gave them, and their cases. Looks after those products: knowledge, goals, routines, watched pages and settings |
| **Viewer** | nothing | Sees everything an Admin sees and changes nothing. In chat, Athena only reads for them |

Everyone except Viewers sets their own working hours, auto-send choice and first-day steps. Nobody's role or level changes from a chat: that's a deliberate click in [People](#/athena/people).
