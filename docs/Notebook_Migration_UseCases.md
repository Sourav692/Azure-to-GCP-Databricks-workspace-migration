# `migrate_notebooks_cli.py` — Migration Use Cases & Flag Guide

A practical, scenario-first guide to **`migrate_notebooks_cli.py`** (Method 1: CLI export/import + audit). Pick the row that matches what you're trying to do, run the command, done.

- **Source (AWS):** profile `aws-prod` → `https://fevm-classic-stable-oo7hxl.cloud.databricks.com`
- **Target (GCP):** profile `gcp-prod` → `https://8259554521567186.6.gcp.databricks.com`
- **Scope:** notebooks only — does **not** move jobs, pipelines, clusters, ACLs, or secrets (use `migrate_jobs_dab.py` / DABs / Terraform for those).

> Defaults: `--format DBC`, overwrite **on**, audit **on** (local + UC volume + UC table), 1:1 path mapping, `aws-prod` → `gcp-prod`.

---

## The mental model (4 behaviors)

Almost every use case is just a combination of **format** and **a mode flag**. Understand these behaviors and the table below is obvious:

| Behavior | How to get it | Existing target notebooks | New source notebooks | Notebooks deleted at source |
|----------|---------------|---------------------------|----------------------|-----------------------------|
| **Full replace** | `--format DBC` (default) | Overwritten (folder wiped & re-imported) | Added | **Removed** from target |
| **Update + keep** | `--format SOURCE` | Overwritten in place (file-by-file) | Added | **Kept** on target |
| **Additive only** | `--only-new` | **Untouched** (never overwritten) | Added | **Kept** on target |
| **Incremental sync** | `--changed-only` | Overwritten **only if modified** (by `modified_at`) | Added | **Kept** on target |

Everything else (`--target-prefix`, `--dry-run`, `--no-audit`, …) is orthogonal and can be combined with any of the above.

---

## Use-case → command table

Replace `<PATH>` with your workspace path, e.g. `/Shared/etl` or `/Users/me@x.com/folder1`.

| # | Use case | Required flags | Command |
|---|----------|----------------|---------|
| 1 | **Fresh migration** — target is empty, first-time copy | *(none — defaults)* | `python3 migrate_notebooks_cli.py --paths <PATH>` |
| 2 | **Full re-sync / mirror source exactly** — push updates AND reflect source deletions | *(none — DBC default)* | `python3 migrate_notebooks_cli.py --paths <PATH>` |
| 3 | **Notebook deleted at source, but KEEP it on target** (still update the others) | `--format SOURCE` | `python3 migrate_notebooks_cli.py --paths <PATH> --format SOURCE` |
| 4 | **Only copy newly-added notebooks** — never touch what's already on target | `--only-new` | `python3 migrate_notebooks_cli.py --paths <PATH> --only-new` |
| 5 | **Incremental sync — migrate only NEW + MODIFIED notebooks**, skip unchanged | `--changed-only` | `python3 migrate_notebooks_cli.py --paths <PATH> --changed-only` |
| 6 | **Preserve cell outputs** (binary archive) | `--format DBC` (default) | `python3 migrate_notebooks_cli.py --paths <PATH> --format DBC` |
| 7 | **Editable copy to rewrite `s3://` → `gs://`** before importing | `--format SOURCE` `--target-prefix` | `python3 migrate_notebooks_cli.py --paths <PATH> --format SOURCE --target-prefix /Shared/_staging` |
| 8 | **Stage into a sandbox** without touching the real target path | `--target-prefix` | `python3 migrate_notebooks_cli.py --paths <PATH> --target-prefix /Shared/_migrated` |
| 9 | **Preview only** — no exports, writes, or SQL | `--dry-run` | `python3 migrate_notebooks_cli.py --paths <PATH> --dry-run` |
| 10 | **Migrate several trees at once** | `--paths` (multi) | `python3 migrate_notebooks_cli.py --paths /Shared/a /Shared/b /Users/me@x.com/c` |
| 11 | **Migrate a long list of paths from a file** | `--paths-file` | `python3 migrate_notebooks_cli.py --paths-file paths.txt` |
| 12 | **Migrate an entire top-level root** (`/Shared`, `/Users`, `/Repos`) with DBC overwrite | `--allow-root-overwrite` | `python3 migrate_notebooks_cli.py --paths /Shared --allow-root-overwrite` |
| 13 | **Add new only, but don't overwrite existing** (folder-level, keeps outputs) | `--no-overwrite` | `python3 migrate_notebooks_cli.py --paths <PATH> --no-overwrite` |
| 14 | **Unattended / CI run** — skip the confirmation prompt | `--yes` | `python3 migrate_notebooks_cli.py --paths <PATH> --yes` |
| 15 | **Migrate without writing any audit** | `--no-audit` | `python3 migrate_notebooks_cli.py --paths <PATH> --no-audit` |
| 16 | **Migrate but only keep a local audit** (no UC volume/table) | `--no-audit-volume` `--no-audit-table` | `python3 migrate_notebooks_cli.py --paths <PATH> --no-audit-volume --no-audit-table` |
| 17 | **Skip the source-vs-target count check** (silences expected MISMATCH in additive runs) | `--no-verify` | `python3 migrate_notebooks_cli.py --paths <PATH> --format SOURCE --no-verify` |
| 18 | **See what was migrated before** — query the audit table, no migration | `--show-audit` | `python3 migrate_notebooks_cli.py --show-audit` (or `--show-audit <RUN_ID>`) |

