# `migrate_notebooks_cli.py` — Usage Guide

Automates **Databricks notebook migration (Method 1: CLI export/import)** with a per-run **audit trail**. It drives the `databricks` CLI under the hood, so it reuses your existing CLI auth profiles (OAuth U2M or PAT).

> **Scope:** notebooks only. It does **not** migrate jobs, pipelines, clusters, ACLs, or secrets — use DABs or the Terraform exporter for those (see `Migration_Methods_Guide.md`).

---

## 1. Prerequisites

```bash
# Databricks CLI on PATH
databricks --version

# Authenticate BOTH workspaces once (OAuth U2M). Profile names are your choice.
databricks auth login --host https://fevm-classic-stable-oo7hxl.cloud.databricks.com --profile aws-prod
databricks auth login --host https://8259554521567186.6.gcp.databricks.com           --profile gcp-prod

# Sanity check
databricks current-user me -p aws-prod
databricks current-user me -p gcp-prod
```
Python 3.8+ (standard library only — no `pip install` needed).

---

## 2. Quick start

```bash
# Migrate one folder AWS -> GCP (DBC, verify, audit to all 3 sinks)
python3 migrate_notebooks_cli.py --paths /Shared/unilever-retail-demo

# Always preview first on anything unfamiliar
python3 migrate_notebooks_cli.py --paths /Shared --dry-run
```

---

## 3. What it does (per run)

1. **Connectivity check** — authenticates the source and target profiles (fails fast with a fix hint).
2. **Pre-flight confirm** — prints the plan and asks **Proceed? [y/N]** (skipped with `--dry-run` or `--yes`; auto-aborts in a non-interactive shell unless `--yes`).
3. **Per path:** export from source → import into target → (optional) **verify** notebook counts match.
4. **Audit** — writes one record per notebook to the enabled sinks (best-effort; never aborts the migration).
5. **Summary** — per-path status and an overall exit code.

```
export (source)  ->  import (target)  ->  verify counts  ->  audit (local + volume + table)
```

---

## 4. Options reference

| Flag | Default | Description |
|------|---------|-------------|
| `--paths P [P ...]` | `/Shared` | One or more **workspace paths** to migrate (folders or single notebooks). Merged with `--paths-file`. |
| `--paths-file FILE` | — | File of workspace paths (one per line; blank lines and `#` comments ignored). Merged with `--paths`. |
| `--source-profile` | `aws-prod` | CLI profile for the **source** workspace. |
| `--target-profile` | `gcp-prod` | CLI profile for the **target** workspace. |
| `--format {DBC,SOURCE}` | `DBC` | `DBC` preserves cell outputs (binary archive). `SOURCE` writes editable `.py/.sql/...` files (no outputs; lets you rewrite paths on disk). |
| `--target-prefix` | `""` (1:1) | Prepend to each source path on the target. Empty = same path. e.g. `--target-prefix /Shared/_migrated` mirrors the tree under that prefix. |
| `--export-dir` | `./ws-export-<timestamp>` | Local staging directory for exported artifacts. |
| `--no-overwrite` | overwrite **on** | Do **not** overwrite existing objects on the target. |
| `--only-new` | off | **Additive mode.** Import only notebooks that don't already exist on the target (matched by mapped path); existing target notebooks are **never overwritten or deleted**. Imports per-notebook, so it's notebook-granular (skips `FILE` objects). Overwrite/verify settings are ignored. |
| `--skip-repos` / `--no-skip-repos` | **skip on** | Skip Git folders (**Repos**) when enumerating the source. **On by default** — a Repo should be re-cloned from Git on the target, not copied as hundreds of loose workspace objects. Pass `--no-skip-repos` to walk into them. |
| `--notebooks-only` | off | Enumerate `NOTEBOOK` objects only; ignore workspace `FILE` objects (`.py`/`.json`/`.whl`/images/…). Off by default (files are included). |
| `--no-verify` | verify **on** | Skip the post-migration source-vs-target count check (status becomes `DONE` instead of `OK`/`MISMATCH`). |
| `--allow-root-overwrite` | off | Permit DBC overwrite (delete-then-import) on a **top-level root** (`/Shared`, `/Users`, `/Repos`, `/`). Off by default — a root migration is otherwise **refused** to prevent wiping the whole target tree. |
| `--dry-run` | off | Print every action without executing. **No** files, network writes, or SQL. Enumerates the source (read-only) and reports **"would migrate N notebook(s)"** per path. |
| `--yes`, `-y` | off | Skip the pre-flight confirmation prompt (for automation/CI). |
| `--databricks-bin` | `databricks` | Path to the `databricks` CLI binary. |
| **Audit** | | |
| `--no-audit` | audit **on** | Master switch — disable all audit capture/publishing. |
| `--no-audit-local` | local **on** | Skip the local manifest files. |
| `--no-audit-volume` | volume **on** | Skip the UC Volume copy. |
| `--no-audit-table` | table **on** | Skip the UC Delta table insert. |
| `--audit-dir` | `./audit-logs` | Local directory for the CSV/JSON manifests + cumulative JSONL. |
| `--audit-table` | `gcp_ws.unilever_migration.migration_audit` | Fully-qualified UC table for the audit sink. |
| `--audit-volume` | `dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit` | UC Volume folder for audit file copies. |
| `--warehouse-id` | `25006e8fd0d7afac` | SQL warehouse id used to write the audit table (serverless; auto-starts). |
| `--audit-profile` | = `--target-profile` | Profile for the UC sinks (table + volume), since they live in the target cloud. |
| `--show-audit [RUN_ID]` | — | **Mode:** query the audit table and exit (no migration). With a `RUN_ID`, lists that run's notebooks; with no value, lists the last 20 runs. |
| `-h`, `--help` | — | Show the built-in help and exit. |

