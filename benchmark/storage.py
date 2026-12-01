"""SQLite and raw-artifact persistence with idempotency and interrupted-run recovery."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from benchmark.models import (
    AttemptStatus,
    ContextMode,
    ExtractedFinding,
    FindingJudgment,
    FindingLabel,
    ReviewAttempt,
    RunKind,
    utc_now_iso,
)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS benchmark_runs (
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_attempts (
    attempt_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    case_id TEXT NOT NULL,
    context_mode TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    pr_ref TEXT NOT NULL,
    trigger TEXT NOT NULL,
    provider_model_or_plan TEXT NOT NULL,
    run_kind TEXT NOT NULL,
    repeat_index INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    error TEXT,
    quota_info_json TEXT NOT NULL DEFAULT '{}',
    raw_response_path TEXT,
    raw_response_json TEXT,
    findings_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_attempts_run_provider_case
    ON review_attempts (run_id, provider, case_id, context_mode);

CREATE TABLE IF NOT EXISTS finding_judgments (
    judgment_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    case_id TEXT NOT NULL,
    context_mode TEXT NOT NULL,
    finding_id TEXT,
    expected_defect_id TEXT,
    label TEXT NOT NULL,
    rationale TEXT NOT NULL,
    verification_evidence TEXT NOT NULL,
    raw_excerpt TEXT NOT NULL DEFAULT '',
    is_critical INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_judgments_attempt
    ON finding_judgments (attempt_id);
"""


def _sanitize_utf8_text(val: str | None) -> str | None:
    if val is None:
        return None
    return val.encode("utf-8", errors="replace").decode("utf-8")


_SAFE_PATH_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _validate_path_component(value: str, field_name: str) -> str:
    if not value or ".." in value or "/" in value or "\\" in value or not _SAFE_PATH_COMPONENT_RE.fullmatch(value):
        raise ValueError(f"Unsafe path component for {field_name}: {value!r}")
    return value


