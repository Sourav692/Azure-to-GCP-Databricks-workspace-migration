# Databricks Workspace Migration — Three Methods (Hands-On Guide)

**Azure Databricks → GCP Databricks · Unilever Migration Programme**

This guide covers the **three migration methods validated end-to-end** in this engagement, with the exact commands used, their advantages/disadvantages (several proven empirically), and how to run each. Companion files: [`Notebook_Migration.md`](./Notebook_Migration.md), [`Workflow_Migration.md`](./Workflow_Migration.md).

Validated against:
- **Azure (source):** `https://adb-7405616941326346.6.azuredatabricks.net` — profile `azure-prod`
- **GCP (target):** `https://8259554521567186.6.gcp.databricks.com` — profile `gcp-prod`

---

## At-a-glance comparison

| Dimension | 1. CLI export/import | 2. DABs (Asset Bundles) | 3. Terraform Exporter |
|---|---|---|---|
| Runbook method | Method 1 | Method 3 / 3a | Method 4 |
| Scope | Notebooks only | Notebooks + jobs + pipelines + clusters | Notebooks + jobs + clusters + policies + ACLs |
| Cell outputs | ✅ (DBC) | ❌ (source) | ❌ (source) |
| Cross-cloud transforms (paths, node types) | Manual | ✅ via variables | Manual (edit HCL) |
| **Incremental / delta** | ❌ overwrites all, never deletes | ✅ delta upload + prune | ✅ plan/apply + prune |
| State / drift detection | ❌ none | ✅ (TF under the hood) | ✅ (tfstate) |
| CI/CD ready | Scriptable | ✅ native | ✅ |
| Setup effort | Lowest (CLI only) | Medium (YAML + refactor) | Highest (TF + provider + state) |
| Status | Stable | Stable | Experimental |
| Best for | One-shot bulk lift of ad-hoc notebooks | Production workloads, ongoing deployment | Initial IaC lift incl. infra/ACLs |

---

## Prerequisites (shared by all three)

```bash
# Databricks CLI (v0.205+); installed via Homebrew on macOS
databricks --version

# Authenticate both workspaces with OAuth (U2M) — no PAT pasting
databricks auth login --host https://adb-7405616941326346.6.azuredatabricks.net --profile azure-prod
databricks auth login --host https://8259554521567186.6.gcp.databricks.com  --profile gcp-prod

# Verify
databricks current-user me -p azure-prod
databricks current-user me -p gcp-prod
```

---

# 1. Databricks CLI (export / import) — Method 1

The simplest method: export the notebook tree from Azure, import it into GCP. **Notebooks only.**

### Advantages
- **Simplest path** — two commands, nothing to install beyond the CLI.
- **DBC format preserves cell outputs**, metadata, and notebook structure.
- **Scales cleanly to thousands** of notebooks — one archive regardless of count.
- Fully scriptable; SOURCE format lets you edit paths on disk before import.

### Disadvantages
- **Notebooks only** — does not migrate jobs, pipelines, clusters, ACLs, or secrets.
- **Stateless — no incremental.** Re-runs overwrite the whole tree blindly; there is no "only what changed." *(Proven: editing 1 of 3 notebooks re-imported all 3.)*
- **Never deletes** — notebooks removed at source remain in the target, so the target drifts. *(Proven: deleting a notebook from source left it stranded in GCP.)*
- No drift detection / dry-run; SOURCE format loses cell outputs.

### How to do it

**Option A — DBC archive (preserves outputs):**
```bash
# Export a folder from Azure as a single DBC archive
databricks workspace export --format DBC /Shared/unilever-retail-demo \
  --file ./demo.dbc -p azure-prod

# Import into GCP (create the parent first; import lands the tree under it)
databricks workspace mkdirs /Shared/_cli_migrated -p gcp-prod
databricks workspace import --format DBC --file ./demo.dbc \
  /Shared/_cli_migrated/unilever-retail-demo -p gcp-prod
```

