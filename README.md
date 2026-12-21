# fanout

Take a list of things you want built, work out what can run at once, and run it —
one worker per cluster, one isolated branch per shippable change.

Pure Python standard library: no dependencies, no network, no assumption about
which agent or runtime you use.

```bash
python3 fanout.py --asks asks.txt \
  --recon-exec 'your-agent-cli -p {prompt}' \
  --exec 'your-agent-cli -p {prompt}' \
  --base main
```

`asks.txt` is plain text, one request per line. Everything else — which files
each one touches, what can run in parallel, who waits for whom, which model tier,
what each agent is told — fanout works out.

## The problem

Hand an agent five tasks and it will usually do them one at a time, because
deciding what is safe to run concurrently is genuinely hard: two tasks that edit
the same file must not run together, a task that consumes another's output must
wait for it, and two tasks that look independent can still collide (both adding a
sequentially-numbered migration to the same app, for instance).

Guessing is slow when you are too cautious and corrupting when you are not.
fanout computes the answer instead — and the part that cannot be computed
(reading "add a resolved filter" and working out which files that touches) it
delegates to an agent, then computes everything downstream deterministically.

## What it computes

```mermaid
flowchart TB
  A["asks.txt<br/><i>plain text, one per line</i>"] --> R["<b>recon</b><br/>one agent per ask<br/>graph → grep → structure"]
  G[("graph.json<br/><i>optional</i>")] -. queried first .-> R
  R --> I["<b>leaves</b><br/>task · files · complexity<br/>acceptance · file_notes"]
  I --> M["<b>MSPs</b><br/>one branch, one PR"]
  M --> C["<b>clusters</b><br/>what one agent owns"]
  C --> T["<b>tier</b><br/>blast radius × complexity"]
  T --> X["<b>--exec</b><br/>one agent per cluster"]
  X --> P["<b>review worktree</b><br/>per MSP"]

  style R fill:#bf872922,stroke:#bf8729
  style M fill:#1f6feb22,stroke:#1f6feb
  style C fill:#1f6feb22,stroke:#1f6feb
  style P fill:#2da44e22,stroke:#2da44e
```

Only the orange box is an LLM. Everything blue is deterministic and takes
milliseconds — same inputs, same plan, and `plan_id` hashes it.

Two units, and the difference matters:

- an **MSP** is one shippable change: one branch, one PR. Two leaves that edit
  the same file are forced into one MSP, because two open PRs must never touch
  the same file.
- a **cluster** is what one agent owns inside an MSP — leaves that must run in
  sequence because they collide or depend on each other. Independent leaves are
  clusters of one. Clusters run in parallel; a cluster with a dependency starts
  when its producer finishes, and nothing else waits with it.

A cluster never spans two MSPs, since it converges into one branch. So a
dependency between MSPs stays a dispatch **edge** — the consumer waits for the
producer's build, and nothing is merged into one agent behind your back.

There are no waves. A barrier would make a task wait on unrelated slow
neighbours; an edge makes it wait only on its actual predecessor.

If you already have items with their files worked out, skip recon and pass
`--items items.json` instead.

Give it the items and the files each one will edit:

```json
[
  {"name": "api",    "files": ["app/api/orders.py"], "cost": 3},
  {"name": "ui",     "files": ["src/pages/Orders.tsx"], "after": ["api"]},
  {"name": "typo-a", "files": ["src/copy/a.ts"]},
  {"name": "typo-b", "files": ["src/copy/b.ts"]}
]
```

It returns:

| field | what it answers |
|---|---|
| `msps` | which leaves ship together — one MSP is one branch and one PR |
| `clusters` | what one agent owns: leaves that must run in sequence |
| `cluster_after` | which clusters wait on which, carried per cluster, never per MSP |
| `cluster_briefs` | **what each agent must be told** — leaves, files, tasks, acceptance, and a ready-to-send prompt |
| `tier` | per item, `top` or `cheap`, from blast radius × complexity — route models off this |
| `underspecified` | leaves with no task — an agent whose whole brief is a name |
| `waves`, `ready_after` | legacy schedule fields; dispatch off clusters instead |
| `context_packs` | the files each task should read, so an agent is not left hunting |
| `coupling_review` | file-disjoint pairs that still carry a coupling signal |
| `integration_order` | with `--shared-files`: for each shared file two or more MSPs edit, the order to merge them in |
| `shared_file_candidates` | files that, declared with `--shared-files`, would split the batch into more MSPs: a suggestion, never applied |
| `verdict_groups` | those pairs bucketed, so one ruling covers many |
| `coalesce` | small tasks cheaper merged into one worker than spawned separately |
| `shared_context` | files several tasks would each read — read once, share the digest |
| `verify_mode` | whether a task's check needs a live session or can be offloaded |
| `plan_id` | a hash of the ordered input items and the plan, excluding recon diagnostics |