class BenchmarkStore:
    """Stores benchmark runs, attempts, raw payloads, and verification judgments."""

    def __init__(self, db_path: Path, raw_dir: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.raw_dir = raw_dir or (self.db_path.parent / "raw")
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA_SQL)
            conn.commit()

    def create_run(self, run_id: str, config: dict[str, Any], description: str = "") -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO benchmark_runs (run_id, created_at, description, config_json) VALUES (?, ?, ?, ?)",
                (run_id, utc_now_iso(), description, json.dumps(config, sort_keys=True)),
            )
            conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM benchmark_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            return {
                "run_id": row["run_id"],
                "created_at": row["created_at"],
                "description": row["description"],
                "config": json.loads(row["config_json"]),
            }

    def save_raw_artifact(self, attempt: ReviewAttempt) -> str | None:
        if attempt.raw_response is None:
            return attempt.raw_response_path
        safe_run_id = _validate_path_component(attempt.run_id, "run_id")
        safe_provider = _validate_path_component(attempt.provider, "provider")
        safe_case_id = _validate_path_component(attempt.case_id, "case_id")

        raw_root = self.raw_dir.resolve()
        run_dir = (raw_root / safe_run_id).resolve()
        run_dir.relative_to(raw_root)
        filename = (
            f"{safe_provider}_case{safe_case_id}_{attempt.context_mode.value}"
            f"_{attempt.run_kind.value}_{attempt.repeat_index}.json"
        )
        out_path = (run_dir / filename).resolve()
        out_path.relative_to(raw_root)

        run_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(attempt.raw_response, indent=2, ensure_ascii=True, default=str) + "\n",
            encoding="utf-8",
        )
        return str(out_path)

    def upsert_attempt(self, attempt: ReviewAttempt) -> ReviewAttempt:
        """Persist an attempt idempotently by idempotency_key (safe against webhook/poll duplicates)."""
        raw_path = self.save_raw_artifact(attempt)
        attempt.raw_response_path = raw_path
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO review_attempts (
                    attempt_id, idempotency_key, run_id, provider, case_id, context_mode,
                    base_sha, head_sha, pr_ref, trigger, provider_model_or_plan,
                    run_kind, repeat_index, retry_count, started_at, completed_at,
                    status, error, quota_info_json, raw_response_path, raw_response_json, findings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    run_id = excluded.run_id,
                    pr_ref = excluded.pr_ref,
                    provider_model_or_plan = excluded.provider_model_or_plan,
                    retry_count = MAX(review_attempts.retry_count, excluded.retry_count),
                    completed_at = excluded.completed_at,
                    status = excluded.status,
                    error = excluded.error,
                    quota_info_json = excluded.quota_info_json,
                    raw_response_path = COALESCE(excluded.raw_response_path, review_attempts.raw_response_path),
                    raw_response_json = COALESCE(excluded.raw_response_json, review_attempts.raw_response_json),
                    findings_json = excluded.findings_json
                """,
                (
                    attempt.attempt_id,
                    attempt.idempotency_key,
                    attempt.run_id,
                    attempt.provider,
                    attempt.case_id,
                    attempt.context_mode.value,
                    attempt.base_sha,
                    attempt.head_sha,
                    attempt.pr_ref,
                    attempt.trigger,
                    attempt.provider_model_or_plan,
                    attempt.run_kind.value,
                    attempt.repeat_index,
                    attempt.retry_count,
                    attempt.started_at,
                    attempt.completed_at,
                    attempt.status.value,
                    _sanitize_utf8_text(attempt.error),
                    json.dumps(attempt.quota_info, sort_keys=True, ensure_ascii=True),
                    attempt.raw_response_path,
                    json.dumps(attempt.raw_response, default=str, ensure_ascii=True)
                    if attempt.raw_response is not None
                    else None,
                    json.dumps([vars(f) for f in attempt.findings], ensure_ascii=True),
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM review_attempts WHERE idempotency_key = ?",
                (attempt.idempotency_key,),
            ).fetchone()
            assert row is not None
            return self._row_to_attempt(row)

    def _row_to_attempt(self, row: sqlite3.Row) -> ReviewAttempt:
        findings = [ExtractedFinding(**f) for f in json.loads(row["findings_json"] or "[]")]
        raw = json.loads(row["raw_response_json"]) if row["raw_response_json"] else None
        return ReviewAttempt(
            attempt_id=row["attempt_id"],
            idempotency_key=row["idempotency_key"],
            run_id=row["run_id"],
            provider=row["provider"],
            case_id=row["case_id"],
            context_mode=ContextMode(row["context_mode"]),
            base_sha=row["base_sha"],
            head_sha=row["head_sha"],
            pr_ref=row["pr_ref"],
            trigger=row["trigger"],
            provider_model_or_plan=row["provider_model_or_plan"],
            run_kind=RunKind(row["run_kind"]),
            repeat_index=int(row["repeat_index"]),
            retry_count=int(row["retry_count"]),
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            status=AttemptStatus(row["status"]),
            error=row["error"],
            quota_info=json.loads(row["quota_info_json"] or "{}"),
            raw_response_path=row["raw_response_path"],
            raw_response=raw,
            findings=findings,
        )

    def get_by_idempotency_key(self, key: str) -> ReviewAttempt | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM review_attempts WHERE idempotency_key = ?", (key,)).fetchone()
            return self._row_to_attempt(row) if row else None

    def list_attempts(
        self,
        run_id: str | None = None,
        provider: str | None = None,
    ) -> list[ReviewAttempt]:
        query = "SELECT * FROM review_attempts WHERE 1=1"
        params: list[Any] = []
        if run_id:
            query += " AND run_id = ?"
            params.append(run_id)
        if provider:
            query += " AND provider = ?"
            params.append(provider)
        query += " ORDER BY started_at, provider, case_id, context_mode, repeat_index"
        with closing(self._connect()) as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_attempt(r) for r in rows]

    def has_terminal_primary_attempt(
        self,
        provider: str,
        case_id: str,
        context_mode: ContextMode,
        base_sha: str,
        head_sha: str,
    ) -> ReviewAttempt | None:
        """Return existing completed/quota_stopped primary attempt for recovery & duplicate prevention."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM review_attempts
                WHERE provider = ? AND case_id = ? AND context_mode = ?
                  AND base_sha = ? AND head_sha = ? AND run_kind = 'primary'
                  AND status IN ('completed', 'quota_stopped')
                LIMIT 1
                """,
                (provider, case_id, context_mode.value, base_sha, head_sha),
            ).fetchone()
            return self._row_to_attempt(row) if row else None

    def has_terminal_repeat_attempt_for_run(
        self,
        run_id: str,
        provider: str,
        case_id: str,
        context_mode: ContextMode,
        base_sha: str,
        head_sha: str,
    ) -> ReviewAttempt | None:
        """Return existing completed/quota_stopped repeat attempt recorded under this run_id."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM review_attempts
                WHERE run_id = ? AND provider = ? AND case_id = ? AND context_mode = ?
                  AND base_sha = ? AND head_sha = ? AND run_kind = 'repeat'
                  AND status IN ('completed', 'quota_stopped')
                LIMIT 1
                """,
                (run_id, provider, case_id, context_mode.value, base_sha, head_sha),
            ).fetchone()
            return self._row_to_attempt(row) if row else None

    def next_repeat_index(
        self,
        provider: str,
        case_id: str,
        context_mode: ContextMode,
        base_sha: str,
        head_sha: str,
    ) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(repeat_index), 0) AS max_idx FROM review_attempts
                WHERE provider = ? AND case_id = ? AND context_mode = ?
                  AND base_sha = ? AND head_sha = ? AND run_kind = 'repeat'
                """,
                (provider, case_id, context_mode.value, base_sha, head_sha),
            ).fetchone()
            return int(row["max_idx"]) + 1

    def upsert_judgment(self, judgment: FindingJudgment) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO finding_judgments (
                    judgment_id, attempt_id, provider, case_id, context_mode,
                    finding_id, expected_defect_id, label, rationale,
                    verification_evidence, raw_excerpt, is_critical
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(judgment_id) DO UPDATE SET
                    attempt_id = excluded.attempt_id,
                    provider = excluded.provider,
                    case_id = excluded.case_id,
                    context_mode = excluded.context_mode,
                    finding_id = excluded.finding_id,
                    expected_defect_id = excluded.expected_defect_id,
                    label = excluded.label,
                    rationale = excluded.rationale,
                    verification_evidence = excluded.verification_evidence,
                    raw_excerpt = excluded.raw_excerpt,
                    is_critical = excluded.is_critical
                """,
                (
                    judgment.judgment_id,
                    judgment.attempt_id,
                    judgment.provider,
                    judgment.case_id,
                    judgment.context_mode.value,
                    judgment.finding_id,
                    judgment.expected_defect_id,
                    judgment.label.value,
                    judgment.rationale,
                    judgment.verification_evidence,
                    judgment.raw_excerpt,
                    1 if judgment.is_critical else 0,
                ),
            )
            conn.commit()

    def list_judgments(self, provider: str | None = None) -> list[FindingJudgment]:
        query = "SELECT * FROM finding_judgments WHERE 1=1"
        params: list[Any] = []
        if provider:
            query += " AND provider = ?"
            params.append(provider)
        query += " ORDER BY provider, case_id, context_mode, judgment_id"
        with closing(self._connect()) as conn:
            rows = conn.execute(query, params).fetchall()
            return [
                FindingJudgment(
                    judgment_id=r["judgment_id"],
                    attempt_id=r["attempt_id"],
                    provider=r["provider"],
                    case_id=r["case_id"],
                    context_mode=ContextMode(r["context_mode"]),
                    finding_id=r["finding_id"],
                    expected_defect_id=r["expected_defect_id"],
                    label=FindingLabel(r["label"]),
                    rationale=r["rationale"],
                    verification_evidence=r["verification_evidence"],
                    raw_excerpt=r["raw_excerpt"],
                    is_critical=bool(r["is_critical"]),
                )
                for r in rows
            ]