**Option B — SOURCE tree (editable on disk, e.g. for path rewrites):**
```bash
databricks workspace export-dir /Shared/unilever-retail-demo ./src-export -p azure-prod
# ... optionally rewrite abfss:// -> gs:// here ...
databricks workspace import-dir ./src-export /Shared/_cli_migrated/unilever-retail-demo \
  --overwrite -p gcp-prod
```

**Verify:**
```bash
databricks workspace list /Shared/_cli_migrated/unilever-retail-demo/transform -p gcp-prod
```

### When to use
One-time bulk lift of ad-hoc/exploratory user notebooks where you don't need jobs, ongoing sync, or deletion handling.

### Automation + audit trail — `migrate_notebooks_cli.py`
A stdlib-only Python wrapper drives the **export → import → verify → audit** flow and reuses your CLI OAuth profiles. Every run stamps a `run_id` and records **one row per notebook** (`migrated_at`, source/target path, `object_id`s, `language`, `status`, `operator`, source/target host) to three sinks, so anyone can check **what migrated and when**:

| Sink | Location (default) |
|------|--------------------|
| Local manifest | `./audit-logs/migration_audit_<run_id>.csv` + `.json` + cumulative `migration_audit_all.jsonl` |
| UC Volume | `dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit/` |
| UC Delta table | `gcp_ws.unilever_migration.migration_audit` (queryable) |

```bash
# Migrate + audit to all three sinks (defaults target the gcp_ws.unilever_migration UC objects)
python3 migrate_notebooks_cli.py --paths /Shared/unilever-retail-demo

# Preview only — no writes, no SQL
python3 migrate_notebooks_cli.py --paths /Shared/etl --dry-run

# Local audit only (no UC volume/table)
python3 migrate_notebooks_cli.py --paths /Shared/etl --no-audit-volume --no-audit-table
```

Audit is **best-effort**: a sink failure logs a `WARN` and never aborts the migration (a bad warehouse still exits 0). Flags: `--no-audit`, `--no-audit-local|volume|table`, `--audit-dir`, `--audit-table`, `--audit-volume`, `--warehouse-id`, `--audit-profile`.

Query "which notebook migrated when":
```sql
SELECT migrated_at, notebook_name, status, operator
FROM gcp_ws.unilever_migration.migration_audit
WHERE run_id = '<run_id>' ORDER BY migrated_at;
```

> Baked-in gotchas the tool handles: DBC folder import rejects `--overwrite` → re-runs **delete-then-import** (idempotent); `fs cp` to a Volume needs the folder created first → the tool runs `fs mkdir` before copying.

---

# 2. Databricks Asset Bundles (DABs) — Method 3 / 3a

Define notebooks **+ jobs + pipelines + clusters** as YAML + source in one bundle. One source tree deploys to **multiple clouds** via per-target variable overrides. Method **3a** is the same flow for notebooks that start *outside* Git (bundleize first).

### Advantages
- **Migrates everything together** — notebooks, jobs, DLT pipelines, clusters as one unit.
- **Cross-cloud by design** — `abfss://`→`gs://` paths and `Standard_*`→`n2-*` node types handled via variables, not code edits. *(The only method that automates the transforms.)*
- **True incremental** — `bundle deploy` uploads only changed files and **prunes** removed resources. *(Proven: editing 1 notebook → 1 file uploaded; unchanged redeploy → 0 files synced.)*
- State-based (uses Terraform under the hood) but driven by **YAML, not HCL**; native CI/CD; rollback = git revert + redeploy; `validate` gives a pre-deploy check.

### Disadvantages
- **Upfront "bundleize" effort** — author `databricks.yml`, refactor notebooks to be cloud-agnostic (read params, no hardcoded paths).
- Not for ad-hoc one-off notebooks (overkill).
- Does **not** migrate data, secrets, ACLs, or cell outputs.

### How to do it

**1) Structure** (`unilever-retail-dab/`):
```
databricks.yml          # bundle + variables + azure-prod/gcp-prod targets
resources/
  retail_job.yml        # multi-task job (node_type via variable)
  retail_pipeline.yml   # serverless DLT pipeline
src/notebooks/...       # cloud-agnostic notebooks (read storage_root/catalog/schema)
```

