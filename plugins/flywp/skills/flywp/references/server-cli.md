# The `fly` CLI on a FlyWP server

Use this for the jobs the API can't do: restarts, logs, WP-CLI and cache flushes. It only works when you can run shell commands (Claude Code) and the user's SSH key is on the server.

## Connecting

1. Get `ip_address`, `ssh_port` and `username` from `flywp_get_server`.
2. Check the user's key is on the server with `flywp_list_ssh_keys`. If it isn't, see "Giving someone SSH access" in workflows.md.
3. Run each command as `ssh -p <ssh_port> <username>@<ip_address> '<command>'`.

**Read-only commands** run freely: `status`, `logs`, and `wp ... list` or `get`. **Ask before anything that restarts, stops, updates or writes.**

## Commands

These are the commands documented at https://flywp.com/docs/server/flywp-server-cli/. A site command runs inside the site's folder, or anywhere with `--domain`.

| Command | What it does |
| --- | --- |
| `fly --help` | List the commands. |
| `fly status` | Show the system status. |
| `fly base start` / `stop` / `restart` | Start, stop or restart the shared services: MySQL, Redis, Ofelia and the Nginx proxy. **This affects every site on the server.** |
| `fly start` / `stop` / `restart --domain example.com` | Start, stop or restart one site's containers. |
| `fly restart <container> --domain example.com` | Restart one container of a site, for example its PHP container. |
| `fly sites start` / `stop` / `restart` | Start, stop or restart every site. |
| `fly logs --domain example.com` | Show a site's logs. Inside the site folder, `fly logs <container>` shows one container's logs. |
| `fly exec <container> --domain example.com` | Open a shell in a site's container. |
| `fly wp --domain example.com -- <wp-cli args>` | Run WP-CLI for a site. |

## Useful WP-CLI calls

Each of these runs through `fly wp --domain example.com -- ...`.

| Task | Arguments | Changes the site? |
| --- | --- | --- |
| List plugins | `plugin list --format=csv` | No |
| Update all plugins | `plugin update --all` | **Yes.** Back up first. |
| Check the core version | `core version` | No |
| Flush the object cache | `cache flush` | Yes |
| Read the site URLs | `option get siteurl` and `option get home` | No |
| Rewrite URLs after a domain move | `search-replace 'https://old.example' 'https://new.example' --all-tables --dry-run` | Not with `--dry-run`. Run the dry run first, then again without `--dry-run` on a yes. |
| Export the database | `db export --skip-ssl -` | No. Put the redirect outside the SSH quotes to save the dump on your machine: `ssh ... 'fly wp --domain example.com -- db export --skip-ssl -' > example_com.sql`. |
| Repair the database | `db repair --skip-ssl` | Yes |

A PHP version change and server-level settings stay in the dashboard at https://app.flywp.com.
