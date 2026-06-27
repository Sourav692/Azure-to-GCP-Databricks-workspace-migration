#!/usr/bin/env python3
"""
migrate_jobs_dab.py — Automate AWS -> GCP Databricks JOB migration via Databricks Asset Bundles (DABs).

Built for the case where source jobs were created MANUALLY in the UI (no existing IaC):
it reverse-engineers each live job into bundle YAML, fixes the cross-cloud (AWS->GCP)
specifics it safely can, flags the rest, validates, and (when you ask) deploys to GCP.

Pipeline per run:
  inventory (source jobs)
    -> scaffold bundle (databricks.yml with aws-prod + gcp-prod targets; schedules land PAUSED)
    -> generate   (databricks bundle generate job ...  pulls job config + referenced notebooks)
    -> transform  (s3://->gs://, map node types, drop aws_attributes/instance_profile_arn)
    -> lint       (flag remaining AWS-isms for manual review — file:line)
    -> validate   (databricks bundle validate -t gcp-prod)
    -> deploy      [gated: only with --deploy + confirmation]
    -> run         [optional: --run, after a successful deploy]
    -> audit       (local manifest: what was migrated, by whom, status)

Notes
-----
* `bundle generate` downloads the notebooks a job references into the bundle's source dir,
  so `bundle deploy` re-uploads them to GCP — the job's own notebooks come along for free.
  (Notebooks NOT referenced by a job still go through migrate_notebooks_cli.py.)
* Transform is best-effort and intentionally conservative. It will NOT silently ship an
  AWS-shaped cluster: anything it can't safely convert is surfaced by the lint report and
  must be hand-fixed before deploy. Cross-cloud equivalence (node types, buckets, IAM) is a
  human decision — this script automates the mechanical 80% and makes the rest visible.

Prerequisites
-------------
  databricks --version
  databricks auth login --host <aws> --profile aws-prod
  databricks auth login --host <gcp> --profile gcp-prod
  # PyYAML is optional but recommended for structural transforms:  pip install pyyaml

Examples
--------
  # 1) List the source jobs (then pick ids/names to migrate)
  python3 migrate_jobs_dab.py --list

  # 2) Generate + transform + lint + validate for two jobs (no deploy yet)
  python3 migrate_jobs_dab.py --job-ids 858240203161002 251124898699267

  # 3) Migrate ALL jobs and actually deploy to GCP (schedules land paused)
  python3 migrate_jobs_dab.py --all --deploy

  # 4) Deploy and smoke-run one job
  python3 migrate_jobs_dab.py --job-names "Unilever Retail Medallion" --deploy --run

  # 5) Preview every command without executing
  python3 migrate_jobs_dab.py --all --deploy --dry-run
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# Defaults match the Unilever AWS->GCP engagement; override on the CLI.
DEFAULT_SOURCE_PROFILE = "aws-prod"
DEFAULT_TARGET_PROFILE = "gcp-prod"
DEFAULT_BUNDLE_DIR = "./jobs-bundle"
DEFAULT_BUNDLE_NAME = "unilever-jobs-migration"

# Approximate AWS -> GCP node-type equivalents. VERIFY these for your workload/SKUs;
# override with --node-type-map <file.json>. Unmapped types are left as-is and flagged by lint.
DEFAULT_NODE_TYPE_MAP = {
    "i3.xlarge": "n2-highmem-4",
    "i3.2xlarge": "n2-highmem-8",
    "i3.4xlarge": "n2-highmem-16",
    "m5.large": "n2-standard-2",
    "m5.xlarge": "n2-standard-4",
    "m5.2xlarge": "n2-standard-8",
    "m5d.large": "n2-standard-2",
    "m5d.xlarge": "n2-standard-4",
    "m5d.2xlarge": "n2-standard-8",
    "r5.xlarge": "n2-highmem-4",
    "r5d.xlarge": "n2-highmem-4",
    "c5.xlarge": "c2-standard-4",
    "c5.2xlarge": "c2-standard-8",
}

# Patterns the lint pass flags as "needs manual review" (checked against transformed YAML).
AWS_ISM_PATTERNS = [
    (r"aws_attributes", "AWS-only cluster attributes block — remove or replace for GCP."),
    (r"instance_profile_arn", "AWS IAM instance profile — GCP uses a GCE service account."),
    (r"arn:aws:", "AWS ARN reference — repoint to a GCP equivalent."),
    (r"\bs3://", "S3 URI left after transform — confirm the gs:// bucket/path."),
    (r"\bs3a://", "S3A URI — repoint to gs://."),
    (r"ebs_volume_(type|count|size)", "AWS EBS volume setting — not applicable on GCP."),
    (r"zone_id\s*:", "AWS availability zone — set a GCP zone or omit for auto."),
    (r"\b(spot_bid_price_percent|first_on_demand)\b", "AWS spot settings — use GCP preemptible/availability instead."),
]

AUDIT_FIELDS = (
    "run_id", "migrated_at", "source_job_id", "job_name", "bundle_key", "target",
    "generate_status", "validate_status", "deploy_status", "run_status",
    "operator", "source_host", "target_host",
)

try:
    import yaml  # type: ignore  # optional; enables structural transforms
    HAVE_YAML = True
except Exception:  # noqa: BLE001
    HAVE_YAML = False


def log(msg: str, level: str = "INFO") -> None:
    print(f"{datetime.now():%H:%M:%S} [{level}] {msg}", flush=True)


def run(cmd, *, check=True, capture=True, dry_run=False, cwd=None):
    """Run a CLI command. capture=False streams output live (for long bundle ops)."""
    printable = " ".join(cmd)
    if dry_run:
        log(f"DRY-RUN  {printable}" + (f"   (cwd={cwd})" if cwd else ""))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    log(f"$ {printable}", level="CMD")
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                          capture_output=capture, text=True, cwd=cwd)
    if check and proc.returncode != 0:
        if capture:
            log((proc.stdout or "").strip(), level="ERR")
            log((proc.stderr or "").strip(), level="ERR")
        raise RuntimeError(f"command failed ({proc.returncode}): {printable}")
    return proc


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def slugify(name: str, job_id) -> str:
    """A valid, stable bundle resource key from a job name (+id for uniqueness)."""
    base = re.sub(r"[^A-Za-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    base = base or "job"
    return f"{base}_{job_id}"


def profile_host(cli: str, profile: str) -> str:
    proc = run([cli, "auth", "env", "--profile", profile], check=False)
    if proc.returncode == 0 and proc.stdout:
        m = re.search(r"https://[A-Za-z0-9._-]*databricks[A-Za-z0-9._-]*", proc.stdout)
        if m:
            return m.group(0).rstrip("/")
    return ""


def confirm(prompt: str) -> bool:
    if not sys.stdin.isatty():
        log("non-interactive shell and --yes not set; aborting deploy. Re-run with --yes.",
            level="ERR")
        return False
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


# --------------------------------------------------------------------------- #
# Inventory + selection
# --------------------------------------------------------------------------- #
def list_jobs(cli: str, profile: str) -> list[dict]:
    """Return [{job_id, name}] for all jobs on the source workspace."""
    proc = run([cli, "jobs", "list", "--output", "json", "--profile", profile], check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    items = data if isinstance(data, list) else data.get("jobs", []) or []
    out = []
    for j in items:
        jid = j.get("job_id") or j.get("id")
        name = (j.get("settings") or {}).get("name") or j.get("name") or ""
        if jid is not None:
            out.append({"job_id": jid, "name": name})
    return out


def print_jobs(jobs: list[dict]) -> None:
    if not jobs:
        log("no jobs found on source.")
        return
    width = max((len(str(j["job_id"])) for j in jobs), default=6)
    print(f"  {'JOB_ID'.ljust(width)}  NAME")
    print(f"  {'-' * width}  {'-' * 40}")
    for j in sorted(jobs, key=lambda x: x["name"].lower()):
        print(f"  {str(j['job_id']).ljust(width)}  {j['name']}")


def select_jobs(jobs, ids, names, take_all) -> list[dict]:
    if take_all:
        return jobs
    chosen, idset = [], {str(i) for i in (ids or [])}
    wanted_names = {n.lower() for n in (names or [])}
    for j in jobs:
        if str(j["job_id"]) in idset or j["name"].lower() in wanted_names:
            chosen.append(j)
    # Report any requested ids/names we couldn't find.
    found_ids = {str(j["job_id"]) for j in chosen}
    for missing in idset - found_ids:
        log(f"job id not found on source: {missing}", level="WARN")
    found_names = {j["name"].lower() for j in chosen}
    for missing in wanted_names - found_names:
        log(f"job name not found on source: {missing}", level="WARN")
    return chosen


# --------------------------------------------------------------------------- #
# Scaffold
# --------------------------------------------------------------------------- #
DATABRICKS_YML = """\
# Generated by migrate_jobs_dab.py — AWS -> GCP job migration bundle.
bundle:
  name: {name}

