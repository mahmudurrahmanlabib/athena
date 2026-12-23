# Changelog

Notable changes to AgentWebUI, newest first. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/): while the version starts with 0, a minor release may
change settings or behavior, and its entry says how.

## [Unreleased]

### Security

- Replies, shared chats and Markdown files can't add markup to the page: the renderer finds images, links and web
  addresses first and makes each tag once, so an address in an image's description or a link's label stays text, and
  a broken `%` sequence in a path shows as text instead of breaking the chat. A reply that still can't be drawn shows
  as plain text. Pages carry a script policy (`Content-Security-Policy`): only the app's own scripts and its one inline
  theme script run (images from any https site, Google Fonts, and frames from this server and `ATHENA_CONSOLE_URL`).
  An HTML or SVG code preview runs in a sandboxed page of its own (`/preview`).
- An image from another site in a reply waits for a click ("Image from <site> · Show"), so a reply can't send
  anything out in an image address by itself.
- A model's ```file block named `.svg` or `.html` downloads, and an SVG shows only as an image: neither opens as a page.
  The image viewer has no **Open** for images made in the page.
- A `#/?ask=` link fills in the question and waits for you to send it; only Athena's console, from inside the Athena
  tab, still sends a question at once. The Athena tab shows only pages on Athena's console, and its frame no longer
  asks to read the clipboard.

- Files and Git: nothing is written, moved or deleted inside a repository's `.git` folder through the Files view, and
  `git` runs with only `PATH`, `HOME`, `LANG`, `SSH_AUTH_SOCK` and `GIT_SSH_COMMAND` from the server's environment,
  with hooks, the file system monitor, `ext::` remotes and bare repositories found by looking around turned off, and
  plain `ssh` unless `GIT_SSH_COMMAND` is set. Push and pull still use the server's own Git sign-in.
- `AUTH_MODE=athena`: Viewers change nothing in any shared folder (write, upload, new folder, rename, delete, commit,
  switch branch, push, pull, start or clone a repository), not only in the product folders, and the Files view hides
  those controls for them everywhere. Only people who manage products (Athena's "Adds and edits products": Admins and
  Leads by default) add, change or delete chat products, and one linked to an Athena product only when they may open
  it; picking one of your products the first time still links it. A product's instructions reach the model as the
  team's guidance, not as the person's own words. One shared `PASSWORD` may still do everything.

### Added

- The claim check on an Athena approval card lists the team's reply rules the draft breaks (the rule, the words that
  break it, a note), or says the rules were kept; "Rules changed since this check" when the product's rules changed
  after the check. Advice only: approving works as before.
- An Athena draft that repeats a list from an internal note says so on its card, before the note for the reviewer:
  "Repeats a list from an internal note: <entry title>".
- With Athena's ElevenLabs voice set up (Athena's Settings → Connections → Voice): Read aloud, automatic reading and
  voice mode play the team's voice through Athena (`/api/athena/voice/speak`, streamed through the bridge), with pause
  and the sentence being read highlighted; the microphone records and Athena transcribes (`voice/transcribe`), with a
  level meter and "Listening…" / "Transcribing…"; voice mode records until a pause. Settings › Voice shows the team's
  voice and today's allowance. Without it, the browser's own voices and recognition work as before.
