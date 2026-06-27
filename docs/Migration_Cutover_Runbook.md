# Unilever AWS → GCP Databricks — Layered Cutover Runbook

A dependency-ordered runbook for migrating the Unilever Databricks workspace from **AWS → GCP**. Each layer names the **object types**, the **tool** to use, and **why it runs in that order**.

- **Source (AWS):** profile `aws-prod` → `https://fevm-classic-stable-oo7hxl.cloud.databricks.com`
- **Target (GCP):** profile `gcp-prod` → `https://8259554521567186.6.gcp.databricks.com`
- **Context:** jobs were created **manually via the UI** (no existing IaC), so workloads must be reverse-engineered into code.

## Guiding principles

1. **Order by dependency, not by convenience.** Identities → platform → data → code → workloads → permissions. A job can't deploy before its notebooks, secrets, compute policy, and target tables exist.
2. **Land everything as code where possible.** The migration is also the moment to exit manual UI management → DABs for workloads, Terraform for platform.
3. **Right tool per layer** — no single tool does it all; forcing one is the classic migration failure.
4. **Validate each layer before starting the next.** Don't discover a missing group while debugging a failed job run.
5. **Nothing rewrites cross-cloud specifics for you** (`s3://`→`gs://`, instance profiles, node types) — budget for manual edits in every layer.

---

## The layered map (the core of the runbook)