**2) `databricks.yml` — cross-cloud targets:**
```yaml
bundle:
  name: unilever-retail
variables:
  storage_root: {description: "abfss:// on Azure, UC Volume on GCP"}
  node_type:    {description: "cloud-specific node type"}
  catalog:      {default: "main"}
  schema:       {default: "unilever_migration"}
targets:
  azure-prod:
    workspace: {host: https://adb-7405616941326346.6.azuredatabricks.net}
    variables: {storage_root: "abfss://curated@unileverdatalake.dfs.core.windows.net", node_type: "Standard_DS3_v2", catalog: "main"}
  gcp-prod:
    default: true
    workspace: {host: https://8259554521567186.6.gcp.databricks.com}
    variables: {storage_root: "/Volumes/gcp_ws/unilever_migration/landing", node_type: "n2-highmem-4", catalog: "gcp_ws"}
```

**3) GCP prerequisites** (for the storage_root volume):
```bash
databricks schemas create unilever_migration gcp_ws -p gcp-prod
databricks volumes create gcp_ws unilever_migration landing MANAGED -p gcp-prod
```

**4) Validate → deploy → run:**
```bash
cd unilever-retail-dab
databricks bundle validate -t gcp-prod -p gcp-prod      # also: -t azure-prod
databricks bundle deploy   -t gcp-prod -p gcp-prod      # incremental on re-runs
databricks bundle run      -t gcp-prod retail_medallion -p gcp-prod
```

**Method 3a note (non-Git notebooks):** export them from the workspace, drop them into `src/`, add `databricks.yml`, then deploy via the same CLI commands. The workspace UI can bundleize but **cannot deploy cross-workspace** — cross-cloud deploy is always CLI.

### When to use
Production workloads and any **ongoing/incremental** deployment. This is the recommended steady-state target for everything.

---

# 3. Terraform Experimental Exporter — Method 4

Extract existing workspace objects as **Terraform HCL** (notebooks, and optionally jobs/clusters/policies/ACLs with cross-resource references), then `apply` into the target.

### Advantages
- **Broadest scope as IaC** — can export notebooks **plus** jobs, clusters, policies, pipelines, and ACLs, preserving cross-resource references.
- **State-based incremental** — `plan` shows the delta, `apply` changes only what differs, and removing a resource **prunes** it in the target. *(Proven: edit → `1 to change`; remove from config → `1 to destroy`.)*
- `plan` is a real preview before any change; ~99.5% Azure→GCP instance-type mapping.

### Disadvantages
- **Experimental** — always review generated HCL before applying.
- **The exporter is one-shot** — it regenerates the whole config each run (overwriting hand-edits). For incremental you **maintain the HCL going forward**, not re-export each cycle.
- **Notebooks export as SOURCE** → cell outputs lost; large workspaces produce thousands of `.tf` files.
- Heaviest setup: install Terraform/OpenTofu **and** the provider; manage a state file. ACLs may need identity remapping (Entra ID → Google).
- Not designed for ongoing ops — transition production to DABs afterward.

### How to do it

**1) Get the tools** (Homebrew's `terraform` formula is disabled — use OpenTofu for apply; download the provider binary for the exporter):
```bash
brew install opentofu
# provider binary (for the exporter subcommand) from GitHub releases:
TAG=$(curl -fsSL https://api.github.com/repos/databricks/terraform-provider-databricks/releases/latest | jq -r .tag_name)
curl -fsSL -o p.zip "https://github.com/databricks/terraform-provider-databricks/releases/download/${TAG}/terraform-provider-databricks_${TAG#v}_darwin_arm64.zip"
unzip -o p.zip
```

**2) Export NOTEBOOKS ONLY from Azure** (`-services`/`-listing` scope it; `-match` filters by path):
```bash
export DATABRICKS_CONFIG_PROFILE=azure-prod
./terraform-provider-databricks_v* exporter \
  -services=notebooks -listing=notebooks \
  -match=/Shared/unilever-retail-demo \
  -directory=./generated -skip-interactive
# Generates: databricks.tf (provider), notebooks.tf (one databricks_notebook each),
#            the .py source files, import.sh, state stats.
```

