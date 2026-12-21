---
name: fanout
description: "Plan two or more work-items before building. Replan when items arrive. Predict edited files, group changes into independently shippable MSPs and ordered clusters, and assign risk tiers."
---

# fanout

Turn "fan out only on disjoint files" from manual judgment into a computed plan -
and, with `--exec`, into the dispatch itself.

Planning reads inputs and returns JSON. Optional `--exec` builds in isolated
worktrees and hands the edits back to the caller for review. Workers must leave
changes uncommitted. Never publish from a worker.

## Use it

Run these examples from the target repository. Replace `<fanout.py>` with the absolute path to the script at the root of the fanout checkout.

**From plain asks (fanout does the recon):**

`python3 "<fanout.py>" --asks <asks.txt> --recon-exec 'claude -p {prompt}' [--graph <graph.json>] --emit-items items.json --risk-markers <a,b,c>`

One ask per line. Fanout runs one recon worker per ask, in parallel, and each
returns the leaves that ask decomposes into - with a `task`, the files it will
edit, `file_notes`, a `complexity` and an `acceptance` line. Recon resolves
files in this order: **the graphify graph if `--graph` names one** (it is told
the path and told to query it first), then grep for the named surface, then -
for net-new work with nothing to grep - the directory structure. `--emit-items`
writes the derived items so they can be read and corrected before anything is
built.

Keep all host hooks active. Re-run incomplete recon and resolve missing
producer references before dispatch. A partial report cannot authorize a build.

**From items you already have:**

`python3 "<fanout.py>" --items <items.json> [--graph <graph.json>] --risk-markers <a,b,c> [--serial-verify-markers <d,e>] [--trajectories <store.jsonl> | --no-trajectories]`

Each item may carry an optional `complexity` (`simple` | `complex`) and `type`
(`fix` | `feature` | `port` | `design` | `sweep` | `contract`). `complexity`
feeds the tier's second axis; omit it and tiering falls back to blast radius
alone, exactly as before. An item of `type: contract` inside a `contract_group`
PINS that interface: its consumers then run in parallel against a fixed shape
instead of serializing under one owner.

Standalone by design: pure stdlib, no network, no runtime assumptions - JSON in,
JSON out. Every project-specific input (risk markers, verify markers, graph,
history store) is passed IN; nothing about any project or stack is baked in.
`FANOUT_TRAJECTORY_STORE` overrides the default history path.

## Running the plan (`--exec`)

Without `--exec` this only PRINTS a plan, and a plan is advice an agent can
quietly ignore - usually by running a parallel plan serially, which looks
identical in a transcript and loses the whole speed win. `--exec` dispatches it:

`... --exec 'claude -p {prompt}' --concurrency 4 [--dry-run] [--run-log run.jsonl]`

Each MSP gets a clean worktree off `--base` (default HEAD). Independent trees
run in parallel. Within one tree the CLI runs one cluster at a time to attribute
writes. Before accepting a cluster it requires exit zero, exactly one
`{item, status, files_changed, notes}` JSON line per leaf in order, status
`ok`, a unique list of relative paths and notes of at most 200 characters.
Use stdout for reports and stderr for diagnostics. Git-visible changes must
match the reported paths and each leaf's edit list, including shared files.
Leave changes unstaged. Check saved plans against the current work-set.
Ignored files and writes outside the tree are outside this check. Only run
trusted workers with permission to edit their assigned files.

The executor leaves dirty worktrees in `msps` with `status: review-required`,
`path`, `branch` and `base`. Review each diff and run your project's checks before
committing or publishing. Cross-MSP consumers stay blocked with a nonzero
exit until you integrate the producer and replan the remaining work on the
updated base. Inspect partial work before a fresh run. The CLI rejects
`--resume`, `--pr-exec` and `--no-return-contract` during execution.
`--no-push` is redundant. Reserve `--no-branches` for small disposable scratch
directories. It runs serially and hashes the directory before and after each
worker, excluding Git internals and the run directory.

