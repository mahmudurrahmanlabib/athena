# For Admins & Leads

## Products and mailboxes

1. **Add a product.** [Products](#/athena/projects) → *Add a product*, or *New product* in the sidebar. Give it a name and a logo, its public sources (website, docs, changelog, status, pricing) and internal ones (GitHub runbooks, an MCP server's read tool, uploaded playbooks). It can start from another product's settings.
2. **Athena learns it.** It reads the sources and shows its progress page by page, then proposes settings. With the team AI it also writes a brief where every line is cited, plus FAQs, limits and known issues.
3. **Review & go live.** Verify or reject what it learned, edit the proposed settings, and approve them. That approval is L4, so a Lead or Admin gives it, and nothing changes before it.
4. **Map the mailboxes.** [Settings → Connections → FreeScout](#/athena/settings?p=/settings/connections/freescout) → *Mailboxes*: pick the product each mailbox is for. Athena brings in the mailboxes ticked there, and picking a product for a mailbox moves its cases that have no product into it.

Who sees a mailbox's cases: Admins and Leads see all of them. Someone who connected their own FreeScout sees the mailboxes FreeScout lets them open; anyone else sees the mailboxes of their products. A mailbox with no product stays with Admins, Leads and the people FreeScout lets in.

## People and their products

- **Invite**: [People](#/athena/people) → *Invite people*. Paste a list of emails, pick each person's role, products and inboxes, then *Create*. Each temporary password is shown **once**: send the sign-in link and the password in separate messages. Unused, it stops working after 72 hours (Settings → Access).
- **Give Engineers products**: open the person → *Products and inboxes*. Narrow them to some inboxes if you like; none picked means every inbox of those products. **Teams** (Settings → Teams) give many people the same products at once.
- **Engineers look after their own products**: they verify knowledge, set goals, routines and watched pages, and edit the products they work. They never take another product's inbox or raise what Athena sends on her own. Turn it off in Settings → Roles & permissions.
- **Approval level per product**: on the same page, set someone lower on one product, for example L1 while they learn it. Never above their role's cap.
- **Roles**: the person's page → *Role*. It shows exactly what changes before it saves. Athena never changes a role or a level from a chat.
- **Locked out?** There's no reset link or email. Make a new temporary password on the person's page: it's shown once and signs them out everywhere.
- Accounts are disabled, never deleted, so the history keeps their name.

## Connections

[Settings → Connections](#/athena/settings?p=/settings/connections) lists everything Athena can connect to: team chat, customer inboxes, engineering, monitoring, community and the web, voice and automation. Most teams start with these:

| Connection | What it does |
|---|---|
| **FreeScout** | Brings in conversations from the mailboxes you pick, and sends approved replies back on the same thread. Through the API module, or freescout-mcp when you can't use it |
| **People's own FreeScout** | On the FreeScout page: the address and token of your team's freescout-mcp server, so each person can connect their own FreeScout account |
| **Telegram** | Your bot from BotFather: alerts and one-tap approvals in your team group |
| **Slack** or **Mattermost** | Your own bot: a thread per case, approval buttons, @Athena (when bot mode is on for your team) |
| **GitHub** | Issues, PRs and releases: follows a fix from open to merged, released, deployed and verified |
| **Monitoring** | Uptime Kuma, Alertmanager or any JSON alert. Alerts with one cause become one incident |

Every connection has **Test connection**: one quick check that its settings work. Secrets are encrypted and only ever shown as their last four characters.

## The team AI

People's chats run on their own Claude Code or Codex. Work that belongs to nobody runs on the **team AI**: overnight triage, drafts for cases nobody holds, learning a new product.

- **Set it** in [Settings → Background](#/athena/settings?p=/settings/background) → *Team AI*: the Anthropic API or OpenRouter on the team's key, a local or OpenAI-compatible model, or none. *Test* sends one call to check it.
- **With no team AI**, that work waits for a person. Reply clocks, follow-ups and alerts keep running.
- **Background work** (when it's on for your team) sets how that work runs: on the configured model, on the team's own key with a monthly budget (you hear at 80% and at 100%), on a local model, waiting for engineers, or with no model at all.
- **Which personal AI people may connect** (Claude Code, Codex) is on the same card. Turning one off stops its connections from being used.
- [Usage](#/athena/usage) shows this month's model use.

## Approvals and auto-send

- **The approval line** (see [Approval levels](#/athena/guide?s=approval-levels)). [Settings → Configuration](#/athena/settings?p=/settings/config) → *Approvals* sets where a person starts approving (L3 by default), how high Athena acts alone (L2 by default), whether new cases get an acknowledgment, whether follow-ups need approval, and when they go out.
- **Auto-send** lets Athena send a safe L3 reply without a click. It's off unless your team turns it on, and then three things must all allow it:
  1. the **product** allows *routine* or *all* replies (the product's settings, by an Admin or Lead),
  2. the **person** is allowed it (their page in People),
  3. the person **opts in** themselves (*Athena sends my replies* on their home).
- **What never goes on its own**: refunds, credits, discounts, promised dates, flagged or VIP customers, security matters, internal knowledge, resolutions, public posts, and anything above L3. *Routine* also needs every cited entry verified and public, and a short reply.
- **Each auto-send** waits 60 seconds and can be cancelled, is logged under the person's name, and counts toward a daily cap per person.

## Response targets and late tickets

[Settings → Configuration](#/athena/settings?p=/settings/config) → *Approvals* holds the first-reply targets: urgent 30 min, high 1 h, normal 4 h, low 8 h, 8 h for tickets nobody has rated, and 5 min for live chats. A product can set its own per severity. The clock runs in real time from the customer's message until someone replies.

- **SLA messages** start switched off: Athena only writes what it would have sent to the audit log, so you can see how many there would be. Turn on *Send SLA warnings* when the count looks right.
- **Acknowledge late tickets** (off unless you turn it on): when a ticket reaches its target and nobody has replied, Athena sends the acknowledgment as the ticket's owner, and one short "still working on it" reply at 12 h. Nothing is sent the moment a ticket arrives. An acknowledgment doesn't count as a first response.
- **Limits**: one message per person every 30 minutes, 10 a day, and one backlog message per inbox every 2 hours once 5 tickets there are late. All of them can be changed on the same page.

## Setting goals, routines and watched pages

- **[Goals](#/athena/goals)**: one target per metric, per product: first response time, resolution time, first responses inside the SLA, reopened cases, knowledge verified, issues followed to verified, and satisfaction when surveys are on. Measured for the product or for one person. The leaderboard is off by default.
- **[Settings → Routines](#/athena/settings?p=/settings/routines)**: every routine Athena runs on its own, per product, with its level and schedule. Switching one off for a product stops new work; drafts already waiting for approval stay. A few can't be switched per product because they cover everyone: the daily briefing, the shift handoff note, incident linking, risk flags and the check for unconfirmed sends.
- **Team-wide switches**: satisfaction surveys, voice of the customer, review invites and the tech watch are off until your team turns them on. Their routines say so.
- **[Watched pages](#/athena/watched)**: pricing, changelog, docs and status pages, each checked on its own schedule. Athena can propose pages from a product's addresses. Only changes that matter reach a person.

## Health and your daily check

[Settings → Health](#/athena/settings?p=/settings/health) runs the same checks as `athena doctor`: model access, each connection's last check-in and last test, MCP servers, which features are on, and whether Athena's public address answers from outside.

A five-minute daily check:

1. **What needs you** on the home, and [Approvals](#/athena/approvals): especially drafts above L3, which Engineers can't approve.
2. **The bell**: failed sends. Admins also see someone's FreeScout sign-in that stopped working, and temporary passwords about to expire.
3. **Health**: a connection that stopped checking in, or a failing test.
4. **[Knowledge](#/athena/knowledge)**: *Proposed* and *Needs review* entries to verify, and anything under *Unassigned* (older entries with no product, which Athena doesn't cite until you place them).
5. **[Usage](#/athena/usage)**: this month's model use, and the background budget if you set one.
6. **`/briefing`** in a chat: new and resolved cases, approvals waiting, follow-ups due, open incidents and urgent cases in one message.

## What Leads can't do

By default a Lead can do everything an Admin can, except:

- **Change an Admin's account**: no role change, disabling, password reset, turning off two-factor sign-in, signing out or editing. Admin rows are read-only to Leads.
- **Make anyone an Admin.**
- **Approve L5.** Leads approve up to L4. L5 needs two different people cleared for L5, which by default means two Admins.
- **Edit the reviewers kept in athena.yaml** (Settings → Configuration). That stays Admin-only.

An Admin can change these defaults in Settings → Roles & permissions.
