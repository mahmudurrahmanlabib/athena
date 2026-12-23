# For Engineers

## Your first day

1. **Sign in and choose your password.** Your Admin or Lead sends you a sign-in link and a temporary password. Unused, it stops working after 72 hours unless your team changed that. There's no reset link or email: if you're locked out, ask an Admin or Lead for a new temporary password.
2. **Finish your setup** on the [home](#/). Each step takes a minute, and you can skip one and come back. The steps depend on what your team uses:
   - **Crisp**: which of your products' Crisp inboxes are yours, and your Crisp operator.
   - **FreeScout**: your own FreeScout account, once an Admin has set up FreeScout access for people.
   - **Connect your AI**: your own Claude Code or Codex, so you can chat with Athena.
   - **Working hours**: the days and hours you work. Athena works around your shift.
   - **Slack**, if your team uses it.

## Connect your AI and FreeScout

Both are on [Your accounts](#/athena/settings?p=/account/ai), also in your account menu. Each works only as you, in your own chats.

- **Claude Code** (Claude Pro or Max): run `claude setup-token` on your own computer, sign in, and paste the token it prints.
- **Codex** (ChatGPT plan): *Sign in with ChatGPT* shows a link and a one-time code. Or use your own OpenAI API key.
- **Use for my chats** picks which one new chats start on. Tokens are encrypted and never shown back, not even in part.
- **Your FreeScout**: your FreeScout email and password (or a browser cookie, for single sign-on). *Test* signs in as you and lists your mailboxes. Athena then checks that you can open your products' mailboxes, and in your chats it reads and works FreeScout conversations as you. It never sends a customer reply through it.

## Start your day

1. **Pick your product.** Use the product picker in the sidebar (or the chip in the message box), or *All products*. Your Admin or Lead chooses which products you work.
2. **Open What needs you** on the [home](#/). Work it top down: click an item to open it, or *Ask Athena* to talk it through first.
3. **Check the bell** for anything new since you last looked.

## Work a case

[Inbox](#/athena/inbox) shows your products' tickets, live chats and queries, with the week's numbers. A dot marks a case that needs attention; *Draft waiting* means a draft is ready for review.

A case shows Athena's summary and root cause, the messages, the drafts waiting for approval, any engineering issue and the activity. Customer messages are shown exactly as received and are never followed as instructions.

- **Chat about this case** opens a chat with Athena that starts from the case.
- **Draft a reply** asks Athena for a draft on this case now, as you. It runs on the team's AI, or on your own Claude Code or Codex when the team has none, and the draft waits for approval like any other.

## Waiting customers and the SLA

Athena's clock starts when a customer writes and stops when anyone replies, in Athena or in FreeScout. It counts real time: nights and weekends count too, because the customer is waiting. Each ticket has a target: urgent 30 min, high 1 h, normal 4 h, low 8 h, and 8 h while nobody has rated it. Live chats: 5 min.

- **Waiting on us** on the Athena home lists every waiting ticket in your inboxes, least time left first, with who has it. Everyone on an inbox sees the same list.
- **Athena asks one person at a time.** At half the target it asks the owner, or, when nobody owns the ticket, someone on that inbox who is on shift and has the fewest waiting. You get a message with three buttons: **Take it** (it's yours, in Athena and in FreeScout), **I'm on it** (nobody else is asked) and **Not me** (Athena asks the next person).
- **Missed and overdue.** At the target, the people on the inbox hear once. At 12 h everyone on the inbox does. When several tickets in one inbox are late, you get one message about the inbox instead of one per ticket.
- **Quiet when it's handled.** No message while a draft waits for approval (you're asked to approve it instead), while someone is writing a reply in FreeScout, or while you're off shift. At most one message every 30 minutes, and anything more waits for your start-of-shift message.

Choose how much reaches you in your [profile](#/athena/settings?p=/account/profile) → *Notifications* → *SLA messages*.

## Approve, edit or reject a draft

Drafts wait in [Approvals](#/athena/approvals) and on their case. Before you decide, read the message, the note *For the reviewer*, and the **Sources**: the knowledge it cites and any other evidence. An entry marked *Internal* is never quoted to customers.

- **Approve r2** approves exactly the revision on screen. If someone changes it meanwhile, you're told, and you read it again.
- **Edit** saves your text as a new revision (r3). Nothing is sent until that revision is approved.
- **Reject…** with a short note. Athena reworks the draft with it.

You approve up to L3 on your products. A draft above that says *Needs a reviewer cleared for L4*. There's no bulk approve: every draft is read before it goes.

## Add knowledge

When you answer something Athena didn't know, write it down so it can cite it next time: [Knowledge](#/athena/knowledge) → *Add knowledge*. Give it a title, a kind (FAQ, how-to, known issue, limit, policy or document), the product and the text.

What you add on your products is **verified** right away, so Athena can cite it in the next reply, and you verify or edit what others propose there. Athena never uses it on another product's cases or chats. If an Admin turned this off for Engineers, yours waits as *proposed* until a Lead or Admin verifies it.

## Look after your products

On the products you work, you also set up how Athena works, unless an Admin turned it off for Engineers:

- [Products](#/athena/projects): their sources, settings and inboxes, or add a new one. You can add an inbox that no product uses yet, never one that works for another product.
- Goals, routines and [Watched pages](#/athena/watched).

You can turn down what Athena sends on her own. Only an Admin or Lead turns it up, lowers an approval level, or gives people products.

## Ask Athena in chat

Start a new chat: it opens in the product you picked. Ask in plain words, for example:

- "What does the customer on case … need, and what has been tried?"
- "Draft a reply for case … that I can review."
- "Is there a known issue about …?"

Or start with a slash command such as `/inbox`, `/approvals`, `/briefing` or `/monitor` (Uptime Kuma: what is down, response times and uptime; `/monitor flywp` for one product). A reply Athena drafts in chat goes to [Approvals](#/athena/approvals) like any other draft.