> **Tip:** always pair an unfamiliar run with `--dry-run` first (use case #9). It enumerates the real source scope read-only and prints exactly what *would* happen.

---

## Re-running after the initial migration — which mode?

After the first migration, on later runs you usually want to move **only what changed**. Pick by intent:

| On the next run you want to… | Use | New notebooks | Edited notebooks | Untouched notebooks |
|------------------------------|-----|:-------------:|:----------------:|:-------------------:|
| Move **new + edited**, skip the rest (typical incremental) | `--changed-only` | ✅ added | ✅ overwritten | ⏭️ skipped |
| Move **only brand-new**, never re-touch existing | `--only-new` | ✅ added | ⏭️ skipped | ⏭️ skipped |
| Re-push **everything** (mirror, incl. deletions) | *(DBC default)* | ✅ added | ✅ overwritten | ♻️ re-imported |

**Example:** initial run migrated 3 notebooks. Then on source you edited 1 and added 1. A re-run with **`--changed-only`** migrates exactly those 2 (1 modified + 1 new) and skips the 3 unchanged — verified behavior.

> `--changed-only` detects edits by comparing each source notebook's `modified_at` against the target copy's. On import the target's `modified_at` becomes ~now, so an *un*edited notebook reads as "not newer" next run and is skipped; a later source edit reads as newer and re-syncs.

---

## Conflict handling — changed on BOTH sides (`--on-conflict`)

Sometimes a notebook was edited on **both** the source **and** the target since the last migration. Blindly overwriting would silently lose the target-side change. `--changed-only` detects this as a **CONFLICT** and lets you decide.

How it's detected: the audit table records each notebook's `source_modified_at` and `target_modified_at` at migration time — that's the **merge base**. On the next run, if *both* the current source and current target are newer than that baseline, it's a conflict. (No baseline yet — first migration or audit disabled — falls back to a plain source-vs-target compare, no conflict detection.)

| `--on-conflict` | What happens on a both-sides change |
|-----------------|-------------------------------------|
| `prompt` (default) | Ask per notebook: `[s]ource overwrites / [k]eep target / [x]skip` (append `a` → apply to all remaining, e.g. `sa`). Non-interactive shell → keeps target. |
| `source` | Always overwrite the target with the source version. |
| `target` | Always keep the target version (records a baseline so the decision **sticks** — not re-flagged next run). |
| `skip` | Leave it for now; **re-flagged** on the next run until resolved. |

```bash
# Interactive: decide each conflict as it comes up
python3 migrate_notebooks_cli.py --paths <PATH> --changed-only

# Automation: source always wins / target always wins
python3 migrate_notebooks_cli.py --paths <PATH> --changed-only --on-conflict source --yes
python3 migrate_notebooks_cli.py --paths <PATH> --changed-only --on-conflict target --yes
```

Non-conflicting notebooks in the same run still migrate normally (new added, source-only edits overwritten). Requires the audit table (the default sink) to be enabled so the baseline exists.

---

## "Deleted at source" — which mode keeps it?

| You want… | Use | Existing notebooks updated? | Deleted-at-source notebook |
|-----------|-----|-----------------------------|----------------------------|
| Target to **mirror** source (deletions propagate) | `--format DBC` (default) | ✅ yes | ❌ removed from target |
| Keep deleted one **and** refresh the rest | `--format SOURCE` | ✅ yes | ✅ kept |
| Keep deleted one, refresh only changed | `--changed-only` | ✅ if modified | ✅ kept |
| Keep everything as-is, **only add brand-new** | `--only-new` | ❌ no (untouched) | ✅ kept |

None of the per-notebook modes (`--only-new`, `--changed-only`) ever delete from the target — only full DBC re-runs propagate deletions.

---

## Flag reference (quick)

| Flag | Default | What it does |
|------|---------|--------------|
| `--paths P [P …]` | `/Shared` | Workspace path(s) to migrate. |
| `--paths-file FILE` | — | File of paths, one per line (`#` comments allowed). |
| `--source-profile` | `aws-prod` | CLI profile for the source workspace. |
| `--target-profile` | `gcp-prod` | CLI profile for the target workspace. |
| `--format {DBC,SOURCE}` | `DBC` | `DBC` = preserves outputs, full-replace on re-run. `SOURCE` = editable files, no deletion prune. |
| `--only-new` | off | Additive: import only notebooks missing on target; never overwrite/delete existing. |
| `--changed-only` | off | Incremental: import only new + modified notebooks (by `modified_at`); skip unchanged. New added, modified overwritten. Never deletes. Per-notebook; skips FILE objects; mutually exclusive with `--only-new`. |
| `--on-conflict {prompt,source,target,skip}` | `prompt` | In `--changed-only`, when a notebook changed on **both** sides since last migration (audit-table baseline): prompt, always take source, always keep target, or skip. Non-interactive + prompt → keep target. |
| `--target-prefix` | `""` (1:1) | Prepend to each source path on the target (mirror under a sandbox). |
| `--no-overwrite` | overwrite on | Don't overwrite existing objects on the target. |
| `--no-verify` | verify on | Skip the post-migration source-vs-target count check. |
| `--allow-root-overwrite` | off | Permit DBC delete-then-import on a top-level root (`/`, `/Shared`, `/Users`, `/Repos`). |
| `--dry-run` | off | Print actions without executing (no files/network/SQL). |
| `--yes`, `-y` | off | Skip the pre-flight confirmation prompt. |
| `--export-dir` | `./ws-export-<ts>` | Local staging directory for exported artifacts. |
| `--no-audit` / `--no-audit-local` / `--no-audit-volume` / `--no-audit-table` | audit on | Disable all / specific audit sinks. |
| `--audit-table` | `gcp_ws.unilever_migration.migration_audit` | UC Delta table audit sink. |
| `--audit-volume` | `dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit` | UC Volume audit sink. |
| `--warehouse-id` | `25006e8fd0d7afac` | Serverless SQL warehouse for the audit-table sink. |
| `--show-audit [RUN_ID]` | — | Query the audit table and exit (no migration). |

---

## Gotchas & notes

- **DBC re-runs are a full replace.** For a folder migrated with DBC + overwrite, the script deletes the target folder, then re-imports — so the target matches the source exactly, including deletions *within that folder*.
- **SOURCE drops cell outputs.** Only code is preserved. Use `DBC` when you need rendered outputs; use `SOURCE` for editable files or to keep deleted-at-source notebooks.
- **`--changed-only` vs `--only-new`** are mutually exclusive. `--changed-only` is the superset (new + modified); `--only-new` is new-only. Both are per-notebook and skip `FILE` objects.
- **Path rewrites aren't automatic.** AWS notebooks may hardcode `s3://…`; on GCP those need `gs://…`. `--format SOURCE` gives editable files; or use DABs (parameterizes storage paths via variables).
- **`/Users/<email>` targets need the user provisioned on GCP.** Databricks won't create another user's home folder on import if that principal doesn't exist in the destination.
- **Root guard.** Migrating a bare top-level root with DBC + overwrite is refused unless you pass `--allow-root-overwrite`. A specific subfolder is never affected.
- **MISMATCH is expected in additive runs.** With `--format SOURCE`, `--only-new`, or `--changed-only`, the target legitimately has more notebooks than the source, so the count check logs `MISMATCH`. Add `--no-verify` to silence it.
- **Audit is best-effort.** It never aborts a migration; failures are logged at `WARN`. Every migrated notebook is recorded (who/what/when, source→target object ids) to the local manifest, UC volume, and UC table.
</content>
