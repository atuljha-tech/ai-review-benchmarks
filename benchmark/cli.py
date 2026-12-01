"""Command-line interface for running, resuming, verifying, and reporting benchmarks."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from benchmark.case_verifier import verify_all_cases
from benchmark.cases import load_cases
from benchmark.github_provision import open_case_prs
from benchmark.models import ContextMode, RunKind
from benchmark.providers.manual_import import import_github_review_json
from benchmark.providers.registry import get_provider, list_provider_names
from benchmark.report import generate_reports
from benchmark.runner import execute_benchmark
from benchmark.scoring import load_judgments_file
from benchmark.storage import BenchmarkStore


DEFAULT_ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m benchmark.cli",
        description="Reproducible AI code-review benchmark harness.",
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Repository root path")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Benchmark SQLite path (default: <root>/results/benchmark_runs.sqlite)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    vc = sub.add_parser("verify-cases", help="Run programmatic ground-truth verification on cases 01-08")
    vc.add_argument("--json", action="store_true", help="Print JSON output")

    sub.add_parser("providers", help="List available provider adapters and readiness status")

    prov = sub.add_parser("provision-repos", help="Provision isolated per-provider GitHub repo and PRs")
    prov.add_argument("--owner", required=True, help="GitHub user or organization")
    prov.add_argument("--repo", required=True, help="Isolated repository name (e.g. bench-proofline)")
    prov.add_argument("--no-snapshot-prs", action="store_true", help="Skip creating with_snapshot PRs")

    run_p = sub.add_parser("run", help="Run benchmark batch across providers and cases")
    run_p.add_argument("--run-id", required=True, help="Batch run identifier")
    run_p.add_argument("--providers", required=True, help="Comma-separated provider names")
    run_p.add_argument("--cases", default=None, help="Comma-separated case IDs (default: all)")
    run_p.add_argument(
        "--context",
        choices=["code_only", "with_snapshot", "both"],
        default="code_only",
        help="Context condition",
    )
    run_p.add_argument("--repeat", action="store_true", help="Record an intentional repeat run")
    run_p.add_argument("--timeout", type=int, default=600, help="Per-attempt timeout in seconds")
    run_p.add_argument("--poll-interval", type=int, default=15, help="PR polling interval in seconds")

    res_p = sub.add_parser("resume", help="Resume an interrupted benchmark batch run")
    res_p.add_argument("--run-id", required=True, help="Existing run identifier to resume")
    res_p.add_argument("--timeout", type=int, default=600)
    res_p.add_argument("--poll-interval", type=int, default=15)

    imp = sub.add_parser("import-review", help="Import an authentic exported GitHub PR review JSON")
    imp.add_argument("--run-id", required=True)
    imp.add_argument("--provider", required=True)
    imp.add_argument("--case", required=True)
    imp.add_argument("--context", choices=["code_only", "with_snapshot"], default="code_only")
    imp.add_argument("--file", type=Path, required=True, help="Path to exported JSON payload")
    imp.add_argument("--pr-ref", required=True, help="e.g. owner/repo#1")
    imp.add_argument("--model", default="github-app")

    sc = sub.add_parser("score", help="Load verified finding judgments JSON into the benchmark store")
    sc.add_argument("--judgments", type=Path, required=True, help="Path to judgments JSON array")

    rep = sub.add_parser("report", help="Generate JSON, CSV, and Markdown benchmark reports")
    rep.add_argument("--providers", required=True, help="Comma-separated providers to include")
    rep.add_argument("--cases", default=None, help="Comma-separated case IDs (default: all)")
    rep.add_argument("--context", choices=["code_only", "with_snapshot"], default="code_only")
    rep.add_argument("--run-id", default=None)
    rep.add_argument("--output-dir", type=Path, default=None)

    return parser


def _parse_contexts(val: str) -> list[ContextMode]:
    if val == "both":
        return [ContextMode.CODE_ONLY, ContextMode.WITH_SNAPSHOT]
    return [ContextMode(val)]


def _parse_case_ids_arg(raw_cases: str | None, valid_ids: set[str] | None = None) -> list[str] | None:
    if raw_cases is None:
        return None
    cids = [c.strip().zfill(2) for c in raw_cases.split(",") if c.strip()]
    if not cids:
        raise ValueError("No valid case IDs supplied to --cases.")
    if valid_ids is not None:
        unknown = sorted(set(cids) - valid_ids)
        if unknown:
            raise ValueError(
                f"Unknown case ID(s): {', '.join(unknown)}. Available: {', '.join(sorted(valid_ids))}"
            )
    return cids


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()
    db_path: Path = args.db or (root / "results" / "benchmark_runs.sqlite")

    if args.command == "verify-cases":
        results = verify_all_cases(root)
        if args.json:
            print(json.dumps([asdict(r) for r in results], indent=2))
        else:
            for r in results:
                flag = "BUG" if r.bug_reproduced else "CLEAN"
                print(f"[{r.case_id}] ({flag}) {r.title}: {r.summary}")
        return 0

    if args.command == "providers":
        statuses = [asdict(get_provider(name).check_readiness()) for name in list_provider_names()]
        print(json.dumps(statuses, indent=2))
        return 0

    if args.command == "provision-repos":
        prs = open_case_prs(
            root,
            owner=args.owner,
            repo_name=args.repo,
            include_snapshot_prs=not args.no_snapshot_prs,
        )
        print(json.dumps([asdict(p) for p in prs], indent=2))
        return 0

    store = BenchmarkStore(db_path)

    if args.command == "run":
        provs = [p.strip() for p in args.providers.split(",") if p.strip()]
        if not provs:
            print("No valid provider names supplied to --providers.", file=sys.stderr)
            return 1
        try:
            cids = _parse_case_ids_arg(args.cases)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        summary = execute_benchmark(
            repo_root=root,
            store=store,
            run_id=args.run_id,
            provider_names=provs,
            case_ids=cids,
            context_modes=_parse_contexts(args.context),
            repeat=args.repeat,
            timeout_seconds=args.timeout,
            poll_interval_seconds=args.poll_interval,
        )
        print(
            json.dumps(
                {
                    "run_id": summary.run_id,
                    "executed": summary.executed,
                    "skipped_existing": summary.skipped_existing,
                    "quota_halted_providers": summary.quota_halted_providers,
                    "attempts": [
                        {
                            "provider": a.provider,
                            "case_id": a.case_id,
                            "context_mode": a.context_mode.value,
                            "status": a.status.value,
                            "findings": len(a.findings),
                            "error": a.error,
                        }
                        for a in summary.attempts
                    ],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "resume":
        run_meta = store.get_run(args.run_id)
        if not run_meta:
            print(f"Run '{args.run_id}' not found in {db_path}", file=sys.stderr)
            return 1
        cfg = run_meta["config"]
        summary = execute_benchmark(
            repo_root=root,
            store=store,
            run_id=args.run_id,
            provider_names=cfg["providers"],
            case_ids=cfg["cases"],
            context_modes=[ContextMode(m) for m in cfg["context_modes"]],
            repeat=bool(cfg.get("repeat", False)),
            timeout_seconds=args.timeout,
            poll_interval_seconds=args.poll_interval,
            resuming=True,
        )
        print(
            json.dumps(
                {
                    "run_id": summary.run_id,
                    "executed": summary.executed,
                    "skipped_existing": summary.skipped_existing,
                    "quota_halted_providers": summary.quota_halted_providers,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "import-review":
        attempt = import_github_review_json(
            store=store,
            repo_root=root,
            run_id=args.run_id,
            provider=args.provider,
            case_id=args.case.zfill(2),
            context_mode=ContextMode(args.context),
            payload_path=args.file,
            pr_ref=args.pr_ref,
            model_or_plan=args.model,
            run_kind=RunKind.PRIMARY,
        )
        print(json.dumps({"attempt_id": attempt.attempt_id, "findings": len(attempt.findings)}, indent=2))
        return 0

    if args.command == "score":
        try:
            n = load_judgments_file(store, args.judgments)
        except (ValueError, json.JSONDecodeError, KeyError, TypeError) as exc:
            print(f"Invalid judgments file '{args.judgments}': {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"loaded_judgments": n}, indent=2))
        return 0

    if args.command == "report":
        provs = [p.strip() for p in args.providers.split(",") if p.strip()]
        if not provs:
            print("No valid provider names supplied to --providers.", file=sys.stderr)
            return 1
        all_case_ids = [c.case_id for c in load_cases(root)]
        try:
            parsed_cids = _parse_case_ids_arg(args.cases, valid_ids=set(all_case_ids))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        cids = parsed_cids if parsed_cids is not None else all_case_ids
        out_dir = args.output_dir or (root / "results")
        paths = generate_reports(
            store=store,
            output_dir=out_dir,
            providers=provs,
            case_ids=cids,
            context_mode=ContextMode(args.context),
            run_id=args.run_id,
        )
        print(json.dumps({k: str(v) for k, v in paths.items()}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
