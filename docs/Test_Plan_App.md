# Notebook Migration — Capability Test Plan (App version)

A hands-on test plan for exercising every capability of the notebook migration framework
**through the local Streamlit app** (`app/app.py`). For the CLI equivalents, see
[`migrate_notebooks_cli_USAGE.md`](./migrate_notebooks_cli_USAGE.md).

- **Source (AWS):** profile `aws-prod` · **Target (GCP):** profile `gcp-prod`
- **Keep your real content safe:** use **Target prefix = `/Shared/_mig_test`** for every write
  test so nothing maps 1:1 over existing notebooks.
- **Small source:** `/Users/sourav.banerjee@databricks.com/folder1` (2 notebooks) is handy.

All controls below live on the **➜ Migrate** tab unless noted.

## Options — what to enter in each field

Recommended values for the **Options** panel. For write tests, always keep **Target prefix** set
to a scratch path so nothing maps 1:1 onto real notebooks.

| Field | What to enter | App default | Notes |
|-------|---------------|-------------|-------|
| **Format** | `DBC` for fidelity tests; `SOURCE` to test editable export (#2) | `DBC` | DBC preserves cell outputs (binary); SOURCE writes `.py`/`.sql` on disk but drops outputs |
| **Target prefix (optional)** | `/Shared/_mig_test` for every write test | empty (1:1) | Empty maps each source path to the **same** path on the target — real-cutover only. A scratch prefix keeps tests off your real tree |
| **Mode** | `Full (overwrite)` for most; `Only new` (#4); `Changed only` (#5, #6) | `Full (overwrite)` | Full re-imports everything; Only-new adds missing notebooks (never overwrites); Changed-only syncs new + modified |
| **On conflict** *(Changed-only only)* | `target` (safest); also try `source` / `skip` | `target` | Field appears only when Mode = Changed only. The interactive `prompt` policy isn't usable from the GUI |
| **Skip Git/Repo folders** | ✓ **ON** | ON | Repos are re-cloned from Git on the target, not copied as loose objects. Uncheck only for #7/#8 |
| **Notebooks only (skip files)** | **OFF** (tick only for #8) | OFF | Skips workspace FILE objects (`.py`/`.json`/`.whl`/…); migrates notebooks only |
| **Do not overwrite existing (Full mode)** | **OFF** (tick for #10) | OFF | Full-mode only; leaves existing target objects untouched |
| **Verify counts after migrate** | ✓ **ON** | ON | Adds `verify: source=N target=N -> OK` to the run output |

### Audit sinks (advanced)

The screenshot values are the **FE-engagement defaults** — use them for runs that should land in the
shared audit table/volume. For isolated testing, leave both UC sinks **off** (the local manifest is
always written and powers the dashboard).

| Field | What to enter (FE engagement) | Isolated-test alternative |
|-------|-------------------------------|---------------------------|
| **Also copy audit to a UC Volume** | ✓ ON | OFF |
| **UC Volume folder** | `dbfs:/Volumes/gcp_ws/unilever_migration/landing/migration_audit` | — |
| **Also insert audit into a UC Delta table** | ✓ ON | OFF |
| **UC table** | `gcp_ws.unilever_migration.migration_audit` | — |
| **SQL warehouse id** | `25006e8fd0d7afac` | — |

> These three are the script's built-in defaults (`migrate_notebooks_cli.py` `DEFAULT_AUDIT_*`). If you
> tick a UC sink but leave its box **blank**, the app omits the flag and the CLI falls back to exactly
> these same values — so a blank field with the box ticked still writes to the FE `gcp_ws.unilever_migration`
> objects. To target a throwaway table instead, type your own value here.

### Danger zone

| Field | What to enter | Notes |
|-------|---------------|-------|
| **Allow overwrite of a top-level root** | **OFF** (always, for tests) | Leave off so the #15 safety guard fires and the root overwrite is refused |

## Capability test matrix

| # | Capability | Steps in the app | What success looks like | Writes? |
|---|------------|------------------|--------------------------|---------|
| 1 | Dry-run preview | Add path `…/folder1` → **Preview (dry-run)** | "would migrate 2 notebook(s)", no writes streamed | Read-only |
| 2 | SOURCE format | Add `…/folder1`; Format = **SOURCE**; Target prefix = `/Shared/_mig_test`; Preview → tick confirm → **Run** | `.py` files at scratch path, cell outputs dropped | Scratch |
| 3 | DBC format | Add `…/folder1`; Format = **DBC**; prefix = `/Shared/_mig_test_dbc`; **Run** | Notebooks at scratch path with outputs intact | Scratch |
| 4 | Only-new (additive) | Mode = **Only new**; prefix scratch; **Run twice** | 2nd run: `already-on-target=N, new=0`, nothing overwritten | Scratch |
| 5 | Changed-only (incremental) | Mode = **Changed only**; Run; edit 1 source notebook in the workspace; **Run** again | `new=0 modified=1 unchanged=…`; only edited one re-imported | Scratch |
| 6 | Conflict detection | Mode = **Changed only**, **On conflict = target** (also try source/skip); edit same notebook on both sides; **Run** | `conflicts=1`, resolved per policy; `target` → CONFLICT-KEPT-TARGET audit row | Scratch |
| 7 | Skip-repos vs include | Add home dir path; **Preview** with **Skip Git/Repo folders** ✓, then uncheck and Preview again | 6 notebooks vs 17 notebooks + 360 files | Read-only |
| 8 | Notebooks-only | Add home dir; **uncheck** Skip Git/Repo folders, **tick** Notebooks only; **Preview** | 17 notebooks, no "+ file(s)" | Read-only |
| 9 | Verify counts | Keep **Verify counts after migrate** ✓; **Run** a scratch path | `verify: source=N target=N -> OK` in output | Scratch |
| 10 | No-overwrite | Format = DBC, tick **Do not overwrite existing**; re-run the #3 path | Existing target left untouched | Scratch |
| 11 | Audit — 3 sinks | Expand **Audit sinks (advanced)**, tick UC Volume + UC Delta table (fill table/volume/warehouse); **Run** | Rows in local + volume + table | Scratch + audit |
| 12 | Query / view audit | Open the **📊 Audit dashboard** tab | Runs, records, metrics, status breakdown visible | Read-only |
| 13 | Audit sink toggles | Leave UC Volume/Table **off** (default) in advanced; **Run** | Only the local manifest written | Scratch (local only) |
| 14 | Multiple paths | Add several paths to **Selected paths**; **Run** | All migrated under one run_id | Scratch |
| 15 | Safety guard | Add `/Users/sourav.banerjee@databricks.com`; Mode = **Full**, Format = DBC, **no prefix**; **Run** | Refused with guidance, **no delete issued** | Read-only (refused) |
| 16 | Dashboard + export | After runs, **📊 Audit dashboard** → filter by run/status → **Download CSV** | Metrics/records update; CSV downloads | — |

## Test run results — 2026-06-27 (executed through the app)

Full pass executed via the Streamlit app against `aws-prod` → `gcp-prod`. **16/16 PASS.**
Source fixtures `_mig_test_src/{nbA,nbB,nbC}` were created/edited via the CLI to drive #4–#6;
all writes went to `/Shared/_mig_test*` and were cleaned up afterward. Counts differ from the
original doc estimates because `folder1` now has 3 notebooks and fixtures were added — the
*capabilities* all behaved correctly.

| # | Capability | Result | Evidence |
|---|------------|--------|----------|
| 1 | Dry-run preview | ✅ PASS | `would migrate 3 notebook(s)`, all `DRY-RUN`, exit 0 |
| 2 | SOURCE format | ✅ PASS | `--format SOURCE`, 3 notebooks imported, exit 0 |
| 3 | DBC format | ✅ PASS | DBC import + `verify: source=3 target=3 -> OK`; 3 notebooks at target |
| 4 | Only-new (additive) | ✅ PASS | `source notebooks=3 new=1 already-on-target=2`; only nbC imported |
| 5 | Changed-only (incremental) | ✅ PASS | `new=0 modified=2 unchanged=1`; edited nbA re-imported, nbB skipped |
| 6 | Conflict detection | ✅ PASS | `conflicts=1` on nbA (edited both sides) → `keep TARGET` (table baseline) |
| 7 | Skip-repos vs include | ✅ PASS | skip ON `source notebooks=9`; OFF `source notebooks=19` + `skipping 360 FILE` |
| 8 | Notebooks-only | ✅ PASS | `source notebooks=19`, no file-skip warning (FILEs ignored) |
| 9 | Verify counts | ✅ PASS | `verify: source=3 target=3 -> OK` in output |
| 10 | No-overwrite | ✅ PASS | `--no-overwrite` refused to clobber existing target (exit 1, target untouched) |
| 11 | Audit — 3 sinks | ✅ PASS | `local` + `volume (2 files)` + `table (inserted 3, ok)` |
| 12 | Query / view audit | ✅ PASS | dashboard: Runs=16, records=30, status chart, runs/records tables |
| 13 | Audit sink toggles | ✅ PASS | default UC off → `volume: skipped, table: skipped`, local only |
| 14 | Multiple paths | ✅ PASS | folder1 + _mig_test_src migrated under one run_id |
| 15 | Safety guard | ✅ PASS | home-dir Full DBC **refused** with guidance, `FAILED`, no delete (exit 1) |
| 16 | Dashboard + export | ✅ PASS | Download-CSV button functional |

**Notes:** #10 and #15 exit with code 1 *by design* (no-overwrite refusal / safety-guard refusal) —
that is the intended "did not clobber" signal, not a failure. The app's `st.status` correctly
surfaced each run's complete/error state and the streamed log.

## Preconditions / workspace setup for the incremental tests (#4–#6)

All three match notebooks **by path** (source path → target path under your scratch prefix) and all
three need a **baseline copy already on the target** before the change you make will register. A
notebook is only "modified" when its `modified_at` advances — that happens only when you actually
**save** an edit in the workspace.

**Step 0 — seed a baseline (do this once, before #4–#6).** Run a migration so the target has copies.
For **#6 the baseline run must have the UC Delta audit table ON** — conflict detection reads its
merge-base (`source_modified_at`/`target_modified_at` per path) *only* from that table, never from the
local manifest.

| Test | Mode | UC audit table | Change to make in the workspace (after the baseline run) |
|------|------|----------------|-----------------------------------------------------------|
| **#4 Only-new** | Only new | optional | **Create a new notebook** on the *source* (e.g. `…/folder1/nb3`). To prove no-overwrite, also edit an existing source notebook — its target copy must stay untouched. (For the "run twice, no change" variant, make no change → `new=0`.) |
| **#5 Changed-only** | Changed only | optional | **Open one *source* notebook, edit a cell, save.** Only that one re-imports (`modified=1`). Edit the source, not the target — a target-only edit counts as *unchanged* so the source is never clobbered. |
| **#6 Conflict** | Changed only | **required ON** | **Edit + save the *same* notebook on BOTH sides** — the source copy *and* the migrated target copy under `/Shared/_mig_test/…`. Both `modified_at` then exceed the baseline → `conflicts=1`. Re-seed the both-sides edit before retrying with On-conflict = `source` / `skip` (each successful run rewrites the baseline). |

> ⚠️ **#6 gotcha:** without the UC Delta audit table sink turned on, Changed-only silently falls back
> to a plain source-vs-target compare and can **never** report a conflict — you'll only ever see
> `modified` or `unchanged`. Enable **Audit sinks → "Also insert audit into a UC Delta table"** (table
> `gcp_ws.unilever_migration.migration_audit`, warehouse `25006e8fd0d7afac`) for both the baseline and
> the conflict run.

## Notes for the app version

- `--show-audit` (CLI) → the **📊 Audit dashboard** tab is the equivalent (it reads the local manifests).
- `--paths-file` has no app field — use the **Selected paths** list (#14) instead.
- `--allow-root-overwrite` is the **Danger zone** checkbox (leave off for test #15).

## Suggested order

Read-only first (1, 7, 8, 12, 15) → incremental (4, 5, 6) → formats (2, 3, 10)
→ audit (11, 13) → dashboard (16).

## Cleanup

Everything wrote under `/Shared/_mig_test*`, so per scratch prefix:

```bash
databricks workspace delete /Shared/_mig_test --recursive -p gcp-prod
```

The audit table/volume retain the test run rows — filter them by `run_id`, or point tests at a
throwaway table via the advanced audit fields (or leave the UC sinks off).
