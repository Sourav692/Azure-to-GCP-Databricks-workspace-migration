# Workflow Migration — Lakeflow Jobs & Pipelines (Azure → GCP Databricks)

**Unilever Migration Programme**
_Split from `Notebook_Migration_Complete_Runbook.docx`. Companion file: [`Notebook_Migration.md`](./Notebook_Migration.md)._

Lakeflow Jobs (formerly Databricks Jobs/Workflows) orchestrate multi-task workflows. Jobs and pipelines are **workspace-level objects and NOT portable across clouds**. Migration means: **extract the job/pipeline definition → transform cloud-specific attributes → recreate in GCP**.

---

## Table of Contents
1. [Migration Flow](#1-migration-flow)
2. [What Needs to Change per Job](#2-what-needs-to-change-per-job)
3. [Method A — Jobs API (Bulk Script)](#3-method-a--jobs-api-bulk-script)
4. [Method B — Terraform Exporter](#4-method-b--terraform-exporter)
5. [Method C — DABs (Recommended for Ongoing)](#5-method-c--dabs-recommended-for-ongoing)
6. [Lakeflow Declarative Pipelines (DLT/SDP)](#6-lakeflow-declarative-pipelines-dltsdp)
7. [Lakeflow Migration Method Comparison](#7-lakeflow-migration-method-comparison)
8. [Node Type Mapping Reference](#8-node-type-mapping-reference)
9. [Job & Pipeline Validation](#9-job--pipeline-validation)

---

## 1. Migration Flow

A job/pipeline cannot be "moved" — it must be re-created from its definition, with cloud-specific attributes transformed along the way.

```mermaid
flowchart LR
    subgraph AZ["Azure workspace"]
        J1["Job / Pipeline<br/>definition (JSON)"]
    end
    subgraph X["Transform"]
        T1["Map node types<br/>Standard_* → n2-*"]
        T2["Rewrite paths<br/>abfss:// → gs://"]
        T3["Strip Azure spark_conf<br/>(fs.azure.account.key)"]
        T4["Recreate pools / policies<br/>remap run_as / webhooks"]
    end
    subgraph GCP["GCP workspace"]
        G1["Job / Pipeline<br/>recreated & verified"]
    end

    J1 -->|extract| T1 --> T2 --> T3 --> T4 -->|recreate| G1

    classDef az fill:#0078d4,stroke:#004578,color:#fff;
    classDef gc fill:#1a73e8,stroke:#0b3d91,color:#fff;
    classDef tr fill:#6e7681,stroke:#30363d,color:#fff;
    class J1 az;
    class G1 gc;
    class T1,T2,T3,T4 tr;
```

**Recommended path:** Terraform Exporter for the initial lift → **DABs for ongoing operations**.

```mermaid
flowchart LR
    A["Azure jobs<br/>(existing)"] -->|"initial lift"| B["Terraform Exporter<br/>extract as HCL"]
    B -->|"apply"| C["Running on GCP"]
    C -->|"per job: author resources/jobs.yml"| D["DABs + CI/CD"]
    D -->|"terraform state rm"| E["Steady state:<br/>DAB-managed"]
    classDef step fill:#1f6feb,stroke:#0b3d91,color:#fff;
    class A,B,C,D,E step;
```

---

## 2. What Needs to Change per Job

| Job Component | Azure Value | GCP Transformation |
|---------------|-------------|--------------------|
| `node_type_id` | `Standard_DS3_v2` | Map to GCP: `n2-highmem-4` ([table](#8-node-type-mapping-reference)) |
| `notebook_path` | `/Shared/etl_pipeline` | Verify path exists in GCP workspace |
| `spark_conf` (Azure keys) | `fs.azure.account.key...` | Remove — GCP uses service account |
| `libraries` (ADLS paths) | `abfss://` paths | Rewrite to `gs://` |
| `init_scripts` | `abfss://` or `dbfs://` | Rewrite to `gs://` or workspace paths |
| storage paths in params | `abfss://<ctr>@<acct>.dfs...` | Rewrite to `gs://<bucket>/` |
| `instance_pool_id` | Azure pool ID | Recreate pool in GCP, use new ID |
| `policy_id` | Azure policy ID | Recreate policy in GCP, use new ID |
| `webhook_notifications` | Azure webhook URLs | Update to GCP-accessible endpoints |
| `run_as` (service principal) | Azure SP object ID | Map to GCP SP or user |

---

## 3. Method A — Jobs API (Bulk Script)

Best for a **one-time bulk migration** of existing jobs.

```python
#!/usr/bin/env python3
"""migrate_all_jobs.py — Bulk migrate Lakeflow Jobs Azure → GCP"""
import requests, json, os, re

AZURE_HOST  = "https://adb-<workspace-id>.azuredatabricks.net"
GCP_HOST    = "https://<workspace-id>.gcp.databricks.com"
AZURE_TOKEN = os.environ["AZURE_DATABRICKS_TOKEN"]
GCP_TOKEN   = os.environ["GCP_DATABRICKS_TOKEN"]

NODE_MAP = {
    "Standard_DS3_v2": "n2-highmem-4",
    "Standard_DS4_v2": "n2-highmem-8",
    "Standard_DS5_v2": "n2-highmem-16",
    "Standard_E8s_v3": "n2-highmem-8",
    "Standard_F8s_v2": "n2-highcpu-8",
}

def api(host, token, method, endpoint, **kw):
    r = requests.request(method, f"{host}{endpoint}",
        headers={"Authorization": f"Bearer {token}"}, **kw)
    r.raise_for_status()
    return r.json()

def transform(obj):
    """Recursively map Azure → GCP in job settings."""
    if isinstance(obj, dict):
        return {k: (NODE_MAP.get(v, v) if k == "node_type_id"
                     else transform(v))
                for k, v in obj.items()
                if k not in ("instance_pool_id", "policy_id")}
    elif isinstance(obj, list):
        return [transform(i) for i in obj]
    elif isinstance(obj, str):
        s = re.sub(r'abfss://([^@]+)@([^.]+)\.dfs\.core\.windows\.net',
                   lambda m: f'gs://{m.group(2)}-{m.group(1)}', obj)
        return re.sub(r'wasbs://([^@]+)@([^.]+)\.blob\.core\.windows\.net',
                      lambda m: f'gs://{m.group(2)}-{m.group(1)}', s)
    return obj

# List all jobs (paginated)
all_jobs, offset = [], 0
while True:
    resp = api(AZURE_HOST, AZURE_TOKEN, "GET", "/api/2.1/jobs/list",
               params={"expand_tasks": True, "offset": offset, "limit": 25})
    all_jobs.extend(resp.get("jobs", []))
    if not resp.get("has_more"): break
    offset += 25

print(f"Found {len(all_jobs)} jobs in Azure")
migrated = failed = 0
job_id_map = {}

for job in all_jobs:
    old_id = job["job_id"]
    settings = transform(job["settings"])
    # Remove Azure spark conf keys
    for jc in settings.get("job_clusters", []):
        sc = jc.get("new_cluster", {}).get("spark_conf", {})
        jc["new_cluster"]["spark_conf"] = {
            k: v for k, v in sc.items()
            if "fs.azure" not in k and "azure.account" not in k}
    try:
        new_id = api(GCP_HOST, GCP_TOKEN, "POST",
                     "/api/2.1/jobs/create", json=settings)["job_id"]
        job_id_map[old_id] = new_id; migrated += 1
        print(f"  OK  {old_id} → {new_id}  {settings.get('name','')}")
    except Exception as e:
        failed += 1; print(f"  FAIL {old_id}: {e}")

print(f"Done: {migrated} migrated, {failed} failed")
with open("job_id_mapping.json", "w") as f:
    json.dump(job_id_map, f, indent=2)
```

---

## 4. Method B — Terraform Exporter

Export jobs alongside notebooks and clusters as HCL — preserves cross-resource references (`job→notebook`, `job→cluster`). Best for the **initial lift**. See [`Notebook_Migration.md` §7](./Notebook_Migration.md#7-method-4--terraform-experimental-exporter) for provider setup and the export/apply commands; add `jobs` and `clusters` to `-services`/`-listing`.

---

## 5. Method C — DABs (Recommended for Ongoing)

A single definition deployed to Azure or GCP, with cloud-specific values injected via variables (see `databricks.yml` in [`Notebook_Migration.md` §6.2](./Notebook_Migration.md#62--databricksyml-with-cross-cloud-targets)).

```yaml
# resources/jobs.yml — single definition, deployed to Azure or GCP
resources:
  jobs:
    daily_etl:
      name: "[${var.env}] Daily ETL Pipeline"
      schedule:
        quartz_cron_expression: "0 0 6 * * ?"
        timezone_id: "Europe/London"
      email_notifications:
        on_failure:
          - data-ops@unilever.com
      job_clusters:
        - job_cluster_key: "etl_cluster"
          new_cluster:
            spark_version: "15.4.x-scala2.12"
            node_type_id: ${var.node_type}
            autoscale:
              min_workers: 2
              max_workers: 8
      tasks:
        - task_key: "ingest"
          job_cluster_key: "etl_cluster"
          notebook_task:
            notebook_path: ../src/notebooks/ingest/raw_ingestion.py
            base_parameters:
              storage_root: ${var.storage_root}
              catalog: ${var.catalog}
        - task_key: "transform"
          depends_on:
            - task_key: "ingest"
          job_cluster_key: "etl_cluster"
          notebook_task:
            notebook_path: ../src/notebooks/transform/silver_transform.py
            base_parameters:
              storage_root: ${var.storage_root}
        - task_key: "aggregate"
          depends_on:
            - task_key: "transform"
          job_cluster_key: "etl_cluster"
          notebook_task:
            notebook_path: ../src/notebooks/transform/gold_aggregation.py
            base_parameters:
              storage_root: ${var.storage_root}
```

Deploy & run:
```bash
databricks bundle deploy -t gcp-prod
databricks bundle run    -t gcp-prod daily_etl
```

---

## 6. Lakeflow Declarative Pipelines (DLT/SDP)

DLT notebook code is **cloud-agnostic — no code changes needed**. Only pipeline **configuration** (node types, storage paths, catalog/target) requires transformation.

```yaml
# resources/pipelines.yml
resources:
  pipelines:
    medallion_pipeline:
      name: "[${var.env}] Medallion Pipeline"
      catalog: ${var.catalog}
      target: "${var.env}_dlt"
      continuous: false
      libraries:
        - notebook:
            path: ../src/notebooks/ingest/raw_ingestion.py
        - notebook:
            path: ../src/notebooks/transform/silver_transform.py
      configuration:
        storage_root: ${var.storage_root}
      clusters:
        - label: "default"
          node_type_id: ${var.node_type}
          autoscale:
            min_workers: 1
            max_workers: 5
```
> Tip: `serverless: true` removes the need for a `clusters` block entirely and sidesteps node-type mapping for pipelines.

---

## 7. Lakeflow Migration Method Comparison

| Method | Best For | Automation | Ongoing? |
|--------|----------|------------|----------|
| **Jobs API script** | One-time bulk migration of existing jobs | Python/bash | No |
| **Terraform Exporter** | Jobs + notebooks + clusters as IaC | `tf plan/apply` | Not recommended |
| **DABs + CI/CD** | Production jobs needing ongoing deployment | GitHub Actions/ADO | **Yes — recommended** |

> ✅ **RECOMMENDED:** Terraform Exporter for the initial lift → DABs for ongoing operations.

---

## 8. Node Type Mapping Reference

| Azure SKU | vCPU | RAM | GCP Machine Type | Use Case |
|-----------|------|-----|------------------|----------|
| `Standard_DS3_v2` | 4 | 14 GB | `n2-highmem-4` | General ETL |
| `Standard_DS4_v2` | 8 | 28 GB | `n2-highmem-8` | Medium workloads |
| `Standard_DS5_v2` | 16 | 56 GB | `n2-highmem-16` | Large ETL/ML |
| `Standard_E8s_v3` | 8 | 64 GB | `n2-highmem-8` | Memory-optimized |
| `Standard_E16s_v3` | 16 | 128 GB | `n2-highmem-16` | Memory-optimized |
| `Standard_F8s_v2` | 8 | 16 GB | `n2-highcpu-8` | Compute-optimized |
| `Standard_NC6s_v3` | 6 | 112 GB | `a2-highgpu-1g` | GPU / ML |

---

## 9. Job & Pipeline Validation

| Check | How | Pass Criteria |
|-------|-----|---------------|
| Job count | `databricks jobs list ... \| jq '.jobs \| length'` | Azure == GCP |
| Job paths valid | List jobs → check `notebook_task` paths | All paths exist in GCP |
| Job run success | Trigger runs → check task status | All tasks succeed |
| Pipeline health | DLT UI → latest update status | All datasets green |
| No Azure paths | `grep "abfss://\|wasbs://"` job/pipeline JSON | Zero matches |
| Permissions | Compare via Permissions API | Grants match |

```bash
#!/bin/bash
echo "=== Job count ==="
AZ_J=$(databricks jobs list --profile azure-prod --output JSON | jq '.jobs | length')
GC_J=$(databricks jobs list --profile gcp-prod   --output JSON | jq '.jobs | length')
echo "Azure: $AZ_J jobs | GCP: $GC_J jobs"
[ "$AZ_J" -eq "$GC_J" ] && echo "PASS" || echo "FAIL"
```

---

_See [`Notebook_Migration.md`](./Notebook_Migration.md) for the 5 notebook-migration methods, the method decision tree, path-rewrite tooling, and the notebook validation checklist._
