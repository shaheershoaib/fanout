# fanout v2 — from a work-set to isolated edits for review

## Input

A plain list of asks. No tracker adapters, no auth, no network.

```
1 export button on /reports downloads an empty CSV
2 add a "resolved" filter to the incidents table
3 rename owner_id -> assignee_id across API + frontend
4 redesign the incident detail page
```

Whoever assembles that list — a human, or an LLM reading a Notion/Monday/Jira
board — is not fanout's concern. Enumeration stays with the caller; fanout owns
everything about the work once it is stated.

## Vocabulary (breaking rename)

The word **cluster moves down one level.**

| v2 term     | today       | meaning                                          |
|-------------|-------------|--------------------------------------------------|
| **MSP**     | `cluster`   | top unit. One MSP = one branch = one PR.         |
| **cluster** | *(none)*    | a connected dependency component in an MSP; one owner. |

So `cluster_items()` must be renamed `msp_items()`. Without that rename the code
returns the opposite of what this spec says.

## What is and is not an MSP

An MSP is a **minimum shippable product**: independently mergeable, CI-green,
deployable and revertable on its own. The test is one question — *if only this
merged, is the integration branch still coherent?*

A login form is one MSP. Its email field is not: merging it alone ships a login
with no password, which is the partial slice the definition exists to forbid.
Fields, layers and layers-of-one-feature are **clusters**, not MSPs.

Over-splitting into MSPs is the more damaging error, because each one opens its
own PR and invites a partial merge.

## Pipeline

```mermaid
flowchart TB
  A["plain text asks"] --> R["<b>recon</b> <i>(top-down)</i><br/>MSP boundary + its leaves<br/>files via graphify → grep → structural"]
  R --> G["<b>merge colliding MSPs</b><br/><i>safety net: shared file or<br/>contract_group fuses two.<br/>merge-only, never split</i>"]
  G --> S["<b>split each MSP into clusters</b><br/><i>connected dependency components:<br/>one owner, sequential inside,<br/>independent of every other cluster</i>"]
  S --> T["<b>tier</b><br/>blast radius × complexity"]
  T --> D["<b>dispatch</b><br/>one process per cluster"]
  D --> B["clusters converge<br/>into ONE branch per MSP"]
  B --> P["<b>review worktree</b>"]
  D --> C["<b>reconcile</b><br/>predicted vs actual files"]

  style R fill:#1f6feb22,stroke:#1f6feb
  style G fill:#1f6feb22,stroke:#1f6feb
  style P fill:#2da44e22,stroke:#2da44e
  style C fill:#bf872922,stroke:#bf8729
```

**MSP boundaries are semantic, and recon draws them.** "What merges coherently
on its own" is readable from the ask itself, before any file has been looked at.
File overlap does not *define* an MSP — it can only ever **fuse** two that recon
proposed separately and whose leaves collide. Fuse-only, never split.

**Two kinds of serialization, one primitive.** A *dependency* is directed — A
then B, and reversing it is wrong. A *collision* (two leaves editing one file)
is undirected — they must not run concurrently, but either order is fine. Both
are satisfied the same way: put them in one cluster and let one agent walk them
sequentially. Everything below follows from that.

1. **Ingest** — plain text asks.
2. **Recon** — top-down, in one pass: read each ask, decide the **MSP** it
   represents (the shippability test below), and enumerate that MSP's **leaves**.
   One ask may yield several MSPs, and an MSP has one or more leaves. Per leaf,
   derive `files`, `type`, and an `acceptance` line. Resolution order for files:
   - **graphify** — query the item's neighbourhood in `graph.json`.
   - **grep** — search the codebase for the named surface.
   - **structural** — for net-new work there is nothing to grep; reason from
     directory and module shape instead.

   Every path returns the same schema, tagged with its `source`.

   **Registration files are always predicted for net-new items.** Nearly every
   project has somewhere that new work must register itself — a file that
   lists, exports, wires or enumerates things of its kind — and what that is
   differs completely by stack. No structural or grep pass infers it from the
   ask, because the ask never mentions it.

   The reliable way to find it is not a name but a precedent: look at how an
   EXISTING thing of the same kind is hooked up, and whatever that one had to
   touch, this one will too. Recon adds those files to any `feature` or `port`
   item by default. Two net-new items silently editing one shared registry is a
   genuine cross-MSP collision that grouping would otherwise never see — and it
   is the single most common way a plan that looked disjoint was not.
3. **Fuse MSPs whose leaves collide** — a consequence of one structural rule,
   not a separate safety net: **a cluster cannot span two MSPs**, because a
   cluster converges into one branch and one PR. Two leaves editing the same
   file must serialize, which means one cluster; if they sit in different MSPs
   that cluster would have to straddle both, so the MSPs fuse. Same for a
   `contract_group`. Collisions *within* one MSP need nothing here — clustering
   handles them at step 4. This step only ever reduces the MSP count. A file the
   caller declared **shared** (see "Shared files") is the one overlap that fuses
   nothing.
