# Notebook Migration — Azure Databricks → GCP Databricks

**Unilever Migration Programme**
_Split from `Notebook_Migration_Complete_Runbook.docx`. Companion file: [`Workflow_Migration.md`](./Workflow_Migration.md) (Lakeflow Jobs & Pipelines)._

Databricks notebooks are **workspace objects** stored in the control plane. There is no "move notebook" button across clouds. Migration = **export from Azure → optionally transform (path rewrites) → import into GCP**.

---

## Table of Contents
1. [Migration Methods — Overview & Comparison](#1-migration-methods--overview--comparison)
2. [Decision Tree — Which Method to Use](#2-decision-tree--which-method-to-use)
3. [Advantages & Limitations](#3-advantages--limitations)
4. [Method 1 — Databricks CLI (Bulk Export/Import)](#4-method-1--databricks-cli-bulk-exportimport)
5. [Method 2 — Git Folders (Repos)](#5-method-2--git-folders-repos)
6. [Method 3 — Databricks Asset Bundles (DABs) + CI/CD](#6-method-3--databricks-asset-bundles-dabs--cicd)
7. [Method 3a — Workspace-Native DABs (Stepping Stone)](#6a-method-3a--workspace-native-dabs-stepping-stone)
8. [Method 4 — Terraform Experimental Exporter](#7-method-4--terraform-experimental-exporter)
9. [Post-Migration: Path Rewrites (abfss → gs)](#8-post-migration-path-rewrites-abfss--gs)
10. [Post-Migration: Validation Checklist](#9-post-migration-validation-checklist)
11. [Recommended Hybrid Strategy](#10-recommended-hybrid-strategy)

---

## 1. Migration Methods — Overview & Comparison

Five methods, each with a distinct purpose.

| # | Method | Best For | Outputs? | Automation | Scale |
|---|--------|----------|----------|------------|-------|
| 1 | **Databricks CLI** | Bulk workspace tree migration | Yes (DBC) | Scriptable | ★★★★★ |
| 2 | **Git Folders (Repos)** | Already version-controlled notebooks | No | Git-native | ★★★★ |
| 3 | **DABs + CI/CD** | Production workloads, ongoing deployment | No (source) | CI/CD | ★★★★★ |
| 3a | **Workspace DABs** | Non-Git notebooks → bundleize → deploy | No (source) | Hybrid | ★★★★ |
| 4 | **Terraform Exporter** | Full workspace IaC + cross-resource refs | Yes | Terraform | ★★★★ |

### Capability Matrix

| Capability | CLI | Git Folders | DABs+CI/CD | WS DABs | Terraform |
|------------|-----|-------------|------------|---------|-----------|
| Notebooks | ✓ | ✓ | ✓ | ✓ | ✓ |
| Cell outputs | ✓ (DBC) | ✗ | ✗ | ✗ | ✓ |
| Jobs/Workflows | ✗ | ✗ | ✓ | ✓* | ✓ |
| DLT Pipelines | ✗ | ✗ | ✓ | ✓* | ✓ |
| Clusters/Policies | ✗ | ✗ | ✓ | ✓* | ✓ |
| ACLs/Permissions | ✗ | ✗ | ✗ | ✗ | ✓ |
| Cross-resource refs | ✗ | ✗ | ✓ | ✓* | ✓ |
| Cross-WS deploy | ✓ | ✓ | ✓ | ✗ (UI) | ✓ |
| CI/CD native | Script | Git | ✓ | UI→CLI | ✓ |
| Path rewrites | SOURCE | Git | Variables | Variables | HCL edit |
| Rollback | Re-import | Git revert | Git revert | Git revert | tf destroy |
| Repeatable | Script | ✓ | ✓ | ✓ | ✓ |
| Scale | ★★★★★ | ★★★★ | ★★★★★ | ★★★★ | ★★★★ |

> \* WS DABs: jobs/pipelines/clusters deploy to the **same** workspace only via UI; cross-workspace requires the CLI.

> Jobs, DLT pipelines, and clusters are covered in detail in [`Workflow_Migration.md`](./Workflow_Migration.md).

---

## 2. Decision Tree — Which Method to Use

Walk from top to bottom. First matching path = primary method. Overlay conditions layer additional tools.

```mermaid
flowchart TD
    Q1{"Are notebooks already in Git?<br/>(GitHub / GitLab / ADO)"}
    Q1 -->|YES| Q2{"Need CI/CD with jobs /<br/>pipelines deployed together?"}
    Q1 -->|NO| Q3{"Will these become production<br/>workloads needing ongoing CI/CD?"}

    Q2 -->|YES| M3["★ Method 3<br/>DABs + CI/CD"]
    Q2 -->|NO| M2["★ Method 2<br/>Git Folders (re-clone)"]

    Q3 -->|YES| M3A["★ Method 3a<br/>Workspace DABs<br/>(bundleize in Azure UI → Git → CLI deploy to GCP)"]
    Q3 -->|NO| M1["★ Method 1<br/>CLI export / import<br/>(DBC or SOURCE)"]

    M4["Method 4 — Terraform Exporter<br/>jobs + clusters + ACLs + policies as IaC"]

    M1 -.->|"also need infra as IaC?"| M4
    M2 -.->|"also need infra as IaC?"| M4
    M3A ==>|"after initial lift → steady state"| M3

    classDef primary fill:#1f6feb,stroke:#0b3d91,color:#fff;
    classDef overlay fill:#6e7681,stroke:#30363d,color:#fff,stroke-dasharray:5 5;
    class M1,M2,M3,M3A primary;
    class M4 overlay;
```

### How to Read the Decision Tree

**Question 1 — "Are notebooks already in Git?"** — the most important fork. If notebooks are committed to a Git repo (GitHub, GitLab, Azure DevOps, Bitbucket), follow the **left** branch (simpler paths). If they live only in the workspace, follow the **right** branch.

**Left branch (YES — in Git):** One follow-up — _"Do you need CI/CD with jobs and pipelines deployed together?"_
- **Yes →** Method 3 (DABs + CI/CD): bundles notebooks, jobs, DLT pipelines, and clusters into one deployable unit with cross-cloud targets.
- **No →** Method 2 (Git Folders): just re-clone the same repo in GCP. Zero export/import.

**Right branch (NO — not in Git):** _"Will these become production workloads needing ongoing CI/CD?"_
- **Yes →** Method 3a (Workspace DABs): bundleize in the Azure UI by moving notebooks into a Git Folder, create a bundle, commit, then CLI deploy to GCP.
- **No (ad-hoc/exploratory) →** Method 1 (CLI): fastest bulk lift; DBC preserves outputs, SOURCE allows path rewrites on disk.

**Overlay — Terraform Exporter (Method 4):** layers on top of any primary method when you also need to migrate jobs, clusters, policies, and ACLs as infrastructure-as-code. It is an **extraction tool for the initial lift** — not for ongoing operations. After extraction, convert production workloads to DABs (Method 3) for steady-state.

---

## 3. Advantages & Limitations

### Method 1 — Databricks CLI
**✓** Fastest bulk export/import — entire workspace tree recursively · DBC preserves cell outputs/metadata · SOURCE allows on-disk path rewrites · fully scriptable · supports JUPYTER format.
**✗** Notebooks only (no jobs/clusters/ACLs/secrets) · DBC is binary (can't edit paths on disk) · no drift detection/idempotency (re-runs overwrite) · SOURCE loses outputs · no cross-resource dependency tracking.

### Method 2 — Git Folders (Repos)
**✓** Zero export/import (clone same repo in GCP) · full Git history · natural for Git-based teams · ongoing sync during coexistence.
**✗** No cell outputs (source only) · no notebook metadata (widgets, dashboard attachments) · only for already-committed notebooks · per-user Git credential setup in GCP · no jobs/schedules/cluster configs.

### Method 3 — DABs + CI/CD
**✓** Deploys notebooks + jobs + DLT + clusters as one bundle · multi-target (Azure & GCP with variable overrides) · cloud-specific configs via variables · native CI/CD (GitHub Actions, ADO, GitLab) · declarative YAML · rollback = Git revert + redeploy · `bundle validate` drift detection · **best long-term approach**.
**✗** Requires cloud-agnostic refactor (no hardcoded paths) · does not migrate data/Delta/MLflow · no cell outputs · no secrets/ACLs · upfront "bundleize" investment · not for ad-hoc user notebooks.

### Method 3a — Workspace-Native DABs (Stepping Stone)
**✓** Bundleize non-Git notebooks in the Azure UI (no local tooling) · no YAML knowledge to start · converts ad-hoc notebooks into Git-versioned CI/CD assets · source-linked dev · then deploys cross-cloud via CLI.
**✗** **Cannot deploy to a different workspace from the UI** (cross-workspace = CLI) · bundle must live in a Git Folder · no cell outputs · notebooks must be moved into the Git Folder first · path refactoring still needed · stepping stone, not standalone.

### Method 4 — Terraform Experimental Exporter
**✓** Exports notebooks + jobs + clusters + policies + pipelines + ACLs as HCL · preserves cross-resource refs · ~99.5% instance-type similarity mapping Azure→GCP · `plan`/`apply` preview · state-based drift detection.
**✗** **Experimental** — always review HCL · no MLflow export (use `mlflow-export-import`) · HCL needs manual cloud-specific refactor · large workspaces → thousands of `.tf` files · ACLs may need manual identity re-mapping (Entra ID → Google) · not for ongoing ops.

---

## 4. Method 1 — Databricks CLI (Bulk Export/Import)

### 4.1 — Configure CLI Profiles
```ini
# ~/.databrickscfg
[azure-prod]
host  = https://adb-<workspace-id>.azuredatabricks.net
token = dapi_xxxxxxxxxxxxxx

[gcp-prod]
host  = https://<workspace-id>.gcp.databricks.com
token = dapi_xxxxxxxxxxxxxx
```
> Tip: prefer OAuth U2M — `databricks auth login --host <host> --profile <name>` — over long-lived PATs.

### 4.2 — Export & Import
```bash
# DBC format — preserves cell outputs + metadata
databricks workspace export-dir / ./azure-export-dbc \
  --profile azure-prod --format DBC --overwrite

# SOURCE format — editable on disk for path rewrites
databricks workspace export-dir / ./azure-export-source \
  --profile azure-prod --format SOURCE --overwrite

# Import into GCP
databricks workspace import-dir ./azure-export-dbc / \
  --profile gcp-prod --overwrite
```

### 4.3 — Full Automation Script
```bash
#!/bin/bash
set -euo pipefail

AZURE_PROFILE="azure-prod"
GCP_PROFILE="gcp-prod"
EXPORT_DIR="./notebook-export-$(date +%Y%m%d)"
FORMAT="DBC"
PATHS=("/Shared" "/Users" "/Repos")

echo "=== Phase 1: Export from Azure ==="
for path in "${PATHS[@]}"; do
    dest="${EXPORT_DIR}${path}"
    mkdir -p "$dest"
    echo "Exporting $path ..."
    databricks workspace export-dir "$path" "$dest" \
        --profile "$AZURE_PROFILE" --format "$FORMAT" --overwrite
done

echo "=== Phase 2: Import to GCP ==="
for path in "${PATHS[@]}"; do
    src="${EXPORT_DIR}${path}"
    echo "Importing $path ..."
    databricks workspace import-dir "$src" "$path" \
        --profile "$GCP_PROFILE" --overwrite
done

echo "=== Phase 3: Verify ==="
AZURE_CT=$(databricks workspace list / --profile "$AZURE_PROFILE" -l --absolute | wc -l)
GCP_CT=$(databricks workspace list / --profile "$GCP_PROFILE" -l --absolute | wc -l)
echo "Azure: $AZURE_CT | GCP: $GCP_CT"
[ "$AZURE_CT" -eq "$GCP_CT" ] && echo "PASS" || echo "FAIL: Count mismatch"
```

### Export Format Reference
| Format | Extension | Preserves Outputs | Editable | Use Case |
|--------|-----------|-------------------|----------|----------|
| DBC | `.dbc` | Yes | No (binary) | Full-fidelity migration |
| SOURCE | `.py/.sql/.scala/.r` | No | Yes | Path rewrites before import |
| JUPYTER | `.ipynb` | Yes | Yes (JSON) | Jupyter ecosystem interop |

---

## 5. Method 2 — Git Folders (Repos)

If notebooks are already in Git, just re-clone in the GCP workspace. No export/import needed.

### 5.1 — Configure Git Credentials in GCP
```bash
curl -s -X PATCH \
  "https://<gcp-ws>.gcp.databricks.com/api/2.0/repos/git-credentials" \
  -H "Authorization: Bearer $GCP_TOKEN" \
  -d '{"git_provider":"gitHub","git_username":"<user>","personal_access_token":"<pat>"}'
```

### 5.2 — Clone Repo in GCP
```bash
databricks repos create \
  --url "https://github.com/org/repo.git" \
  --provider gitHub \
  --path "/Repos/<user>/repo-name" \
  --profile gcp-prod
```

### 5.3 — Bulk Clone All Repos
```python
#!/usr/bin/env python3
"""clone_all_repos.py — Clone all Azure Git Folders into GCP"""
import requests, os

AZURE_HOST  = os.environ["AZURE_HOST"]
GCP_HOST    = os.environ["GCP_HOST"]
AZURE_TOKEN = os.environ["AZURE_TOKEN"]
GCP_TOKEN   = os.environ["GCP_TOKEN"]

repos = requests.get(f"{AZURE_HOST}/api/2.0/repos",
    headers={"Authorization": f"Bearer {AZURE_TOKEN}"}).json().get("repos", [])

for repo in repos:
    try:
        requests.post(f"{GCP_HOST}/api/2.0/repos",
            headers={"Authorization": f"Bearer {GCP_TOKEN}"},
            json={"url": repo["url"], "provider": repo["provider"],
                  "path": repo["path"]}).raise_for_status()
        print(f"  OK {repo['url']}")
    except Exception as e:
        print(f"  FAIL {repo['url']}: {e}")
```

---

## 6. Method 3 — Databricks Asset Bundles (DABs) + CI/CD

DABs define notebooks, jobs, DLT pipelines, and clusters as **YAML + source files in Git**. Multiple targets in `databricks.yml` deploy the same code to Azure and GCP with cloud-specific variable overrides.

> The `resources/jobs.yml` and `resources/pipelines.yml` definitions are documented in [`Workflow_Migration.md`](./Workflow_Migration.md). This section focuses on notebooks, bundle structure, targets, and CI/CD.

### 6.1 — Repository Structure
```
my-databricks-project/
├── databricks.yml               # Bundle config with azure + gcp targets
├── resources/
│   ├── jobs.yml                 # Job definitions   (see Workflow_Migration.md)
│   ├── pipelines.yml            # DLT pipelines     (see Workflow_Migration.md)
│   └── clusters.yml             # Cluster configs
├── src/
│   ├── notebooks/
│   │   ├── ingest/raw_ingestion.py
│   │   ├── transform/silver_transform.py
│   │   └── ml/model_training.py
│   └── libraries/
│       └── path_config.py       # Cloud-agnostic path helper
├── tests/
├── .github/workflows/
│   ├── ci.yml                   # PR validation
│   ├── deploy-gcp.yml           # GCP deploy
│   └── deploy-azure.yml         # Azure deploy (coexistence)
└── README.md
```

### 6.2 — `databricks.yml` with Cross-Cloud Targets
```yaml
bundle:
  name: unilever-data-platform

variables:
  storage_root:
    description: "Root storage path (abfss:// or gs://)"
  node_type:
    description: "Compute node type"
  catalog:
    description: "Unity Catalog name"
    default: "main"
  env:
    description: "Environment label"
    default: "prod"

workspace:
  root_path: /Shared/.bundle/${bundle.name}/${var.env}

include:
  - resources/*.yml

targets:
  azure-prod:
    default: true
    workspace:
      host: https://adb-<azure-workspace-id>.azuredatabricks.net
    variables:
      storage_root: "abfss://curated@datalakeprod.dfs.core.windows.net"
      node_type: "Standard_DS3_v2"

  gcp-prod:
    workspace:
      host: https://<gcp-workspace-id>.gcp.databricks.com
    variables:
      storage_root: "gs://datalakeprod-curated"
      node_type: "n2-highmem-4"

  gcp-staging:
    workspace:
      host: https://<gcp-staging-id>.gcp.databricks.com
    variables:
      storage_root: "gs://datalakestaging-curated"
      node_type: "n2-standard-4"
      catalog: "staging"
      env: "staging"
```

### 6.3 — Cloud-Agnostic Notebook Code
```python
# src/libraries/path_config.py
def get_paths(spark, dbutils):
    """Return cloud-agnostic paths from DAB job parameters."""
    try:
        root = dbutils.widgets.get("storage_root")
    except:
        root = spark.conf.get("spark.databricks.storage_root",
                              "gs://datalakeprod-curated")
    return {
        "raw":    f"{root}/raw",
        "silver": f"{root}/silver",
        "gold":   f"{root}/gold",
    }

# In notebooks — use paths dict, never hardcode abfss:// or gs://
# paths = get_paths(spark, dbutils)
# df = spark.read.format("delta").load(paths["raw"] + "/events/")
```

### 6.4 — GitHub Actions: Deploy to GCP
```yaml
# .github/workflows/deploy-gcp.yml
name: Deploy to GCP
on:
  push:
    branches: [main]
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: gcp-production
    steps:
      - uses: actions/checkout@v4
      - uses: databricks/setup-cli@main
      - name: Validate
        env:
          DATABRICKS_HOST: ${{ secrets.GCP_WORKSPACE_HOST }}
          DATABRICKS_TOKEN: ${{ secrets.GCP_SP_TOKEN }}
        run: databricks bundle validate -t gcp-prod
      - name: Deploy
        env:
          DATABRICKS_HOST: ${{ secrets.GCP_WORKSPACE_HOST }}
          DATABRICKS_TOKEN: ${{ secrets.GCP_SP_TOKEN }}
        run: databricks bundle deploy -t gcp-prod
      - name: Smoke test
        env:
          DATABRICKS_HOST: ${{ secrets.GCP_WORKSPACE_HOST }}
          DATABRICKS_TOKEN: ${{ secrets.GCP_SP_TOKEN }}
        run: databricks bundle run -t gcp-prod etl_daily_pipeline
```

### 6.5 — Azure DevOps Pipeline
```yaml
# azure-pipelines.yml
trigger:
  branches:
    include: [main]
pool:
  vmImage: "ubuntu-latest"
stages:
  - stage: Validate
    jobs:
      - job: ValidateBundle
        steps:
          - script: curl -fsSL https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh | sh
          - script: databricks bundle validate -t gcp-prod
            env:
              DATABRICKS_HOST: $(GCP_WORKSPACE_HOST)
              DATABRICKS_TOKEN: $(GCP_SP_TOKEN)
  - stage: DeployGCP
    dependsOn: Validate
    jobs:
      - deployment: DeployToGCP
        environment: gcp-production
        strategy:
          runOnce:
            deploy:
              steps:
                - checkout: self
                - script: curl -fsSL https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh | sh
                - script: databricks bundle deploy -t gcp-prod
                  env:
                    DATABRICKS_HOST: $(GCP_WORKSPACE_HOST)
                    DATABRICKS_TOKEN: $(GCP_SP_TOKEN)
```

### 6.6 — DAB CLI Commands Reference
| Command | Purpose |
|---------|---------|
| `databricks bundle validate -t <target>` | Check config + workspace connectivity |
| `databricks bundle deploy -t <target>` | Deploy notebooks, jobs, pipelines |
| `databricks bundle run -t <target> <job>` | Trigger a specific job after deploy |
| `databricks bundle destroy -t <target>` | Remove all deployed resources |
| `databricks bundle summary -t <target>` | Show deployed resource state |
| `databricks bundle init` | Scaffold new bundle from template |

---

## 6a. Method 3a — Workspace-Native DABs (Stepping Stone)

For non-Git workspace notebooks destined for production: bundleize in the Azure workspace UI, commit to Git, then CLI deploy to GCP. **The workspace UI CANNOT deploy to a different workspace** — cross-workspace deploy requires the CLI.

### 6a.1 — Step-by-Step Workflow

**Phase A — Create Git Folder in Azure workspace:**
```bash
# Azure workspace UI: Workspace → Create → Git Folder
#   Connect to: https://github.com/org/migration-bundle.git
# Or via CLI:
databricks repos create \
  --url "https://github.com/org/migration-bundle.git" \
  --provider gitHub \
  --path "/Repos/<user>/migration-bundle" \
  --profile azure-prod
```

**Phase B — Move notebooks into Git Folder + create bundle:**
```bash
databricks workspace export-dir /Shared/etl_project ./temp-export \
  --profile azure-prod --format SOURCE
databricks workspace import-dir ./temp-export \
  /Repos/<user>/migration-bundle/src/notebooks \
  --profile azure-prod --overwrite
# In workspace UI: Git Folder → Create → Bundle (or hand-author databricks.yml)
```

**Phase C — Add GCP target, commit, deploy via CLI:**
```bash
# Edit databricks.yml — add gcp-prod target (same format as §6.2)
# Commit to Git, then from local machine or CI/CD:
databricks bundle validate -t gcp-prod
databricks bundle deploy   -t gcp-prod
```

> ⚠️ **CRITICAL:** The workspace UI can only deploy to the **same** workspace. Cross-workspace = CLI only. This makes workspace DABs a **bundleization tool**, not a migration tool by itself.

### 6a.2 — When to Use This vs Other Methods
| Scenario | Use Workspace DABs? | Better Alternative |
|----------|---------------------|--------------------|
| Non-Git notebooks → need to become CI/CD-ready | **YES** — ideal stepping stone | — |
| Already in Git | No | Method 3 (DABs + CI/CD) directly |
| Ad-hoc user notebooks, no CI/CD needed | No — overkill | Method 1 (CLI bulk) |
| Bulk lift of 1000s of notebooks | No — too slow | Method 1 (CLI) |
| Team wants DABs but lacks CLI experience | **YES** — UI-first onboarding | — |

---

## 7. Method 4 — Terraform Experimental Exporter

Use the exporter for the **initial lift** (extract the Azure workspace as IaC), then transition production workloads to DABs for ongoing operations.

### 7.1 — Provider Setup
```hcl
# providers.tf
terraform {
  required_providers {
    databricks = {
      source  = "databricks/databricks"
      version = ">= 1.50.0"
    }
  }
}
provider "databricks" {
  alias = "azure"
  host  = "https://adb-<workspace-id>.azuredatabricks.net"
  token = var.azure_token
}
provider "databricks" {
  alias                  = "gcp"
  host                   = "https://<workspace-id>.gcp.databricks.com"
  google_service_account = var.gcp_service_account
}
```

### 7.2 — Export from Azure
```bash
terraform-provider-databricks exporter \
  -host "https://adb-<id>.azuredatabricks.net" \
  -token "$AZURE_TOKEN" \
  -directory ./exported-tf \
  -services=notebooks,jobs,clusters \
  -listing=notebooks,jobs,clusters
```

### 7.3 — Refactor and Apply to GCP
```bash
cd ./exported-tf
sed -i 's/provider = databricks.azure/provider = databricks.gcp/g' *.tf
sed -i 's/Standard_DS3_v2/n2-highmem-4/g' *.tf
terraform init
terraform plan   # ALWAYS review before applying
terraform apply
```

### 7.4 — Terraform → DABs Transition
1. Pick a job from the Terraform-managed resources.
2. Create the equivalent `resources/jobs.yml` in a DAB repo (see [`Workflow_Migration.md`](./Workflow_Migration.md)).
3. Deploy via DABs: `databricks bundle deploy -t gcp-prod`.
4. Remove the job from Terraform state: `terraform state rm databricks_job.xxx`.
5. Repeat until all production jobs are DAB-managed.
6. Keep Terraform only for infra DABs cannot manage (ACLs, pools, policies, secret scopes).

---

## 8. Post-Migration: Path Rewrites (abfss → gs)

Critical for **all methods except DABs** (which use variables). Every Azure storage reference in notebook code must be rewritten for GCP.

### 8.1 — Pattern Reference
| Azure Pattern | GCP Equivalent | Example |
|---------------|----------------|---------|
| `abfss://<ctr>@<acct>.dfs.core.windows.net/<path>` | `gs://<bucket>/<path>` | `abfss://raw@datalake.dfs...net/data` → `gs://datalake-raw/data` |
| `wasbs://<ctr>@<acct>.blob.core.windows.net/<path>` | `gs://<bucket>/<path>` | `wasbs://raw@datalake.blob...net/` → `gs://datalake-raw/` |
| `/mnt/<mount>/<path>` | `gs://<bucket>/<path>` | `/mnt/datalake/raw` → `gs://datalake-raw/` |
| `dbfs:/mnt/<mount>/<path>` | `gs://<bucket>/<path>` | `dbfs:/mnt/datalake/` → `gs://datalake-raw/` |
| `spark.conf` Azure SPN keys | Remove (use GCP SA) | `fs.azure.account.key` → delete |

### 8.2 — Automated Rewrite Script
```python
#!/usr/bin/env python3
"""rewrite_paths.py — Azure → GCP path rewrites.
Usage:  python rewrite_paths.py ./notebooks --dry-run
        python rewrite_paths.py ./notebooks --apply
"""
import re, argparse
from pathlib import Path

BUCKET_MAP = {
    ("datalakeprod", "raw"):     "datalakeprod-raw",
    ("datalakeprod", "curated"): "datalakeprod-curated",
    ("datalakeprod", "sandbox"): "datalakeprod-sandbox",
}
MOUNT_MAP = {
    "/mnt/raw":      "gs://datalakeprod-raw",
    "/mnt/curated":  "gs://datalakeprod-curated",
    "dbfs:/mnt/raw": "gs://datalakeprod-raw",
}
PATTERNS = [
    (r'abfss://([^@]+)@([^.]+)\.dfs\.core\.windows\.net(/[^"\'\s]*)?',
     lambda m: f'gs://{BUCKET_MAP.get((m.group(2), m.group(1)), m.group(2) + "-" + m.group(1))}{m.group(3) or ""}'),
    (r'wasbs://([^@]+)@([^.]+)\.blob\.core\.windows\.net(/[^"\'\s]*)?',
     lambda m: f'gs://{BUCKET_MAP.get((m.group(2), m.group(1)), m.group(2) + "-" + m.group(1))}{m.group(3) or ""}'),
]

def rewrite(filepath, dry_run=True):
    with open(filepath, 'r', errors='ignore') as f:
        content = f.read()
    original, changes = content, 0
    for pat, repl in PATTERNS:
        content, n = re.subn(pat, repl, content); changes += n
    for mount, gcs in sorted(MOUNT_MAP.items(), key=lambda x: -len(x[0])):
        if mount in content:
            content = content.replace(mount, gcs); changes += 1
    if changes and not dry_run:
        with open(filepath, 'w') as f:
            f.write(content)
    return changes

parser = argparse.ArgumentParser()
parser.add_argument("directory")
parser.add_argument("--apply", action="store_true")
args = parser.parse_args()
total = sum(rewrite(str(p), not args.apply)
    for p in Path(args.directory).rglob('*')
    if p.suffix.lower() in {'.py', '.sql', '.scala', '.r', '.ipynb'})
print(f"[{'APPLIED' if args.apply else 'DRY RUN'}] {total} changes")
```

### 8.3 — Spark Config & Mount Rewrites
| Azure Config (Remove) | GCP Equivalent |
|-----------------------|----------------|
| `spark.hadoop.fs.azure.account.key.<acct>...` | Not needed — GCS uses SA on cluster |
| `fs.azure.account.oauth2.client.id/secret/endpoint` | Not needed — use Google SA |
| `spark.databricks.passthrough.enabled = true` | Remove — GCP uses SA, not AAD passthrough |

```python
# AZURE mount (remove)
dbutils.fs.mount(source="abfss://raw@dl.dfs.core.windows.net/",
    mount_point="/mnt/raw",
    extra_configs={"fs.azure.account.key...": dbutils.secrets.get("kv","key")})

# GCP option A — direct path (recommended, no mount)
df = spark.read.parquet("gs://datalakeprod-raw/data/")

# GCP option B — GCS mount (no extra_configs needed)
dbutils.fs.mount(source="gs://datalakeprod-raw", mount_point="/mnt/raw")
```
> ✅ **BEST PRACTICE:** Databricks recommends **UC external locations / Volumes** over mounts for GCP.

---

## 9. Post-Migration: Validation Checklist

| Check | How | Pass Criteria |
|-------|-----|---------------|
| Notebook count | `databricks workspace list / -l --profile <p> \| wc -l` | Azure == GCP |
| Folder structure | Compare recursive `ls` outputs | Identical tree |
| Content hash | Export SOURCE → `sha256sum` | Matching (post-rewrite) |
| No Azure paths | `grep -r "abfss://\|wasbs://\|dfs.core.windows" .` | Zero matches |
| No unmapped mounts | `grep -r "/mnt/" .` (pointing to Azure) | Zero or mapped |
| Cell outputs (DBC) | Open samples in GCP UI | Outputs render |
| Permissions | Compare via Permissions API | Grants match |

```bash
#!/bin/bash
echo "=== Residual Azure paths ==="
grep -rn "abfss://\|wasbs://\|dfs\.core\.windows" ./exported/ || echo "PASS"

echo "=== Notebook count ==="
AZ=$(databricks workspace list / --profile azure-prod -l --absolute | wc -l)
GC=$(databricks workspace list / --profile gcp-prod -l --absolute | wc -l)
echo "Azure: $AZ | GCP: $GC"
[ "$AZ" -eq "$GC" ] && echo "PASS" || echo "FAIL"
```

> Job-, pipeline-, and run-level validation is in [`Workflow_Migration.md`](./Workflow_Migration.md).

---

## 10. Recommended Hybrid Strategy

No single method covers all scenarios. Combine by notebook type:

| Notebook Category | Method | Rationale |
|-------------------|--------|-----------|
| Production ETL/ML (in Git) | DABs + CI/CD (Method 3) | Ongoing deployment, cloud-agnostic |
| Production workloads NOT in Git | Workspace DABs → CI/CD (3a → 3) | Bundleize in UI → Git → CLI deploy |
| Shared libraries in Git | Git Folders re-clone (Method 2) | Zero effort |
| Ad-hoc user notebooks (bulk) | CLI DBC export/import (Method 1) | Fastest lift, preserves outputs |
| Jobs + clusters + ACLs as IaC | Terraform Exporter (Method 4) | Initial lift, then transition to DABs |

### Phased Execution
| Phase | Weeks | What | Method(s) |
|-------|-------|------|-----------|
| 1. Inventory | 1 | Catalog notebooks: in Git vs workspace-only, prod vs ad-hoc | CLI list + scripts |
| 2. Bundleize (Git) | 2–3 | Refactor Git-based prod notebooks into DABs, deploy to Azure first | DABs (Method 3) |
| 2a. Bundleize (non-Git) | 2–3 | Move workspace-only prod notebooks into Git Folders, create bundles | Workspace DABs (3a) |
| 3. Bulk lift ad-hoc | 1–2 | CLI export DBC for user notebooks, import to GCP | CLI (Method 1) |
| 4. Re-clone Git repos | 1 | Clone all Git Folders into GCP workspace | Git Folders (Method 2) |
| 5. Path rewrites | 1–2 | Run rewrite script on SOURCE exports, fix remaining refs | `rewrite_paths.py` |
| 6. Parallel run | 3–4 | DABs deploy to both targets, compare job outputs | DABs CI/CD |
| 7. Cutover | 1+ | Disable Azure schedules, GCP primary, destroy Azure after sign-off | `bundle destroy` |

---

_See [`Workflow_Migration.md`](./Workflow_Migration.md) for Lakeflow Jobs & Pipelines migration, the per-job transformation table, and the Azure→GCP node-type mapping reference._