Each agent receives its cluster as a JSON brief - the leaves in dependency
order, and per leaf: `task`, `edit`, `read`, `acceptance`, and `file_notes` when
the item supplies them. It is JSON rather than prose so a non-LLM worker can
consume the same dispatch. A multi-leaf cluster is told to walk its leaves in
order and to emit one contract line per leaf; those land in `returns`, while
`returned` keeps its old single-line shape.

**`task` is what tells the agent what to DO, and it comes from the item.** An
item without one dispatches an agent whose entire brief is a name, so the plan
lists those under `underspecified` rather than letting the run look normal while
the work is guesswork.

- The command template is split into argv BEFORE substitution, so a prompt
  containing quotes, newlines or `;` can never be re-read as shell syntax. No shell.
- Each item gets a SELF-CONTAINED prompt built from its `context_packs` entry (a
  spawned process inherits no conversation) - override with `--prompt-template`.
- A non-zero exit marks the item `failed` and its dependents `blocked`;
  independent work continues. The process exits non-zero if anything failed or
  was blocked, so a green exit is never a silent skip.
- `--run-log` records what ACTUALLY ran against the plan's `plan_id`, which is
  what makes "was the parallel plan run in parallel?" checkable rather than assumed.
- **This is what makes fanout portable to an agent runtime with no subagent
  primitive** (a plain CLI agent): spawning becomes a subprocess concern, which
  every runtime has, instead of a capability the host must provide.

The runner guarantees DISPATCH - order, concurrency, dependencies. It says
nothing about whether the changes meet the acceptance criteria. Review the
diff and run the relevant checks before publishing.

### Keeping the ORCHESTRATOR's context small

An orchestrator's context grows from what its workers hand back, and every turn
re-sends that context - so unbounded worker reports are the dominant cost of a
long run, and the least visible one (each report looks reasonable on its own).
Two mechanisms bound it:

- **A return contract.** Each worker returns one JSON object per leaf
  (`{item, status, files_changed, notes}`). The runner keeps the
  structured results in the record. Emit one line per leaf, in brief order.
  Send progress and diagnostics to stderr.
  Use the same shape when dispatching workers directly.
- **Run state on disk.** `--run-dir` (default `.fanout/<plan_id>`) holds
  `plan.json`, `state.json` and per-item output, written after EVERY completion.
  Inspect the records and worktrees before replanning interrupted work.

Workers receive `FANOUT_ITEMS`, `FANOUT_PLAN_ID`, `FANOUT_TIER` and
`FANOUT_FILES`. Use the brief to identify each leaf's assigned files when
a cluster contains several leaves.

Keep the original symptom and verification evidence together when handing
off an item for review.