- Athena's redesign in the chat: the sign-in page with Athena's owl (Show password, **Forgot your password?** that
  names the Admins to ask and gives a message to send them, and an expired temporary password explained), a
  **Choose your own password** page with a strength meter and the rules as they're met, and the owl as Athena's mark
  in the sidebar, on the home and beside Athena's replies. With Athena's newer API the sidebar gets a project
  switcher (the person's Athena projects, each kept as a chat project), the home shows a support engineer's morning
  brief and their **Athena sends my replies** choice, or for an Admin the drafts waiting and **Finish setting up**,
  and the Athena dashboard gets a **Setup** tab with the checklist, connector tests and **Ask Athena to finish**,
  which starts a chat with a live setup checklist above it. Parts an older Athena doesn't answer are left out.

- `AUTH_MODE=athena`: people sign in with their own Athena accounts (email, password, and a two-factor code when
  they turned it on) instead of the shared `PASSWORD`. A temporary password must be replaced first, on a screen like
  the sign-in page, and the account menu gets **Change password** and, with `ATHENA_CONSOLE_URL`, **Open console**.
  The Athena dashboard acts as the signed-in person, so Athena shows and allows only what they may. Needs Athena
  with `features: {accounts: true}`.

- Docs for running it on your own computer (a model, an agent, where agents work, how to tell it started and how
  to update), how `.env` is read, what stops it from starting, setting up each agent, what `DATA_DIR` holds, what a
  backup leaves out, and how to restore one. The HTTP API, its events and embed-link signing are in `docs/API.md`,
  and the README shows screenshots again.
- Docs for which models count as local: the engines that are recognised, how an address is classed,
  `PROVIDER_<ID>_LOCAL` both ways for engines it doesn't recognise, and how to read the reason the picker gives.

### Changed

- **Hide** a model provider or an agent you don't use in Settings → Providers and agents: it leaves your pickers on this
  browser, stays set up, and is under **Hidden** on the same page with **Show again**. AI hidden in Athena leaves the
  model menu and no longer counts as "not set up".
- **Add an agent** offers Antigravity (`agy acp`) in place of Gemini CLI, which Google has moved to it. An agent already
  set up with `AGENT_GEMINI_COMMAND` keeps working.
- The Python package, the command, the systemd service and the install script's paths are all named `agentwebui`:
  run `agentwebui` (and `agentwebui backup`), and the install script uses `/opt/agentwebui`, `/etc/agentwebui` and
  `/var/lib/agentwebui`. Browser settings, sign-ins and `.env` settings are unchanged. Docker setups need nothing: the
  image, the volumes and the paths inside the container are the same.
- On a server set up by the install script of 0.3.0 or earlier: stop and disable the old service and delete its unit
  and its file in `/etc/cron.d`; move its `.env` to `/etc/agentwebui/.env` and its data folder to
  `/var/lib/agentwebui`, and set `DATA_DIR=/var/lib/agentwebui` in that `.env`; then run the script again. The chats,
  the password and the agents' sign-ins carry over.

## [0.3.0] - 2026-10-25

### Added

- Contributor guide, Code of Conduct, security policy and support page; issue forms for bugs, features,
  agent or provider compatibility and docs; Discussions forms for Q&A, Ideas, Show and tell and General; a pull
  request template; and tests on Python 3.11 to 3.14 for every pull request.
- A published Docker image, `ghcr.io/hackershostel/agentwebui`, for amd64 and arm64: `latest` and each release with
  Claude Code and Codex, `slim` without agents, and `edge` from `main`. `docker compose up -d` now pulls it.

### Changed

- The Docker image no longer turns on `TRUST_PROXY` by itself; the compose file still does, for Caddy. Run on its
  own, the container could otherwise be told any client address and so get around the sign-in limit.
- AgentWebUI is released under the MIT license, copyright HackersHostel. It was proprietary. The project is now
  called AgentWebUI.
- The new AgentWebUI logo, in the ink of each theme and accent. The installed app gets 192, 512 and maskable icons.
  `BRAND_LOGO` still replaces it everywhere.
- The model picker lists connected agents first, has a Models tab with every model and no agents, and shows only the
  tabs that can have something in them.
- The picker's On this machine tab is now Local models, and lists a provider's models only when its address leads to
  this server or a network it is on and a known local engine answers there (Ollama, LM Studio, vLLM, llama.cpp's
  server). Ollama cloud models and gateways such as LiteLLM on localhost no longer count. The picker and
  Settings › Providers say why each one counts or not, and the new `PROVIDER_<ID>_LOCAL=true|false` overrides the
  check. With no local provider, the tab says how to add one.

### Fixed

- Every theme's button, muted, accent, status and code text meets 4.5:1 contrast. Paper no longer uses the dark
  theme's status and code colors, and pressed buttons keep the theme's own color.

### Removed

- The PyPI release workflow. AgentWebUI is not published to PyPI from this repository.
- The `docs/` folder of planning notes and screenshots.

## [0.2.0] - 2026-10-20

### Added

- `LOGIN_EMAIL`: with `PASSWORD`, sign-in asks for this email as well.
- `AGENT_<ID>_MODELS`: the agent's model menu offers only these models, in this order.

### Fixed

- `AGENT_IDLE_MINUTES` is read as a setting again. In 0.1.0, setting it stopped the server at start with
  "AGENT_IDLE_COMMAND is missing".

## [0.1.0] - 2026-10-20

The first release.

- Chat with any OpenAI-compatible API, and with any agent that speaks the Agent Client Protocol over stdio, all
  configured in `.env`.
- Agent chats with the agent's own models, effort, modes and slash commands, streamed thinking, plans, tool calls
  and diffs, and permission requests.
- Attachments in, files and images out, `choices` pickers, message versions and branching, projects, temporary
  chats, search, Files and Git, voice, notifications with a webhook, branding and themes.
- Managed mode for a site that frames the page: `FRAME_ANCESTORS`, one-time `/embed` links signed with
  `EMBED_SECRET`, `LOCK_MODEL` and `LOCK_FOLDER`.
- A VPS install script with systemd and Caddy, a Docker image and compose file, and `agentwebui backup`.

[Unreleased]: https://github.com/HackersHostel/AgentWebUI/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/HackersHostel/AgentWebUI/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/HackersHostel/AgentWebUI/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/HackersHostel/AgentWebUI/releases/tag/v0.1.0
