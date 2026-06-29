#!/usr/bin/env python3
"""
Local Streamlit front-end for notebook migration.

This is a THIN LAUNCHER over ../migrate_notebooks_cli.py — it builds the command
line and shells out to that script. All migration logic, safety rails, and the
audit trail stay in the script. The app adds: profile pickers (reusing your local
`databricks` CLI auth), a workspace folder browser, the important options as
controls, a Preview→Run flow, and a dashboard over the local audit manifests.

Run it:
    pip install -r requirements.txt
    streamlit run app/app.py
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #
REPO_ROOT = Path(__file__).resolve().parent.parent
NOTEBOOK_SCRIPT = REPO_ROOT / "migrate_notebooks_cli.py"
DEFAULT_AUDIT_DIR = REPO_ROOT / "audit-logs"
DATABRICKS_CFG = Path(os.path.expanduser("~/.databrickscfg"))
PROTECTED_ROOTS = {"/", "/Shared", "/Users", "/Repos"}

st.set_page_config(page_title="Databricks Notebook Migration", page_icon="📓", layout="wide")


# --------------------------------------------------------------------------- #
# CLI helpers (all read-only; cached so reruns don't hammer the network)
# --------------------------------------------------------------------------- #
def parse_profiles(cfg_path: Path) -> dict[str, dict]:
    """Parse ~/.databrickscfg into {profile_name: {key: value}}. Skips the
    internal __settings__ section. Tolerant of `;`/`#` comments."""
    profiles: dict[str, dict] = {}
    cur: str | None = None
    if not cfg_path.exists():
        return profiles
    for raw in cfg_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
            cur = None if name == "__settings__" else name
            if cur is not None:
                profiles.setdefault(cur, {})
            continue
        if cur and "=" in line:
            k, v = line.split("=", 1)
            profiles[cur][k.strip()] = v.strip()
    return profiles


@st.cache_data(ttl=60, show_spinner=False)
def whoami(cli_bin: str, profile: str) -> tuple[bool, str]:
    """Return (ok, userName-or-error) for a profile via `current-user me`."""
    try:
        proc = subprocess.run(
            [cli_bin, "current-user", "me", "--output", "json", "--profile", profile],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return (False, f"'{cli_bin}' not found on PATH")
    if proc.returncode != 0:
        return (False, (proc.stderr or proc.stdout).strip() or "auth failed")
    try:
        return (True, json.loads(proc.stdout).get("userName", "?"))
    except Exception:
        return (True, "?")


@st.cache_data(ttl=30, show_spinner=False)
def ws_list(cli_bin: str, profile: str, path: str) -> list[dict]:
    """Immediate children of a workspace path. [] on error/empty."""
    try:
        proc = subprocess.run(
            [cli_bin, "workspace", "list", path, "--output", "json", "--profile", profile],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except Exception:
        return []
    objs = data.get("objects", data) if isinstance(data, dict) else data
    return objs or []


def run_and_stream(cmd: list[str], cwd: Path, *, label: str = "Running…") -> int:
    """Run a command, streaming combined stdout/stderr into a live code block.

    Wrapped in st.status so the run shows an explicit in-progress / complete /
    error state (visibility of system status) instead of a silent code block."""
    buf: list[str] = []
    rc = 127
    with st.status(label, expanded=True) as status:
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
        except FileNotFoundError as e:
            status.update(label="Could not launch migration", state="error")
            st.error(f"Cannot launch migration: {e}")
            return 127
        assert proc.stdout is not None
        placeholder = st.empty()
        for line in proc.stdout:
            buf.append(line.rstrip("\n"))
            placeholder.code("\n".join(buf[-600:]), language="log")
        rc = proc.wait()
        if rc == 0:
            status.update(label="Finished — exit code 0", state="complete")
        else:
            status.update(label=f"Finished with errors — exit code {rc}", state="error")
    if rc == 0:
        st.success("Migration finished cleanly (exit code 0).")
    else:
        st.error(f"Finished with errors — exit code {rc} "
                 "(2 = auth, 1 = a path failed/mismatch).")
    return rc


def load_audit_rows(audit_dir: Path) -> list[dict]:
    """Prefer the cumulative JSONL; fall back to per-run JSON manifests."""
    rows: list[dict] = []
    jsonl = audit_dir / "migration_audit_all.jsonl"
    if jsonl.exists():
        for line in jsonl.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
        return rows
    for f in sorted(audit_dir.glob("migration_audit_*.json")):
        try:
            rows.extend(json.loads(f.read_text()).get("records", []))
        except Exception:
            pass
    return rows


# --------------------------------------------------------------------------- #
# Sidebar — global config
# --------------------------------------------------------------------------- #
if not NOTEBOOK_SCRIPT.exists():
    st.error(f"Cannot find {NOTEBOOK_SCRIPT}. Run this app from inside the project "
             "(expected `migrate_notebooks_cli.py` one level up from app/).")
    st.stop()

st.sidebar.title("⚙️ Configuration")
st.sidebar.caption("Global settings — apply to both tabs.")
cli_bin = st.sidebar.text_input("databricks CLI binary", value="databricks",
                                help="Path to the databricks CLI (default: on PATH).")
audit_dir = Path(st.sidebar.text_input("Audit directory", value=str(DEFAULT_AUDIT_DIR),
                                        help="Where local audit manifests are written/read."))
if st.sidebar.button("🔄 Refresh profiles / auth cache"):
    st.cache_data.clear()
    st.rerun()

profiles = parse_profiles(DATABRICKS_CFG)
profile_names = list(profiles.keys())

st.sidebar.markdown("---")
if not profile_names:
    st.sidebar.warning(f"No profiles found in {DATABRICKS_CFG}.\n\n"
                       "Run `databricks auth login --host <url> --profile <name>` first.")
else:
    st.sidebar.caption(f"{len(profile_names)} profile(s) in ~/.databrickscfg")

st.title("📓 Databricks Notebook Migration")
st.caption("Local front-end over `migrate_notebooks_cli.py` — uses your existing "
           "`databricks` CLI auth. Notebooks only (jobs/pipelines/ACLs use other tools).")

tab_migrate, tab_audit = st.tabs(["➜  Migrate", "📊  Audit dashboard"])


# --------------------------------------------------------------------------- #
# Tab 1 — Migrate
# --------------------------------------------------------------------------- #
with tab_migrate:
    if not profile_names:
        st.info("Add at least one CLI profile (see the sidebar) to start.")
        st.stop()

    def fmt(p: str) -> str:
        host = profiles.get(p, {}).get("host", "")
        return f"{p} — {host}" if host else p

    # Pre-select sensible defaults: source ~ aws/azure, target ~ gcp.
    def pick_default(substrings: list[str]) -> int:
        for i, n in enumerate(profile_names):
            if any(s in n.lower() for s in substrings):
                return i
        return 0

    st.subheader("1 · Connect workspaces", divider="gray")
    with st.container(border=True):
        c1, c2 = st.columns(2)
        with c1:
            src = st.selectbox("Source workspace (profile)", profile_names,
                               index=pick_default(["aws", "azure", "source"]), format_func=fmt)
            ok_s, who_s = whoami(cli_bin, src)
            if ok_s:
                st.success(f"✓ Authenticated as {who_s}")
            else:
                st.error(f"✗ Not authenticated: {who_s} — run "
                         f"`databricks auth login --profile {src}`")
        with c2:
            tgt = st.selectbox("Target workspace (profile)", profile_names,
                               index=pick_default(["gcp", "target", "dest"]), format_func=fmt)
            ok_t, who_t = whoami(cli_bin, tgt)
            if ok_t:
                st.success(f"✓ Authenticated as {who_t}")
            else:
                st.error(f"✗ Not authenticated: {who_t} — run "
                         f"`databricks auth login --profile {tgt}`")

        if src == tgt:
            st.warning("⚠️ Source and target are the same profile — double-check this is intentional.")

    st.subheader("2 · Choose what to migrate", divider="gray")
    st.caption("Add one or more source workspace folders or notebooks — browse the tree below, "
               "or type a path and press **Add**.")
    st.session_state.setdefault("paths", [])

    pc1, pc2 = st.columns([4, 1])
    with pc1:
        new_path = st.text_input("Add a workspace path", value="",
                                 placeholder="/Shared/unilever-retail-demo",
                                 label_visibility="collapsed")
    with pc2:
        if st.button("➕ Add", width="stretch") and new_path.strip():
            p = new_path.strip()
            if p not in st.session_state.paths:
                st.session_state.paths.append(p)
            st.rerun()

    with st.expander("🗂️  Browse the source workspace"):
        st.session_state.setdefault("browse_dir", "/")
        bd = st.session_state.browse_dir
        nav1, nav2 = st.columns([1, 5])
        with nav1:
            if st.button("⬆️ Up", disabled=(bd == "/")):
                st.session_state.browse_dir = "/" + "/".join(bd.strip("/").split("/")[:-1])
                st.rerun()
        with nav2:
            st.code(bd, language="text")
        if st.button(f"➕ Add this folder ({bd})") and bd not in st.session_state.paths:
            st.session_state.paths.append(bd)
            st.rerun()
        children = ws_list(cli_bin, src, bd)
        if not children:
            st.caption("No children, or path not accessible with the source profile.")
        for obj in children:
            otype, opath = obj.get("object_type", ""), obj.get("path", "")
            label = opath.rstrip("/").split("/")[-1] or opath
            cc1, cc2 = st.columns([5, 1])
            if otype == "DIRECTORY":
                if cc1.button(f"📁 {label}", key=f"dir_{opath}"):
                    st.session_state.browse_dir = opath
                    st.rerun()
            else:
                cc1.write(f"📄 {label}  ·  _{otype}_")
            if cc2.button("➕", key=f"add_{opath}", help=f"Add {opath} to the migration list") \
                    and opath not in st.session_state.paths:
                st.session_state.paths.append(opath)
                st.rerun()

    if st.session_state.paths:
        st.write("**Selected paths:**")
        for i, p in enumerate(list(st.session_state.paths)):
            rc1, rc2 = st.columns([6, 1])
            rc1.code(p, language="text")
            if rc2.button("🗑️", key=f"rm_{i}", help="Remove this path"):
                st.session_state.paths.pop(i)
                st.rerun()
    else:
        st.caption("No paths selected yet.")

    st.subheader("3 · Options", divider="gray")
    o1, o2, o3 = st.columns(3)
    with o1:
        fmt_choice = st.radio("Format", ["DBC", "SOURCE"],
                              help="DBC preserves cell outputs (binary). SOURCE is editable "
                                   "files on disk but drops outputs.")
        target_prefix = st.text_input("Target prefix (optional)", value="",
                                      placeholder="/Shared/_migrated",
                                      help="Prepend to each path on the target. Empty = same path (1:1).")
    with o2:
        mode = st.radio("Mode", ["Full (overwrite)", "Only new", "Changed only"],
                        help="Full re-imports everything. Only-new adds missing notebooks "
                             "(never overwrites). Changed-only syncs new + modified.")
        on_conflict = "target"
        if mode == "Changed only":
            on_conflict = st.selectbox(
                "On conflict (changed on both sides)", ["target", "source", "skip"],
                help="Resolution when an object changed on both sides. Without the UC audit "
                     "table, content differences can't be attributed to a side, so they ALL "
                     "count as conflicts: 'target' keeps the target (safest — but your source "
                     "edit won't propagate), 'source' overwrites with source (propagates "
                     "edits), 'skip' defers. Pick 'source' if you just want source edits to sync.")
    with o3:
        is_full = mode == "Full (overwrite)"
        _na = " — N/A in Full mode (applies to Only-new / Changed-only)" if is_full else ""
        skip_repos = st.checkbox("Skip Git/Repo folders", value=True, disabled=is_full,
                                 help="On by default. A Repo should be re-cloned from Git on "
                                      "the target, not copied as loose objects. Uncheck to "
                                      "walk into Repos." + _na)
        notebooks_only = st.checkbox("Notebooks only (skip files)", value=False, disabled=is_full,
                                     help="Ignore workspace FILE objects (.py/.json/.whl/...); "
                                          "migrate notebooks only." + _na)
        verify = st.checkbox("Verify counts after migrate", value=True,
                             help="After migrating, re-list source and target and confirm the "
                                  "notebook counts match.")
    if is_full:
        st.caption("ℹ️ **Full mode copies the whole folder** via DBC/SOURCE — **Skip-repos / "
                   "Notebooks-only do not apply** (disabled above; the copy includes Git/Repo "
                   "folders and non-notebook files regardless). To migrate notebooks while "
                   "skipping Repos/files, switch to **Only-new** or **Changed-only**. Full mode "
                   "also can't overwrite a user home directory (e.g. `/Users/you@co.com`) — pick "
                   "specific subfolders or use the per-notebook modes for those.")
    else:
        st.caption("ℹ️ **Skip-repos / Notebooks-only** apply in this mode — they filter, "
                   "per-object, which notebooks/files are copied.")

    with st.expander("🧾  Audit sinks (advanced)"):
        st.caption("Local manifests are always written (they power the dashboard). The UC "
                   "Volume/Table sinks need access to those objects on the target workspace.")
        audit_volume_on = st.checkbox("Also copy audit to a UC Volume", value=False)
        audit_volume = st.text_input("UC Volume folder", value="",
                                     placeholder="dbfs:/Volumes/<cat>/<schema>/<vol>/migration_audit",
                                     disabled=not audit_volume_on)
        audit_table_on = st.checkbox("Also insert audit into a UC Delta table", value=False)
        ac1, ac2 = st.columns(2)
        audit_table = ac1.text_input("UC table", value="",
                                     placeholder="<catalog>.<schema>.migration_audit",
                                     disabled=not audit_table_on)
        warehouse_id = ac2.text_input("SQL warehouse id", value="",
                                      disabled=not audit_table_on)

    with st.expander("⚠️  Danger zone"):
        allow_root = st.checkbox(
            "Allow overwrite of a top-level root (/Shared, /Users, /Repos, /)", value=False,
            help="DBC overwrite deletes-then-imports. On a root this wipes the whole target "
                 "tree. Leave OFF unless you are certain.")

    selected_roots = [p for p in st.session_state.paths if p.rstrip("/") in PROTECTED_ROOTS or p == "/"]
    if selected_roots and is_full and fmt_choice == "DBC" and not allow_root:
        st.warning(f"Selected top-level root(s) {selected_roots} with DBC overwrite will be "
                   "refused by the script unless you enable the Danger-zone option.")

    # --- build the command ---------------------------------------------------
    def build_cmd(dry_run: bool) -> list[str]:
        cmd = [sys.executable, str(NOTEBOOK_SCRIPT),
               "--source-profile", src, "--target-profile", tgt,
               "--format", fmt_choice, "--databricks-bin", cli_bin,
               "--audit-dir", str(audit_dir), "--yes"]
        if st.session_state.paths:
            cmd += ["--paths", *st.session_state.paths]
        if target_prefix.strip():
            cmd += ["--target-prefix", target_prefix.strip()]
        if mode == "Only new":
            cmd += ["--only-new"]
        elif mode == "Changed only":
            cmd += ["--changed-only", "--on-conflict", on_conflict]
        # Full mode: always overwrites (the CLI default). No additive sub-option — for an
        # additive copy use Only-new; --no-overwrite is CLI-only (it can't skip-and-continue).
        if not verify:
            cmd += ["--no-verify"]
        # Skip-repos / Notebooks-only only affect the per-notebook modes; the Full-mode
        # whole-folder copy ignores them, so don't emit them there (keeps the CLI's
        # scope/preview output honest about what actually gets copied).
        if mode != "Full (overwrite)":
            if not skip_repos:
                cmd += ["--no-skip-repos"]
            if notebooks_only:
                cmd += ["--notebooks-only"]
        if allow_root:
            cmd += ["--allow-root-overwrite"]
        # Audit: local always on; volume/table opt-in.
        if not audit_volume_on:
            cmd += ["--no-audit-volume"]
        elif audit_volume.strip():
            cmd += ["--audit-volume", audit_volume.strip()]
        if not audit_table_on:
            cmd += ["--no-audit-table"]
        else:
            if audit_table.strip():
                cmd += ["--audit-table", audit_table.strip()]
            if warehouse_id.strip():
                cmd += ["--warehouse-id", warehouse_id.strip()]
        if dry_run:
            cmd += ["--dry-run"]
        return cmd

    st.subheader("4 · Preview & run", divider="gray")
    can_run = bool(st.session_state.paths) and ok_s and ok_t
    if not st.session_state.paths:
        st.info("Add at least one path above to enable preview and run.")
    elif not (ok_s and ok_t):
        st.info("Fix the authentication errors above before running.")
    else:
        prefix_note = f"`{target_prefix.strip()}`" if target_prefix.strip() else "_1:1 (same path)_"
        st.markdown(
            f"**Ready** — {len(st.session_state.paths)} path(s) · "
            f"`{src}` → `{tgt}` · format **{fmt_choice}** · mode **{mode}** · prefix {prefix_note}"
        )

    st.caption("Always **Preview (dry-run)** first — it streams what would happen without writing.")
    b1, b2 = st.columns(2)
    with b1:
        if st.button("👁️ Preview (dry-run)", width="stretch", disabled=not can_run):
            cmd = build_cmd(dry_run=True)
            st.code(" ".join(shlex.quote(c) for c in cmd), language="bash")
            run_and_stream(cmd, cwd=REPO_ROOT, label="Previewing (dry-run)…")
    with b2:
        confirm = st.checkbox("I previewed this and want to write to the target",
                              help="Required before a real run — guards against accidental writes.")
        if st.button("🚀 Run migration", type="primary", width="stretch",
                     disabled=not (can_run and confirm)):
            cmd = build_cmd(dry_run=False)
            st.code(" ".join(shlex.quote(c) for c in cmd), language="bash")
            run_and_stream(cmd, cwd=REPO_ROOT, label="Running migration…")
            st.cache_data.clear()  # so the dashboard picks up the new run


# --------------------------------------------------------------------------- #
# Tab 2 — Audit dashboard
# --------------------------------------------------------------------------- #
with tab_audit:
    st.subheader("Audit dashboard", divider="gray")
    st.caption(f"Reading local audit manifests from `{audit_dir}`")
    if st.button("🔄 Reload audit data"):
        st.rerun()

    rows = load_audit_rows(audit_dir)
    if not rows:
        st.info("No audit records yet. Run a migration (with local audit on) to populate this.")
        st.stop()

    df = pd.DataFrame(rows)
    # Normalise expected columns.
    for col in ("run_id", "migrated_at", "notebook_name", "status", "operator",
                "source_path", "target_path", "source_host", "target_host"):
        if col not in df.columns:
            df[col] = None

    with st.container(border=True):
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Runs", df["run_id"].nunique())
        m2.metric("Notebook records", len(df))
        m3.metric("Distinct notebooks", df["notebook_name"].replace("", pd.NA).nunique())
        last = df["migrated_at"].dropna().max()
        m4.metric("Last activity", str(last)[:19] if last else "—")

    st.subheader("Status breakdown", divider="gray")
    status_counts = df["status"].fillna("(none)").value_counts()
    st.bar_chart(status_counts)

    st.subheader("Runs", divider="gray")
    runs = (df.groupby("run_id")
              .agg(records=("run_id", "size"),
                   first_at=("migrated_at", "min"),
                   operator=("operator", "first"),
                   statuses=("status", lambda s: ", ".join(sorted(set(map(str, s))))),
                   source=("source_host", "first"),
                   target=("target_host", "first"))
              .reset_index()
              .sort_values("first_at", ascending=False))
    st.dataframe(runs, width="stretch", hide_index=True)

    st.subheader("Records", divider="gray")
    run_filter = st.selectbox("Filter by run", ["(all)"] + runs["run_id"].tolist())
    status_filter = st.multiselect("Filter by status", sorted(df["status"].dropna().unique().tolist()))
    view = df.copy()
    if run_filter != "(all)":
        view = view[view["run_id"] == run_filter]
    if status_filter:
        view = view[view["status"].isin(status_filter)]
    show_cols = [c for c in ("migrated_at", "run_id", "notebook_name", "language", "status",
                             "source_path", "target_path", "operator") if c in view.columns]
    st.dataframe(view[show_cols], width="stretch", hide_index=True)
    st.download_button("⬇️ Download filtered records (CSV)",
                       view.to_csv(index=False).encode(), "migration_audit_filtered.csv", "text/csv")