**Nothing here is stack-specific.** fanout reasons about edited files and
declared dependencies, and never about what kind of thing is being built. A
library, a CLI, a service, a data pipeline and a web app all plan the same way:
the examples happen to be web-shaped, the tool is not.

**Merge safety keys on the edited FILE.** Not on symbols, not on transitive
imports. Graph-driven impact analysis was tried and rejected: transitive coupling
collapses a real codebase into one serial blob and destroys the parallelism you
came for. The graph stays advisory.

## Shared files: build in parallel, integrate in order

Some files are edited by nearly every feature, each in its own region: a type
registry, a test registry, an API doc, a very large screen component. File-overlap
fusing reads that as "these must be one PR", and a dozen independent features
collapse into one MSP. The edits do not conflict in substance (they merge with a
trivial keep-both), so the right plan is to build in parallel and integrate in a
fixed order.

```bash
python3 fanout.py --items items.json \
  --shared-files 'API_CONTRACT.md,packages/contract/src/types.ts,docs/*.md'
```

An entry matches a path when the path **equals** it, **ends with `/` + the
entry**, or **matches it as an fnmatch glob** over the whole path (`*` also crosses
`/`; `[` `]` in a path such as `app/[id]/page.tsx` still match literally, since
equality is tried first).

- An overlap **only** on shared files fuses nothing: not one MSP, not one cluster,
  not one serialize edge. An overlap on any other file fuses exactly as before,
  and `contract_group` and `after` are untouched.
- Each such pair appears in `coupling_review` with one `shared-file:<path>` signal
  per shared file it shares, default `parallel` (any other signal that says
  `serialize` still wins).
- `integration_order` maps each shared file that two or more MSPs edit to those
  MSPs (indices into `msps`): **merge or rebase them in this order, and at each
  step read the hunks both sides changed in that file.** Dependency order comes
  first (an MSP follows every MSP holding a producer of one of its leaves), then
  the critical-path priority the schedule already uses, then input order. It is
  absent when nothing qualifies.
- Leaves of **one** MSP (fused by a declared `msp`, say) still serialize on a
  shared file: they share one worktree, and two agents editing one file in one
  tree at once is a race no merge reconciles.
- Every writer must include shared paths in its own edit list. Sharing
  changes integration order only. An unexpected edit fails execution.

Use it for files many features append to or edit in disjoint regions. **Never**
for a file whose shared lines carry one contract: two features that must agree on
the same lines belong in one MSP, and declaring that file shared hides it.

**Not sure which files they are?** The plan suggests them in
`shared_file_candidates`. It walks the undeclared files three or more leaves
predict, most-predicted first (then by path), adds each to a trial declared list on
top of `--shared-files`, and recomputes the MSP count after each step. The walk is
cumulative because a batch is usually fused by several such files at once, and no
one of them alone splits anything. It reports `msps_now` (the count with only the
declared list) and `files`: the walk up to and including the last step that raised
the count, each step as `{file, items, msps_after}`, at most 20. A step whose
`msps_after` did not rise is still listed, because a later split needs it declared
too. The key is absent when no step raises the count.

It is a suggestion and is never applied: `msps`, `clusters`, tiers and everything
else are computed as if it were absent. fanout cannot tell edits in separate
regions from edits to one shared contract, so before declaring a candidate, read
what each leaf predicts to change in it. Declare it only when the features edit it
in separate places; never when its shared lines carry one contract.

Without `--shared-files` the output is byte-identical to a plan computed without
the feature, apart from `shared_file_candidates` when the walk finds a split; the
plan echoes `shared_files` when given, so a saved plan executes the same way later.

## Running the plan

A plan is advice a caller can quietly ignore — usually by running a parallel plan
serially, which looks identical afterwards and loses the entire win. `--exec`
removes the choice:

```bash
python3 fanout.py --items items.json \
  --exec 'your-agent-cli --prompt {prompt}' --concurrency 4
```

It dispatches one agent per cluster, up to the concurrency cap.

For `--plan-file`, supply the original items in the same order. Save them
with `--emit-items` if you used recon. Regenerate older plans and replan
after any input change, including an edit to the task or acceptance criteria.
The Python helper now takes both arguments, `plan_id(plan_obj, items)`.
Recon reads its report from stdout. With `--run-dir`, diagnostics go to
`recon/ask-<index>.err`.