4. **Split each MSP into clusters** — a cluster is a **weakly-connected
   component of the dependency graph** within the MSP: one owner, sequential
   inside, and independent of every other cluster by construction, **subject to
   the contract rule below**. An MSP with no internal disjointness is a single
   cluster; an item with no dependencies is a cluster of one.

   **All-independent leaves is the best case** — every leaf its own cluster,
   every cluster parallel. So recon should prefer a split whose leaves do not
   depend on each other. It must never buy that by *pretending*: two coupled
   leaves declared independent is the contract-divergence failure with extra
   steps. A dependency recon can see belongs in the graph, where it costs one
   sequential step inside a cluster instead of a wrong build.
5. **Tier** — per cluster, from blast radius *and* complexity (see below).
6. **Dispatch** one process per cluster, one writer per worktree.
7. **Reconcile** worker reports and disk changes before releasing dependents.
8. **Handoff** the isolated worktree for review.

## The contract rule

Two halves of one interface — an endpoint and the UI that calls it — are
file-disjoint, so file-grouping alone would happily run them in parallel. Built
independently, they invent two different request shapes. `contract_group` marks
them.

The rule has two branches:

- **Contract not pinned → serialize.** The group is one cluster, one owner. This
  is today's behaviour and stays the default.
- **Contract pinned → parallel.** The interface becomes the **head of the
  chain**; the halves declare `after` it and then run concurrently against a
  fixed shape.

Pinning is what real teams do — agree the interface, then build both sides at
once. It is the only way `contract_group` members may be split.

## Cross-MSP dependencies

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

## Shared files

Fusing on a shared edited file assumes two leaves on one file are two edits to
the same lines. Some files break that assumption in bulk: a type registry, a
test registry, an API doc, a very large screen component, every feature adds to
or edits them in its own region. On a real codebase, twelve independent features
touched five such files and fused all 82 leaves into **one** MSP. The edits merge
with a trivial keep-both, so the right plan is *build in parallel, integrate in a
fixed order, and read the shared hunks at each integration*.

`--shared-files <entry,...>` declares them. An entry matches a path when the path
**equals** it, **ends with `"/" + entry`**, or **matches it as an fnmatch glob**
over the whole path. (Equality is tried first, so a path made of glob
metacharacters, `app/(x)/[id]/page.tsx`, still matches itself.)

**What changes.** An overlap that is *only* on shared files fuses nothing: not one
MSP, not one cluster, not one serialize edge. An overlap on any other file fuses
exactly as before. `contract_group` and `after` are untouched.

**Within one MSP the relaxation does not apply.** Leaves fused into one MSP by
other means (a declared `msp`, a pinned `contract_group`) share one worktree. Two
agents editing one file in one tree at once is a race, not a merge, so they still
serialize into one cluster on a shared file.

**What is reported.**

- `coupling_review` carries each such pair with one `shared-file:<path>` signal
  per shared file the pair shares. The default is `parallel` unless another
  signal on the pair already says `serialize`; the existing precedence is
  unchanged. The verdict asked of the orchestrator is whether the two regions
  really are disjoint.
- `integration_order` maps each shared file that **two or more MSPs** edit to
  those MSPs (indices into `msps`): merge or rebase them in this order, and at
  each step read the hunks both sides changed in that file. The order is one total
  order over MSPs, restricted to each file's editors: dependency order first (an
  MSP follows every MSP that holds a producer of one of its leaves), then the
  critical-path priority the schedule uses, then input order, so it is
  deterministic. Two MSPs that each hold a producer of the other have no valid
  order; they keep a repeatable one and the plan is not refused.
- `shared_files` echoes the declared entries, so a saved plan run later with
  `--plan-file` reconciles the same way.
- `shared_file_candidates` suggests entries, with or without the flag. Undeclared
  files that three or more leaves predict, most-predicted first then by path, are
  added one at a time to a trial declared set on top of the declared list, and the
  MSP count is recomputed after each. It carries `msps_now` (the count with only
  the declared list) and `files`: that walk up to and including the last step that
  raised the count, each step `{file, items, msps_after}`, capped at 20. The walk
  is cumulative because several such files usually fuse the same leaves and no one
  of them alone splits anything: on a real batch, fifteen leaves sat in three MSPs,
  no single file moved the count, and fourteen declared in turn gave six. It is
  advice: nothing in the plan is computed from it. Before declaring one, read what
  each leaf predicts to change in that file; declare it only when the features
  edit it in separate places, never when its shared lines carry one contract.

`shared_files` and `integration_order` are present only when the flag is given
(`integration_order` only when some shared file is edited by two or more MSPs);
`shared_file_candidates` only when a step of its walk raises the count. Without
the flag and with no candidates, the output is byte-identical to a plan computed
without this feature.

