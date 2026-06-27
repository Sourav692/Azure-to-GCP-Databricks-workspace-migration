# Notebook Migration — Capability Test Plan (App version)

A hands-on test plan for exercising every capability of the notebook migration framework
**through the local Streamlit app** (`app/app.py`). For the CLI equivalents, see
[`migrate_notebooks_cli_USAGE.md`](./migrate_notebooks_cli_USAGE.md).

- **Source (AWS):** profile `aws-prod` · **Target (GCP):** profile `gcp-prod`
- **Keep your real content safe:** use **Target prefix = `/Shared/_mig_test`** for every write
  test so nothing maps 1:1 over existing notebooks.
- **Small source:** `/Users/sourav.banerjee@databricks.com/folder1` (2 notebooks) is handy.

All controls below live on the **➜ Migrate** tab unless noted.

## Capability test matrix

| # | Capability | Steps in the app | What success looks like | Writes? |
|---|------------|------------------|--------------------------|---------|
| 1 | Dry-run preview | Add path `…/folder1` → **Preview (dry-run)** | "would migrate 2 notebook(s)", no writes streamed | Read-only |
| 2 | SOURCE format | Add `…/folder1`; Format = **SOURCE**; Target prefix = `/Shared/_mig_test`; Preview → tick confirm → **Run** | `.py` files at scratch path, cell outputs dropped | Scratch |
| 3 | DBC format | Add `…/folder1`; Format = **DBC**; prefix = `/Shared/_mig_test_dbc`; **Run** | Notebooks at scratch path with outputs intact | Scratch |
| 4 | Target-prefix mapping | Set **Target prefix** = `/Shared/_mig_test`; **Run** | Source tree mirrored under the prefix (not 1:1) | Scratch |
| 5 | Only-new (additive) | Mode = **Only new**; prefix scratch; **Run twice** | 2nd run: `already-on-target=N, new=0`, nothing overwritten | Scratch |
| 6 | Changed-only (incremental) | Mode = **Changed only**; Run; edit 1 source notebook in the workspace; **Run** again | `new=0 modified=1 unchanged=…`; only edited one re-imported | Scratch |
| 7 | Conflict detection | Mode = **Changed only**, **On conflict = target** (also try source/skip); edit same notebook on both sides; **Run** | `conflicts=1`, resolved per policy; `target` → CONFLICT-KEPT-TARGET audit row | Scratch |
| 8 | Skip-repos vs include | Add home dir path; **Preview** with **Skip Git/Repo folders** ✓, then uncheck and Preview again | 6 notebooks vs 17 notebooks + 360 files | Read-only |
| 9 | Notebooks-only | Add home dir; **uncheck** Skip Git/Repo folders, **tick** Notebooks only; **Preview** | 17 notebooks, no "+ file(s)" | Read-only |
| 10 | Verify counts | Keep **Verify counts after migrate** ✓; **Run** a scratch path | `verify: source=N target=N -> OK` in output | Scratch |
| 11 | No-overwrite | Format = DBC, tick **Do not overwrite existing**; re-run the #3 path | Existing target left untouched | Scratch |
| 12 | Audit — 3 sinks | Expand **Audit sinks (advanced)**, tick UC Volume + UC Delta table (fill table/volume/warehouse); **Run** | Rows in local + volume + table | Scratch + audit |
| 13 | Query / view audit | Open the **📊 Audit dashboard** tab | Runs, records, metrics, status breakdown visible | Read-only |
| 14 | Audit sink toggles | Leave UC Volume/Table **off** (default) in advanced; **Run** | Only the local manifest written | Scratch (local only) |
| 15 | Multiple paths | Add several paths to **Selected paths**; **Run** | All migrated under one run_id | Scratch |
| 16 | Safety guard | Add `/Users/sourav.banerjee@databricks.com`; Mode = **Full**, Format = DBC, **no prefix**; **Run** | Refused with guidance, **no delete issued** | Read-only (refused) |
| 17 | Dashboard + export | After runs, **📊 Audit dashboard** → filter by run/status → **Download CSV** | Metrics/records update; CSV downloads | — |

## Notes for the app version

- `--show-audit` (CLI) → the **📊 Audit dashboard** tab is the equivalent (it reads the local manifests).
- `--paths-file` has no app field — use the **Selected paths** list (#15) instead.
- `--allow-root-overwrite` is the **Danger zone** checkbox (leave off for test #16).

## Suggested order

Read-only first (1, 8, 9, 13, 16) → incremental (5, 6, 7) → formats & mapping (2, 3, 4, 11)
→ audit (12, 14) → dashboard (17).

## Cleanup

Everything wrote under `/Shared/_mig_test*`, so per scratch prefix:

```bash
databricks workspace delete /Shared/_mig_test --recursive -p gcp-prod
```

The audit table/volume retain the test run rows — filter them by `run_id`, or point tests at a
throwaway table via the advanced audit fields (or leave the UC sinks off).
