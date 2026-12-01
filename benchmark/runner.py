"""Batch benchmark execution with interrupted-run recovery and duplicate prevention."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from benchmark.cases import build_isolated_input, load_cases
from benchmark.models import AttemptStatus, ContextMode, ReviewAttempt, RunKind
from benchmark.providers.base import AttemptContext, RetryPolicy, ReviewerProvider
from benchmark.providers.registry import get_provider
from benchmark.storage import BenchmarkStore


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    executed: int
    skipped_existing: int
    quota_halted_providers: list[str]
    attempts: list[ReviewAttempt]


def execute_benchmark(
    repo_root: Path,
    store: BenchmarkStore,
    run_id: str,
    provider_names: Iterable[str],
    case_ids: Iterable[str] | None = None,
    context_modes: Iterable[ContextMode] = (ContextMode.CODE_ONLY,),
    repeat: bool = False,
    timeout_seconds: int = 600,
    poll_interval_seconds: int = 15,
    max_retries: int = 2,
    providers_override: dict[str, ReviewerProvider] | None = None,
    resuming: bool = False,
) -> RunSummary:
    """Run or resume a benchmark batch across providers and cases."""
    all_cases = load_cases(repo_root)
    known_ids = {c.case_id for c in all_cases}
    if case_ids is not None:
        raw_ids = [cid.strip() for cid in case_ids if cid.strip()]
        if not raw_ids:
            raise ValueError("No case IDs selected.")
        wanted_ids = {cid.zfill(2) for cid in raw_ids}
        unknown_ids = sorted(wanted_ids - known_ids)
        if unknown_ids:
            raise ValueError(
                f"Unknown case ID(s): {', '.join(unknown_ids)}. Available: {', '.join(sorted(known_ids))}"
            )
    else:
        wanted_ids = known_ids
    selected_cases = [c for c in all_cases if c.case_id in wanted_ids]
    modes = list(context_modes)
    prov_list = [p.strip() for p in provider_names if p.strip()]
    if not prov_list:
        raise ValueError("No providers selected.")
    resolved_providers = {
        pname: (providers_override or {}).get(pname) or get_provider(pname)
        for pname in prov_list
    }

    store.create_run(
        run_id=run_id,
        config={
            "providers": prov_list,
            "cases": [c.case_id for c in selected_cases],
            "context_modes": [m.value for m in modes],
            "repeat": repeat,
            "timeout_seconds": timeout_seconds,
        },
    )

    executed = 0
    skipped = 0
    quota_halted: list[str] = []
    attempts: list[ReviewAttempt] = []

    for pname in prov_list:
        provider = resolved_providers[pname]
        halted_for_quota = False

        for case in selected_cases:
            for mode in modes:
                if mode == ContextMode.WITH_SNAPSHOT and not case.has_snapshot:
                    continue

                base_sha = case.base_sha or "pilot/base"
                head_sha = case.head_sha or f"case-{case.case_id}"

                if not repeat:
                    existing = store.has_terminal_primary_attempt(
                        provider=pname,
                        case_id=case.case_id,
                        context_mode=mode,
                        base_sha=base_sha,
                        head_sha=head_sha,
                    )
                    if existing is not None:
                        skipped += 1
                        attempts.append(existing)
                        continue
                elif resuming:
                    existing = store.has_terminal_repeat_attempt_for_run(
                        run_id=run_id,
                        provider=pname,
                        case_id=case.case_id,
                        context_mode=mode,
                        base_sha=base_sha,
                        head_sha=head_sha,
                    )
                    if existing is not None:
                        skipped += 1
                        attempts.append(existing)
                        continue

                if halted_for_quota:
                    break

                run_kind = RunKind.REPEAT if repeat else RunKind.PRIMARY
                repeat_idx = (
                    store.next_repeat_index(pname, case.case_id, mode, base_sha, head_sha)
                    if repeat
                    else 0
                )
                ctx = AttemptContext(
                    run_id=run_id,
                    run_kind=run_kind,
                    repeat_index=repeat_idx,
                    timeout_seconds=timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                    retry_policy=RetryPolicy(max_retries=max_retries),
                )
                review_input = build_isolated_input(case, mode, repo_root=repo_root)
                attempt = provider.run_review(review_input, ctx)
                saved = store.upsert_attempt(attempt)
                attempts.append(saved)
                executed += 1

                if saved.status == AttemptStatus.QUOTA_STOPPED:
                    halted_for_quota = True
                    quota_halted.append(pname)
                    break

    return RunSummary(
        run_id=run_id,
        executed=executed,
        skipped_existing=skipped,
        quota_halted_providers=quota_halted,
        attempts=attempts,
    )