# Pull in the per-job resource files written by `bundle generate job --config-dir resources`.
include:
  - resources/*.yml

targets:
  # Source workspace (read-only here; used by `bundle generate`).
  {src_profile}:
    workspace:
      profile: {src_profile}

  # Target workspace. Production mode keeps real names; schedules land PAUSED so
  # nothing fires on deploy — review, then unpause when you're ready to cut over.
  {tgt_profile}:
    mode: production
    presets:
      trigger_pause_status: PAUSED
    workspace:
      profile: {tgt_profile}
      root_path: /Workspace/Users/${{workspace.current_user.userName}}/.bundle/${{bundle.name}}/${{bundle.target}}
"""


def scaffold_bundle(bundle_dir, name, src_profile, tgt_profile, dry_run) -> None:
    yml = os.path.join(bundle_dir, "databricks.yml")
    if dry_run:
        log(f"DRY-RUN  would scaffold bundle at {bundle_dir} (databricks.yml, resources/, src/)")
        return
    os.makedirs(os.path.join(bundle_dir, "resources"), exist_ok=True)
    os.makedirs(os.path.join(bundle_dir, "src"), exist_ok=True)
    if os.path.exists(yml):
        log(f"bundle exists, reusing: {yml}")
        return
    with open(yml, "w") as f:
        f.write(DATABRICKS_YML.format(name=name, src_profile=src_profile, tgt_profile=tgt_profile))
    log(f"wrote {yml}")


def generate_job(cli, bundle_dir, src_profile, job, dry_run, force) -> bool:
    key = slugify(job["name"], job["job_id"])
    # The bundle has multiple targets and no default, so every bundle command needs
    # --target. Generate reads from the SOURCE workspace, whose target is named after
    # the source profile (see DATABRICKS_YML); that target also supplies the auth.
    cmd = [cli, "bundle", "generate", "job",
           "--existing-job-id", str(job["job_id"]),
           "--target", src_profile,
           "--key", key,
           "--config-dir", "resources",
           "--source-dir", "src"]
    if force:
        cmd.append("--force")
    proc = run(cmd, check=False, capture=True, dry_run=dry_run, cwd=bundle_dir)
    job["bundle_key"] = key
    if dry_run:
        return True
    if proc.returncode != 0:
        log((proc.stderr or proc.stdout or "").strip()[:300], level="ERR")
        return False
    return True


# --------------------------------------------------------------------------- #
# Transform (AWS -> GCP)
# --------------------------------------------------------------------------- #
def _walk_transform(node, nodemap, changes):
    """Recursively mutate a loaded-YAML structure in place."""
    if isinstance(node, dict):
        for k in list(node.keys()):
            v = node[k]
            if k in ("aws_attributes",):
                del node[k]
                changes.append("dropped aws_attributes")
                continue
            if k == "instance_profile_arn":
                del node[k]
                changes.append("dropped instance_profile_arn")
                continue
            if k in ("node_type_id", "driver_node_type_id") and isinstance(v, str) and v in nodemap:
                node[k] = nodemap[v]
                changes.append(f"{k}: {v} -> {nodemap[v]}")
                continue
            if isinstance(v, str) and ("s3://" in v or "s3a://" in v):
                node[k] = v.replace("s3a://", "gs://").replace("s3://", "gs://")
                changes.append(f"{k}: s3 -> gs")
            else:
                _walk_transform(v, nodemap, changes)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if isinstance(v, str) and ("s3://" in v or "s3a://" in v):
                node[i] = v.replace("s3a://", "gs://").replace("s3://", "gs://")
                changes.append("list item: s3 -> gs")
            else:
                _walk_transform(v, nodemap, changes)


def transform_resources(bundle_dir, nodemap, dry_run) -> list[str]:
    """Apply safe AWS->GCP edits to generated resource YAML. Returns a change log."""
    files = sorted(glob.glob(os.path.join(bundle_dir, "resources", "*.yml")) +
                   glob.glob(os.path.join(bundle_dir, "resources", "*.yaml")))
    if dry_run:
        log("DRY-RUN  would transform generated resource YAML (s3->gs, node types, strip aws_attributes)")
        return []
    if not files:
        log("no resource files to transform (nothing generated).", level="WARN")
        return []
    changes: list[str] = []
    for path in files:
        if HAVE_YAML:
            with open(path) as f:
                doc = yaml.safe_load(f)
            file_changes: list[str] = []
            _walk_transform(doc, nodemap, file_changes)
            if file_changes:
                with open(path, "w") as f:
                    yaml.safe_dump(doc, f, sort_keys=False, default_flow_style=False)
        else:
            # Fallback: line-level s3->gs only; structural edits left to the lint report.
            with open(path) as f:
                text = f.read()
            new = text.replace("s3a://", "gs://").replace("s3://", "gs://")
            file_changes = ["s3 -> gs (text)"] if new != text else []
            if file_changes:
                with open(path, "w") as f:
                    f.write(new)
        for c in file_changes:
            changes.append(f"{os.path.basename(path)}: {c}")
    if not HAVE_YAML:
        log("PyYAML not installed — only s3->gs text replace applied. "
            "Install pyyaml for node-type mapping + aws_attributes removal.", level="WARN")
    for c in changes:
        log(f"  transform: {c}")
    return changes


def lint_resources(bundle_dir, dry_run) -> list[str]:
    """Grep transformed YAML for AWS-isms that need a human. Returns findings."""
    if dry_run:
        log("DRY-RUN  would lint resources for AWS-isms")
        return []
    findings = []
    files = sorted(glob.glob(os.path.join(bundle_dir, "resources", "*.yml")) +
                   glob.glob(os.path.join(bundle_dir, "resources", "*.yaml")))
    for path in files:
        with open(path) as f:
            for n, line in enumerate(f, 1):
                for pat, hint in AWS_ISM_PATTERNS:
                    if re.search(pat, line):
                        findings.append(f"{os.path.basename(path)}:{n}  {line.strip()[:80]}  -> {hint}")
    if findings:
        log("-" * 64)
        log(f"LINT: {len(findings)} AWS-ism(s) need manual review before deploy:", level="WARN")
        for fnd in findings:
            log(f"  {fnd}", level="WARN")
        log("-" * 64)
    else:
        log("lint: no AWS-isms detected in generated resources.")
    return findings


# --------------------------------------------------------------------------- #
# Validate / deploy / run
# --------------------------------------------------------------------------- #
def bundle_validate(cli, bundle_dir, target, dry_run) -> bool:
    proc = run([cli, "bundle", "validate", "--target", target],
               check=False, capture=False, dry_run=dry_run, cwd=bundle_dir)
    return True if dry_run else proc.returncode == 0


def bundle_deploy(cli, bundle_dir, target, dry_run) -> bool:
    proc = run([cli, "bundle", "deploy", "--target", target],
               check=False, capture=False, dry_run=dry_run, cwd=bundle_dir)
    return True if dry_run else proc.returncode == 0


def bundle_run(cli, bundle_dir, target, key, dry_run) -> bool:
    proc = run([cli, "bundle", "run", key, "--target", target],
               check=False, capture=False, dry_run=dry_run, cwd=bundle_dir)
    return True if dry_run else proc.returncode == 0


# --------------------------------------------------------------------------- #
# Audit (local manifest)
# --------------------------------------------------------------------------- #
def write_audit(rows, run_id, audit_dir, dry_run) -> None:
    if dry_run:
        log(f"DRY-RUN  would write job-migration audit ({len(rows)} row(s)) to {audit_dir}")
        return
    os.makedirs(audit_dir, exist_ok=True)
    csv_path = os.path.join(audit_dir, f"job_migration_{run_id}.csv")
    json_path = os.path.join(audit_dir, f"job_migration_{run_id}.json")
    jsonl_path = os.path.join(audit_dir, "job_migration_all.jsonl")
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=AUDIT_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    with open(json_path, "w") as f:
        json.dump({"run_id": run_id, "generated_at": iso_now(),
                   "count": len(rows), "records": rows}, f, indent=2, default=str)
    with open(jsonl_path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
    log(f"audit: {csv_path}  (+ .json, + {os.path.basename(jsonl_path)})")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Automate AWS->GCP Databricks job migration via DABs.")
    ap.add_argument("--list", action="store_true", help="List source jobs and exit (no migration).")
    ap.add_argument("--job-ids", nargs="+", default=None, help="Source job id(s) to migrate.")
    ap.add_argument("--job-names", nargs="+", default=None, help="Source job name(s) to migrate (exact).")
    ap.add_argument("--all", action="store_true", help="Migrate every job on the source workspace.")
    ap.add_argument("--name-regex", default=None,
                    help="Further filter selected jobs by a regex on the job name (for batching by team/domain).")
    ap.add_argument("--skip", type=int, default=0,
                    help="Skip the first N selected jobs (deterministic order by job_id) — for batching.")
    ap.add_argument("--limit", type=int, default=None,
                    help="Process at most N jobs after --skip — slice a large inventory into batches.")
    ap.add_argument("--generate-parallelism", type=int, default=1,
                    help="Concurrent `bundle generate` calls (default 1). Raise (e.g. 8) for 1000s of jobs.")
    ap.add_argument("--source-profile", default=DEFAULT_SOURCE_PROFILE)
    ap.add_argument("--target-profile", default=DEFAULT_TARGET_PROFILE)
    ap.add_argument("--target", default=None,
                    help="DABs target name to validate/deploy against (default: --target-profile).")
    ap.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)
    ap.add_argument("--bundle-name", default=DEFAULT_BUNDLE_NAME)
    ap.add_argument("--node-type-map", default=None,
                    help="JSON file overriding/extending the AWS->GCP node-type map.")
    ap.add_argument("--no-transform", action="store_true", help="Skip the AWS->GCP transform pass.")
    ap.add_argument("--no-lint", action="store_true", help="Skip the AWS-ism lint report.")
    ap.add_argument("--no-validate", action="store_true", help="Skip `bundle validate`.")
    ap.add_argument("--deploy", action="store_true", help="Actually deploy to GCP (gated by confirmation).")
    ap.add_argument("--run", action="store_true", help="Run each job after a successful deploy.")
    ap.add_argument("--force", action="store_true", help="Overwrite previously generated bundle files.")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without executing.")
    ap.add_argument("--yes", "-y", action="store_true", help="Skip the deploy confirmation prompt.")
    ap.add_argument("--databricks-bin", default="databricks", help="Path to the databricks CLI.")
    ap.add_argument("--no-audit", action="store_true", help="Skip the local audit manifest.")
    ap.add_argument("--audit-dir", default="./audit-logs")
    args = ap.parse_args()

    cli = args.databricks_bin
    args.target = args.target or args.target_profile   # deploy/validate target name
    nodemap = dict(DEFAULT_NODE_TYPE_MAP)
    if args.node_type_map:
        try:
            with open(args.node_type_map) as f:
                nodemap.update(json.load(f))
        except OSError as e:
            log(f"cannot read --node-type-map: {e}", level="ERR")
            return 2

    # Connectivity (read-only) + operator/host capture.
    operator = "?"
    for label, prof in (("source", args.source_profile), ("target", args.target_profile)):
        proc = run([cli, "current-user", "me", "--output", "json", "--profile", prof], check=False)
        if proc.returncode != 0:
            log(f"cannot authenticate {label} profile '{prof}'. Run: "
                f"databricks auth login --profile {prof}", level="ERR")
            return 2
        who = json.loads(proc.stdout).get("userName", "?") if proc.stdout.strip() else "?"
        log(f"{label} '{prof}' OK as {who}")
        if label == "target":
            operator = who
    source_host = profile_host(cli, args.source_profile)
    target_host = profile_host(cli, args.target_profile)

    jobs = list_jobs(cli, args.source_profile)

    if args.list:
        log(f"{len(jobs)} job(s) on source '{args.source_profile}':")
        print_jobs(jobs)
        return 0

    selected = select_jobs(jobs, args.job_ids, args.job_names, args.all)
    if not selected:
        log("no jobs selected. Use --list to see them, then --job-ids/--job-names/--all.", level="WARN")
        print_jobs(jobs)
        return 0

    # Scale controls: optional name filter, then a deterministic slice for batching
    # a large inventory (1000s of jobs) into smaller, reviewable bundles.
    total_matched = len(selected)
    if args.name_regex:
        rx = re.compile(args.name_regex)
        selected = [j for j in selected if rx.search(j["name"] or "")]
    selected.sort(key=lambda j: int(j["job_id"]) if str(j["job_id"]).isdigit() else 0)
    if args.skip:
        selected = selected[args.skip:]
    if args.limit is not None:
        selected = selected[:args.limit]
    if (args.name_regex or args.skip or args.limit is not None):
        log(f"batch slice: {len(selected)} job(s) selected "
            f"(from {total_matched} matched; skip={args.skip}, limit={args.limit}, "
            f"name_regex={args.name_regex or '-'})")
    if not selected:
        log("no jobs left after filter/slice.", level="WARN")
        return 0

    run_id = new_run_id()
    log("=" * 64)
    log("AWS -> GCP job migration via DABs")
    log(f"run id         : {run_id}")
    log(f"source profile : {args.source_profile}   target profile: {args.target_profile}")
    log(f"bundle         : {args.bundle_name}  @ {args.bundle_dir}  (target={args.target})")
    log(f"jobs selected  : {len(selected)}  -> {', '.join(str(j['job_id']) for j in selected)}")
    log(f"transform={not args.no_transform}  lint={not args.no_lint}  "
        f"validate={not args.no_validate}  deploy={args.deploy}  run={args.run}  dry-run={args.dry_run}")
    log(f"yaml engine    : {'PyYAML (structural)' if HAVE_YAML else 'text-only (install pyyaml for full transform)'}")
    log("=" * 64)

    scaffold_bundle(args.bundle_dir, args.bundle_name, args.source_profile,
                    args.target_profile, args.dry_run)

    # Generate each job's YAML + sources (optionally in parallel for large inventories).
    def _do_generate(job):
        log(f"GENERATE  job {job['job_id']}  ({job['name']})")
        ok = generate_job(cli, args.bundle_dir, args.source_profile, job, args.dry_run, args.force)
        if not ok:
            log(f"generate failed for job {job['job_id']}", level="ERR")
        return job, ok

    rows, gen_ok = [], []
    log("-" * 64)
    if args.generate_parallelism > 1 and not args.dry_run:
        log(f"generating {len(selected)} job(s) with parallelism={args.generate_parallelism}")
        with ThreadPoolExecutor(max_workers=args.generate_parallelism) as ex:
            gen_results = list(ex.map(_do_generate, selected))
    else:
        gen_results = [_do_generate(j) for j in selected]

    for job, ok in gen_results:
        rows.append({
            "run_id": run_id, "migrated_at": iso_now(), "source_job_id": job["job_id"],
            "job_name": job["name"], "bundle_key": job.get("bundle_key", ""),
            "target": args.target, "generate_status": "OK" if ok else "FAILED",
            "validate_status": "", "deploy_status": "", "run_status": "",
            "operator": operator, "source_host": source_host, "target_host": target_host,
        })
        if ok:
            gen_ok.append(job)
    if not gen_ok and not args.dry_run:
        log("nothing generated successfully; stopping.", level="ERR")
        if not args.no_audit:
            write_audit(rows, run_id, args.audit_dir, args.dry_run)
        return 1

    # Transform + lint.
    if not args.no_transform:
        log("-" * 64)
        transform_resources(args.bundle_dir, nodemap, args.dry_run)
    lint_findings = [] if args.no_lint else lint_resources(args.bundle_dir, args.dry_run)

    # Validate.
    validated = True
    if not args.no_validate:
        log("-" * 64)
        log(f"VALIDATE  (target={args.target})")
        validated = bundle_validate(cli, args.bundle_dir, args.target, args.dry_run)
        for r in rows:
            r["validate_status"] = "OK" if validated else "FAILED"
        if not validated:
            log("bundle validate failed — fix the resources above, then re-run. Not deploying.",
                level="ERR")

    # Deploy (gated).
    deployed = False
    if args.deploy and validated:
        if lint_findings and not args.yes:
            log(f"{len(lint_findings)} unresolved AWS-ism(s) flagged above.", level="WARN")
        if args.dry_run:
            bundle_deploy(cli, args.bundle_dir, args.target, True)
        elif args.yes or confirm(
                f"Deploy {len(gen_ok)} job(s) to '{args.target}' "
                f"({target_host}, schedules PAUSED)? [y/N] "):
            log("-" * 64)
            log(f"DEPLOY  (target={args.target})")
            deployed = bundle_deploy(cli, args.bundle_dir, args.target, args.dry_run)
            for r in rows:
                r["deploy_status"] = "OK" if deployed else "FAILED"
        else:
            log("deploy aborted — bundle generated/validated but not deployed.")
    elif args.deploy and not validated:
        log("skipping deploy because validate failed.", level="WARN")

    # Run (optional, after deploy).
    if args.run:
        if not (deployed or args.dry_run):
            log("--run requested but deploy did not succeed; skipping run.", level="WARN")
        else:
            for job in gen_ok:
                log("-" * 64)
                log(f"RUN  {job['bundle_key']}")
                rok = bundle_run(cli, args.bundle_dir, args.target, job["bundle_key"], args.dry_run)
                for r in rows:
                    if r["source_job_id"] == job["job_id"]:
                        r["run_status"] = "OK" if rok else "FAILED"

    if not args.no_audit:
        write_audit(rows, run_id, args.audit_dir, args.dry_run)

    # Summary.
    log("=" * 64)
    log("SUMMARY")
    for r in rows:
        bits = [f"gen={r['generate_status'] or '-'}"]
        if r["validate_status"]:
            bits.append(f"validate={r['validate_status']}")
        if r["deploy_status"]:
            bits.append(f"deploy={r['deploy_status']}")
        if r["run_status"]:
            bits.append(f"run={r['run_status']}")
        log(f"  job {r['source_job_id']}  ({r['job_name']})  [{', '.join(bits)}]")
    if lint_findings:
        log(f"{len(lint_findings)} AWS-ism(s) flagged — review before unpausing schedules.", level="WARN")
    log("=" * 64)
    if not args.deploy:
        log("Generated + validated only. Re-run with --deploy to push to GCP (schedules land paused).")
    else:
        log("Deployed with schedules PAUSED. Review jobs on GCP, then unpause to cut over.")
    log("Reminder: secret scopes, UC grants, and target tables must already exist on GCP "
        "(see Migration_Cutover_Runbook.md). Notebooks a job references are carried by the bundle.")

    failed = any(r["generate_status"] == "FAILED" or r["deploy_status"] == "FAILED"
                 or r["run_status"] == "FAILED" for r in rows) or not validated
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("interrupted", level="ERR")
        sys.exit(130)
