#!/usr/bin/env python3
"""
migrate_notebooks_cli.py — Automate Databricks notebook migration (Method 1: CLI export/import)
                           with a per-run AUDIT trail (who/what/when, queryable by anyone).

Drives the Databricks CLI under the hood, so it reuses your existing CLI auth
profiles (OAuth U2M or PAT). Notebooks only — does not move jobs, pipelines,
clusters, ACLs, or secrets (use DABs / Terraform for those).

Flow per path:  export from source  ->  import into target  ->  verify counts  ->  audit

Audit sinks (each can be disabled): one record per migrated notebook, published to
  1. local manifest   — ./audit-logs/migration_audit_<run_id>.csv + .json + cumulative .jsonl
  2. UC Volume        — the CSV/JSON copied to a Volume folder anyone can open
  3. UC Delta table   — appended rows anyone can SQL: "which notebook migrated when"

Prerequisites
-------------
  databricks --version                       # CLI on PATH
  databricks auth login --host <aws> --profile aws-prod
  databricks auth login --host <gcp> --profile gcp-prod

Examples
--------
  # DBC migrate + audit to all three sinks (defaults target the gcp_ws.unilever_migration UC objects)
  python migrate_notebooks_cli.py --paths /Shared/unilever-retail-demo

  # Preview everything (no writes, no SQL)
  python migrate_notebooks_cli.py --paths /Shared/unilever-retail-demo --dry-run

  # Local audit only (no UC volume/table)
  python migrate_notebooks_cli.py --paths /Shared/etl --no-audit-volume --no-audit-table

  # Additive: import only notebooks not already on the target; never touch existing ones
  python migrate_notebooks_cli.py --paths /Shared/etl --only-new
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

# Defaults match the Unilever AWS->GCP engagement; override on the CLI.
DEFAULT_SOURCE_PROFILE = "aws-prod"
DEFAULT_TARGET_PROFILE = "gcp-prod"

# Audit defaults point at the existing GCP Unity Catalog objects.
DEFAULT_AUDIT_TABLE = "gcp_ws.unilever_migration.migration_audit"
DEFAULT_AUDIT_VOLUME = "dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit"
DEFAULT_WAREHOUSE_ID = "25006e8fd0d7afac"

# Top-level roots that must not be wiped by DBC delete-then-import without an explicit flag.
PROTECTED_ROOTS = {"/", "/Shared", "/Users", "/Repos"}

# A user/group home root (e.g. /Users/<email>, /Repos/<name>) CANNOT be deleted, so a DBC
# delete-then-import against it removes its contents and then fails on import ("already
# exists"). Match these so we refuse before doing damage.
HOME_ROOT_RE = re.compile(r"^/(Users|Repos)/[^/]+$")


def is_protected_target(path: str) -> bool:
    """True for top-level roots AND user/group home roots — paths a DBC delete-then-import
    must not wipe (and, for home roots, physically cannot delete)."""
    p = path.rstrip("/") or "/"
    return p in PROTECTED_ROOTS or bool(HOME_ROOT_RE.match(p))

# Sentinel for `--show-audit` used with no run_id (show recent runs).
SHOW_AUDIT_ALL = "__ALL__"

# Single source of truth for CSV header, JSON keys, and SQL columns (order matters).
AUDIT_FIELDS = (
    "run_id", "migrated_at", "source_path", "target_path", "notebook_name",
    "language", "source_object_id", "source_modified_at", "target_object_id",
    "target_modified_at", "status", "format", "operator", "source_host", "target_host",
)
AUDIT_INT_FIELDS = {"source_object_id", "source_modified_at",
                    "target_object_id", "target_modified_at"}
AUDIT_INSERT_BATCH = 500

AUDIT_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS {table} ("
    "run_id STRING, migrated_at STRING, source_path STRING, target_path STRING, "
    "notebook_name STRING, language STRING, source_object_id BIGINT, "
    "source_modified_at BIGINT, target_object_id BIGINT, target_modified_at BIGINT, "
    "status STRING, format STRING, operator STRING, source_host STRING, "
    "target_host STRING, _ingested_at TIMESTAMP) USING DELTA "
    "COMMENT 'Notebook migration audit log (one row per notebook per run).'"
)


def log(msg: str, level: str = "INFO") -> None:
    print(f"{datetime.now():%H:%M:%S} [{level}] {msg}", flush=True)


def run(cmd: list[str], *, check: bool = True, capture: bool = True, dry_run: bool = False):
    """Run a CLI command. Returns CompletedProcess. stdin is /dev/null so the
    Databricks CLI never swallows our loop input."""
    printable = " ".join(cmd)
    if dry_run:
        log(f"DRY-RUN  {printable}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    log(f"$ {printable}", level="CMD")
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=capture,
        text=True,
    )
    if check and proc.returncode != 0:
        log(proc.stdout.strip(), level="ERR")
        log(proc.stderr.strip(), level="ERR")
        raise RuntimeError(f"command failed ({proc.returncode}): {printable}")
    return proc


# --------------------------------------------------------------------------- #
# Workspace helpers
# --------------------------------------------------------------------------- #
def ws_list(cli: str, profile: str, path: str) -> list[dict]:
    """List immediate children of a workspace path. [] if empty/missing."""
    proc = run([cli, "workspace", "list", path, "--output", "json", "--profile", profile],
               check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def ws_walk(cli: str, profile: str, root: str, *,
            skip_repos: bool = False, notebooks_only: bool = False) -> list[dict]:
    """Recursively collect NOTEBOOK (and, unless notebooks_only, FILE) objects under root.

    skip_repos     — do not descend into Git folders (REPO). On by default at the CLI
                     because a Repo should be re-cloned from Git on the target, not
                     copied as hundreds of loose workspace objects.
    notebooks_only — ignore workspace FILE objects (.py/.json/.whl/images/…).
    """
    found: list[dict] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        for obj in ws_list(cli, profile, cur):
            otype = obj.get("object_type")
            if otype == "DIRECTORY":
                stack.append(obj["path"])
            elif otype == "REPO":
                if not skip_repos:
                    stack.append(obj["path"])
            elif otype == "NOTEBOOK":
                found.append(obj)
            elif otype == "FILE":
                if not notebooks_only:
                    found.append(obj)
    return found


def walk(cli: str, profile: str, path: str, args) -> list[dict]:
    """ws_walk with the skip-repos / notebooks-only settings from parsed args applied."""
    return ws_walk(cli, profile, path,
                   skip_repos=args.skip_repos, notebooks_only=args.notebooks_only)


def ws_exists(cli: str, profile: str, path: str) -> bool:
    proc = run([cli, "workspace", "get-status", path, "--output", "json", "--profile", profile],
               check=False)
    return proc.returncode == 0


def mkdirs(cli: str, profile: str, path: str, dry_run: bool) -> None:
    if path in ("", "/"):
        return
    run([cli, "workspace", "mkdirs", path, "--profile", profile], dry_run=dry_run)


def target_for(src_path: str, target_prefix: str) -> str:
    """Default 1:1 mapping; with --target-prefix, mirror the source tree under it."""
    if not target_prefix:
        return src_path
    return target_prefix.rstrip("/") + src_path


def sanitize(path: str) -> str:
    return path.strip("/").replace("/", "__") or "root"


def read_paths_file(path: str) -> list[str]:
    """Read workspace paths from a file: one per line; blank lines and #-comments skipped."""
    out = []
    with open(path) as f:
        for line in f:
            s = line.strip()
            if s and not s.startswith("#"):
                out.append(s)
    return out


