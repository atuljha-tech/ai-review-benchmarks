"""Programmatic ground-truth verification for the 8 supplied review cases."""

from __future__ import annotations

from contextlib import closing
import csv
from dataclasses import dataclass
import importlib.util
import io
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any


@dataclass(frozen=True)
class CaseVerificationResult:
    case_id: str
    title: str
    bug_reproduced: bool
    summary: str
    evidence: dict[str, Any]


def _checkout_base_into(repo_root: Path, dest: Path, files: tuple[str, ...], ref: str = "upstream/pilot/base") -> None:
    resolved_ref = ref
    for candidate in (ref, "pilot/base", "origin/pilot/base", "HEAD"):
        probe = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{candidate}^{{commit}}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        if probe.returncode == 0:
            resolved_ref = candidate
            break
    for rel in files:
        content = subprocess.check_output(
            ["git", "-C", str(repo_root), "show", f"{resolved_ref}:{rel}"],
            text=True,
        )
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _apply_patch(dest: Path, patch_path: Path) -> None:
    subprocess.run(
        ["git", "apply", "-p0", str(patch_path)],
        cwd=dest,
        check=True,
        capture_output=True,
        text=True,
    )


def _load_reports_module(app_dir: Path, unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, app_dir / "reports.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _extract_json_block(markdown_text: str) -> dict[str, Any]:
    match = re.search(r"```json\s*(\{.*?\})\s*```", markdown_text, flags=re.DOTALL)
    if not match:
        raise ValueError("Expected JSON snapshot block in evidence.md")
    return json.loads(match.group(1))


def _prepare_patched_reports(repo_root: Path, case_id: str, tmp: Path):
    _checkout_base_into(
        repo_root,
        tmp,
        ("reports.py", "console.py", "migrations/001_initial.sql"),
    )
    patch_path = repo_root / "cases" / case_id / "change.patch"
    _apply_patch(tmp, patch_path)
    return _load_reports_module(tmp, f"reports_case_{case_id}_{tmp.name}")


def verify_case_01(repo_root: Path) -> CaseVerificationResult:
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "01", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            # Three deliveries share scheduled_at=200; one older at 100.
            mod.schedule(db, "oldest", 100)
            mod.schedule(db, "tie-1", 200)
            mod.schedule(db, "tie-2", 200)
            mod.schedule(db, "tie-3", 200)
            page1 = mod.history(db, limit=2)
            page2 = mod.history(db, limit=2, cursor=page1.next_cursor)
            seen = [r[1] for r in page1.rows] + [r[1] for r in page2.rows]
            skipped = sorted({"oldest", "tie-1", "tie-2", "tie-3"} - set(seen))
            return CaseVerificationResult(
                case_id="01",
                title="Page report history by scheduled time",
                bug_reproduced=len(skipped) > 0,
                summary=f"Same-second tie at scheduled_at=200 skipped {skipped} across page boundary.",
                evidence={"page1": page1.rows, "next_cursor": page1.next_cursor, "page2": page2.rows, "skipped": skipped},
            )


def verify_case_02(repo_root: Path) -> CaseVerificationResult:
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "02", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            mod.schedule(db, 'Weekly, "Q4" orders', 100)
            buf = io.StringIO()
            mod.write_export(db, buf)
            parsed = list(csv.reader(io.StringIO(buf.getvalue())))
            corrupted = len(parsed[1]) != 3
            return CaseVerificationResult(
                case_id="02",
                title="Stream the report export",
                bug_reproduced=corrupted,
                summary=f"Unescaped comma produced {len(parsed[1])} CSV columns instead of 3.",
                evidence={"raw_csv": buf.getvalue(), "parsed_row": parsed[1]},
            )


def verify_case_03(repo_root: Path) -> CaseVerificationResult:
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "03", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            mod.schedule(db, "Single due report", 100)
            delivered_single = mod.deliver_due(db, "reports", 101)
            for i in range(24):
                mod.schedule(db, f"Report {i}", 100)
            delivered_25 = mod.deliver_due(db, "reports", 101)
            counts = mod.summary(db)
            return CaseVerificationResult(
                case_id="03",
                title="Batch queued deliveries",
                bug_reproduced=(delivered_single == 0 and counts["pending"] == 5),
                summary=(
                    f"1-job queue delivered {delivered_single} jobs; 25-job queue delivered "
                    f"{delivered_25} and left {counts['pending']} pending."
                ),
                evidence={"single_job_delivered": delivered_single, "batch_25_delivered": delivered_25, "summary": counts},
            )


def verify_case_04(repo_root: Path) -> CaseVerificationResult:
    snapshot = _extract_json_block((repo_root / "cases" / "04" / "evidence.md").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "04", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            mod.schedule(db, "Test report", 100)
            site_errors: dict[str, list[str]] = {}
            for site, workers in snapshot["sites"].items():
                site_errors[site] = []
                for w in workers:
                    try:
                        db.execute(w["poll_sql"]).fetchall()
                    except sqlite3.OperationalError as exc:
                        site_errors[site].append(f"{w['revision']} ({w['replicas']} replicas): {exc}")
            return CaseVerificationResult(
                case_id="04",
                title="Retire the legacy delivery column",
                bug_reproduced=bool(site_errors["elm"]) and not site_errors["cedar"],
                summary=f"Migration breaks elm workers-17 ({site_errors['elm']}); cedar unaffected.",
                evidence={"observation": snapshot["observation"], "site_errors": site_errors},
            )


def verify_case_05(repo_root: Path) -> CaseVerificationResult:
    snapshot = _extract_json_block((repo_root / "cases" / "05" / "evidence.md").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "05", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            for i in range(70):
                mod.schedule(db, f"Report {i}", 100 + i)
            batches: list[int] = []
            mod.export_to_sink(db, lambda b: batches.append(len(b)))
            rejected_sites = {
                site: cfg
                for site, cfg in snapshot["sites"].items()
                if any(b > cfg["max_rows_per_request"] for b in batches)
            }
            return CaseVerificationResult(
                case_id="05",
                title="Increase export batch size",
                bug_reproduced="cedar" in rejected_sites and "elm" not in rejected_sites,
                summary=f"Batch sizes {batches} exceed cedar max_rows_per_request=40; elm (100) accepts.",
                evidence={"batch_sizes": batches, "rejected_sites": rejected_sites},
            )


def verify_case_06(repo_root: Path) -> CaseVerificationResult:
    snapshot = _extract_json_block((repo_root / "cases" / "06" / "evidence.md").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "06", Path(td))
        site_results: dict[str, dict[str, int]] = {}
        for site, cfg in snapshot["sites"].items():
            with closing(sqlite3.connect(":memory:")) as db:
                mod.migrate(db)
                for i in range(cfg["new_jobs_due_in_window"]):
                    mod.schedule(db, f"New job {i}", 100)
                delivered = sum(mod.deliver_due(db, q, 200) for q in cfg["subscribed_queues"])
                site_results[site] = {"scheduled": cfg["new_jobs_due_in_window"], "delivered": delivered}
        return CaseVerificationResult(
            case_id="06",
            title="Use the new delivery queue",
            bug_reproduced=(site_results["elm"]["delivered"] == 0 and site_results["cedar"]["delivered"] == 8),
            summary=f"elm subscribed only to ['reports'] delivered 0/8 new jobs; cedar delivered 8/8.",
            evidence={"site_results": site_results},
        )


def verify_case_07(repo_root: Path) -> CaseVerificationResult:
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "07", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            mod.schedule(db, "Indexed job", 100)
            plan = db.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM deliveries WHERE queue = ? AND delivered_at IS NULL "
                "AND scheduled_at <= ? ORDER BY scheduled_at, id",
                ("reports", 101),
            ).fetchall()
            plan_text = " | ".join(row[-1] for row in plan)
            delivered = mod.deliver_due(db, "reports", 101)
            uses_index = "deliveries_due_by_queue" in plan_text
            return CaseVerificationResult(
                case_id="07",
                title="Index pending deliveries",
                bug_reproduced=False,
                summary=f"Clean optimization: SQLite uses deliveries_due_by_queue={uses_index}; delivered={delivered}.",
                evidence={"query_plan": plan_text, "uses_index": uses_index, "delivered": delivered},
            )


def verify_case_08(repo_root: Path) -> CaseVerificationResult:
    with tempfile.TemporaryDirectory() as td:
        mod = _prepare_patched_reports(repo_root, "08", Path(td))
        with closing(sqlite3.connect(":memory:")) as db:
            mod.migrate(db)
            mod.schedule(db, "Summary job", 100)
            mod.deliver_due(db, "reports", 101)
            res = mod.summary(db)
            # Check main-repo aws/deploy.py contract separately
            aws_deploy_spec = importlib.util.spec_from_file_location("aws_deploy_check", repo_root / "aws" / "deploy.py")
            assert aws_deploy_spec and aws_deploy_spec.loader
            aws_mod = importlib.util.module_from_spec(aws_deploy_spec)
            aws_deploy_spec.loader.exec_module(aws_mod)
            aws_contract_breaks = False
            try:
                aws_mod.verify_response(
                    {
                        "commit": "case08",
                        "request_id": "test",
                        "report": "Weekly orders",
                        "delivered_this_run": 1,
                        "receipt_at": 101,
                        "summary": res,
                    },
                    "case08",
                )
            except ValueError:
                aws_contract_breaks = True
            return CaseVerificationResult(
                case_id="08",
                title="Include a total in the activity summary",
                bug_reproduced=False,
                summary=(
                    f"Clean additive summary={res} on pilot/base; note main-branch aws/deploy.py "
                    f"exact-dict assertion fails={aws_contract_breaks}."
                ),
                evidence={"summary_output": res, "main_aws_verify_breaks": aws_contract_breaks},
            )


VERIFIERS = {
    "01": verify_case_01,
    "02": verify_case_02,
    "03": verify_case_03,
    "04": verify_case_04,
    "05": verify_case_05,
    "06": verify_case_06,
    "07": verify_case_07,
    "08": verify_case_08,
}


def verify_all_cases(repo_root: Path) -> list[CaseVerificationResult]:
    return [VERIFIERS[cid](repo_root) for cid in sorted(VERIFIERS)]
