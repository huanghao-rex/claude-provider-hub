# clagy API error investigation — 2026-11-12

## Finding and scope

The latest recurring error is an **Antigravity Argon subscription quota exhaustion**, amplified by avoidable client retries. Local bridge defects add independent timeout and false-success failure modes. Fixing the bridge cannot replenish upstream quota or guarantee that an external service never fails.

Target: `/Users/huanghao/Developer/claude-provider-hub`. `~/.local/bin/clagy` resolves to this repository's `clhub`. In contrast, the installed `clcd` dispatches to `~/.local/share/claude-driven-ai-providers/current/clcd`, using a different upstream, quota pool, and HTTP Responses translation implementation. No controlled long-term failure-rate comparison was performed.

## Verified evidence

1. The historical 2026-11-08 session error wrapped `RESOURCE_EXHAUSTED`, HTTP 429 and a 166-hour reset as HTTP 502. A pre-existing local change already corrected this classification. This task preserves that change rather than claiming it as new work.
2. On 2026-11-12 the old daemon logged ten consecutive HTTP 429 responses between 11:30:39 and 11:34:07 PST. The associated session error identified `gemini-4-argon-high` and a reset at approximately **2026-11-15 08:21 PST**. Short retry delays cannot clear this quota.
3. A new synthetic live probe through the repaired bridge independently confirmed the same Argon quota/reset. The bridge persisted the model-specific cooldown; Claude's next request was served locally without invoking AGY again. The CLI returned `is_error: true` and exit code 1. Its `subtype: success` alone is not a success criterion.
4. A Flash synthetic live probe returned exactly `CLAGY_LIVE_OK` in 10.838 seconds, with `is_error: false` and exit code 0. These live probes used an isolated local port, empty working directories, explicit synthetic prompts, and disabled Claude tools, MCP, hooks and session persistence. No project materials were supplied as probe prompts, and no subscription upgrade or purchase was made.
5. Three historical `Not logged in` records exist. Their precise original invocation context is unavailable, so this report does not attribute them all to one cause. Independently, the installed Claude 2.1.287 `--bare` mode requires explicit API-key authentication; the wrapper now supplies its already-selected local/provider credential in that mode. An executable launcher regression reproduced the missing credential before this change.

## Repairs

- Cache long quota resets by the actual requested upstream model, across requests/restarts. Return 429, integer `Retry-After`, and `x-should-retry: false` during cooldown. Transient short rate limits remain retryable. Never silently switch models.
- Replace both streaming and non-streaming subprocess loops with one nonblocking stdin/stdout/stderr pump. This prevents stderr-pipe deadlocks, buffered-line stalls, partial-line blocking and stdin backpressure bypassing timeouts. SSE pings preserve client liveness without extending upstream inactivity limits.
- Treat an empty response or failed result event as failure, preserve all non-streaming deltas, and terminate the entire owned subprocess group even after its leader exits. Failed streams never emit a successful `message_stop`.
- Validate the running daemon's source fingerprint, rather than treating an open port as proof that new code is running. Publish the PID only after claiming the listener, so a losing parallel launcher cannot overwrite the live daemon's PID.
- Write launcher profile state using locked backup/temp-file/atomic replacement, preserve unrelated fields and the saved model, and support explicit auth in `--bare` mode. No Google or Claude account tokens were read or saved by this investigation; account authentication remains inside the existing official CLI.

## Validation and review material

`baseline.json`, `bridge.py.before`, and `clhub.before` preserve the exact pre-task state, including pre-existing uncommitted edits. `bridge.py.task.diff` and `clhub.task.diff` contain only this task's changes relative to that state. The repository already had modified `bridge.py`, modified `clhub`, and untracked `test_repro_defects.py`; these were not reset or overwritten.

- `baseline-red.txt`: all eight initial behavioral regressions fail on the preserved original source. The regressions check observed HTTP/process behavior, not source-string presence.
- `regression-green.txt` / `regression-summary.json`: 20 new offline tests pass, including three tests using the installed Claude CLI against a fake upstream; the three pre-existing tool-call/disconnect/timeout behavior tests also pass.
- The tests cover long versus transient quota, per-model cache isolation, expiration, concurrent cache writes, stderr saturation, partial output, stdin backpressure, empty/failed results, complete text reconstruction, SSE pings, process-group cleanup, CLI retry termination, preserved profile fields and stale-daemon rejection.
- `live-candidate.json`: the real Flash success and Argon quota error described above. `repair-hashes.json`: source/test hashes at validation time.
- `activation.json`: the old listener was replaced during a confirmed idle gap, without stopping an active AGY child. The running daemon reports version **2.2**, PID **68457**, and source fingerprint `9aff79f0dc5340b599739d52d0e982f6008cf28a8cea51a332bc6a2c3fc4429e`, matching the accepted source.
- `live-installed.json`: the actual `clagy` launcher through the installed listener returned `CLAGY_INSTALLED_OK` on Flash in **14.810 seconds** with exit code 0 and `is_error: false`. Argon was rejected from the existing cooldown in **0.788 seconds**, with exit code 1, `is_error: true`, the correct reset time and no new upstream call. The final source/test hashes were checked against the accepted manifest; `git diff --check` passed.

Official protocol references: [Claude gateway compatibility](https://code.claude.com/docs/en/llm-gateway-protocol#response-headers) documents retry headers and stalled-stream behavior; [Anthropic SDK retry implementation](https://github.com/anthropics/anthropic-sdk-typescript/blob/main/src/client.ts) prioritizes `x-should-retry` over the retryable 429 status. The installed CLI behavior was tested directly rather than inferred solely from these documents.

## Activation and remaining boundary

**The repaired bridge is active and the actual launcher path is verified.** Initial activation attempts were deferred while the old daemon was serving requests. A later idle gap permitted the switch; the in-use listener's fingerprint and subsequent end-to-end `clagy` requests were then verified. The earlier question about interrupting the busy request no longer needs an answer.

Argon remains unavailable until the provider resets its quota (unless the provider independently changes it). Flash availability was verified only for the synthetic request above. A successful text probe does not establish long-running interactive/tool reliability or a general failure-rate guarantee. Provider availability, network failures, upstream authentication expiry and limits remain external conditions.

Rollback: restore only this task's `bridge.py.before` and `clhub.before` snapshots, keeping their executable modes, then restart the verified idle daemon. Do not use `git reset`, since it would discard pre-existing work. The model/reset-only quota state can be restored from its adjacent `.bak` if needed; do not edit account credentials. No GitHub push, release or external publication was performed.

This infrastructure repair supports the producer workflow by turning the user's actual failure report into reproducible checks and corrected execution behavior. It makes no claim about educational or learning outcomes.

## GitHub preservation

After the investigation and local acceptance, the owner explicitly requested that the repair be pushed to GitHub. The repair source, regression tests and this evidence package are included in the repair commit. The `github_push: NOT_PERFORMED` field in `final-status.json` and the no-push statement above describe the earlier local-acceptance checkpoint; subsequent publication is established by the GitHub branch/commit read-back, not by changing that historical evidence.

Before publication, the staged Git tree was exported into a fresh temporary directory and all 23 offline checks passed there, with zero real provider requests. The accepted source/test hashes and original snapshot hashes were verified in that exported tree. See `pre-push-verification.json` for the tested tree and result. Raw snapshot/diff/red-test files retain their original whitespace; `.gitattributes` limits whitespace-check exemptions to those historical evidence files.