**3) Repoint at GCP, then init → plan → apply:**
```bash
cd ./generated
# provider block is empty -> select target via env (or add profile = "gcp-prod")
# (optional) remap paths so they don't collide with other copies:
sed -i '' 's#"/Shared/unilever-retail-demo#"/Shared/_tf_migrated/unilever-retail-demo#g' notebooks.tf

export DATABRICKS_CONFIG_PROFILE=gcp-prod
tofu init
tofu plan          # review (experimental!)
tofu apply -auto-approve
```

### When to use
The **initial IaC lift** when you also need jobs/clusters/policies/ACLs captured as code with their cross-references — then migrate production workloads to DABs for steady state.

---

## Incremental migration — proven comparison

Every cell below was demonstrated live on the workspaces above.

| Scenario | 1. CLI | 2. DABs | 3. Terraform |
|---|---|---|---|
| Edit 1 of 3 notebooks | ❌ re-imports **all 3** | ✅ **1** file uploaded | ✅ `plan: 1 to change` |
| Re-run, nothing changed | ❌ re-imports all 3 again | ✅ **0** files synced | ✅ `No changes` |
| Delete a notebook at source | ❌ stays in target (drift) | ✅ pruned | ✅ `plan: 1 to destroy` |

**Takeaway:** for incremental/ongoing sync, use **DABs** (best — YAML-driven, state-based, carries jobs too) or **Terraform** (state-based, maintain HCL after the initial export). The **CLI is unsuitable** for incremental — it's stateless and never deletes.

---

## Cross-cloud transformations (apply to all methods)

| Concern | Azure | GCP | Who handles it |
|---|---|---|---|
| Storage paths | `abfss://ctr@acct.dfs.core.windows.net/…` | `gs://bucket/…` or UC Volume | **DABs:** variables · **CLI/TF:** manual rewrite |
| Storage auth | `fs.azure.account.key…` spark_conf | Cluster service account (remove conf) | Remove for all |
| Node types | `Standard_DS3_v2`, `Standard_DS4_v2`, … | `n2-highmem-4`, `n2-highmem-8`, … | **DABs:** variables · **CLI/TF:** manual |

Full path patterns and the node-type table are in [`Notebook_Migration.md`](./Notebook_Migration.md) and [`Workflow_Migration.md`](./Workflow_Migration.md).

---

## Decision guide

```mermaid
flowchart TD
    A{"What are you migrating?"}
    A -->|"Ad-hoc notebooks, one-time"| CLI["★ CLI export/import<br/>(DBC preserves outputs)"]
    A -->|"Production workloads,<br/>ongoing / incremental"| DABS["★ DABs (Asset Bundles)<br/>notebooks + jobs + pipelines"]
    A -->|"Whole workspace as IaC<br/>incl. clusters/policies/ACLs"| TF["★ Terraform Exporter<br/>(initial lift) → then DABs"]

    classDef m fill:#1f6feb,stroke:#0b3d91,color:#fff;
    class CLI,DABS,TF m;
```

- **CLI** → fastest one-shot copy; no incremental, no deletes.
- **DABs** → the recommended steady-state for production and incremental work.
- **Terraform** → initial IaC extraction (esp. with infra/ACLs), then hand off production to DABs.

---

## What was validated this session
- **DABs:** deployed job `251124898699267` + DLT pipeline to GCP, ran green, wrote `gcp_ws.unilever_migration.gold_sales_by_region`.
- **CLI:** DBC export → import to GCP `/Shared/_cli_migrated/…`.
- **Terraform:** notebooks-only export (provider v1.118.0 + OpenTofu) → applied to GCP `/Shared/_tf_migrated/…`.
- **Incremental:** all three behaviors in the comparison table proven live.