def confirm_or_abort(prompt: str) -> bool:
    """Interactive y/N gate. Returns True to proceed. Refuses in a non-interactive shell."""
    if not sys.stdin.isatty():
        log("non-interactive shell and --yes not set; aborting. Re-run with --yes to proceed.",
            level="ERR")
        return False
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------------- #
# Audit helpers
# --------------------------------------------------------------------------- #
def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def profile_host(cli: str, profile: str) -> str:
    """Best-effort workspace host for a profile (from `databricks auth env`)."""
    proc = run([cli, "auth", "env", "--profile", profile], check=False)
    if proc.returncode == 0 and proc.stdout:
        m = re.search(r"https://[A-Za-z0-9._-]*databricks[A-Za-z0-9._-]*", proc.stdout)
        if m:
            return m.group(0).rstrip("/")
    return ""


def index_by_path(objs: list[dict]) -> dict:
    return {o.get("path"): o for o in objs if o.get("path")}


def child_target_path(child_src: str, src_root: str, tgt_root: str) -> str:
    """Map a source child path under src_root to its path under tgt_root."""
    base = src_root.rstrip("/")
    if child_src == src_root:
        return tgt_root
    if child_src.startswith(base + "/"):
        return tgt_root.rstrip("/") + child_src[len(base):]
    return child_src


def capture_audit_rows(src_objs, tgt_index, *, src, tgt, status, fmt, run_id,
                       operator, source_host, target_host) -> list[dict]:
    ts = iso_now()
    rows = []
    for o in src_objs:
        sp = o.get("path", "")
        tp = child_target_path(sp, src, tgt)
        t = tgt_index.get(tp, {})
        rows.append({
            "run_id": run_id,
            "migrated_at": ts,
            "source_path": sp,
            "target_path": tp,
            "notebook_name": sp.rsplit("/", 1)[-1],
            "language": o.get("language", "") or "",
            "source_object_id": o.get("object_id"),
            "source_modified_at": o.get("modified_at"),
            "target_object_id": t.get("object_id"),
            "target_modified_at": t.get("modified_at"),
            "status": status,
            "format": fmt,
            "operator": operator,
            "source_host": source_host,
            "target_host": target_host,
        })
    return rows


def synthetic_row(src, tgt, status, fmt, run_id, operator, source_host, target_host) -> dict:
    """A single placeholder row for a path that was skipped or failed (no notebooks)."""
    return {
        "run_id": run_id, "migrated_at": iso_now(), "source_path": src, "target_path": tgt,
        "notebook_name": "", "language": "", "source_object_id": None,
        "source_modified_at": None, "target_object_id": None, "target_modified_at": None,
        "status": status, "format": fmt, "operator": operator,
        "source_host": source_host, "target_host": target_host,
    }


def sql_str(v) -> str:
    if v is None or v == "":
        return "NULL"
    s = "".join(ch for ch in str(v) if ch >= " ").replace("'", "''")
    return "'" + s + "'"


def build_insert(table: str, rows: list[dict]) -> str:
    cols = ", ".join(AUDIT_FIELDS) + ", _ingested_at"
    values = []
    for r in rows:
        cells = []
        for f in AUDIT_FIELDS:
            v = r.get(f)
            if f in AUDIT_INT_FIELDS:
                cells.append("NULL" if v in (None, "") else str(int(v)))
            else:
                cells.append(sql_str(v))
        cells.append("current_timestamp()")
        values.append("(" + ", ".join(cells) + ")")
    return f"INSERT INTO {table} ({cols}) VALUES " + ", ".join(values)


def run_sql(cli, profile, warehouse_id, statement, dry_run, *, polls=12, interval=5):
    """Execute one SQL statement via the SQL Statement Execution API. Best-effort:
    returns the parsed response on SUCCEEDED, else None (logged at WARN)."""
    payload = {"warehouse_id": warehouse_id, "statement": statement, "wait_timeout": "50s"}
    proc = run([cli, "api", "post", "/api/2.0/sql/statements",
                "--json", json.dumps(payload), "--profile", profile],
               check=False, dry_run=dry_run)
    if dry_run:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        log(f"audit SQL transport error: {(proc.stderr or '').strip()[:200]}", level="WARN")
        return None
    try:
        resp = json.loads(proc.stdout)
    except json.JSONDecodeError:
        log("audit SQL: unparseable response", level="WARN")
        return None
    state = (resp.get("status") or {}).get("state")
    stmt_id = resp.get("statement_id")
    tries = 0
    while state in ("PENDING", "RUNNING") and stmt_id and tries < polls:
        time.sleep(interval)
        tries += 1
        p2 = run([cli, "api", "get", f"/api/2.0/sql/statements/{stmt_id}",
                  "--profile", profile], check=False)
        if p2.returncode != 0 or not p2.stdout.strip():
            break
        try:
            resp = json.loads(p2.stdout)
        except json.JSONDecodeError:
            break
        state = (resp.get("status") or {}).get("state")
    if state == "SUCCEEDED":
        return resp
    msg = ((resp.get("status") or {}).get("error") or {}).get("message", state)
    log(f"audit SQL not successful (state={state}): {str(msg)[:200]}", level="WARN")
    return None


def ensure_audit_table(cli, profile, warehouse_id, table, dry_run) -> bool:
    res = run_sql(cli, profile, warehouse_id, AUDIT_TABLE_DDL.format(table=table), dry_run)
    return True if dry_run else (res is not None)


def write_audit_local(rows, run_id, audit_dir, dry_run, *, write_jsonl=True) -> dict:
    csv_path = os.path.join(audit_dir, f"migration_audit_{run_id}.csv")
    json_path = os.path.join(audit_dir, f"migration_audit_{run_id}.json")
    jsonl_path = os.path.join(audit_dir, "migration_audit_all.jsonl")
    if dry_run:
        log(f"DRY-RUN  would write {csv_path}, {json_path}"
            + (f", append {jsonl_path}" if write_jsonl else ""))
        return {"csv": csv_path, "json": json_path, "jsonl": jsonl_path if write_jsonl else None}
    os.makedirs(audit_dir, exist_ok=True)
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=AUDIT_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    with open(json_path, "w") as f:
        json.dump({"run_id": run_id, "generated_at": iso_now(),
                   "count": len(rows), "records": rows}, f, indent=2, default=str)
    if write_jsonl:
        with open(jsonl_path, "a") as f:
            for r in rows:
                f.write(json.dumps(r, default=str) + "\n")
    return {"csv": csv_path, "json": json_path, "jsonl": jsonl_path if write_jsonl else None}