- `--graph` (optional): a graphify `graph.json` (node-link). Per-repo, or the
  merged multi-repo graph (run graphify from the repos' common parent dir).
  Missing/absent graph = the plan loses ONLY the `import-adjacent` coupling
  signal; clustering, waves, tiers, and the marker/history signals all still
  compute - so a project with no graph runs the planner rather than skipping it
  (build the graph first when the stack supports it; it feeds better verdicts).
- `--items`: JSON `[{"name": "...", "files": ["path", ...], "contract_group": "tag", "after": ["producer", ...]}]` -
  one entry per work-item (leaf/ticket/ask) with the files it will edit. Two
  optional relationship fields, with OPPOSITE semantics:
  - `contract_group`: items sharing a tag are forced into one serialize-together
    cluster - declare it when two FILE-DISJOINT leaves are halves of ONE change
    (e.g. a backend split + the serializer that exposes it) so a single owner
    holds both. Deterministic "do not parallelize these; one MSP."
  - `after`: DIRECTIONAL producer->consumer ordering - "this item starts only
    after the named items INTEGRATE." It does NOT merge them into one owner:
    two consumers of one producer stay parallel with EACH OTHER (waves put the
    producer earlier, both consumers together later). Use it for cross-repo/API
    dependencies (BE endpoint -> the FE items that consume it) and design->impl
    chains; using contract_group there over-serializes independent consumers.
- `--risk-markers`: comma-separated path substrings that force the top model tier
  (the PROJECT supplies these - its own high-risk surfaces, e.g. financial, auth,
  migration, or contract paths).
- `--shared-files`: (optional) comma-separated files many features edit in
  DISJOINT regions. An overlap ONLY on these fuses nothing (no MSP, cluster or
  serialize edge); overlap on any other file fuses as ever. An entry matches a
  path that equals it, ends with `"/" + entry`, or matches it as an fnmatch glob
  over the whole path. Use it for files many features append to or edit in
  disjoint regions: type registries, test registries, API docs, a very large
  screen component; never a file whose shared lines carry one contract. The
  features build in parallel and integrate in `integration_order`, reading the
  hunks both sides changed in that file at each step. Not sure which files? Plan
  without it first and read `shared_file_candidates`.
- `--trajectories`: (optional) a trajectory-memory JSONL store, if the setup
  provides one. Defaults to the global store when present and is read
  automatically, so the plan is HISTORY-AWARE: a surface with a bad track record
  gets tiered up and surfaces known to break each other get a serialize hint. A missing/empty store - or `--no-trajectories` - yields the
  marker-only plan (identical output). History only ever ADDS caution; it never
  relaxes a tier or drops a signal.

Output JSON:
- `msps`: lists of item names - the **top unit**, one MSP = one branch = one PR.
  Items are fused into one MSP when they share an edited file OR a declared
  `contract_group`, so two open PRs never touch the same file. This does not
  DEFINE the boundary (that is a semantic call made upstream); it only FUSES two
  that turn out to collide.
- `clusters`: lists of item names - the **unit one agent owns** and walks
  sequentially. A cluster is a connected component of the serialization graph:
  a shared file or an UNPINNED `contract_group` fuses (undirected - must not run
  at once, either order fine), and a single-consumer `after` link fuses (nothing
  to parallelize). A BRANCHING `after` edge does not fuse, because splitting is
  the whole point of it; nor does any edge across MSPs, since a cluster
  converges into one branch and cannot span two. Independent items come out as
  clusters of one, which is the common case and the best one.
  **BREAKING: `clusters` used to mean what `msps` now means.**
- `unpredicted`: leaves recon returned NO files for. They collide with nothing,
  so they look safely parallel with everything - which is also exactly what a
  recon failure looks like. The plan cannot tell those apart; you can.
- `cluster_briefs`: **what each subagent must be told.** One entry per cluster:
  its `leaves`, the `msp` it belongs to, its `tier`, the clusters it waits on,
  and a ready-to-send `prompt`. `--exec` sends exactly this, so an orchestrator
  spawning its OWN subagents sends the same thing rather than reconstructing it
  and telling them less. On by default; `--no-briefs` omits them when you only
  want the shape of the plan, since each carries a full prompt and they dominate
  the output on a wide batch.
- `cluster_after`: cluster index -> the clusters whose build must finish first.
  Use these edges for dispatch. Cross-MSP edges require integration before
  dependent builds. `waves` and `ready_after` are internal planning data.
- `coupling_review`: for each file-disjoint, NOT-co-clustered PAIR that carries a soft
  coupling signal, an entry `{pair, signals, default}`. Signals: `import-adjacent`
  (their files are one hop apart in the graph), `shared-risk-marker:<M>` (the SAME
  risk-marker matches a file in both), `regression-history` (trajectory memory
  records a fix on one of these surfaces having BROKEN the other), and
  `same-migration-app:<A>` (both leaves add a migration to app `<A>`'s
  sequentially-numbered `migrations/` dir, so building them in parallel produces
  two migrations at the SAME number and one loses the rebase - a collision
  file-overlap clustering misses because the new files have different names).
  With `--shared-files`, also `shared-file:<path>`: they overlap on a declared
  shared file (one signal per file; default stays `parallel` unless another
  signal says `serialize`).
  `default` is `serialize` when they share a risk-marker, have a regression
  history, OR would collide on a migration number (same high-risk subsystem /
  known to break each other / guaranteed rebase conflict -> likely must
  serialize), else `parallel`. Signal-free pairs are omitted, and so are pairs
  already ORDERED by an `after` path (their verdict is declared, not pending).
  This FEEDS the mandatory verdict below; it does NOT decide - the orchestrator does.
- `integration_order`: (only with `--shared-files`, and only when a shared file
  is edited by 2+ MSPs) shared file -> those MSPs (indices into `msps`) in the
  order to merge or rebase them; at each step read the hunks both sides changed
  in that file. Dependency order first (an MSP after its producers), then the
  critical-path priority, then input order.
- `shared_files`: the declared entries, echoed so a saved plan executes the same.
- `shared_file_candidates`: (only when a step of its walk raises the MSP count;
  with or without `--shared-files`) a SUGGESTION of files to declare, never
  applied - nothing else in the plan is computed from it. `{msps_now, files:
  [{file, items, msps_after}, ...]}`: undeclared files 3+ leaves predict,
  most-predicted first then path, each declared on top of the list and the ones
  before it, up to and including the last step that raised the count (cap 20).
  Cumulative because several such files usually fuse the same leaves and no one
  of them alone splits anything, so a step whose `msps_after` did not rise is
  still needed. Before declaring one, READ what each leaf predicts to change in
  it: declare it only when the features edit it in separate places, never when
  its shared lines carry one contract (those leaves belong in one MSP).
- `tier`: per item, `top` or `cheap` (map to your models, e.g. top=Opus, cheap=Sonnet).
  A path-marker match forces `top`; trajectory memory ALSO forces `top` for a surface
  with a bad track record (a recorded revert, a speculative ship, a caused-regression,
  or >=2 prior wrong-surface traps).
- `tier_notes`: present ONLY when history bumped something - per bumped item, the
  reason (e.g. `"history: 1 reverted, 2 prior traps"`). Absent otherwise.

Execution-cost outputs (additive - clustering and merge safety are unchanged):
- `context_packs`: per item, `{edit: [...], read: [...]}` - the files to change
  plus their graph neighbours. **Hand the pack to the agent** instead of letting
  it hunt: locating the work (grep/glob/open) is where a subagent's tokens
  actually go. `read` is capped (`--max-context-files`) and reports
  `read_truncated` rather than silently dropping. Without a graph, `edit` only.
- `shared_context`: per wave, files that MORE THAN ONE item would read. Read them
  once at the orchestrator and pass a digest rather than paying N times.
- `coalesce`: per wave, groups of small `cheap` items ONE agent can take together
  (a subagent costs a fixed spawn + context load before any work). Never includes
  `top` tier, and members always share the same `ready_after`, so a group never
  waits on the union of its members' deps. Advisory - ignore it freely.
- `verdict_groups`: `coupling_review` pairs bucketed by identical signals, biggest
  first. Render ONE verdict per bucket rather than one per pair - the per-pair
  verdict is the only consumption cost that grows quadratically with batch size,
  and it is all top-tier. Every pair is still covered; nothing is dropped.
- `verify_mode`: per item, `serial` (needs the orchestrator's own session, e.g. an
  authenticated UI) or `offload` (a by-value check a session-less cheap agent can
  do). Driven by `--serial-verify-markers`, which the PROJECT supplies.

Scheduling is makespan-aware: `cost` (explicit, else edited-file count) feeds a
critical-path priority, so the longest remaining chain dispatches first - both
across waves and WITHIN one, since a wave wider than your concurrency cap queues.

## Consuming the plan
- **Render the coupling verdict FIRST (mandatory, every fan-out).** For EVERY
  `coupling_review` pair, make an explicit parallelize-vs-serialize call with a
  one-line rationale BEFORE dispatch. This is deterministic - always done, on any
  fan-out, regardless of leaf count - and the ORCHESTRATOR renders it inline (no
  extra judge agent). Skeptical default: a `default:"serialize"` pair STAYS
  serialized under one owner unless you can state why the two are genuinely
  independent. The signals are a HINT; the failure this prevents is parallelizing
  coupled-but-file-disjoint halves of one contract (what file-overlap clustering
  misses) - catch them here, or declare them up front with `contract_group`.
- **Dispatch `cluster_briefs` using `cluster_after` and `msps`.** Pass
  `context_packs` and respect the ordered leaves inside each cluster. Use
  parallel workers on independent trees and reconcile each result before
  releasing its dependents. Leave checks and publication to the caller.
- Risk markers match a WORD of the path, case-insensitively - `auth` fires on
  `types/AuthResponse.ts` and on `app/auth/route.ts`, but NOT inside
  `(unauthenticated)`. A marker containing a separator (`api/auth`, `.sql`) is
  read as a path fragment and keeps substring behaviour.
- **Route the model off `tier` in the SPAWN COMMAND**, not by hand: `--exec
  'claude --model {model} -p {prompt}' --tier-models top=opus,cheap=sonnet`
  (`codex exec -m {model} {prompt}` works the same way). A tier nothing routes
  on saves nothing, and fanout refuses to start if `{model}` is used with an
  unmapped tier rather than silently falling back to your default model. The
  orchestrator + every review/gate step stays top-tier.
- A cluster never spans two MSPs, because it converges into one branch. A
  dependency ACROSS MSPs therefore stays a dispatch edge and is never fused into
  one agent - two PRs must stay two PRs. `tier` now reads TWO axes - blast radius (path markers, plus a
  history bump) and `complexity` when the item supplies it. `cheap` requires BOTH
  mechanical and low-blast-radius: path markers alone send the capable model to
  one-word copy changes and the cheap model to hard refactors.
- Review `reconcile` for any unplanned writes. Even an unplanned file
  labeled `noise` blocks the executor. A declared overlap marked `shared-file`
  contributes to `shared_overlaps` and carries its integration order. Any
  edit outside the assigned list still fails.
- **Use `verify_mode` to assign checks.** Set `--serial-verify-markers` for
  steps such as an authenticated UI check that need your session. Keep those
  `serial` checks with the orchestrator. You can delegate `offload` checks
  such as fixture comparisons. Review the evidence for every leaf yourself.
- **Tier REVIEW depth by the same risk**, not just the model: `top` leaves get a
  full adversarial review, `cheap` leaves an orchestrator diff-glance. The
  orchestrator still reviews every diff and does all gating/shipping - parallelism
  never delegates the trust boundary.

## Caveats (it is a HINT, not a merge-safety oracle)
- **Clustering keys on edited-file overlap, NOT graph coupling - by design.**
  Graph-driven impact-set clustering was weighed and deliberately rejected:
  transitive coupling collapses a real codebase into one serial blob and kills
  parallelism. The graph stays advisory (the `coupling_review` signals feeding the
  mandatory verdict); the verdict + gate + orchestrator review catch logical breaks
  between file-disjoint items - and `contract_group` lets the scoper declare a known
  coupling outright (deterministic), without relying on the graph at all.
- **Producer->consumer dependency must be DECLARED - the graph cannot see it.**
  Two file-disjoint items where one needs the other's output first (a
  reasoning/design leaf that decides a contract, then impl leaves that build to
  it; a BE endpoint and its FE consumers) read as "parallel" unless you declare
  `after` on the consumers - recon/triage is where those edges are discovered,
  and declaring them is part of scaffolding the items JSON. With `after`
  declared, `cluster_after` and the leaf order capture the dependency.
  Without it, conflict
  structure alone often approximates contract-first (hubs early) but is NOT
  semantic dependency - do not rely on the accident.
- File-level granularity: two agents editing different symbols in the SAME file still
  conflict - file is the safe parallel unit, not symbol.
- The graph can be stale (worktree commits may not rebuild it) - treat output as advisory.
- It is BLIND to the cross-repo API contract (per-repo graphs; a merged graph tags `repo`
  but does not model HTTP coupling) - cover that with the project's contract check.
- The orchestrator still reviews every diff before commit.
- **Trajectory matching is heuristic + strictly additive.** It joins history to items
  by edited-file overlap first, then surface/tag/name substring (for prose-only
  entries), so it can over-match - but the only effects are bumping a tier UP or
  adding a serialize HINT (the orchestrator still renders the verdict). It never
  relaxes anything, and an absent/empty store is a no-op. Populate `files` (and
  `regressed` when a fix breaks a twin) when appending trajectory entries, for
  precise joins.

## Related
- `graphify` - produces the optional `graph.json` this reads.
- A trajectory-memory store (whichever MCP/plugin the setup provides) - the optional history this reads for history-aware tiering + the `regression-history` coupling signal.
