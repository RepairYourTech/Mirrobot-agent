# RYT Mirrobot execution profile

This is an additive deployment profile for Mirrowel's Mirrobot agent, not a renamed
copy of its automation suite. Upstream files/history and MIT attribution are retained.
The fork's `ryt/` layer uses upstream review guidance and the actual pinned OpenCode
agent loop with read/search/probe tools, plus deterministic RYT delivery evidence.

## What runs

RYT's existing trusted dispatcher and dedicated review pool call `ReviewBackend`.
It provides complete diff chunks, immutable exact-head/base snapshots, and previous
bot findings to OpenCode. The bounded diff packet is verified in the actual initial model request; revisited
pages carry independent delivery receipts. The model must submit structured file
analysis/findings through the MCP interface. The only approved model is
GLM-5.3-Flash/max; the b.ai Qwen fallback was removed (RepairYourTech#2710).
The existing PR-Agent library is retained ONLY as the proven GitHub diff/formatting/
inline-publication adapter, not as the mandatory review's inference engine.

No upstream issue, contributor, cross-repository, or auto-merge bot is activated.
No GitHub credential enters OpenCode. The upstream broad token-aware shell profile
is deliberately not used on RYT's persistent hosts. Instead the agent has only
custom snapshot tools; scratch code runs under Bubblewrap/seccomp with no network,
no host home, read-only repository files and bounded CPU/time/files/output. The
OpenCode engine itself also has a private Bubblewrap network namespace: it has no
host or Internet route. A trusted relay on sandbox-local loopback forwards only to
a mode-0600 Unix-domain socket owned by the host provider bridge; that bridge can
call only the fixed Z.AI endpoint, rejects redirects,
and retains the real API key outside the agent.
OpenCode permission rules are defense-in-depth, not the egress boundary. No public
session sharing, external plugins, model-controlled routing, input compaction, system
installation or runner-administration capability.

Persistent-host state is isolated under a mode-0700 `ryt-mirrobot-sessions` root.
Every review sweeps bounded stale `review-*` directories before creating a new
session, active sessions heartbeat their directory, and normal teardown removes the
current tree. The independent `ops/systemd/ryt-mirrobot-hygiene.timer` contract
covers SIGKILL/OOM/host-crash leftovers even when no later review starts. Sweeping
refuses symlinks, foreign ownership, permissive directories and ages shorter than
the maximum review wall time; it never broad-deletes arbitrary runner paths.

## Limits and guarantees

A disposition plus independently verified provider receipts proves input delivery
and a completed model response, not that an AI
understood every line or that the code has no defects. Per-request context is 128K,
output 32K, request timeout 600 seconds; sessions are allocated from an 85-minute total review budget, at most 30 minutes per
chunk (divided fairly when multiple chunks remain), with 64 model
calls/384 tool calls. RYT retains its eight-session and total-job limits. Oversized or
failed work remains incomplete; it must not be relabeled clean. Large background
snapshot files (>2MiB) and non-regular entries are unavailable as full-file reads,
explicitly inventoried, while the changed-file diff still follows RYT policy.

Follow-ups retain full current-diff coverage; prior findings include resolution and
outdated state. Context bounds are disclosed. No model-controlled merge authority.
Run tests with `python3 -m unittest discover -s ryt/tests -v`. Set
`RYT_OPENCODE_BIN` to the checksum-verified pinned executable to include the actual
OpenCode/MCP/sandbox integration test; that test uses a synthetic provider, not an
API secret. The separate deployment canary verifies the real model endpoint.

A rejected finding submission cannot be replaced by a report with fewer findings
in the same session. Correcting the finding fields remains allowed. This deliberately
fails closed if the model abandons a candidate after a submission error; a fresh
review is required for genuine deduplication or withdrawal at that point. The count
guard does not prove semantic equivalence between successive nonempty reports.
Finding text and line validation records only a trusted field path and error code in tool
evidence. Runtime coverage is separate from benchmark defect-detection quality.

Malformed nested file or finding records receive indexed, value-free field
diagnostics before object or path operations. They do not poison the session;
a fully corrected report remains possible. Exact file accounting and the
attempted-finding count guard remain mandatory. Genuine internal or fatal
inspection/probe errors still prevent completion. No malformed entries are
coerced, ignored or silently removed.

See PLAN.md for promotion gates and rollback. RYT source, diffs, prompts containing
private context, API keys and raw model session logs must never be committed here.

Provider request receipts also verify that each diff tool response actually reached
the inference request unchanged. Tool pages are serialized below OpenCode truncation
limits; linked requirements, trusted repository guidance and prior findings are
paginated rather than silently omitted. Assistant-generated text cannot forge a
tool receipt. Prior finding count/body limits remain explicitly disclosed.

The provider output allowance is 32K, within the documented GLM-5.3-Flash 128K maximum output;
input+output remains within RYT128K policy. The previous16K cap could terminate
long maximum-reasoning responses. Truncation still fails; no partial response is
accepted. GLM keeps maximum reasoning. Typed
stream-failure codes and final metadata distinguish limits from transport failures.
The fallback wrapper preserves those codes for non-retryable failures too, alongside
tool validation records. Engine completion and receipt validation failures receive
fixed public-safe codes; arbitrary exception text is never copied into job evidence.
The retry decision is recorded separately and does not change completeness checks.
An unavailable tool call rejected by the pinned OpenCode engine before execution
may be corrected within the same session. The exact engine rejection is counted
in evidence; unexpected tool execution or any other undeclared-tool event still
fails. A corrected session must satisfy every submission and receipt check.


## Bounded multi-file investigation sessions

A review is planned before inference into at most eight independent sessions. Each
normally contains at most four files and targets 8192 diff tokens, with the full
initial request estimated below 49152 tokens to leave room for investigation and
the unchanged 32K output reservation. An indivisible file above the diff target is
kept intact only when its full initial packet fits. Otherwise the job fails with
an explicit split-required error; nothing is silently omitted or clipped.

Every session starts with fresh OpenCode state and the same immutable head/base
snapshot. Cross-file reads remain available, including files assigned to other
sessions. Histories are not summarized into replacement context. All original
diffs, paths, order and bytes must match the plan before the existing publisher
can run. The final coverage verifier accounts for every successful session. The
eight-session, 85-minute reasoning and 90-minute job constraints
remain unchanged. From 56000 input tokens on, or
twelve requests before the end, the bridge tells the model that the reading tools will close
and that it should finish; at 72000, or eight requests before the end, only `ryt_submit_review`
is left. The tools used to close at 63488 without a word, and the model then asked for its next
file through the submission (RYT issue 5186). A submission
that calls itself unfinished is refused at any length; `ryt/tests/substance_cases.json` holds the
texts that got through. Smaller fully paginated search/read replies reduce needless
context growth; the bridge discloses remaining headroom and still rejects an
oversized request rather than fabricating a completed review.

## Inference availability pool

The host reads only `OPENAI_KEY` (route `zai-01`). Other provider variables,
including the retired `PR_REVIEW_BAI_*` slots, are ignored. Route aliases, never
credentials, appear in evidence. The pool stays generic, but only HTTP 429,
500/502/503/504 and transport timeouts/errors are availability failures.
Authentication, coverage, model identity, truncation and other assurance failures
fail closed.

Before any of those reach the pool, the bridge resends the same request on the same
route when the provider refuses it with HTTP 429 or 500/502/503/504 (`ryt/upstream.py`).
A refusal arrives before any byte reaches OpenCode, so the engine never sees a partial
stream and the retry does not count as another provider request. At most six attempts
are made per request; the wait honours `Retry-After` (capped at 120 s) and otherwise
backs off 4, 8, 16, 32 and 60 s with jitter; one request never waits more than 240 s
in total, and closing the bridge abandons a pending wait. Each retry and the final
refusal are recorded on the request as the HTTP status plus the provider's typed
`code`, `param` and `type` fields (charset-checked, at most 64 characters), never
its message text.

When the bridge gives up on a rate limit (`HTTP_429`), only the current chunk
fails: the next chunk starts on GLM again, because a busy provider is not an
outage. Any other availability failure retires the route for the rest of the
review. A route is never attempted twice within one chunk.

Each attempt starts fresh OpenCode state with the same complete input and trusted
policy. The original session time, 64 provider requests and 384 tool calls are
shared across attempts. The completed session records actual provider/model,
reasoning mode, safe route aliases and bounded attempt accounting.
Provider-internal behavior beyond observable output is not independently measurable.

This pool is local to one review. It does not claim independent quotas for keys
on one account, coordinate quota cooldown across runners, or prove sustained free
capacity. Additional providers require explicit fixed profiles and verification.

Once a bridge fails it rejects SDK retries before any further upstream requests
and preserves the first failure.

GLM enters a finalization phase when at most 32K plus 1K safety of input capacity,
or eight provider requests, remain. The provider is then asked for the structured
submission by explicit function choice; every original message and complete
diff stays in the input. The bridge leaves a mark in the evidence directory, and the
trusted tool server refuses every other tool while it is there. The tool list itself
stays whole: it stands in front of the conversation, and a provider reuses only a
start that is the same as before. For the same reason each budget notice returns to
the place where it stood, so a request starts with the whole request before it. After the trusted MCP server accepts the
structured result, tool choice becomes `none` so the model can acknowledge its
receipt without submitting again. No model text can substitute for that acceptance.
The agent receives the remaining call allocation, and its step budget matches the
host call budget. This reserves room for a result and its provider receipt instead
of consuming all context on repeated searches. Limitations must be disclosed;
missing submission, coverage or receipts still fails the review.