def publish_audit_volume(cli, profile, files, volume_dir, dry_run) -> list[str]:
    # `fs cp` requires the destination folder to exist; create it first (no-op if present).
    run([cli, "fs", "mkdir", volume_dir, "--profile", profile], check=False, dry_run=dry_run)
    dests = []
    for local in files:
        if not local:
            continue
        dest = volume_dir.rstrip("/") + "/" + os.path.basename(local)
        proc = run([cli, "fs", "cp", local, dest, "--overwrite", "--profile", profile],
                   check=False, dry_run=dry_run)
        if dry_run or proc.returncode == 0:
            dests.append(dest)
        else:
            log(f"volume copy failed: {dest}", level="WARN")
    return dests


def publish_audit_table(cli, profile, warehouse_id, table, rows, dry_run) -> dict:
    if not ensure_audit_table(cli, profile, warehouse_id, table, dry_run):
        return {"table": table, "inserted": 0, "ok": False}
    if not rows:
        return {"table": table, "inserted": 0, "ok": True}
    inserted = 0
    for i in range(0, len(rows), AUDIT_INSERT_BATCH):
        chunk = rows[i:i + AUDIT_INSERT_BATCH]
        res = run_sql(cli, profile, warehouse_id, build_insert(table, chunk), dry_run)
        if dry_run or res is not None:
            inserted += len(chunk)
    return {"table": table, "inserted": inserted, "ok": True}


def write_audit(args, cli, run_id, rows) -> None:
    """Publish audit records to the enabled sinks. Best-effort; the caller guards
    this whole call in try/except so audit never aborts a migration."""
    audit_profile = args.audit_profile or args.target_profile
    do_local = not args.no_audit_local
    do_volume = not args.no_audit_volume
    do_table = not args.no_audit_table

    log("=" * 64)
    log(f"AUDIT  (run_id={run_id})  {len(rows)} notebook record(s)")

    # Per-run CSV/JSON are the shared payload for both local and volume sinks.
    local_files = []
    if do_local or do_volume:
        res = write_audit_local(rows, run_id, args.audit_dir, args.dry_run, write_jsonl=do_local)
        local_files = [res.get("csv"), res.get("json")]
        if do_local:
            extra = f", + {os.path.basename(res['jsonl'])}" if res.get("jsonl") else ""
            log(f"  local : {res['csv']}  (+ .json{extra})")
        else:
            log("  local : staged for volume only (--no-audit-local)")
    else:
        log("  local : skipped")

    if do_volume:
        dests = publish_audit_volume(cli, audit_profile, local_files, args.audit_volume, args.dry_run)
        log(f"  volume: {args.audit_volume}  ({len(dests)} file(s))")
    else:
        log("  volume: skipped")

    if do_table:
        info = publish_audit_table(cli, audit_profile, args.warehouse_id,
                                   args.audit_table, rows, args.dry_run)
        state = "ok" if info["ok"] else "FAILED"
        verb = "would insert" if args.dry_run else "inserted"
        log(f"  table : {args.audit_table}  ({verb} {info['inserted']}, {state})",
            level="INFO" if info["ok"] else "WARN")
    else:
        log("  table : skipped")
    log("=" * 64)


def print_table(columns, rows) -> None:
    """Print a simple aligned text table from columns + a list of row arrays."""
    if not columns:
        log("(no columns returned)")
        return
    norm = [[("" if v is None else str(v)) for v in r] for r in rows]
    widths = [len(str(c)) for c in columns]
    for r in norm:
        for i, v in enumerate(r):
            if i < len(widths):
                widths[i] = max(widths[i], len(v))
    print("  " + "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(columns)))
    print("  " + "  ".join("-" * w for w in widths))
    for r in norm:
        print("  " + "  ".join((r[i] if i < len(r) else "").ljust(widths[i])
                               for i in range(len(columns))))


def show_audit(args, cli) -> int:
    """Query and print the audit table, then exit. No migration is performed."""
    profile = args.audit_profile or args.target_profile
    table = args.audit_table
    rid = args.show_audit
    if rid and rid != SHOW_AUDIT_ALL:
        stmt = (f"SELECT migrated_at, status, language, source_path, target_path "
                f"FROM {table} WHERE run_id = {sql_str(rid)} ORDER BY migrated_at, source_path")
        log(f"Audit for run_id={rid}  (table {table})")
    else:
        stmt = (f"SELECT run_id, min(migrated_at) AS started, count(*) AS notebooks, "
                f"concat_ws(',', sort_array(collect_set(status))) AS statuses "
                f"FROM {table} GROUP BY run_id ORDER BY started DESC LIMIT 20")
        log(f"Recent audit runs  (table {table})")
    res = run_sql(cli, profile, args.warehouse_id, stmt, dry_run=False)
    if res is None:
        log("no audit records found (table/warehouse not reachable, or empty).", level="WARN")
        return 1
    cols = [c.get("name") for c in
            (((res.get("manifest") or {}).get("schema") or {}).get("columns") or [])]
    rows = (res.get("result") or {}).get("data_array") or []
    print_table(cols, rows)
    log(f"{len(rows)} row(s)")
    return 0


# --------------------------------------------------------------------------- #
# Export / import (per format)
# --------------------------------------------------------------------------- #
def _import_or_guide(cmd, tgt_path, overwrite, dry_run) -> None:
    """Run a bulk import/import-dir command. When NOT overwriting, the CLI has no
    skip-existing mode — it aborts on the first object that already exists
    (RESOURCE_ALREADY_EXISTS), leaving a partial copy. Catch that and raise an
    actionable error pointing at --only-new (additive) instead of a raw CLI failure."""
    if overwrite or dry_run:
        run(cmd, dry_run=dry_run)            # overwrite-mode failures raise as usual
        return
    proc = run(cmd, check=False, dry_run=dry_run)
    if proc.returncode == 0:
        return
    out = (proc.stdout or "") + (proc.stderr or "")
    if "RESOURCE_ALREADY_EXISTS" in out or "already exists" in out:
        raise RuntimeError(
            f"can't import into '{tgt_path}' without overwriting: objects already exist there, "
            f"and 'Do not overwrite existing' (--no-overwrite) has no skip-existing mode — "
            f"import/import-dir abort on the first collision and may leave a PARTIAL copy. "
            f"For an additive copy that imports only the MISSING notebooks and leaves existing "
            f"ones untouched, use --only-new. To refresh everything, drop --no-overwrite.")
    log(out.strip(), level="ERR")
    raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}")


