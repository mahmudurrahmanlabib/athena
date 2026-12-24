"""`athena users ...` and `athena secret-key`: create the first Admin and manage accounts from a shell (PRD R15)."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from .accounts import ROLE_LABELS, AccountError, Accounts, user_row
from .identity import CLI, ROLE_ALIASES, ROLES
from .secretbox import ENV_KEY, SecretBox, new_key


def register(sub: Any) -> None:
    p = sub.add_parser("users", help="accounts: create the first Admin, list people, reset a password")
    users = p.add_subparsers(dest="users_command", required=True)

    u = users.add_parser("add", help="create an account; prints its temporary password once")
    u.add_argument("email")
    u.add_argument("--role", default="engineer", choices=(*ROLES, *ROLE_ALIASES))  # old names still work
    u.add_argument("--name", default="")
    u.add_argument("--level", type=int, help="highest level they may approve (default: the role's most)")
    u.set_defaults(fn=cmd_users_add)

    u = users.add_parser("list", help="everyone with an account")
    u.set_defaults(fn=cmd_users_list)

    u = users.add_parser("reset-password", help="a new temporary password for an account (id or email)")
    u.add_argument("who")
    u.set_defaults(fn=cmd_users_reset)

    u = users.add_parser("enable", help="enable a disabled account (id or email)")
    u.add_argument("who")
    u.set_defaults(fn=cmd_users_enable)

    p = sub.add_parser("setup-token", help="a one-time link to create the first Admin in the setup wizard (features.setup_ui)")
    p.set_defaults(fn=cmd_setup_token)

    p = sub.add_parser("secret-key", help=f"print a new key for {ENV_KEY} (encrypts connector secrets and 2FA seeds)")
    p.add_argument("--rotate", action="store_true",
                   help=f"re-encrypt stored secrets with the first key in {ENV_KEY} (put the new key first, keep the old one after it)")
    p.set_defaults(fn=cmd_secret_key)


def _hold(cfg: Any) -> None:
    """Keep a restore from starting while this command uses the database, or this command from starting in a restore."""
    from .running import RunningError, announce

    try:
        announce(cfg.data_dir)
    except RunningError as e:
        sys.exit(f"athena can't do that now: {e}.")


def _accounts(args: argparse.Namespace) -> Accounts:
    from .config import load_config
    from .db import Database

    cfg = load_config(args.config)
    _hold(cfg)
    db = Database(cfg.db_url)
    db.create_all()
    accounts = Accounts(db, cfg.organization_id, SecretBox.from_env(cfg.data_dir), timezone=cfg.timezone)
    accounts.seed_from_reviewers(cfg.reviewers)
    if not cfg.feature("accounts"):
        print("Note: sign-in with these accounts starts once athena.yaml has `features: {accounts: true}`.", file=sys.stderr)
    return accounts


def _find(accounts: Accounts, who: str) -> str:
    user = accounts.by_email(who) if "@" in who else accounts.get(who)
    if user is None:
        raise SystemExit(f"no account '{who}'")
    return user.id


def cmd_users_add(args: argparse.Namespace) -> None:
    accounts = _accounts(args)
    try:
        user, temp = accounts.create(email=args.email, role=args.role, name=args.name, max_level=args.level, by=CLI, source="cli")
    except AccountError as e:
        raise SystemExit(f"Couldn't create the account: {e}") from None
    print(f"Created {user.id} <{user.email}>, {ROLE_LABELS[user.role]}.")
    print(f"Temporary password: {temp}")
    print("They sign in with it at /login and must choose their own password first.")


def cmd_users_list(args: argparse.Namespace) -> None:
    accounts = _accounts(args)
    rows = [user_row(u) for u in accounts.list()]
    if not rows:
        print("No accounts yet. Create the first Admin: athena users add you@example.com --role admin")
    for r in rows:
        state = "disabled" if r["disabled"] else "no password" if not r["has_password"] else \
            "temporary password" if r["must_change_password"] else "active"
        print(f"{r['id']:<20} {r['email'] or '-':<32} {r['role_label']:<17} L{r['max_level']}  {state}"
              f"{'  2FA' if r['totp_enabled'] else ''}")
    if rows and not accounts.admins():
        print("\nNo Admin yet, so nobody can manage accounts in the console: athena users add you@example.com --role admin")


def cmd_users_reset(args: argparse.Namespace) -> None:
    accounts = _accounts(args)
    user_id = _find(accounts, args.who)
    try:
        temp = accounts.reset_password(user_id, by=CLI)
    except AccountError as e:
        raise SystemExit(str(e)) from None
    print(f"Temporary password for {user_id}: {temp}")
    print("Their sessions were signed out; they must choose a new password at next sign-in.")


def cmd_users_enable(args: argparse.Namespace) -> None:
    accounts = _accounts(args)
    user_id = _find(accounts, args.who)
    accounts.update(user_id, by=CLI, disabled=False)
    print(f"Enabled {user_id}.")


def cmd_secret_key(args: argparse.Namespace) -> None:
    if args.rotate:
        from .config import load_config
        from .connector_store import ConnectorStore
        from .db import Database
        from .inbound import rotate_key as rotate_endpoint_secrets

        cfg = load_config(args.config)
        _hold(cfg)
        db = Database(cfg.db_url)
        db.create_all()
        box = SecretBox.from_env(cfg.data_dir)
        connectors = ConnectorStore(db, cfg.organization_id, box).rotate_key()
        seeds = Accounts(db, cfg.organization_id, box).rotate_key()
        from .setup import Setup

        others = Setup(db, cfg, box).rotate_key()  # the setup wizard's model key and MCP server headers
        endpoints = rotate_endpoint_secrets(db, box)
        from .storage import StorageService

        others += StorageService(db, cfg, lambda: box).rotate_key()  # the bucket's access keys (Settings → Storage)
        from .site_logins import SiteLogins

        others += SiteLogins(db, cfg.organization_id, box).rotate_key()  # what the browser signs in with (Settings → Site logins)
        print(f"Re-encrypted {connectors} connectors, {endpoints} webhook endpoints, {seeds} 2FA seeds and {others} setup secrets with the first key. "
              "You can drop the old key now.")
        return
    print(new_key())
    print(f"Put it in .env as {ENV_KEY}=... and keep a copy somewhere safe: without it, stored secrets can't be read.",
          file=sys.stderr)


def cmd_setup_token(args: argparse.Namespace) -> None:
    from .config import load_config
    from .db import Database
    from .setup import Setup

    cfg = load_config(args.config)
    _hold(cfg)
    db = Database(cfg.db_url)
    db.create_all()
    box = SecretBox.from_env(cfg.data_dir)
    if Accounts(db, cfg.organization_id, box).admins_with_password():
        raise SystemExit("There is already an Admin who can sign in; use `athena users reset-password` instead.")
    token = Setup(db, cfg, box).issue_token()
    print(f"{cfg.web.public_url.rstrip('/')}/setup?token={token}")
    print("Open it to create the first Admin. It works once; an earlier link stops working.", file=sys.stderr)

