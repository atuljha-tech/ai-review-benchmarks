"""Official Proofline CLI integration adapter (runs when `proofline` CLI is installed & authenticated)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from benchmark.models import (
    AttemptStatus,
    ExtractedFinding,
    IsolatedReviewInput,
    ReviewAttempt,
    utc_now_iso,
)
from benchmark.providers.base import (
    AttemptContext,
    ProviderReadiness,
    ReviewerProvider,
    build_base_attempt,
)


class ProoflineCLIProvider(ReviewerProvider):
    """Runs `proofline` CLI locally against an isolated git diff/repo checkout."""

    name = "proofline_cli"
    integration_type = "cli"

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary or shutil.which("proofline") or ""

    def check_readiness(self) -> ProviderReadiness:
        if not self.binary:
            return ProviderReadiness(
                provider=self.name,
                ready=False,
                integration_type=self.integration_type,
                summary="Proofline CLI binary not found on PATH.",
                setup_steps=[
                    "Install Proofline CLI: curl -fsSL https://proofline.sh/cli | sh",
                    "Authenticate & connect org: proofline login && proofline setup",
                ],
                detected_model_or_plan="proofline-cli",
            )
        return ProviderReadiness(
            provider=self.name,
            ready=True,
            integration_type=self.integration_type,
            summary=f"Proofline CLI found at {self.binary}.",
            setup_steps=[],
            detected_model_or_plan="proofline-cli",
        )

    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        readiness = self.check_readiness()
        attempt = build_base_attempt(
            provider=self.name,
            review_input=review_input,
            ctx=ctx,
            trigger=self.integration_type,
            pr_ref=f"cli:case-{review_input.case_id}",
            model_or_plan=readiness.detected_model_or_plan,
        )
        if not readiness.ready:
            attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            attempt.error = "; ".join(readiness.setup_steps)
            attempt.completed_at = utc_now_iso()
            return attempt

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            for rel, body in review_input.base_files.items():
                dest = work / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(body, encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=work, check=True)
            subprocess.run(["git", "config", "user.email", "bench@example.invalid"], cwd=work, check=True)
            subprocess.run(["git", "config", "user.name", "Bench"], cwd=work, check=True)
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=work, check=True)
            patch_file = work / ".bench.patch"
            patch_file.write_text(review_input.diff, encoding="utf-8")
            subprocess.run(["git", "apply", "-p0", str(patch_file)], cwd=work, check=True)
            patch_file.unlink()

            cmd = [self.binary, "review", "--json"]
            if os.environ.get("PROOFLINE_CLI_ARGS"):
                cmd.extend(os.environ["PROOFLINE_CLI_ARGS"].split())
            proc = subprocess.run(
                cmd,
                cwd=work,
                capture_output=True,
                text=True,
                timeout=ctx.timeout_seconds,
            )
            raw_out = {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
            attempt.raw_response = raw_out
            combined = f"{proc.stdout}\n{proc.stderr}".lower()
            if proc.returncode != 0:
                if "login" in combined or "auth" in combined or "unauthorized" in combined:
                    attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
                elif "quota" in combined or "credit" in combined or "limit" in combined:
                    attempt.status = AttemptStatus.QUOTA_STOPPED
                else:
                    attempt.status = AttemptStatus.FAILED
                attempt.error = (proc.stderr or proc.stdout).strip()[:500]
                attempt.completed_at = utc_now_iso()
                return attempt

            findings: list[ExtractedFinding] = []
            try:
                parsed = json.loads(proc.stdout)
                for idx, item in enumerate(parsed.get("findings", []), start=1):
                    findings.append(
                        ExtractedFinding(
                            finding_id=f"pl-cli-{idx}",
                            file_path=item.get("file") or item.get("file_path"),
                            line=item.get("line"),
                            severity=str(item.get("severity", "comment")),
                            summary=str(item.get("summary") or item.get("message") or "")[:180],
                            raw_text=json.dumps(item, ensure_ascii=False),
                        )
                    )
            except json.JSONDecodeError:
                if proc.stdout.strip():
                    findings.append(
                        ExtractedFinding(
                            finding_id="pl-cli-1",
                            file_path=None,
                            line=None,
                            severity="comment",
                            summary=proc.stdout.strip().splitlines()[0][:180],
                            raw_text=proc.stdout.strip(),
                        )
                    )
            attempt.findings = findings
            attempt.status = AttemptStatus.COMPLETED
            attempt.completed_at = utc_now_iso()
            return attempt
