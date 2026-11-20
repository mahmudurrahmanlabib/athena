# FlyWP recipes

Each recipe assumes you have resolved names to ids (see SKILL.md) and confirmed each change with the user before making it. "Poll" means calling the read tool every 15 to 30 seconds until the status settles.

## Fleet overview

1. `flywp_list_servers` with `include_sites: true`.
2. Show one table with a row per server: name, id, IP, status, size and site count. Under each server, list its sites with domain, status and type.
3. Point out anything that needs attention:
   - a status that is not ready or active
   - `php_outdated: true`
   - `ssl_enabled: false` on a real domain
   - `trial_stage` set to `ending_soon` or `grace`
4. For load, call `flywp_get_server_metrics` on the servers in question. Don't call it on every server: the API allows 60 requests a minute.

## New WordPress site with a domain and SSL

1. Pick the server: `flywp_list_servers`. Ask which one if the user has several.
2. Collect the details:
   - Required: the domain, `site_title`, `admin_email` and `admin_username`.
   - With sensible defaults: stack `nginx` (or `openlitespeed`) and PHP `8.3`.
   - Options: page cache, and multisite. Multisite needs `multisite_subdomain`.
3. Check DNS. If the domain's A record already points at the server's IP, you can pass `domain` and `use_letsencrypt: true` straight to the create. If it doesn't, create the site on a test domain (omit `domain`), give the user the A record to add, and attach the domain later.
4. `flywp_create_site`, then poll `flywp_get_site` until `status` is `active`. If the result has a `generated_admin_password`, give it to the user once.
5. Attach the domain later, once DNS points at the server:
   1. `flywp_add_domain` with `type: primary`. The first real domain replaces the test domain.
   2. Poll `flywp_list_domains` until the domain's status settles.
   3. `flywp_request_certificate` for the domain. Add `www.` too if it is attached.
   4. Poll `flywp_list_certificates` until the certificate is installed.
   5. `flywp_activate_certificate`, then poll until it is active.
6. Report the URL, the admin URL (`/wp-admin`) and the SSL state.

## Staging copy

1. `flywp_clone_site` from the live site. Pick the destination server (the same one is fine), the stack, and `copy_scope`: `standard` copies wp-content, `full` copies the whole docroot. Omit `domain` to get a test domain, or pass something like `staging.example.com`.
2. The clone is a new site. Find it with `flywp_list_sites`, using `search` on the new domain, and poll its status until it is `active`.
3. Remind the user that the clone shares nothing with the live site afterwards. Changes don't sync back.

Only `wp` sites can be cloned. Multisite, sleeping and git-deployed sites can't.

## Backup and restore

- **Take a backup.** Call `flywp_create_backup`, then poll `flywp_list_backups` until the newest backup's status is final.
  - 403 means the site has no backup destination. Set one up in the dashboard.
  - 402 means the team is on the Free plan.
  - 409 means another backup or restore is running, or the site is asleep.
- **Restore.** Restoring overwrites the site's files and database.
  1. `flywp_list_backups`, then show the dates and sizes and let the user pick one.
  2. Offer a fresh backup of the current state first.
  3. Get an explicit yes for the backup's date.
  4. Call `flywp_restore_backup` with `confirm_domain` set to the site's domain.
  5. Poll `flywp_list_backups` (`is_restoring`) and `flywp_get_site`.
- **A stuck backup.** A backup stuck in `creating` blocks new backups and restores. `flywp_delete_backup` clears it, but confirm first because it deletes that archive. A watchdog also sweeps stuck backups after 15 minutes.

## Moving a site to a new domain

1. `flywp_add_domain` with the new domain as `alias`, then poll until it is attached.
2. Issue and activate a certificate that covers it.
3. `flywp_update_domain` on the new domain with `type: primary`. The old primary keeps serving until the server confirms.
4. Make the old domain a `redirect` with `flywp_update_domain`, or remove it with `flywp_delete_domain`. The primary domain and a site's last domain can't be removed.

WordPress keeps its own `siteurl` and `home` options. If they don't follow the change, update them with WP-CLI: see server-cli.md.

## Git deploys

- **Deploy now.** Call `flywp_deploy_site`, then poll `flywp_list_deployments` and finally read the deploy with `deployment_id` to get its log.
- **A failed deploy.** Read the log and quote the failing lines. Common causes:
  - The deploy key was refused. Check with `flywp_deploy_key`. A `refused` key must be added by a repository admin under **Settings → Deploy keys**. Then test with `test: true`.
  - A build command failed, or an `.env` value is missing. See the next item.
- **Environment.** `flywp_get_site_env`, change only the lines asked for, then `flywp_update_site_env` with the full text.
  - Laravel: pass `refresh_config_cache` and `restart_queue`.
  - Node: pass `rebuild_app`.

## WordPress debug mode

1. `flywp_get_wp_config` and note the current values.
2. `flywp_update_wp_config` with `wp_debug: true`, `wp_debug_log: true` and `wp_debug_display: false`. This logs errors without showing them to visitors.
3. The log is `wp-content/debug.log`. The API can't read it, so use the dashboard or `fly` over SSH.
4. When the user is done, turn all three back to their earlier values. Don't leave debug on in production.

## Server health check

1. `flywp_get_server_metrics` with a `range` of `24h` or `7d`.
   - If the agent isn't installed, offer `flywp_install_monitoring_agent`. The install takes several minutes.
2. Report CPU, memory, disk and bandwidth trends, a pending reboot, waiting updates, and the sites using the most.
3. `flywp_get_alert_thresholds` for the server. If the user wants different limits, use `flywp_set_alert_thresholds`.
4. If the server is short of CPU or RAM:
   1. `flywp_list_scale_options` and show the plans and prices.
   2. On a yes, `flywp_scale_server`. The server is off during the resize, and `cpu_ram_disk` is permanent.
   3. Poll `flywp_get_server_scale`.

## Giving someone SSH access

1. Get the person's **public** key: a `.pub` file, or a line starting `ssh-ed25519`.
2. Use the server's `username` from `flywp_get_server` as `user`, unless the user names another.
3. Confirm: "This gives the holder of this key a shell on <server>."
4. `flywp_add_ssh_key`, then poll `flywp_list_ssh_keys` until the key is `active`.
5. To revoke access, `flywp_delete_ssh_key`.

## Decommissioning

- **A site.**
  1. Offer a final backup.
  2. Show the domain, id and server.
  3. On an explicit yes, `flywp_delete_site` with `confirm_domain`.
  4. Poll `flywp_list_sites` until the site is gone.
- **A server.**
  1. List the server's sites. Every one is destroyed with it.
  2. Offer backups of the sites.
  3. Show the name, id, IP and site list.
  4. On an explicit yes, `flywp_delete_server` with `confirm_name`.
  5. Use `force` only if the user asks for it after a failed delete.
  6. A 409 means a White Label plan or customer still needs the server.