def migrate_one(cli, src_profile, tgt_profile, src_path, tgt_path,
                fmt, export_dir, overwrite, dry_run, allow_root=False) -> None:
    if fmt == "DBC":
        archive = os.path.join(export_dir, sanitize(src_path) + ".dbc")
        run([cli, "workspace", "export", "--format", "DBC", src_path,
             "--file", archive, "--profile", src_profile], dry_run=dry_run)
        parent = tgt_path.rsplit("/", 1)[0]
        mkdirs(cli, tgt_profile, parent, dry_run)
        # DBC folder import does NOT support --overwrite; emulate overwrite by
        # deleting an existing target first so re-runs are idempotent.
        if overwrite:
            exists = True if dry_run else ws_exists(cli, tgt_profile, tgt_path)
            if exists:
                if is_protected_target(tgt_path) and not allow_root:
                    raise RuntimeError(
                        f"refusing DBC overwrite of '{tgt_path}' — DBC folder import can't merge "
                        f"into an existing folder, so overwrite deletes the target tree first. "
                        f"For a top-level root this would wipe everything; for a user/group home "
                        f"directory the delete can't even succeed (home dirs aren't deletable). "
                        f"Migrate specific SUBFOLDERS, use --format SOURCE (merges file-by-file, "
                        f"no delete), or use --only-new / --changed-only (per-notebook import). "
                        f"Pass --allow-root-overwrite only if you really mean it.")
                run([cli, "workspace", "delete", tgt_path, "--recursive",
                     "--profile", tgt_profile], check=False, dry_run=dry_run)
                # Some targets (notably home dirs) can't be deleted; the import would then fail
                # with a confusing "already exists". Catch it here with an actionable message.
                if not dry_run and ws_exists(cli, tgt_profile, tgt_path):
                    raise RuntimeError(
                        f"target '{tgt_path}' still exists after a recursive delete — it can't be "
                        f"removed (user/group home directory?), and DBC import won't merge into an "
                        f"existing folder. Use --format SOURCE, --only-new/--changed-only, or "
                        f"migrate specific subfolders instead.")
        _import_or_guide(
            [cli, "workspace", "import", "--format", "DBC", "--file", archive, tgt_path,
             "--profile", tgt_profile], tgt_path, overwrite, dry_run)
    else:  # SOURCE
        local = os.path.join(export_dir, sanitize(src_path))
        os.makedirs(local, exist_ok=True)
        run([cli, "workspace", "export-dir", src_path, local,
             "--profile", src_profile, "--overwrite"], dry_run=dry_run)
        cmd = [cli, "workspace", "import-dir", local, tgt_path, "--profile", tgt_profile]
        if overwrite:
            cmd.append("--overwrite")
        _import_or_guide(cmd, tgt_path, overwrite, dry_run)


def import_one_notebook(cli, src_profile, tgt_profile, src_nb, tgt_nb,
                        fmt, language, export_dir, dry_run, overwrite=False) -> None:
    """Export a SINGLE notebook from source and import it to the target path
    (per-notebook granularity, used by --only-new and --changed-only).

    overwrite=False: never clobber an existing target (the only-new contract).
    overwrite=True : replace the target — SOURCE uses --overwrite; DBC has no
    --overwrite, so we delete-then-import the single notebook."""
    local = os.path.join(export_dir, sanitize(src_nb) + (".dbc" if fmt == "DBC" else ""))
    run([cli, "workspace", "export", "--format", fmt, src_nb, "--file", local,
         "--profile", src_profile], dry_run=dry_run)
    mkdirs(cli, tgt_profile, tgt_nb.rsplit("/", 1)[0], dry_run)
    if fmt == "DBC":
        if overwrite:
            run([cli, "workspace", "delete", tgt_nb, "--profile", tgt_profile],
                check=False, dry_run=dry_run)
        run([cli, "workspace", "import", "--format", "DBC", "--file", local, tgt_nb,
             "--profile", tgt_profile], dry_run=dry_run)
    else:  # SOURCE
        cmd = [cli, "workspace", "import", "--format", "SOURCE", "--file", local, tgt_nb,
               "--profile", tgt_profile]
        if language:
            cmd += ["--language", language]
        if overwrite:
            cmd.append("--overwrite")
        run(cmd, dry_run=dry_run)


def import_one_file(cli, src_profile, tgt_profile, src_file, tgt_file,
                    export_dir, dry_run, overwrite=False) -> None:
    """Export a SINGLE non-notebook workspace FILE (.json/.whl/image/raw .py/…) and import
    it as a file (SOURCE/DBC would turn it into a notebook). Export uses --format AUTO:
    `export --format RAW --file` is rejected by the API (directDownload=false), while AUTO
    downloads the raw bytes. Import uses --format RAW to force file semantics so AUTO can't
    misclassify it as a notebook. Used by --only-new / --changed-only when files are in
    scope (--notebooks-only off)."""
    local = os.path.join(export_dir, sanitize(src_file) + ".rawfile")
    run([cli, "workspace", "export", "--format", "AUTO", src_file, "--file", local,
         "--profile", src_profile], dry_run=dry_run)
    mkdirs(cli, tgt_profile, tgt_file.rsplit("/", 1)[0], dry_run)
    cmd = [cli, "workspace", "import", "--format", "RAW", "--file", local, tgt_file,
           "--profile", tgt_profile]
    if overwrite:
        cmd.append("--overwrite")
    run(cmd, dry_run=dry_run)


def import_one_object(cli, src_profile, tgt_profile, src_path, tgt_path, obj,
                      fmt, export_dir, dry_run, overwrite=False) -> None:
    """Route a single object to the right importer: non-notebook FILEs via --format RAW
    (preserved as files), everything else as a notebook via DBC/SOURCE."""
    if obj.get("object_type") == "FILE":
        import_one_file(cli, src_profile, tgt_profile, src_path, tgt_path,
                        export_dir, dry_run, overwrite=overwrite)
    else:
        import_one_notebook(cli, src_profile, tgt_profile, src_path, tgt_path,
                            fmt, obj.get("language", ""), export_dir, dry_run,
                            overwrite=overwrite)


def _export_bytes(cli, profile, path, obj, export_dir, tag):
    """Export an object to a local temp file and return its bytes; None if the export fails.
    Notebooks use SOURCE (deterministic content — DBC embeds metadata so two exports of the
    same notebook can differ); files use AUTO. (Local scratch only; never touches the target.)"""
    os.makedirs(export_dir, exist_ok=True)
    fmt = "AUTO" if obj.get("object_type") == "FILE" else "SOURCE"
    local = os.path.join(export_dir, sanitize(path) + f".{tag}.cmp")
    proc = run([cli, "workspace", "export", "--format", fmt, path, "--file", local,
                "--profile", profile], check=False, dry_run=False)
    if proc.returncode != 0:
        return None
    try:
        with open(local, "rb") as f:
            return f.read()
    except OSError:
        return None