Each agent gets its cluster as a JSON brief — its leaves in order, and per leaf
the task, the files to edit, what to read for context, the acceptance line, and
per-file notes. That brief is in the plan as `cluster_briefs`, so if you would
rather spawn the agents yourself, you send exactly what `--exec` would.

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

**Route the model off the tier, or the tiering saves nothing.** `--exec`
substitutes `{model}` from `--tier-models`, so the expensive model runs only
where the plan says it is warranted:

```bash
--exec 'claude --model {model} -p {prompt}' --tier-models top=opus,cheap=sonnet
--exec 'codex exec -m {model} {prompt}'     --tier-models top=gpt-5,cheap=gpt-5-mini
```

Agent-agnostic: the template is yours, so anything with a model flag works. If
`{model}` is used and a tier has no mapping, fanout refuses to start rather than
quietly running that cluster on your agent's default — which is the exact
failure tiering exists to prevent. `{tier}` substitutes the raw `top`/`cheap` if
you would rather branch in a wrapper script.

- The command template is split into argv **before** substitution, so a prompt
  containing quotes, newlines or `;` can never be reinterpreted as shell syntax.
- A failure marks its dependents `blocked` and exits non-zero. A green exit is
  never a silent skip.
- `--dry-run` shows the dispatch order and the exact argv, spawning nothing.

Because dispatch is a subprocess concern, this works with an agent runtime that
has **no subagent primitive of its own** — the thing that otherwise forces a
capable planner back into single-file execution.

## What fanout does not do

Fanout leaves the edits unstaged. If you previously used `--pr-exec`, remove
that option and move the publication command into your own review workflow.
Inspect the returned worktree path with `git -C <path> status` and
`git -C <path> diff`. Review untracked files separately.

## The honest caveat

Merge safety rests on the files recon PREDICTED. Recon is an agent, so that is a
judgement, not a fact — and an under-predicted file list is the one error that
breaks a plan rather than slowing it.

So the guarantee is conditional and says so: **the plan is safe if recon was
right, and you are told when it was not.** Every run reconciles automatically —
no flag, nothing to remember — comparing predicted files against what each
cluster reported changing, and a cross-MSP collision exits non-zero even when
every cluster succeeded. An unplanned edit inside an
MSP also fails execution, even when reconciliation labels it as noise. One that lands in another MSP's files means those two were not
disjoint and the plan ran a real collision in parallel.

Read `--emit-items` before dispatching if the batch is expensive. It writes what
recon derived so you can correct it before anything is built.

## Optional inputs

- `--graph` — a [graphify](https://github.com/shaheershoaib) `graph.json`. Adds
  import-adjacency coupling signals and fills in `context_packs` neighbours.
  Without it everything else still computes.
- `--risk-markers` — paths that force the `top` tier. **You** supply these; the
  tool bakes in no paths and knows nothing about your domain. A plain marker
  matches a *word* of the path, case-insensitively, so `auth` matches
  `types/AuthResponse.ts` and `app/auth/route.ts` but not `(unauthenticated)`. A
  marker containing a separator (`api/auth`, `.sql`) is read as a path fragment.
- `--shared-files`: files many features edit in disjoint regions; an overlap only
  there does not fuse MSPs, and `integration_order` says how to merge them.
  `shared_file_candidates` suggests entries. See
  [Shared files](#shared-files-build-in-parallel-integrate-in-order).
- `--serial-verify-markers` — surfaces whose verification needs a real session.
- `--trajectories` — a JSONL history store, if you keep one. Strictly additive:
  history only ever raises caution, never relaxes it. Override the default path
  with `FANOUT_TRAJECTORY_STORE`.

## Testing

```bash
python3 -m unittest discover -s tests
```

Tests cover the scheduling algebra, the safety invariants, shared files, and
the runner (including that a prompt full of shell metacharacters stays one argument).

## Adapters

`adapters/claude-code/SKILL.md` wires it into Claude Code as a skill. The script
itself is the product; adapters are thin.

## License

[Apache 2.0](LICENSE) — free to use, modify, and share, including commercially.
Keep the [`NOTICE`](NOTICE) file with any redistribution (§4(d)), and don't market
a fork under the `fanout` name (§6). The patent grant in §3 means adopting this
doesn't expose you to a patent claim over it.

Required Notice: Copyright Shaheer Shoaib (https://github.com/shaheershoaib)
