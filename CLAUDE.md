# Local Worker project

Claude Code is the technical lead; the `local-worker` MCP server runs a local
Ollama model (`qwen3.6:35b-a3b-coding`) as a constrained implementer. Full
guide: README.md. Spec: claude_local_ollama_engineering_workflow.md.

## When to delegate to local-worker

- Delegate: writing tests, multi-file features with clear acceptance criteria.
- Do directly: small edits, small refactors, anything security-sensitive
  (auth, payments, crypto), architecture decisions.
- Never delegate repos containing secrets (the worker's tests run with the
  developer's permissions).

## How

1. Target repo must be committed and clean. Write a contract: objective,
   context, `allowed_paths`, requirements, acceptance criteria. No secrets.
2. `submit_task` → poll `get_task_status` → `get_task_result` → `get_workspace_diff`.
3. Verify independently: run the FULL suite yourself; check scope and the diff.
   The worker's summaries can describe a partial test run as success.
4. Corrections: `submit_task` with `continue_task=<previous id>` and only the fixes.
5. The worker never commits. Commit/merge only with the developer's approval.
6. Clean up only with `python -m worker.cleanup <id> [--delete-branch]`. NEVER
   `git worktree remove` a task worktree: it follows node_modules/vendor
   junctions and deletes the developer's real folders.

## Languages

Check commands are auto-detected when `permitted_commands` is omitted: pytest,
cargo test/check, npm test/lint, tsc, mvnw/gradlew, php artisan test/pest.
Verified: Python, Rust, TypeScript, Java (Spring Boot, host runner), Laravel with
PHPUnit (compose runner). Untested: Java in Docker, Pest, PHP on the host
(needs `WORKER_PHP`). Details: bench/PHASE5_REPORT.md.

## Developer preferences

- The developer runs installs and downloads (pip, ollama pull) unless they
  explicitly ask Claude to do a specific one.
- Ollama is intentionally exposed on the LAN (laptop access); keep firewall
  rules Private + local subnet only.
- Don't commit unless asked.