def content_differs(cli, src_profile, tgt_profile, src_path, tgt_path, obj, export_dir) -> bool:
    """True if the source and target copies of an object differ in content. The --changed-only
    fallback when there is no audit-table baseline: comparing modified_at across two workspaces
    is unreliable (a target's timestamp is its last WRITE time, not its content version), so
    compare actual bytes. On any export failure, assume they differ — re-migrating is safer
    than silently skipping a real change. Exports are read-only (local scratch only)."""
    src_b = _export_bytes(cli, src_profile, src_path, obj, export_dir, "csrc")
    tgt_b = _export_bytes(cli, tgt_profile, tgt_path, obj, export_dir, "ctgt")
    if src_b is None or tgt_b is None:
        return True
    return src_b != tgt_b


def migrate_new_only(cli, args, src, tgt, run_id, operator, source_host, target_host):
    """Import only the objects missing on the target; existing target objects are never
    overwritten or deleted. Notebooks go via DBC/SOURCE; non-notebook FILEs via --format
    RAW. walk() already drops FILEs when --notebooks-only is set. Returns (result, rows)."""
    src_profile, tgt_profile = args.source_profile, args.target_profile
    src_objs = walk(cli, src_profile, src, args)
    nnb = sum(1 for o in src_objs if o.get("object_type") == "NOTEBOOK")
    nfi = sum(1 for o in src_objs if o.get("object_type") == "FILE")

    tgt_existing = {o.get("path") for o in walk(cli, tgt_profile, tgt, args)}
    new_objs, skipped = [], 0
    for o in src_objs:
        tp = child_target_path(o.get("path", ""), src, tgt)
        if tp in tgt_existing:
            skipped += 1
        else:
            new_objs.append(o)
    log(f"only-new: source notebooks={nnb} files={nfi}  new={len(new_objs)}  "
        f"already-on-target={skipped} (left untouched)")

    status = "DRY-RUN" if args.dry_run else "OK"
    imported = 0
    for o in new_objs:
        sp = o.get("path", "")
        tp = child_target_path(sp, src, tgt)
        kind = "file" if o.get("object_type") == "FILE" else "notebook"
        if args.dry_run:
            log(f"would import NEW {kind}: {tp}")
            continue
        try:
            import_one_object(cli, src_profile, tgt_profile, sp, tp, o,
                              args.format, args.export_dir, False)
            imported += 1
        except RuntimeError as e:
            log(f"failed importing {sp}: {e}", level="WARN")
    if not args.dry_run:
        if imported != len(new_objs):
            status = "PARTIAL"
        log(f"only-new: imported {imported}/{len(new_objs)} new object(s); "
            f"{skipped} existing left untouched",
            level="INFO" if status == "OK" else "WARN")

    rows = []
    if not args.no_audit:
        tgt_index = {} if args.dry_run else index_by_path(walk(cli, tgt_profile, tgt, args))
        if new_objs:
            rows = capture_audit_rows(new_objs, tgt_index, src=src, tgt=tgt,
                                      status=status, fmt=args.format, run_id=run_id,
                                      operator=operator, source_host=source_host,
                                      target_host=target_host)
        else:
            rows = [synthetic_row(src, tgt, "NO-NEW", args.format, run_id,
                                  operator, source_host, target_host)]

    shown_new = len(new_objs) if args.dry_run else imported
    return (src, tgt, status, f"+{shown_new} new", f"{skipped} kept"), rows


def audit_baseline(cli, args, target_paths):
    """Last-migration baseline (source_modified_at, target_modified_at) per target_path,
    read from the audit table — the 'merge base' for --changed-only conflict detection.
    Best-effort: returns {} if audit is disabled or the table/warehouse is unreachable."""
    if args.no_audit or args.no_audit_table:
        return {}
    profile = args.audit_profile or args.target_profile
    paths = [p for p in target_paths if p]
    out = {}
    for i in range(0, len(paths), 200):
        inlist = ", ".join(sql_str(p) for p in paths[i:i + 200])
        stmt = (f"SELECT target_path, max_by(source_modified_at, _ingested_at) AS base_src, "
                f"max_by(target_modified_at, _ingested_at) AS base_tgt FROM {args.audit_table} "
                f"WHERE target_path IN ({inlist}) GROUP BY target_path")
        res = run_sql(cli, profile, args.warehouse_id, stmt, dry_run=False)
        if not res:
            continue
        for row in (res.get("result") or {}).get("data_array") or []:
            bs = int(row[1]) if row[1] not in (None, "") else 0
            bt = int(row[2]) if row[2] not in (None, "") else 0
            out[row[0]] = (bs, bt)
    return out


def _resolve_conflict(args, tp, state):
    """Decide a both-sides-changed notebook: 'source' (overwrite), 'target' (keep, record),
    or 'skip' (defer, re-nag next run). Honors --on-conflict + a sticky 'apply to all'."""
    mode = args.on_conflict
    if mode in ("source", "target", "skip"):
        return mode
    if state.get("all"):
        return state["all"]
    if not sys.stdin.isatty():
        log("conflict needs a decision but shell is non-interactive; keeping target "
            "(pass --on-conflict source/target/skip).", level="WARN")
        return "target"
    while True:
        ans = input(f"CONFLICT — changed on BOTH sides: {tp}\n"
                    f"  [s]ource overwrites target / [k]eep target / [x] skip for now "
                    f"(append 'a' to apply to all remaining, e.g. 'sa'): ").strip().lower()
        one = {"s": "source", "k": "target", "x": "skip"}
        if ans in one:
            return one[ans]
        if ans in ("sa", "ka", "xa"):
            state["all"] = {"sa": "source", "ka": "target", "xa": "skip"}[ans]
            return state["all"]


