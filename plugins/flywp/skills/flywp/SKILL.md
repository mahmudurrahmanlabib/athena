---
name: flywp
description: Manage FlyWP servers and WordPress sites with the flywp_* MCP tools. Use whenever the user mentions FlyWP or their FlyWP servers or sites, for example listing or inspecting them, creating, cloning or deleting a site, provisioning, scaling or deleting a server, backups and restores, adding a domain or SSL certificate, git deploys, .env, nginx, OpenLiteSpeed or wp-config changes, sleep and maintenance mode, server health and alert limits, SSH keys, or one change across many sites.
---

# FlyWP

The `flywp_*` tools (MCP server `flywp`) act on one FlyWP team through the FlyWP public API, with the user's own token. Every tool description says what it needs. This file covers how to use them safely.

## Start here

- **Turn names into ids.** Use `flywp_list_sites` with `search` (part of a domain) or `flywp_list_servers` with `search` (part of a name or IP). Never guess an id. If a search matches more than one record, ask which one.
- **Check the setup when calls fail.** If a tool reports missing configuration, or calls fail with 401, 403 or 404, run `flywp_verify_connection` and follow [Setup](#setup). Never ask the user to paste a token into the chat.
- **Show results as a table.** For more than a few servers or sites, give one row per record: name or domain, id, status, and the fields the user cares about.

## How the API behaves

- **Background work.** Creates, deletes, restores, deploys, domain and certificate changes, sleep, wake and scaling return HTTP 202 at once and run in the background. Say the job has started, then poll the matching read tool every 15 to 30 seconds and report the outcome. Each result includes a `next_step` naming that read tool. Stop after about 10 minutes and tell the user how to check later.
- **Rate limit.** The API allows 60 requests a minute. The tools retry a 429 on their own. Don't poll in a tight loop.
- **Creates are not replayable.** If a create times out, list servers or sites before trying again, so you don't make two.
- **Errors.**
  - 403: the token lacks a permission. Everything under a site, reads included, needs `site:update`. A 403 can also be a free-trial lock (`trial_locked`).
  - 409: the resource is busy or already in that state.
  - 422: fix the fields named in `errors`.
  - 402: a plan or billing limit.
- **Read-only mode.** In read-only mode, only reading tools exist. If the user wants a change, tell them to turn read-only off in the plugin settings.

## Safety rules

Reads run freely. **Before any change, say what it will do and to which server or site (name or domain, and id), and wait for a clear yes.** A yes covers only the change you described. It does not cover the next destructive step.

| Risk | Tools | Before calling |
| --- | --- | --- |
| Irreversible | `flywp_delete_server`, `flywp_delete_site`, `flywp_restore_backup`, `flywp_delete_backup`, `flywp_scale_server` with `cpu_ram_disk` | Read the target. Show its name or domain, its id, its server or IP, and what will be lost, and get an explicit yes. The guarded tools also need `confirm_name` or `confirm_domain`. Pass the name the user confirmed. Never copy it from a tool result to get past a refusal. |
| Costs money | `flywp_create_server`, `flywp_scale_server`, a bulk action whose preview shows a cost | State the provider, region, size and price, where you know them. A site uses up one of the plan's sites. |
| Downtime or access | `flywp_sleep_site`, `flywp_toggle_maintenance_mode`, `flywp_update_web_config`, `flywp_restore_web_config`, `flywp_update_site_env`, `flywp_add_ssh_key`, domain changes | Say what goes offline, or who gets shell access. |

- **Back up first.** Before a restore, a replacement of `.env` or web server config, or a change to a live site's primary domain, offer `flywp_create_backup`.
- **Whole-file writes.** `flywp_update_site_env` and `flywp_update_web_config` replace the whole file. Read the file first, change only the lines asked for, show the user the diff, then write.
- **Maintenance is a toggle.** `flywp_toggle_maintenance_mode` flips the state and can't read it. Say so, and ask the user to check the site afterwards.
- **Secrets.** Don't repeat secrets from `.env`, a generated admin password or a Cloudflare token unless the user asks for them. A generated WordPress password is shown once. Hand it over and suggest a password manager.
- **Bulk actions.** Run `flywp_preview_bulk_action` first. Show the count, the sites left out and any cost. For a `sensitive` preview, pass its `eligible_count` as `confirm`.
- **The escape hatch.** `flywp_api_request` reaches endpoints that have no tool here, such as static sites and Docker Compose apps. Use it only when no tool fits, check the path in the API reference at https://api-doc.flywp.com, and confirm writes the same way.

## Recipes

[references/workflows.md](references/workflows.md) has step-by-step recipes for these tasks:

- a new WordPress site with a domain and SSL
- a staging copy
- a backup and restore
- a domain move
- a git deploy, including a failing one
- turning WordPress debug mode on and off
- a server health check
- a fleet overview
- decommissioning a site or server

## What the API cannot do

The API has no endpoints for these:

- changing the PHP version
- purging the cache
- rebooting a server or restarting services
- WP-CLI
- site logs
- cron jobs
- the firewall
- databases
- backup destinations and schedules
- DNS integrations
- team members

Say so plainly, then offer one of these:

1. The FlyWP dashboard at https://app.flywp.com.
2. The `fly` CLI on the server over SSH, when you have a shell (Claude Code) and the user's SSH key is on the server. See [references/server-cli.md](references/server-cli.md). Confirm a command before you run it, as for any other change.
3. For how-to questions, the FlyWP docs. https://flywp.com/docs/llms.txt is an index of every page.

## Setup

The plugin needs a FlyWP API token and the token's team id:

1. In the FlyWP dashboard, go to **Team settings → API Tokens** and mint a token. Minting needs two-factor authentication. Tick only the permissions Claude should have. For a look-only setup, tick `server:list`, `server:status` and `site:list`, and turn on read-only mode.
2. In Claude Code, run `/plugin configure flywp@athena` and enter the token, the team id and the read-only choice. The token goes into the system's secure credential store. Alternatively, export `FLYWP_API_TOKEN` and `FLYWP_TEAM_ID` before starting Claude.
3. Restart the MCP server (`/mcp`) or start a new session, then run `flywp_verify_connection`.