| Layer | Object types | Tool | Order | Depends on |
|-------|--------------|------|:----:|------------|
| **0. Discovery** | Full inventory of source workspace | **TF exporter (discovery only)** + `databricks ... list` | 0 | — |
| **1. Identity** | Users, groups, service principals, entitlements | **Account SCIM / Terraform** | 1 | GCP account + metastore |
| **2. Platform** | Cluster policies, instance pools, SQL warehouses, secret **scopes** | **Terraform** | 2 | Layer 1 |
| **3. Unity Catalog** | Metastore, catalogs, schemas, external locations, storage credentials, **grants** | **Terraform / UC** | 3 | Layers 1–2, GCS buckets |
| **4. Data** | Tables & files (Delta, Parquet) | **DEEP CLONE / Delta Sharing / GCS Storage Transfer** | 4 | Layer 3 |
| **5. Code** | **Notebooks**, workspace files, init scripts | **`migrate_notebooks_cli.py`** (this CLI) | 5 | Layer 3 (paths/volumes) |
| **6. Repos** | Git folders | **Re-link to Git provider** (don't copy) | 5 | Git access on GCP |
| **7. Workloads** | **Jobs**, DLT pipelines | **DABs** (`bundle generate` → deploy) | 6 | Layers 2–5 |
| **8. BI / ML** | DBSQL queries, dashboards, alerts; MLflow models/experiments | **TF exporter (sql) / MLflow export-import / UC model migration** | 7 | Layers 3–5 |
| **9. Permissions** | Object ACLs on notebooks, jobs, clusters, warehouses | **TF exporter `-services=access` / Permissions API** | 8 | Layers 1, 5, 7 |
| **10. Cutover** | Schedules, triggers, upstream/downstream integrations | **Manual / Terraform** | 9 | All above validated |

---

## Phase-by-phase

### Layer 0 — Discovery & prep
- Inventory everything; build the migration scope sheet.
  ```bash
  databricks jobs list -p aws-prod
  databricks pipelines list-pipelines -p aws-prod
  databricks workspace list /Shared -p aws-prod
  databricks secrets list-scopes -p aws-prod
  # Optional, for a full machine-readable inventory:
  databricks bundle init  # or run the Terraform exporter in discovery mode
  ```
- Produce the **AWS→GCP translation table** (node types, storage URIs, instance profiles, regions, DBR versions).
- Confirm GCP foundations exist: UC metastore, GCS buckets, networking, account-level SCIM.

### Layer 1 — Identity (do this first — everything ACL hangs off it)
- Provision the **same users & groups** on GCP via account-level SCIM/Terraform.
- ⚠️ **`/Users/<email>` notebook paths won't import on GCP unless that user exists there.** This is the #1 blocker for notebook migration.

### Layer 2 — Platform
- Recreate **cluster policies, pools, SQL warehouses** via Terraform.
- Recreate **secret scopes** — ⚠️ secret **values cannot be exported**; re-enter them (`databricks secrets put-secret`).

### Layer 3 — Unity Catalog
- Create catalogs/schemas, **external locations + storage credentials** (pointing at GCS), and apply **grants** via Terraform/UC.
- This must precede data and any job that reads/writes tables.

### Layer 4 — Data
- Move table data: **DEEP CLONE** (Delta), **Delta Sharing**, or **GCS Storage Transfer Service** for raw files. Re-point external tables at `gs://` locations.
- ⚠️ **Lineage, query history, and table history depth do not migrate** — they start fresh on GCP.

### Layer 5 — Code / Notebooks (run with **this CLI script**)
- Migrate notebooks — **before** jobs, so job task references resolve.
  ```bash
  # Fresh / full copy (preserves outputs)
  python3 migrate_notebooks_cli.py --paths /Shared/unilever-... 

  # Editable copy to rewrite s3:// -> gs:// before re-import
  python3 migrate_notebooks_cli.py --paths /Shared/etl --format SOURCE --target-prefix /Shared/_staging

  # Top up only newly-added notebooks on a later pass
  python3 migrate_notebooks_cli.py --paths /Shared/etl --only-new
  ```
- See `Notebook_Migration_UseCases.md` for the full flag-per-scenario matrix. Audit trail lands in `gcp_ws.unilever_migration.migration_audit`.
- Move **init scripts** off `s3://`/DBFS to workspace files or UC volumes on GCS.

### Layer 6 — Repos / Git folders
- **Don't copy** — re-link each Git folder to the Git provider from the GCP workspace. Source of truth is the repo, not the workspace.

### Layer 7 — Workloads: Jobs & Pipelines (**DABs**) — the key step for UI-created jobs
Because the jobs were built in the UI, reverse-engineer them into a bundle, fix the AWS-isms, then deploy:
```bash
databricks bundle generate job --existing-job-id <JOB_ID> -p aws-prod   # emits resources/*.job.yml + pulls notebooks
# edit YAML: node types, remove instance_profile_arn, s3:// -> gs://, notebook paths, DBR, secret scopes, schedules
databricks bundle deploy -t gcp-prod
databricks bundle run <job_key> -t gcp-prod
```
- Repeat for DLT pipelines (`bundle generate pipeline`).
- From here on, jobs are **code-managed** — no more UI drift.

### Layer 8 — BI & ML
- **DBSQL** queries/dashboards/alerts → TF exporter (`-services=sql-dashboards`) or rebuild as Lakeview.
- **MLflow** models/experiments → MLflow export-import or UC model migration; re-register on GCP.

### Layer 9 — Permissions / ACLs
- Apply object-level ACLs (notebooks, jobs, clusters, warehouses) via TF exporter `-services=access` or the Permissions API. Requires the objects (Layers 5/7) and groups (Layer 1) to already exist.

### Layer 10 — Cutover
- Parallel-run jobs on both clouds; reconcile outputs.
- Flip schedules/triggers to GCP; re-point upstream feeds and downstream consumers (BI, integrations).
- Freeze AWS writes → final delta sync (`--only-new` for notebooks, re-deploy bundles) → decommission AWS.

---

## AWS → GCP translation cheatsheet (applies in every layer)

| Item | AWS | → GCP |
|------|-----|-------|
| Storage URIs | `s3://bucket/...` | `gs://bucket/...` |
| Compute identity | `instance_profile_arn` | GCE service account (or none) |
| Node types | `i3.xlarge`, `m5d.*` | `n2-standard-4`, `n2-highmem-*`, etc. |
| Mounts | DBFS S3 mounts | **UC external locations / volumes** (don't recreate mounts) |
| Init scripts | on S3/DBFS | workspace files or UC volumes on GCS |
| Region/zone | `us-east-1` | GCP region/zone |
| DBR version | verify availability | adjust to a GCP-available DBR |

## Things that do NOT migrate (recreate manually)

- **Secret values** — only scope structure is portable; re-enter the secrets.
- **Lineage, query history, table history depth** — start fresh on GCP.
- **DBFS mounts** — replace with UC volumes/external locations.
- **Cluster/job run history** — not portable (your `migration_audit` table is your record of *what* moved).

## Validation checklist (per layer, before advancing)

- [ ] Layer 1: every source group/user resolvable on GCP
- [ ] Layer 3: `SHOW GRANTS` parity on key catalogs/schemas
- [ ] Layer 5: notebook counts reconcile (CLI verify / audit table)
- [ ] Layer 7: each migrated job **runs green** on GCP and writes expected tables
- [ ] Layer 9: ACL spot-check — a non-admin group sees only what it should
- [ ] Cutover: parallel-run output diff is empty before flipping schedules

---

## One-line summary of tool-per-layer

> **Terraform** for platform + identity + UC + ACLs · **DEEP CLONE/Storage Transfer** for data · **this CLI script** for notebooks · **DABs** for jobs & pipelines · **MLflow/TF-sql** for BI/ML. Run them **in that order**; validate each before the next.
</content>
