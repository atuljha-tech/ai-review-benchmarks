# Adding a New Reviewer Provider

The benchmark separates case isolation, execution orchestration, persistence, and scoring from individual reviewer integrations. Adding a new provider does not require modifying `benchmark/runner.py`, `benchmark/storage.py`, `benchmark/scoring.py`, or `benchmark/report.py`.

## Option A: GitHub App PR Reviewer (Zero Code Changes for Standard Apps)

If the new reviewer runs as a GitHub App that posts PR reviews or comments:

1. Add a `GitHubAppSpec` entry to `GITHUB_APP_SPECS` in `benchmark/providers/github_pr.py`:
   ```python
   "cubic": GitHubAppSpec(
       provider_name="cubic",
       repo_env_var="CUBIC_BENCH_REPO",
       bot_logins=("cubic-dev-ai[bot]",),
       display_name="Cubic GitHub App",
       setup_docs_url="https://cubic.dev",
   ),
   ```
2. Ensure upstream `pilot/*` refs are fetched locally (`git fetch upstream 'refs/heads/pilot/*:refs/remotes/upstream/pilot/*'`) and `GITHUB_TOKEN` has permissions to create private repos (`Administration: Read and write`), push branches (`Contents: Read and write`), and open PRs (`Pull requests: Read and write`), then provision an isolated private repo seeded from `pilot/base`:
   ```sh
   python3 -m benchmark.cli provision-repos --owner <your-github-user> --repo bench-cubic
   ```
3. Install the GitHub App only on `<your-github-user>/bench-cubic`.
4. Run the benchmark:
   ```sh
   export CUBIC_BENCH_REPO="<your-github-user>/bench-cubic"
   python3 -m benchmark.cli run --run-id batch-01 --providers cubic
   ```

## Option B: Custom CLI or HTTP API Provider

1. Create `benchmark/providers/<my_provider>.py` implementing `ReviewerProvider` from `benchmark/providers/base.py`:
   - `check_readiness() -> ProviderReadiness`
   - `run_review(review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt`
2. Use `build_base_attempt(...)`, `format_isolated_review_prompt(...)`, and `run_with_retries(...)` from `benchmark/providers/base.py` so idempotency keys, retry counts, quota stops, and raw artifact capture behave identically to existing providers.
3. Register the factory in `benchmark/providers/registry.py`:
   ```python
   register_provider("my_provider", MyProvider)
   ```
4. Verify readiness and run:
   ```sh
   python3 -m benchmark.cli providers
   python3 -m benchmark.cli run --run-id batch-01 --providers my_provider --cases 01,02
   ```
