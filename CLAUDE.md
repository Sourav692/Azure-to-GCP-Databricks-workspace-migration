# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A **Databricks workspace-migration toolkit** built for the Unilever engagement, not a conventional
application. It is two standard-library Python CLI wrappers plus a set of hands-on runbooks. The
scripts drive the `databricks` CLI under the hood and reuse your existing CLI OAuth profiles — they
do not call the REST API directly. There is no package, no test suite, no build, and this directory
is **not a git repo**.

- `migrate_notebooks_cli.py` — Method 1 (CLI export/import) for **notebooks only**, with a per-run audit trail.
- `migrate_jobs_dab.py` — Method 3 (Databricks Asset Bundles) for **jobs** that were created manually in the UI (no existing IaC).
- `docs/` — the runbooks. `docs/Migration_Methods_Guide.md` is the canonical overview of all three validated methods (CLI / DABs / Terraform exporter) and their trade-offs.

### Source cloud is AWS *or* Azure — read this first

The directory is named "Azure to GCP" but the engagement now also covers **AWS → GCP**, and that is
what the code defaults to. Both scripts default `--source-profile aws-prod` / `--target-profile gcp-prod`,
and the storage rewrite is `s3://`→`gs://`. The original Azure POC used profile `azure-prod` and
`abfss://`→`gs://`. Docs are mixed: `Notebook_Migration.md` / `Workflow_Migration.md` describe the
Azure origin; `Migration_Cutover_Runbook.md`, `Notebook_Migration_UseCases.md`, and the scripts are
AWS-current. When editing, confirm which source cloud a given file targets before "fixing" a path or
node-type reference.

Workspaces (FE demo, override on the CLI):
- **AWS source:** `https://fevm-classic-stable-oo7hxl.cloud.databricks.com` — profile `aws-prod`
- **Azure source (original):** `https://adb-7405616941326346.6.azuredatabricks.net` — profile `azure-prod`
- **GCP target:** `https://8259554521567186.6.gcp.databricks.com` — profile `gcp-prod`, catalog `gcp_ws`, serverless SQL warehouse `25006e8fd0d7afac`

## Running

No build step. Both scripts are run directly and are stdlib-only except as noted.

```bash
# Prereqs (once): CLI v0.205+, and OAuth login for each workspace you touch
databricks --version
databricks auth login --host <source-host> --profile aws-prod   # or azure-prod
databricks auth login --host <gcp-host>    --profile gcp-prod

# Notebooks — always dry-run unfamiliar paths first (read-only, no writes/SQL)
python3 migrate_notebooks_cli.py --paths /Shared/foo --dry-run
python3 migrate_notebooks_cli.py --paths /Shared/foo            # DBC + verify + audit to 3 sinks
python3 migrate_notebooks_cli.py --show-audit                   # query audit table, no migration

# Jobs — list, then generate/transform/validate (no deploy), then gated deploy
python3 migrate_jobs_dab.py --list
python3 migrate_jobs_dab.py --job-ids <id> <id>                 # stops before deploy
python3 migrate_jobs_dab.py --all --deploy                      # deploy is gated by a confirmation prompt
python3 migrate_jobs_dab.py --all --deploy --dry-run            # preview every CLI command
```

- `migrate_notebooks_cli.py` is pure stdlib (Python 3.8+).
- `migrate_jobs_dab.py` works without PyYAML but only does **text-based** transforms then; with PyYAML
  installed it does **structural** YAML transforms (dropping `aws_attributes`, mapping node types). Prefer
  having PyYAML present.
- Terraform method (Method 4) uses **OpenTofu** (`tofu`), not `terraform` — the Homebrew `terraform`
  formula is disabled on this machine. See `Migration_Methods_Guide.md`.

## Architecture and conventions that span files

**Three methods, one decision.** Each script automates one method end-to-end; `Migration_Methods_Guide.md`
is the source of truth for when to use which. Short version, empirically proven in this engagement: CLI is
stateless (re-runs overwrite everything, never deletes) so it is for one-shot lifts; DABs is the recommended
steady-state (incremental, prunes, carries jobs+pipelines); Terraform is the initial IaC lift (incl.
clusters/policies/ACLs) before handing production to DABs.

**Audit trail (notebooks script).** `AUDIT_FIELDS` is the single source of truth for the CSV header, JSON
keys, and SQL columns — keep order in sync if you change it. One row per notebook per run, fanned out to
three sinks: local manifest (`./audit-logs/*.csv|json` + cumulative `migration_audit_all.jsonl`), a UC
Volume copy, and the UC Delta table `gcp_ws.unilever_migration.migration_audit`. Audit is **best-effort** —
a sink failure logs `WARN` and never aborts the migration or changes the exit code. Skipped/failed paths
still get a synthetic row, so the table records intent, not just successes.

