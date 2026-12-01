# 120-Second Video Walkthrough Plan & Script

**Target Duration:** 115–120 seconds (max 120s)  
**Setup Before Recording:** Terminal open at repo root, browser tabs ready for (1) isolated PR / provider matrix, (2) this repo's PR with Proofline's review comments, and (3) generated `results/report_code_only.md`.

---

## Timestamped Storyboard & Speaking Script

### 0:00 – 0:18 | Problem & Architecture (Terminal / IDE)
- **Visual:** Show repository tree (`benchmark/`, `docs/protocol.md`, `tests/`).
- **Narration:**
  > "Hi, I'm sharing my AI Review Benchmark submission for Proofline. The core problem with comparing AI PR reviewers is context leakage, missing denominators, and unverified grading. I built a modular Python harness that isolates each provider on clean `pilot/base` branches, persists raw responses in SQLite, supports interrupted-run recovery, and grades claims against executable reproductions."

### 0:18 – 0:38 | Ground-Truth Case Verification (Terminal)
- **Visual:** Run `python3 -m benchmark.cli verify-cases` and `python3 -m pytest -v`.
- **Narration:**
  > "First, before running any reviewer, we froze our scoring rules in `docs/protocol.md` and proved all eight cases programmatically against SQLite. Case 01 silently drops tied `scheduled_at` rows across pages, Case 03 drops tail jobs when queue size isn't a multiple of 20, Cases 04 to 06 depend on the deployment snapshots, and Cases 07 and 08 are clean on `pilot/base`—though 08 breaks `aws/deploy.py`'s strict summary assertion on `main`."

### 0:38 – 1:02 | Provider Comparison & Results Matrix (Terminal / Browser)
- **Visual:** Show `python3 -m benchmark.cli report ...` output and open the provider-by-case matrix Markdown/CSV + raw JSON artifact in `results/raw/`.
- **Narration:**
  > "Next, here is the provider-by-case comparison across identical commits and review windows. Every cell separates completed reviews from errors, quota stops, and unattempted cases—never hiding denominators—and links every TP, FP, or FN back to the preserved raw GitHub payload."

### 1:02 – 1:25 | Deep Dive: One Verified Finding (Split Screen: Raw Comment + Reproduction)
- **Visual:** Highlight one verified finding (e.g., Case 01 tied-timestamp skip or Case 08 contract check) alongside the exact code line and SQLite test output.
- **Narration:**
  > "Zooming in on one finding: here is the exact raw review comment, the affected lines in `reports.py`, and the SQLite reproduction proving why we scored it as [TRUE_POSITIVE / FALSE_POSITIVE] rather than matching keywords."

### 1:25 – 1:48 | Proofline Self-Review on My Own PR (GitHub PR Tab)
- **Visual:** Switch to the PR in the private repo showing Proofline's real review comments and follow-up fix commit.
- **Narration:**
  > "I also installed Proofline on my own working repo to review this PR. Proofline flagged [specific finding], which I verified and fixed in commit [SHA], while I documented why [disagreed/uncertain item] was intentional—showing how I triage real review signal."

### 1:48 – 2:00 | CI, AWS Verification & Close (GitHub Actions Tab)
- **Visual:** Show green `.github/workflows/check.yml` run (and AWS Lambda deploy/verify receipt if executed).
- **Narration:**
  > "Finally, CI packages and smoke-tests the Lambda handler alongside the full `pytest` suite. Everything is reproducible from the README—thanks for watching."
