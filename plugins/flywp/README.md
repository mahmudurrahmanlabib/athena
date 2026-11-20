# FlyWP plugin for Claude

This plugin lets Claude manage your [FlyWP](https://flywp.com) servers and WordPress sites. Ask "which of my sites are on PHP 7.4?", "make a staging copy of shop.example.com", or "add example.org to my blog and give it SSL", and Claude does the work through the [FlyWP public API](https://api-doc.flywp.com).

The plugin bundles two pieces:

- **An MCP server** (`server/flywp_mcp.py`) with 51 tools over the FlyWP API. It is plain Python 3.9+ with no dependencies, so there's nothing to install. Claude Desktop, Cursor, Codex and Athena can use it too.
- **A skill** (`skills/flywp`) that teaches Claude to use those tools safely:
  - resolve a domain to the right id before acting
  - confirm before any change
  - poll background jobs instead of guessing how they ended
  - back up before a restore
  - say plainly what the API can't do

FlyWP's own [AI agents & MCP page](https://flywp.com/docs/cli/ai-agents-and-mcp/) offers a docs-only MCP server that can search the documentation. This plugin is the management side.

## Install (Claude Code)

```text
/plugin install flywp --marketplace mahmudurrahmanlabib/athena
```

On Claude Code older than 2.1.275, use these two commands instead:

```text
/plugin marketplace add mahmudurrahmanlabib/athena
/plugin install flywp@athena
```

The plugin asks for three settings. You can change them later with `/plugin configure flywp@athena`.

| Setting | What to enter |
| --- | --- |
| FlyWP API token | A token from the FlyWP dashboard, under **Team settings → API Tokens**. Minting one requires two-factor authentication. The token is kept in your system's secure credential store. |
| FlyWP team id | The numeric id of the team the token was minted for. Every request is sent with it as `X-Team-Id`. |
| Read-only | When on, Claude gets only the tools that change nothing. |

If you leave the token or the team id empty, the server reads `FLYWP_API_TOKEN` and `FLYWP_TEAM_ID` from the environment Claude Code was started in.

`python3` must be on Claude Code's `PATH`. Check the setup with `/mcp`, or ask Claude to "check the FlyWP connection". From a terminal, run:

```bash
FLYWP_API_TOKEN=... FLYWP_TEAM_ID=... python3 plugins/flywp/server/flywp_mcp.py --check
```

### Which permissions to give the token

A token can only do what its permissions allow. Every endpoint checks for exactly one permission, and FlyWP refuses the rest with a 403. Mint the narrowest token that covers what you want Claude to do.

| Use | Permissions |
| --- | --- |
| Look only (status, fleet overview, metrics) | `server:list`, `server:status`, `site:list`. Turn on read-only mode as well. |
| Day-to-day site work (backups, domains, SSL, deploys, config, sleep and wake) | The read permissions, plus `site:update` and `site:create` |
| Also delete sites | add `site:delete` |
| Server provisioning, scaling and deletion | add `server:create`, `server:scale`, `server:update`, `server:delete` |
| SSH keys | `server:keys:list`, `server:keys:create`, `server:keys:delete` |
| Team-wide alert limits | `team:manage` |

`site:update` covers everything under a site, including reads of backups, domains, certificates, `.env` and config.

## What Claude can do

| Area | Tools |
| --- | --- |
| Connection | `flywp_verify_connection` |
| Servers | `flywp_list_servers`, `flywp_get_server`, `flywp_create_server`, `flywp_update_server`, `flywp_delete_server` |
| Monitoring | `flywp_get_server_metrics`, `flywp_install_monitoring_agent`, `flywp_get_alert_thresholds`, `flywp_set_alert_thresholds` |
| Scaling | `flywp_list_scale_options`, `flywp_scale_server`, `flywp_get_server_scale` |
| SSH keys | `flywp_list_ssh_keys`, `flywp_add_ssh_key`, `flywp_delete_ssh_key` |
| Sites | `flywp_list_sites`, `flywp_get_site`, `flywp_create_site`, `flywp_clone_site`, `flywp_delete_site`, `flywp_sleep_site`, `flywp_wake_site`, `flywp_toggle_maintenance_mode` |
| Backups | `flywp_list_backups`, `flywp_create_backup`, `flywp_restore_backup`, `flywp_delete_backup` |
| Domains and SSL | `flywp_list_domains`, `flywp_add_domain`, `flywp_update_domain`, `flywp_delete_domain`, `flywp_list_certificates`, `flywp_request_certificate`, `flywp_activate_certificate`, `flywp_delete_certificate` |
| Git deploys | `flywp_list_deployments`, `flywp_deploy_site`, `flywp_deploy_key` |
| Site config | `flywp_get_site_env`, `flywp_update_site_env`, `flywp_get_web_config`, `flywp_update_web_config`, `flywp_restore_web_config`, `flywp_get_wp_config`, `flywp_update_wp_config` |
| Bulk actions | `flywp_preview_bulk_action`, `flywp_start_bulk_action`, `flywp_get_bulk_action`, `flywp_cancel_bulk_action` |
| Anything else in the API | `flywp_api_request`, for static sites, Docker Compose apps and the like |

Run `python3 server/flywp_mcp.py --list-tools` to see which tools only read, which write, and which are destructive.

**Not in the FlyWP API:**

- PHP version changes
- cache purges
- server reboots and service restarts
- WP-CLI
- site logs
- cron jobs
- the firewall
- databases
- backup destinations

For these, the skill points Claude to the dashboard. In Claude Code, it can also use the `fly` CLI over SSH, after you confirm the command.

## Safety

The safeguards that matter are enforced in code, not left to the prompt:

- **Typed confirmation.** These tools refuse to run unless the caller passes back the exact name or domain:
  - `flywp_delete_server` and `flywp_scale_server` need the server's name.
  - `flywp_delete_site` and `flywp_restore_backup` need the site's primary domain.

  The tool reads the record and compares the name before it sends anything. When the name doesn't match, the refusal does not say what the right name is.
- **No way around the checks.** `flywp_api_request` refuses the endpoints those four tools guard. It also refuses White Label endpoints, which need a different key.
- **Read-only mode.** Every tool that writes is removed from the tool list, and refused if called anyway.
- **Tool annotations.** Each tool is marked read-only, destructive or idempotent, so Claude Code's permission prompts can tell a read from a delete.
- **Secrets stay out of output.** The token is never logged or returned. A WordPress admin password the server generates for a new site is returned once.
- **Careful retries.** A request that changes something is never retried after a network error, because FlyWP creates are not replayable. A 429 is retried after `Retry-After`.

## Other clients

### Claude Desktop, Cursor, Codex

Add the server to the client's MCP configuration. For Claude Desktop that's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "flywp": {
      "command": "python3",
      "args": ["/absolute/path/to/athena/plugins/flywp/server/flywp_mcp.py"],
      "env": { "FLYWP_API_TOKEN": "…", "FLYWP_TEAM_ID": "…", "FLYWP_READ_ONLY": "false" }
    }
  }
}
```

### Athena

Give Athena a read-only entry for diagnostics, plus gated entries for changes. Athena's autonomy gate then turns each change into an approval request.

```yaml
mcp_servers:
  - name: flywp
    command: python3
    args: [/opt/athena/plugins/flywp/server/flywp_mcp.py]
    env: { FLYWP_API_TOKEN: "${FLYWP_API_TOKEN}", FLYWP_TEAM_ID: "${FLYWP_TEAM_ID}", FLYWP_READ_ONLY: "1" }
    level: 1                       # reads run freely
  - name: flywp-actions
    command: python3
    args: [/opt/athena/plugins/flywp/server/flywp_mcp.py]
    env: { FLYWP_API_TOKEN: "${FLYWP_API_TOKEN}", FLYWP_TEAM_ID: "${FLYWP_TEAM_ID}" }
    level: 4                       # each call needs a reviewer cleared for L4
    allow: [flywp_create_backup, flywp_wake_site, flywp_deploy_site, flywp_request_certificate, flywp_activate_certificate]
  - name: flywp-destructive
    command: python3
    args: [/opt/athena/plugins/flywp/server/flywp_mcp.py]
    env: { FLYWP_API_TOKEN: "${FLYWP_API_TOKEN}", FLYWP_TEAM_ID: "${FLYWP_TEAM_ID}" }
    level: 5                       # two different reviewers
    allow: [flywp_restore_backup, flywp_delete_site]
```

## Configuration reference

| Variable | Default | Meaning |
| --- | --- | --- |
| `FLYWP_API_TOKEN` | — | Personal access token. |
| `FLYWP_TEAM_ID` | — | Team id, sent as `X-Team-Id`. |
| `FLYWP_READ_ONLY` | off | `1`/`true` hides and refuses every write. |
| `FLYWP_API_URL` | `https://api.flywp.com` | API base URL. |
| `FLYWP_TIMEOUT` | `60` | Seconds per request. |

The plugin passes its settings as `FLYWP_PLUGIN_TOKEN`, `FLYWP_PLUGIN_TEAM_ID` and `FLYWP_PLUGIN_READ_ONLY`. A plugin setting wins over the environment variable. Read-only mode is on if either source turns it on.

## Development

The tests live in the Athena repository's test suite. They drive the server against a fake FlyWP API, over the stdio transport, and through Athena's MCP client:

```bash
pytest tests/test_flywp_plugin.py
claude plugin validate plugins/flywp
```

The tools follow the API's OpenAPI document at https://api-doc.flywp.com/openapi.yaml. Check it when FlyWP adds endpoints.
