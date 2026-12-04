# CI auto-fixer (janitor) policy

The janitor is a dedicated DSH session (or a fresh headless session per run,
or an on-demand subagent) that watches the latest `main` push CI for the numeric-lua repositories and fixes
deterministic failures.  The permanent service scans before each project
worker when the `ci-autofix` session is bound and
`ci_autofix_interval` (default 600 seconds) has elapsed.  It is
not the permanent project service and never edits the service unit, the
scheduler, tags, releases, or other coordinator-owned state.

## Entry point

```sh
service/ci-autofix-scan.sh          # report every repo
service/ci-autofix-scan.sh --fail-on-red
```

Only the latest push run on `main` is in scope.  Tag runs, historical red
runs, pull requests, optional macOS jobs and performance-gate variance are
out of scope.  If the latest run is green, there is nothing to do even when
older runs are red.

## Allowed fixes

- test assertions that are toolchain-dependent (e.g. LuaJIT release-build
  printf rounding) and can be made deterministic;
- missing test cleanup/state restoration that cascades into later tests;
- lint/docs/build failures with a clear, reproducible cause;
- a flake whose root cause is understood (network/queue/runner failures are
  not fixes -- report them instead).

Runtime, ABI, security, performance and release changes are **not**
auto-fixed; stop and report with the diagnosis.  Never weaken, skip or delete
a test just to make CI green.  Never rewrite a tag, force-push, publish, bump
a version or create a release.

## Procedure

1. Run `service/ci-autofix-scan.sh` (the daemon does this itself; manual:
   `python3 service/scheduler.py --janitor-once --ignore-window`).
2. For each red repo, fetch `gh run view <id> --log-failed` and identify the
   first root-cause failure (later failures are often cascades).
3. Reproduce in the repo checkout with the **same toolchain as CI**:
   - luar/numlua: Ubuntu LuaJIT 2.1 from `/tmp/oldluajit`
     (`LD_LIBRARY_PATH=/tmp/oldluajit/usr/lib/x86_64-linux-gnu`,
     `LUAJIT=/tmp/oldluajit/usr/bin/luajit`) as well as the local LuaJIT;
   - luatorch: `./scripts/test.sh` after the CI build;
   - others: the repository's `./scripts/test.sh`.
4. Fix only within the allowance above.  Keep the change minimal and add a
   comment explaining the toolchain/state issue when relevant.
5. Run the repository's full relevant test suite locally.
6. Commit on `main` (direct pushes are authorized) with:
   - what failed and why (root cause),
   - what changed,
   - exact local test results with both toolchains when relevant.
7. Push, wait for the new run, and verify it is green.
8. At most **two** fix commits per repository per failure; after that stop and
   report the remaining failure with logs.
9. Never edit the checkout while a permanent-service worker is running
   (`pgrep -f "[b]in/dsh --profile headless"`); wait for it to finish.

## Report

For each repo: status (green/fixed/blocked/out-of-scope), run id, root cause,
commit, local test counts (both toolchains), new CI conclusion, and anything
a human must decide.  Do not stop for questions while an allowed fix is
possible; escalate only when the policy excludes the change or two attempts
failed.
