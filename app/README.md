# Notebook Migration — Local App

A local web UI for migrating Databricks notebooks between workspaces, built on top of
[`migrate_notebooks_cli.py`](../migrate_notebooks_cli.py). It runs entirely on your
machine and **reuses your existing `databricks` CLI auth** — nothing is hosted, no
credentials are entered into the app.

The app is a thin launcher: it builds the command line and runs the script. Every
safety rail (dry-run, root-overwrite guard, conflict handling) and the audit trail
live in the script, not here.

> **Scope:** notebooks only. Jobs, pipelines, clusters, ACLs, and secrets use the
> other tools — see [`../docs/Migration_Methods_Guide.md`](../docs/Migration_Methods_Guide.md).

## Setup (once)

```bash
# 1. Databricks CLI v0.205+ on PATH
databricks --version

# 2. Authenticate BOTH workspaces (OAuth U2M). Profile names are your choice;
#    the app reads them from ~/.databrickscfg.
databricks auth login --host <SOURCE-workspace-url> --profile aws-prod      # or azure-prod
databricks auth login --host <TARGET-workspace-url> --profile gcp-prod

# 3. Install the app's Python deps into a virtual environment (recommended)
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r app/requirements.txt
```

## Run

```bash
source .venv/bin/activate          # if not already active
streamlit run app/app.py
```

It opens in your browser at `http://localhost:8501`.

## Using it

**Migrate tab**
1. Pick the **source** and **target** profiles. A green check confirms each is logged
   in; a red error gives you the exact `databricks auth login` command to fix it.
2. Add paths to migrate — type them, or use **Browse the source workspace** to click
   through folders and add them.
3. Set options: format (DBC keeps cell outputs; SOURCE is editable), mode
   (Full / Only-new / Changed-only), and conflict policy for changed-only.
4. Click **Preview (dry-run)** first — it shows exactly what would happen, with no
   writes. Then tick the confirmation box and click **Run migration**.

**Audit dashboard tab**
Reads the local audit manifests in `audit-logs/` and shows runs, per-notebook records,
status breakdown, and a CSV export. Populated automatically after each real run.

## Notes & safety

- **Dry-run defaults on.** The real run is gated behind an explicit confirmation tick.
- **Root-overwrite is refused** for `/Shared`, `/Users`, `/Repos`, `/` unless you opt
  in under *Danger zone* — this prevents wiping an entire target tree.
- **UC Volume/Table audit sinks are off by default.** Local manifests (which power the
  dashboard) are always written. Enable the UC sinks under *Audit sinks (advanced)*
  and supply your own table/volume/warehouse if you want a queryable audit in the
  target workspace.
- **Stateless, like the script.** Re-runs overwrite (in Full mode); notebooks deleted
  at the source are not removed on the target. For incremental sync with pruning, use
  DABs — see the methods guide.
- Anything you can do in the app maps to a flag on `migrate_notebooks_cli.py`; the app
  prints the exact command it runs, so you can copy it into a terminal or CI.