def migrate_changed_only(cli, args, src, tgt, run_id, operator, source_host, target_host):
    """Incremental sync: import only NEW or MODIFIED objects, skip unchanged ones — and flag
    CONFLICTS (changed on both source and target since the last migration).

    With an audit-table baseline (state captured at the last migration), an object is a
    conflict when BOTH its source and target modified_at are newer than that baseline.
    Without a baseline (first run, or audit off), timestamps across two workspaces can't be
    trusted, so changes are detected by CONTENT diff; since a content difference can't be
    attributed to one side, it is treated as a CONFLICT. Conflicts are resolved per
    --on-conflict (prompt/source/target/skip) — the default keeps the target, so
    --on-conflict source is needed to propagate source-only edits when there is no baseline.
    Returns (result, audit_rows)."""
    src_profile, tgt_profile = args.source_profile, args.target_profile
    src_objs = walk(cli, src_profile, src, args)
    nnb = sum(1 for o in src_objs if o.get("object_type") == "NOTEBOOK")
    nfi = sum(1 for o in src_objs if o.get("object_type") == "FILE")

    tgt_index = index_by_path(walk(cli, tgt_profile, tgt, args))
    existing_tps = [child_target_path(o.get("path", ""), src, tgt) for o in src_objs
                    if child_target_path(o.get("path", ""), src, tgt) in tgt_index]
    baseline = audit_baseline(cli, args, existing_tps)
    if existing_tps and not baseline:
        log(f"changed-only: no audit baseline — will content-compare {len(existing_tps)} "
            f"existing object(s), exporting BOTH the source and target copy of each "
            f"(~{2 * len(existing_tps)} exports this run). Without a baseline a difference "
            f"can't be attributed to source vs target, so it is treated as a CONFLICT and "
            f"resolved per --on-conflict={args.on_conflict} (default keeps the target — use "
            f"--on-conflict source to propagate source edits). Enable the audit Delta table "
            f"(--audit-table) for cheap, attributed incremental sync at scale.",
            level="WARN")

    new_objs, mod_objs, conflicts, unchanged = [], [], [], 0
    for o in src_objs:
        tp = child_target_path(o.get("path", ""), src, tgt)
        t = tgt_index.get(tp)
        if t is None:
            new_objs.append(o)
            continue
        cur_s, cur_t = (o.get("modified_at") or 0), (t.get("modified_at") or 0)
        base = baseline.get(tp)
        if base:
            src_edited, tgt_edited = cur_s > base[0], cur_t > base[1]
            # Some workspace FILE objects expose no modified_at, so a missing timestamp makes
            # `0 > base` always False and hides a real edit. When the SOURCE timestamp is
            # absent, decide src_edited by content instead.
            if not src_edited and not cur_s:
                src_edited = content_differs(cli, src_profile, tgt_profile,
                                             o.get("path", ""), tp, o, args.export_dir)
            # If the source changed but the TARGET timestamp is absent, we can't rule out a
            # concurrent target edit — escalate to the conflict path so --on-conflict decides
            # rather than silently overwriting the target.
            if src_edited and not tgt_edited and not cur_t:
                tgt_edited = True
            if src_edited and tgt_edited:
                conflicts.append(o)
            elif src_edited:
                mod_objs.append(o)
            else:
                unchanged += 1
        # No audit baseline: comparing modified_at across two workspaces is unreliable, so
        # diff the actual CONTENT. Without a baseline a difference can't be attributed to the
        # source or the target, so route it to the conflict path (governed by --on-conflict)
        # rather than blindly overwriting the target.
        elif content_differs(cli, src_profile, tgt_profile, o.get("path", ""), tp,
                             o, args.export_dir):
            conflicts.append(o)
        else:
            unchanged += 1

    note = "" if (baseline or args.no_audit or args.no_audit_table) else "  [no audit baseline]"
    log(f"changed-only: source notebooks={nnb} files={nfi}  new={len(new_objs)}  "
        f"modified={len(mod_objs)}  conflicts={len(conflicts)}  unchanged={unchanged}{note}")

    # Resolve conflicts -> source-overwrite / keep-target(record) / skip(re-nag next run).
    conflict_state, conflict_take, conflict_keep, conflict_skip = {}, [], [], []
    for o in conflicts:
        tp = child_target_path(o.get("path", ""), src, tgt)
        if args.dry_run:
            act = "would prompt" if args.on_conflict == "prompt" else f"would {args.on_conflict}"
            log(f"CONFLICT ({act}): {tp}", level="WARN")
            continue
        decision = _resolve_conflict(args, tp, conflict_state)
        if decision == "source":
            conflict_take.append(o); log(f"  conflict {tp}: take SOURCE (overwrite)")
        elif decision == "target":
            conflict_keep.append(o); log(f"  conflict {tp}: keep TARGET")
        else:
            conflict_skip.append(o); log(f"  conflict {tp}: SKIP (will re-flag next run)")

    to_migrate = ([("NEW", o) for o in new_objs]
                  + [("MODIFIED", o) for o in mod_objs]
                  + [("CONFLICT", o) for o in conflict_take])

    status = "DRY-RUN" if args.dry_run else "OK"
    imported = 0
    for state_lbl, o in to_migrate:
        sp = o.get("path", "")
        tp = child_target_path(sp, src, tgt)
        if args.dry_run:
            log(f"would migrate {state_lbl}: {tp}")
            continue
        try:
            import_one_object(cli, src_profile, tgt_profile, sp, tp, o, args.format,
                              args.export_dir, False,
                              overwrite=(state_lbl in ("MODIFIED", "CONFLICT")))
            imported += 1
        except RuntimeError as e:
            log(f"failed migrating {sp}: {e}", level="WARN")
    if not args.dry_run:
        if imported != len(to_migrate):
            status = "PARTIAL"
        log(f"changed-only: migrated {imported}/{len(to_migrate)} "
            f"({len(new_objs)} new + {len(mod_objs)} modified + {len(conflict_take)} conflict->source); "
            f"{unchanged} unchanged, {len(conflict_keep)} kept-target, {len(conflict_skip)} skipped",
            level="INFO" if status == "OK" else "WARN")

    rows = []
    if not args.no_audit:
        tgt_index2 = {} if args.dry_run else index_by_path(walk(cli, tgt_profile, tgt, args))
        migrated_objs = [o for _, o in to_migrate]
        if migrated_objs:
            rows = capture_audit_rows(migrated_objs, tgt_index2, src=src, tgt=tgt,
                                      status=status, fmt=args.format, run_id=run_id,
                                      operator=operator, source_host=source_host,
                                      target_host=target_host)
        # 'keep target' records a baseline so the decision sticks; 'skip' records nothing.
        if conflict_keep:
            rows += capture_audit_rows(conflict_keep, tgt_index2, src=src, tgt=tgt,
                                       status="CONFLICT-KEPT-TARGET", fmt=args.format, run_id=run_id,
                                       operator=operator, source_host=source_host,
                                       target_host=target_host)
        if not rows:
            rows = [synthetic_row(src, tgt, "NO-CHANGES", args.format, run_id,
                                  operator, source_host, target_host)]

    return (src, tgt, status,
            f"{len(new_objs)} new/{len(mod_objs)} mod/{len(conflicts)} confl",
            f"{unchanged} same"), rows


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Automate Databricks notebook CLI export/import + audit.")
    ap.add_argument("--paths", nargs="+", default=None,
                    help="Workspace path(s) to migrate (default: /Shared). Merged with --paths-file.")
    ap.add_argument("--paths-file", default=None,
                    help="File listing workspace paths to migrate (one per line; # comments allowed).")
    ap.add_argument("--source-profile", default=DEFAULT_SOURCE_PROFILE)
    ap.add_argument("--target-profile", default=DEFAULT_TARGET_PROFILE)
    ap.add_argument("--format", choices=["DBC", "SOURCE"], default="DBC",
                    help="DBC preserves cell outputs; SOURCE is editable on disk.")
    ap.add_argument("--target-prefix", default="",
                    help="Prepend to each source path on the target (default: 1:1 same path).")
    ap.add_argument("--export-dir", default=f"./ws-export-{datetime.now():%Y%m%d-%H%M%S}",
                    help="Local staging directory for exported artifacts.")
    ap.add_argument("--no-overwrite", action="store_true",
                    help="Full mode: do NOT pass --overwrite. NOTE: import/import-dir have no "
                         "skip-existing mode, so this ABORTS on the first object already on the "
                         "target (no additive copy). For additive, use --only-new. (CLI-only; the "
                         "app no longer exposes this.)")
    ap.add_argument("--only-new", action="store_true",
                    help="Migrate ONLY objects that don't already exist on the target; never "
                         "overwrite or delete existing target objects. Imports per-object "
                         "(overwrite/verify settings are ignored). Notebooks via DBC/SOURCE, files "
                         "via RAW; pass --notebooks-only to skip files.")
    ap.add_argument("--changed-only", action="store_true",
                    help="Incremental sync: migrate ONLY new or modified objects (by modified_at "
                         "vs the target copy); skip unchanged ones. New are added, modified overwrite. "
                         "Per-object (verify ignored). Notebooks via DBC/SOURCE, files via RAW; "
                         "pass --notebooks-only to skip files.")
    ap.add_argument("--on-conflict", choices=["prompt", "source", "target", "skip"], default="prompt",
                    help="In --changed-only, when a notebook changed on BOTH source and target since "
                         "the last migration (detected via the audit-table baseline): prompt the user "
                         "(default), always take source, always keep target, or skip. Non-interactive "
                         "+ prompt falls back to keep-target.")
    ap.add_argument("--skip-repos", action=argparse.BooleanOptionalAction, default=True,
                    help="Skip Git folders (Repos) when enumerating the source. ON by default — "
                         "a Repo should be re-cloned from Git on the target, not copied as loose "
                         "workspace objects. Use --no-skip-repos to walk into them.")
    ap.add_argument("--notebooks-only", action="store_true",
                    help="Enumerate NOTEBOOK objects only; ignore workspace FILE objects "
                         "(.py/.json/.whl/images/...). Off by default (files are included).")
    ap.add_argument("--no-verify", action="store_true", help="Skip the post-migration count check.")
    ap.add_argument("--allow-root-overwrite", action="store_true",
                    help="Permit DBC overwrite (delete-then-import) on top-level roots "
                         "(/Shared, /Users, /Repos, /). Off by default to prevent accidental wipes.")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without executing.")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="Skip the pre-flight confirmation prompt (for automation).")
    ap.add_argument("--databricks-bin", default="databricks", help="Path to the databricks CLI.")
    # --- audit flags ---
    ap.add_argument("--no-audit", action="store_true", help="Disable all audit recording/publishing.")
    ap.add_argument("--no-audit-local", action="store_true", help="Skip local manifest files.")
    ap.add_argument("--no-audit-volume", action="store_true", help="Skip the UC Volume copy.")
    ap.add_argument("--no-audit-table", action="store_true", help="Skip the UC Delta table insert.")
    ap.add_argument("--audit-dir", default="./audit-logs",
                    help="Local directory for audit manifests (CSV/JSON + cumulative JSONL).")
    ap.add_argument("--audit-table", default=DEFAULT_AUDIT_TABLE,
                    help="Fully-qualified UC table for the audit sink.")
    ap.add_argument("--audit-volume", default=DEFAULT_AUDIT_VOLUME,
                    help="UC Volume folder (dbfs:/Volumes/...) for audit file copies.")
    ap.add_argument("--warehouse-id", default=DEFAULT_WAREHOUSE_ID,
                    help="SQL warehouse id for the audit-table sink (serverless; auto-starts).")
    ap.add_argument("--audit-profile", default=None,
                    help="Profile for UC sinks (table+volume). Default: --target-profile.")
    ap.add_argument("--show-audit", nargs="?", const=SHOW_AUDIT_ALL, default=None, metavar="RUN_ID",
                    help="Show the audit table (a specific RUN_ID, or recent runs if omitted) "
                         "and exit — no migration.")
    args = ap.parse_args()

    cli = args.databricks_bin

    if args.only_new and args.changed_only:
        log("--only-new and --changed-only are mutually exclusive (changed-only already includes new).",
            level="ERR")
        return 2

    # --show-audit: query the audit table and exit (no migration).
    if args.show_audit is not None:
        return show_audit(args, cli)

    # Resolve paths from --paths and/or --paths-file (default /Shared if neither given).
    paths = list(args.paths) if args.paths else []
    if args.paths_file:
        try:
            paths += read_paths_file(args.paths_file)
        except OSError as e:
            log(f"cannot read --paths-file '{args.paths_file}': {e}", level="ERR")
            return 2
    if not paths:
        paths = ["/Shared"]

    overwrite = not args.no_overwrite
    audit_enabled = not args.no_audit
    run_id = new_run_id()
    os.makedirs(args.export_dir, exist_ok=True) if not args.dry_run else None

    log("=" * 64)
    log(f"Databricks notebook migration (Method 1: CLI {args.format})")
    log(f"run id         : {run_id}")
    log(f"source profile : {args.source_profile}")
    log(f"target profile : {args.target_profile}")
    log(f"paths          : {', '.join(paths)}")
    log(f"target mapping : {'1:1 (same path)' if not args.target_prefix else args.target_prefix + '<path>'}")
    log(f"export dir     : {args.export_dir}")
    log(f"overwrite      : {overwrite}   dry-run: {args.dry_run}")
    if args.only_new or args.changed_only:
        log(f"scope          : repos={'skipped' if args.skip_repos else 'included'}, "
            f"files={'excluded' if args.notebooks_only else 'included'}")
    else:
        log(f"scope          : full {args.format} export copies the WHOLE folder "
            f"(--skip-repos/--notebooks-only do NOT apply here — use --only-new/--changed-only to filter)")
    if args.only_new:
        log("mode           : only-new (import notebooks missing on target; never overwrite/delete)")
    if args.changed_only:
        log("mode           : changed-only (import new + modified; skip unchanged; "
            f"on-conflict={args.on_conflict})")
    if audit_enabled:
        sinks = [n for n, off in (("local", args.no_audit_local), ("volume", args.no_audit_volume),
                                  ("table", args.no_audit_table)) if not off] or ["(none)"]
        log(f"audit sinks    : {', '.join(sinks)}")
    else:
        log("audit sinks    : disabled (--no-audit)")
    log("=" * 64)

    # Connectivity check (also captures operator + hosts for the audit).
    operator = "?"
    for label, prof in (("source", args.source_profile), ("target", args.target_profile)):
        proc = run([cli, "current-user", "me", "--output", "json", "--profile", prof], check=False)
        if proc.returncode != 0:
            log(f"Cannot authenticate {label} profile '{prof}'. Run: "
                f"databricks auth login --profile {prof}", level="ERR")
            return 2
        who = json.loads(proc.stdout).get("userName", "?") if proc.stdout.strip() else "?"
        log(f"{label} '{prof}' OK as {who}")
        if label == "target":
            operator = who
    source_host = profile_host(cli, args.source_profile) if audit_enabled else ""
    target_host = profile_host(cli, args.target_profile) if audit_enabled else ""

    # Pre-flight confirmation (skipped for --dry-run and --yes).
    if not args.dry_run and not args.yes:
        log("-" * 64)
        ow = "n/a (only-new)" if args.only_new else overwrite
        log(f"About to migrate {len(paths)} path(s): {args.source_profile} -> {args.target_profile} "
            f"(format={args.format}, overwrite={ow}, audit={'on' if audit_enabled else 'off'}).")
        if not confirm_or_abort("Proceed? [y/N] "):
            log("aborted — no changes made.")
            return 0

    results = []
    all_rows: list[dict] = []
    t0 = time.time()
    for src in paths:
        tgt = target_for(src, args.target_prefix)
        log("-" * 64)
        mode_tag = "   [only-new]" if args.only_new else ("   [changed-only]" if args.changed_only else "")
        log(f"MIGRATE  {src}  ->  {tgt}{mode_tag}")
        if not args.dry_run and not ws_exists(cli, args.source_profile, src):
            log(f"source path not found, skipping: {src}", level="WARN")
            results.append((src, tgt, "SKIPPED", None, None))
            if audit_enabled and not args.dry_run:
                all_rows.append(synthetic_row(src, tgt, "SKIPPED", args.format, run_id,
                                              operator, source_host, target_host))
            continue

        # only-new / changed-only: per-notebook import of a selected subset.
        if args.only_new or args.changed_only:
            fn = migrate_new_only if args.only_new else migrate_changed_only
            result, rows = fn(cli, args, src, tgt, run_id,
                              operator, source_host, target_host)
            results.append(result)
            if audit_enabled:
                all_rows.extend(rows)
            continue
        try:
            migrate_one(cli, args.source_profile, args.target_profile, src, tgt,
                        args.format, args.export_dir, overwrite, args.dry_run,
                        allow_root=args.allow_root_overwrite)
        except RuntimeError as e:
            log(str(e), level="ERR")
            results.append((src, tgt, "FAILED", None, None))
            if audit_enabled and not args.dry_run:
                all_rows.append(synthetic_row(src, tgt, "FAILED", args.format, run_id,
                                              operator, source_host, target_host))
            continue

        status, sc, tc = "DONE", None, None
        src_objs, tgt_objs = [], []
        if not args.no_verify and not args.dry_run:
            # Full mode copies the WHOLE folder (Repos flattened to plain folders, files
            # included), so verify UNFILTERED on both sides. Applying skip-repos here hides
            # a Repo on the SOURCE (a REPO object) but not on the TARGET (where it landed as
            # a plain folder), which would flag a false MISMATCH.
            src_objs = ws_walk(cli, args.source_profile, src,
                               skip_repos=False, notebooks_only=False)
            tgt_objs = ws_walk(cli, args.target_profile, tgt,
                               skip_repos=False, notebooks_only=False)
            sc, tc = len(src_objs), len(tgt_objs)
            status = "OK" if sc == tc else "MISMATCH"
            log(f"verify: source={sc} target={tc} -> {status}",
                level="INFO" if status == "OK" else "WARN")
        if args.dry_run:
            # Richer dry-run: enumerate the source (read-only) to show real scope.
            # NOTE: only Full mode reaches here (only-new/changed-only return earlier).
            # Full mode copies the WHOLE folder, so enumerate UNFILTERED — the count must
            # reflect what actually gets copied (Repos flattened to plain folders on the
            # target, files included), and it lines up with the post-copy verify counts.
            src_objs = ws_walk(cli, args.source_profile, src,
                               skip_repos=False, notebooks_only=False)
            nnb = sum(1 for o in src_objs if o.get("object_type") == "NOTEBOOK")
            nfi = sum(1 for o in src_objs if o.get("object_type") == "FILE")
            scope = f"{nnb} notebook(s)" + (f" + {nfi} file(s)" if nfi else "")
            log(f"would migrate {scope} from {src} (Full mode copies the WHOLE folder — "
                f"Git/Repo folders flattened to plain folders, files included)")
            if args.skip_repos or args.notebooks_only:
                log("note: Skip-repos/Notebooks-only do NOT apply in Full mode; the count "
                    "above already includes Repo contents and files. Use --only-new/"
                    "--changed-only to actually filter.", level="WARN")
        results.append((src, tgt, status, sc, tc))

        # --- AUDIT capture (reuses the walks above; populated for dry-run too, as a preview) ---
        if audit_enabled:
            if not src_objs:
                src_objs = ws_walk(cli, args.source_profile, src,
                                   skip_repos=False, notebooks_only=False)
            tgt_index = {} if args.dry_run else index_by_path(
                tgt_objs if tgt_objs else ws_walk(cli, args.target_profile, tgt,
                                                  skip_repos=False, notebooks_only=False))
            all_rows.extend(capture_audit_rows(
                src_objs, tgt_index, src=src, tgt=tgt, status=status, fmt=args.format,
                run_id=run_id, operator=operator, source_host=source_host, target_host=target_host))

    # Audit (best-effort: never aborts the migration / changes the exit code)
    if audit_enabled:
        try:
            write_audit(args, cli, run_id, all_rows)
        except Exception as e:  # noqa: BLE001 - audit must not break migration
            log(f"audit failed (non-fatal): {e}", level="WARN")

    # Summary
    log("=" * 64)
    log(f"SUMMARY  ({time.time() - t0:.1f}s)")
    ok = True
    for src, tgt, status, sc, tc in results:
        counts = f"  [{sc} -> {tc}]" if sc is not None else ""
        log(f"  {status:9} {src} -> {tgt}{counts}")
        if status in ("FAILED", "MISMATCH", "PARTIAL"):
            ok = False
    log("=" * 64)
    if args.format == "SOURCE":
        log("Reminder: SOURCE export does not preserve cell outputs; rewrite s3:// -> gs:// "
            "in the export dir before re-importing if needed.")
    log("Note: CLI migration is stateless — re-runs overwrite, and notebooks deleted at "
        "source are NOT removed on the target. Use DABs/Terraform for incremental sync.")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("interrupted", level="ERR")
        sys.exit(130)
