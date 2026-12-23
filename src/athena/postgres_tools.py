"""pg_dump, pg_restore and psql for backups. The connection goes in the PG* environment, never on the command line, where
other users of the server could read the password."""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
from pathlib import Path

from sqlalchemy.engine import URL, make_url

from .backup import BackupError
from .redact import forget_known

_OPTIONS = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY", "host": "PGHOST",
            "port": "PGPORT", "options": "PGOPTIONS", "channel_binding": "PGCHANNELBINDING", "connect_timeout": "PGCONNECT_TIMEOUT"}


def _environment(url: URL) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "LD_LIBRARY_PATH")}
    env["PGCONNECT_TIMEOUT"] = "15"
    for name, value in (("PGHOST", url.host), ("PGPORT", url.port), ("PGUSER", url.username), ("PGPASSWORD", url.password),
                        ("PGDATABASE", url.database)):
        if value is not None:
            env[name] = str(value)
    for key, value in url.query.items():
        if key in _OPTIONS:
            env[_OPTIONS[key]] = value if isinstance(value, str) else value[-1]
    return env


def run(program: str, args: list[str], db_url: str, *, output: Path | None = None) -> str:
    """Run one PostgreSQL program against the database. Returns what it printed (or writes it to `output`)."""
    found = shutil.which(program)
    if found is None:
        raise BackupError(f"{program} isn't installed. The Docker image has it; elsewhere install PostgreSQL's client programs, "
                          "of the server's version or newer")
    url = make_url(db_url)
    out = output.open("wb") if output else subprocess.PIPE
    try:
        done = subprocess.run([found, *args], env=_environment(url), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.PIPE, check=False)
    finally:
        if output:
            out.close()  # type: ignore[union-attr]
    if done.returncode != 0:
        lines = [x for x in done.stderr.decode("utf-8", "replace").splitlines() if x.strip()]
        words = next((x for x in lines if "error" in x.lower()), lines[-1] if lines else f"exit code {done.returncode}")
        if url.password:
            words = words.replace(str(url.password), "••••")
        raise BackupError(f"{program} failed: {forget_known(words)[:300]}")
    return "" if output else done.stdout.decode("utf-8", "replace")


def dump(db_url: str, target: Path, tables: set[str]) -> None:
    """A consistent copy of Athena's tables, checked: pg_restore must be able to read its table of contents. Anything else in
    the database is left out, or a restore would put somebody else's old rows back too."""
    dump_tables(db_url, target, tables)
    if "cases" not in tables_in(target, db_url):
        raise BackupError("pg_dump's copy has no cases table, so it isn't Athena's database")


def dump_tables(db_url: str, target: Path, tables: set[str]) -> None:
    """A copy of only these tables, and pgvector, which their columns may need."""
    run("pg_dump", ["--format=custom", "--no-owner", "--no-privileges", "--extension=vector", *(f"--table=public.{_quoted(t)}" for t in sorted(tables)),
                    f"--file={target}"], db_url)
    target.chmod(0o600)


def _quoted(table: str) -> str:
    return '"' + table.replace('"', '""') + '"'


def tables_in(dump_file: Path, db_url: str) -> set[str]:
    """The tables a dump would create."""
    found = set()
    for line in run("pg_restore", ["--list", str(dump_file)], db_url).splitlines():
        parts = line.split()  # 215; 1259 16385 TABLE public cases athena
        if not line.startswith(";") and len(parts) >= 6 and parts[3:5] == ["TABLE", "public"]:
            found.add(parts[5])
    return found


def restore(dump_file: Path | None, db_url: str, drop: set[str], work: Path) -> None:
    """Replace Athena's tables with the dump's, in one transaction: it all happens, or nothing does. `drop` names the
    tables that go first, including ones a newer Athena added, which the dump knows nothing about. Without a dump they
    only go."""
    first, script = work / "first.sql", work / "restore.sql"
    lines = [f"DROP TABLE IF EXISTS public.{_quoted(t)} CASCADE;\n" for t in sorted(drop)]
    if dump_file is not None and "search_docs" in tables_in(dump_file, db_url):
        # pg_dump leaves out the functions that its tables' triggers and index call, so they are made before the tables.
        search = importlib.import_module("athena.migrations.1601_search_index")
        lines.append("SET client_encoding = 'UTF8';\n")
        lines += [f"{function.strip()};\n" for function in search.pg_functions()]
    first.write_text("".join(lines), encoding="utf-8")
    if dump_file is None:
        script.write_text("")
    else:
        run("pg_restore", ["--no-owner", "--no-privileges", "--no-comments", f"--file={script}", str(dump_file)], db_url)
    run("psql", ["--no-psqlrc", "--quiet", "--single-transaction", "--set=ON_ERROR_STOP=1", f"--file={first}", f"--file={script}"], db_url,
        output=work / "psql.out")