**`--changed-only` uses the audit table as the merge-base.** Incremental sync compares source vs target
`modified_at`, and detects a *conflict* (changed on both sides) by comparing against the last run's recorded
`source_modified_at`/`target_modified_at`. Resolution via `--on-conflict {prompt|source|target|skip}`. This
is the one place migration logic depends on audit data being present and correct. `--only-new` (additive,
never overwrite) and `--changed-only` are mutually exclusive.

**DABs bundle gotchas baked into the jobs script template** (both caused silent failures and are now fixed
in `scaffold_bundle`): (1) the generated `databricks.yml` has two targets (`aws-prod` source, `gcp-prod`
target) and **no default**, so `bundle generate/validate/deploy` must pass an explicit `--target`; (2) the
hand-written `databricks.yml` **must** contain `include: [resources/*.yml]` or the generated per-job files
are silently ignored (validate "OK", deploy "complete", zero resources). Schedules land **PAUSED** on
deploy (`presets.trigger_pause_status: PAUSED`) so nothing fires at cutover.

**Cross-cloud transform is conservative by design (jobs script).** `transform_resources` fixes the
mechanical 80% (`s3://`→`gs://`, node-type map in `DEFAULT_NODE_TYPE_MAP`, strip `aws_attributes` /
`instance_profile_arn`); `lint_resources` flags everything else (`AWS_ISM_PATTERNS`) as file:line for human
review. It will not silently ship an AWS-shaped cluster — node-type/IAM/bucket equivalence is a human
decision. Override the node map with `--node-type-map <file.json>`.

**Enumeration goes through `walk(cli, profile, path, args)`** (a thin wrapper over `ws_walk`)
so the `--skip-repos` (default ON) and `--notebooks-only` flags apply consistently to every
source/target walk across all three modes, the dry-run preview, verify, and audit capture. If
you add a new walk, use `walk(...)`, not `ws_walk(...)` directly, or the flags will be ignored.
`ws_walk` no longer descends into `REPO` (Git folder) objects by default — Repos are re-cloned
on the target, not copied as loose objects; this is what kept a "few notebooks" home dir from
reporting hundreds of objects.

**Safety rails to preserve when editing the notebooks script.** DBC *folder* import rejects `--overwrite`,
so overwrite mode does delete-then-import (idempotent); `is_protected_target()` refuses that
delete-then-import for top-level roots (`PROTECTED_ROOTS`) **and user/group home dirs**
(`/Users/<x>`, `/Repos/<x>` via `HOME_ROOT_RE`) unless `--allow-root-overwrite` — a root would wipe
the whole tree, and a home dir can't be deleted at all (the recursive delete strips its contents and
then DBC import fails on the surviving dir). A post-delete existence re-check raises a clear error if
any target survives deletion. Note: `--skip-repos`/`--notebooks-only` do **not** filter a full
DBC/SOURCE export (whole-folder copy) — they only affect per-notebook modes and counts; `fs cp` to a Volume needs the dir created first, so the script runs `fs mkdir`; `profile_host()`
regex must exclude `/` or it captures the OIDC URL instead of the bare host. DBC preserves cell outputs;
SOURCE loses them but is editable on disk for path rewrites.

## Layout

- `migrate_notebooks_cli.py`, `migrate_jobs_dab.py` — the two tools (stay at project root).
- `app/` — a local **Streamlit** front-end (`app.py`) for the notebooks flow + an audit
  dashboard. It is a **thin launcher**: it parses `~/.databrickscfg` for profile pickers,
  builds the CLI argv, and shells out to `migrate_notebooks_cli.py` (no logic is duplicated).
  Run with `streamlit run app/app.py` after `pip install -r app/requirements.txt`. UC
  volume/table audit sinks default OFF here (the script's defaults are FE-specific);
  local manifests stay on and feed the dashboard. If the script's flags change, update
  `build_cmd()` in `app/app.py`.
- `docs/` — runbooks; `Migration_Methods_Guide.md` (canonical), `Migration_Cutover_Runbook.md`
  (dependency-ordered layered cutover: which tool per object type and why), `*_UseCases.md` and
  `migrate_notebooks_cli_USAGE.md` (scenario→flag guides), plus the Azure-origin Notebook/Workflow docs.
- `audit-logs/` — committed audit output from real runs (notebook + job migrations).
- `bundle-retail/` — an example DABs bundle produced by the jobs flow (5 generated `*.job.yml` under
  `resources/`, source under `src/`); illustrates the generated output shape.
- `archive/` — the user's original `.docx` runbooks (predate the scripts; not script-generated).
- `notion-backups/` — exported notes.