---

## 5. Usage examples

```bash
# 1) Default: DBC, AWS(aws-prod) -> GCP(gcp-prod), same path, verify, full audit
python3 migrate_notebooks_cli.py --paths /Shared/unilever-retail-demo

# 2) Several trees at once
python3 migrate_notebooks_cli.py --paths /Shared/etl /Shared/ml /Users/me@x.com

# 3) Dry run — preview every command, no side effects
python3 migrate_notebooks_cli.py --paths /Shared --dry-run

# 4) SOURCE format into a sandbox prefix (e.g. to rewrite s3:// -> gs:// before re-import)
python3 migrate_notebooks_cli.py --paths /Shared/etl --format SOURCE --target-prefix /Shared/_migrated

# 5) Different workspaces / profiles
python3 migrate_notebooks_cli.py --source-profile prod-aws --target-profile prod-gcp --paths /Shared

# 6) Local audit only (no UC volume or table)
python3 migrate_notebooks_cli.py --paths /Shared/etl --no-audit-volume --no-audit-table

# 7) Additive: import only notebooks missing on the target; never touch existing ones
python3 migrate_notebooks_cli.py --paths /Users/me@x.com/folder1 --only-new

# 7) Audit to a custom table / volume / warehouse
python3 migrate_notebooks_cli.py --paths /Shared/etl \
  --audit-table main.migrations.notebook_audit \
  --audit-volume dbfs:/Volumes/main/migrations/audit \
  --warehouse-id 0123456789abcdef

# 8) Migrate with no audit at all, and don't overwrite existing targets
python3 migrate_notebooks_cli.py --paths /Shared/etl --no-audit --no-overwrite

# 9) Custom staging dir + explicit CLI path
python3 migrate_notebooks_cli.py --paths /Shared --export-dir /tmp/ws-export --databricks-bin /opt/homebrew/bin/databricks

# 10) Migrate a curated list of paths from a file (one per line; # comments ok)
python3 migrate_notebooks_cli.py --paths-file folders.txt --yes

# 11) Non-interactive / CI run — skip the confirmation prompt
python3 migrate_notebooks_cli.py --paths /Shared/etl --yes

# 12) See what migrated (no migration): recent runs, or one run's notebooks
python3 migrate_notebooks_cli.py --show-audit
python3 migrate_notebooks_cli.py --show-audit 20260620T193400Z-2acb4959
```

---

## 6. The audit trail

When audit is enabled (default), each run stamps a `run_id` (`<UTC-timestamp>-<uuid8>`) and writes **one row per notebook** to the enabled sinks:

| Sink | Where (default) | Who can read it |
|------|-----------------|-----------------|
| **Local** | `./audit-logs/migration_audit_<run_id>.csv` + `.json` + cumulative `migration_audit_all.jsonl` | operator / commit to git |
| **UC Volume** | `dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit/` (the CSV + JSON) | anyone with volume access |
| **UC Delta table** | `gcp_ws.unilever_migration.migration_audit` | **anyone, via SQL** |

**Record fields:** `run_id, migrated_at, source_path, target_path, notebook_name, language, source_object_id, source_modified_at, target_object_id, target_modified_at, status, format, operator, source_host, target_host`
(`migrated_at` is ISO-8601 UTC; `*_modified_at` are Unix-ms straight from the workspace objects.)

**Query "which notebook migrated when":**
```sql
SELECT migrated_at, notebook_name, status, operator
FROM gcp_ws.unilever_migration.migration_audit
WHERE run_id = '<run_id>'
ORDER BY migrated_at;
```