**Reconcile.** A cluster that touches a file recon did not predict, which another
MSP did, is a collision and fails the run. If that file is a declared shared file
it is instead an *expected* overlap: the finding has severity `shared-file`,
carries the integration order of the MSPs involved, is counted in
`shared_overlaps`. This describes risk only. Unauthorized writes fail independently.

**When not to use it.** For files many features append to or edit in disjoint
regions. Never for a file whose shared lines carry one contract: two leaves that
must agree on the same lines belong in one MSP, and declaring the file shared
hides that.

## Tiering: add complexity as a second axis

Today `tier_for()` is one line — if any edited path matches a caller-supplied
risk marker the item is `top`, otherwise `cheap` — with
`history_tier_bump()` raising an item whose surface has a bad track record
(reverts, speculative ships, caused regressions, two or more prior traps).
History only ever raises caution, never lowers it.

That is **blast radius only**. A one-word copy change under `api/auth/` is
`top`; a genuinely hard refactor in an unmarked directory is `cheap`. Routing
models off that axis alone sends the capable model to trivial work and the cheap
model to hard work.

v2 adds the axis that was missing, because recon is an LLM and can judge it:

| | low blast radius | high blast radius |
|---|---|---|
| **simple** | cheap | top |
| **complex** | top | top |

Cheap only when the work is *both* mechanical and low-blast-radius. Everything
else goes top — the asymmetry is deliberate, since a wrong cheap-tier call costs
a rebuild and a wrong top-tier call costs tokens.

Fanout still emits `top` / `cheap`, never a model name. Which model each tier
maps to is the caller's, and model names change faster than this tool should.

## There are no waves

`waves` is a barrier schedule: everything in wave N runs, then everything waits,
then wave N+1 starts. fanout's own docstring already calls it the lesser shape —
`ready_after` exists "so a consumer can PIPELINE (start each item when ITS deps
land) instead of marching whole-wave barriers - wall-clock tracks the critical
path, not the sum of per-wave slowest items."

v2 keeps **edges** and drops **barriers**. The distinction is the whole point:
a barrier makes an item wait on unrelated slow neighbours; an edge makes it wait
only on its actual predecessor.

Use `cluster_after` and apply the worktree and integration constraints above.

### What happens to the two scheduling outputs

Treat `waves` and `ready_after` as legacy planning data when present. Dispatch
from `cluster_after` and keep the leaf order in each entry in `cluster_briefs`. Review
and integrate changes from producer MSPs before rebuilding a dependent plan.

## Item schema

```json
{
  "name": "login-form-ui",
  "text": "cool looking login form with email + password",
  "type": "fix | feature | port | design | sweep | contract",
  "files": ["web/src/pages/Login.tsx", "web/src/components/LoginForm.tsx"],
  "source": "graph | grep | structural",
  "acceptance": "submitting valid credentials lands on /dashboard",
  "after": ["auth-contract"],
  "contract_group": "login-api"
}
```

`source` is not for the subagent, which ignores it. It is for grouping and
reconcile: a `structural` prediction is far weaker than a `graph` one, and if
the schema hides that, merge safety silently rests on the weakest item in the
batch. Low-confidence items may default to serialize; a prediction miss on a
`structural` item reads as expected rather than as a grouping bug.

Each leaf's `acceptance` describes an observable result. The cluster brief
carries that expectation into the build. Include it in the review handoff
so the reviewer knows which test to repeat.

## Floor (when not to plan)

Recon plus dispatch costs more than serial execution saves on small work. If the
plan comes out as one MSP with one cluster, fanout says so and recommends
building it directly rather than ceremonially planning a one-agent job.

A scheduler that always finds parallelism is a scheduler that is wrong
sometimes. "Do not fan out" is a valid and useful output.

## Completion

Any failed, blocked, malformed or missing result prevents success.
Inspect the worktree and logs before replanning.

## Reconcile

The plan's merge-safety claim rests on recon's prediction. Reconcile checks it
after the fact:

- predicted vs actual `files_changed`, per cluster;
- a miss inside the MSP is classified as noise but still fails execution;
- a miss that **crosses an MSP boundary** means two MSPs were not disjoint and
  the plan parallelized a real collision. Report it loudly, keyed to `plan_id`.
  The exception is a declared shared file: that miss is an expected overlap,
  reported with its integration order and not counted as a collision.

This is the honest answer to losing determinism. Today's pitch is
"deterministic, milliseconds, JSON in / JSON out"; v2's inputs are an LLM's
guess. The guarantee changes from *the plan is safe* to **the plan is safe if
recon was right, and you will be told when it was not.** The README must say so.

## Boundary

The executor stops at the review handoff. The planning and dry-run modes
do not create branches or publish work.