Audit is **best-effort**: if a sink fails (e.g. a bad warehouse), it logs a `WARN` and the migration still completes with its normal exit code. Skipped/failed paths are still recorded (one synthetic row each), so the audit is a complete record of intent — not just successes.

---

## 7. Output & artifacts

- **Console log** — timestamped lines (`HH:MM:SS [LEVEL] msg`): connectivity, each CLI command (`[CMD]`), verify result, an `AUDIT` block, and a final `SUMMARY`.
- **Local staging** — `./ws-export-<timestamp>/` holds the exported `.dbc` archives or SOURCE trees.
- **Audit files** — under `--audit-dir` (default `./audit-logs/`).

**Status values** (per path / in the audit): `OK` (verified match), `MISMATCH` (counts differ), `DONE` (migrated, verify skipped), `SKIPPED` (source path not found), `FAILED` (export/import error).

---

## 8. Exit codes

| Code | Meaning |
|------|---------|
| `0` | All paths succeeded (`OK`/`DONE`/`SKIPPED`). |
| `1` | At least one path was `FAILED` or `MISMATCH`. |
| `2` | Authentication failed for a profile (run `databricks auth login`). |
| `130` | Interrupted (Ctrl-C). |

---

## 9. Behavior & gotchas

- **Idempotent DBC re-runs** — DBC *folder* import does not support `--overwrite`, so when overwrite is on (default) the tool **deletes the target then imports** fresh. Use `--no-overwrite` to keep existing targets.
- **Root & home-dir guard** — because of the delete-then-import above, migrating a **top-level root** (`/Shared`, `/Users`, `/Repos`, `/`) **or a user/group home directory** (`/Users/<email>`, `/Repos/<name>`) with DBC + overwrite is **refused**. For a root it would wipe the entire tree; for a home directory the recursive delete can't even succeed (home dirs aren't deletable), so DBC import then fails with a confusing "already exists" after the contents were already removed. Use `--format SOURCE` (merges file-by-file, no delete), `--only-new`/`--changed-only` (per-notebook import), or migrate specific subfolders. `--allow-root-overwrite` forces past the guard (rarely what you want).
- **Full DBC/SOURCE copies the WHOLE folder** — `--skip-repos` and `--notebooks-only` only constrain the **per-notebook modes** (`--only-new`/`--changed-only`) and the preview/verify counts; they do **not** filter what a full-folder DBC/SOURCE export moves. To migrate notebooks while skipping a Repo, use `--changed-only`/`--only-new` or pick specific subfolders.
- **Stateless migration** — re-runs overwrite; notebooks **deleted at the source are NOT removed** on the target (no deletion propagation). For incremental sync with pruning, use **DABs** (`bundle deploy`) or **Git Folders** — see `Migration_Methods_Guide.md`.
- **SOURCE drops cell outputs** — use `DBC` if you need outputs preserved; use `SOURCE` if you need to edit paths (`s3://` → `gs://`) before importing.
- **Volume folder auto-created** — the tool runs `fs mkdir` on the audit volume path before copying.
- **Git folders (Repos) are skipped by default** — counting/migrating a Repo's contents as loose workspace objects is almost never right (you'd re-clone it from Git on the target). Use `--no-skip-repos` to include them. This is also why a `/Users/...` home dir that *looks* like "a few notebooks" can report hundreds of objects — most live inside a cloned Repo.
- **`FILE` objects are included unless `--notebooks-only`** — the dry-run preview reports notebooks and files separately so the scope is clear.
- **Path rewrites are not automatic** — this method lifts notebooks as-is; rewrite AWS storage paths (`s3://`) separately (or use DABs, which handles them via variables).

---

## Appendix — `--help`

```
usage: migrate_notebooks_cli.py [-h] [--paths PATHS [PATHS ...]]
                                [--source-profile SOURCE_PROFILE]
                                [--target-profile TARGET_PROFILE]
                                [--format {DBC,SOURCE}]
                                [--target-prefix TARGET_PREFIX]
                                [--export-dir EXPORT_DIR] [--no-overwrite]
                                [--no-verify] [--dry-run]
                                [--databricks-bin DATABRICKS_BIN] [--no-audit]
                                [--no-audit-local] [--no-audit-volume]
                                [--no-audit-table] [--audit-dir AUDIT_DIR]
                                [--audit-table AUDIT_TABLE]
                                [--audit-volume AUDIT_VOLUME]
                                [--warehouse-id WAREHOUSE_ID]
                                [--audit-profile AUDIT_PROFILE]
```
Run `python3 migrate_notebooks_cli.py --help` for the full annotated list.
