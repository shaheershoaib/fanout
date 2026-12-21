"""Plan a parallel subagent fan-out from a graphify graph. Project-agnostic.

cluster_items: items sharing an edited file OR a declared contract_group MUST
serialize (one owner); distinct clusters are file- and contract-disjoint -> safe
to run in parallel (merge-safety unit is the EDITED file, not symbols, not
transitive import-coupling).
coupling_review: for each file-disjoint, NOT-co-clustered PAIR, the soft coupling
signals (import-adjacency, shared risk-marker, a recorded regression between the
two surfaces from trajectory memory, and same-migration-app - both add a migration
to one app's sequentially-numbered migrations/ dir, so parallel builds collide on
the number) that warrant an explicit parallelize-vs-serialize verdict from the
ORCHESTRATOR before dispatch.
tier_for: RISK tier ('top'/'cheap') from caller-supplied path markers; a surface
with a bad track record in trajectory memory (a revert, a speculative ship, a
caused-regression, or repeated wrong-surface traps) is ALSO forced to 'top',
even with no path-marker match.

Trajectory memory is OPTIONAL and strictly ADDITIVE: with no store, an empty
store, or --no-trajectories, the output is identical to the marker-only plan.
History only ever ADDS caution - it bumps a tier UP and adds serialize hints; it
never relaxes a tier or removes a coupling signal.

shared_files (--shared-files): files many features edit in DISJOINT regions - type
registries, test registries, an API doc, a huge screen component. An overlap ONLY
there fuses nothing (no MSP, cluster or serialize edge); the pair is flagged in
coupling_review as `shared-file:<path>` and `integration_order` says in which
order the MSPs editing each such file are to be merged, reading both sides' hunks
at each step. Overlap on any other file fuses exactly as before, and without the
flag the output is unchanged except that `shared_file_candidates` may SUGGEST
files to declare. It is never applied.

The graph is a HINT, not a merge-safety oracle: file-level granularity; may be
stale; blind to the cross-repo API contract. The orchestrator still reviews
diffs AND renders the coupling_review verdicts.

Execution-cost outputs (all ADDITIVE - clustering and merge safety are unchanged):
Ordering is INTERNAL. `global_waves` and `ready_after` still compute the
makespan-aware sequence, because that is what orders the leaves inside a
cluster - but neither is emitted. A barrier schedule is not something a
consumer should dispatch off: it makes an item wait on unrelated slow
neighbours, where `cluster_after` makes it wait only on its actual predecessor.
context_packs: per item, the files to read (its own + graph neighbours), so an
agent does not spend its tokens LOCATING the work. shared_context: files >1 item
in a wave would each read separately. coalesce: small cheap-tier items one agent
can take together (a subagent costs a fixed spawn + context load before any
work). verdict_groups: coupling_review pairs bucketed by identical signals, so
the mandatory verdict is rendered once per bucket, not once per pair.
verify_mode: whether a leaf's check needs the orchestrator's own session or can
be offloaded. Scheduling is makespan-aware: longest remaining chain first.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict

# Optional history store. Overridable by env so the tool carries no assumption
# about which agent runtime (or which home layout) it is running under.
DEFAULT_TRAJECTORY_STORE = os.environ.get(
    "FANOUT_TRAJECTORY_STORE",
    os.path.expanduser("~/.claude/mcp-servers/trajectory-kb/data/trajectories.jsonl"),
)


def load_graph(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return {n["id"]: n for n in d["nodes"]}, d["links"]


def build_file_coupling(nodes_by_id, links):
    adj = defaultdict(set)
    for ln in links:
        s = nodes_by_id.get(ln.get("source"))
        t = nodes_by_id.get(ln.get("target"))
        if not s or not t:
            continue
        sf, tf = s.get("source_file"), t.get("source_file")
        if sf and tf and sf != tf:
            adj[sf].add(tf)
            adj[tf].add(sf)
    return dict(adj)


def _paths_match(a, b):
    """Same file across repo-relative vs prefixed roots: equal, or one is a
    /-boundary suffix of the other (so item 'backend/app/services/x.py' matches
    graph node 'app/services/x.py' but 'yapp/s.py' does NOT match 'app/s.py').
    Without this, item paths that carry a repo prefix never resolve to graph
    nodes and the coupling advisory silently never fires."""
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def _item_graph_files(file_paths, adj_keys):
    """Graph node source_files that path-match an item's edited files."""
    return {k for f in file_paths for k in adj_keys if _paths_match(f, k)}


def shared_file_matcher(entries):
    """A predicate: is this path one of the declared SHARED files?

    A shared file is one many features append to or edit in DISJOINT regions - a
    type registry, a test registry, an API doc, a very large screen component.
    Two leaves overlapping ONLY there merge with a trivial keep-both, so the
    overlap must not fuse them into one PR (see `integration_order`).

    An entry matches a path when the path EQUALS it, ENDS WITH "/" + entry (so a
    bare name or a repo-relative path matches under any prefix), or matches it as
    an fnmatch glob over the whole path. Equality and suffix are tried first, so a
    path made of glob metacharacters - Next.js `app/(x)/[id]/page.tsx` - still
    matches itself. No entries -> nothing is shared."""
    entries = [e.strip() for e in (entries or []) if e and e.strip()]

    def is_shared(path):
        return any(path == e or path.endswith("/" + e)
                   or fnmatch.fnmatchcase(path, e) for e in entries)
    return is_shared


def msp_items(items, shared_files=None):
    """Group items into MSPs - the unit that becomes one branch and one PR.

    Items are unioned when they MUST serialize: a shared edited file, or a
    declared contract_group (two halves of one contract, even when their edited
    files are disjoint). Distinct MSPs are file- and contract-disjoint, so two
    open PRs never touch the same file - except on a declared `shared_files`
    entry, which never fuses anything: such a file is edited by several MSPs on
    purpose and integrated in a fixed order instead.

    This does not DEFINE an MSP boundary - recon does that, semantically. This
    only FUSES two that turn out to collide, because a cluster converges into
    one branch and so cannot span two MSPs."""
    is_shared = shared_file_matcher(shared_files)
    parent = {it["name"]: it["name"] for it in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    owner, group_owner, msp_owner = {}, {}, {}
    for it in items:
        for f in it["files"]:
            if is_shared(f):
                continue
            if f in owner:
                union(it["name"], owner[f])
            else:
                owner[f] = it["name"]
        for key, seen in ((it.get("contract_group"), group_owner),
                          # a declared `msp` is recon saying "these ship as one
                          # PR" for a reason no file overlap can show - a feature
                          # and its docs. Honoured as a MERGE only: it can fuse
                          # leaves, never split ones that collide.
                          (it.get("msp"), msp_owner)):
            if key:
                if key in seen:
                    union(it["name"], seen[key])
                else:
                    seen[key] = it["name"]
    groups = defaultdict(list)
    for it in items:
        groups[find(it["name"])].append(it["name"])
    return list(groups.values())


def _pinned_contract_groups(items):
    """contract_groups whose interface is PINNED by a producer item in the same
    group (an item of type "contract" that the other members declare `after`).
    An unpinned group must serialize under one owner - two agents building two
    halves of one interface invent two different shapes. A pinned one may split,
    because the shape is fixed before either half starts."""
    pinned = set()
    by_group = defaultdict(list)
    for it in items:
        g = it.get("contract_group")
        if g:
            by_group[g].append(it)
    for g, members in by_group.items():
        producers = {m["name"] for m in members if m.get("type") == "contract"}
        if not producers:
            continue
        consumers = [m for m in members if m["name"] not in producers]
        if consumers and all(producers & set(m.get("after") or [])
                             for m in consumers):
            pinned.add(g)
    return pinned


def cluster_items(items, shared_files=None):
    """Partition items into CLUSTERS: the unit one agent owns and walks
    sequentially.

    A cluster is a weakly-connected component of the serialization graph, whose
    edges are the two things that force two leaves not to run concurrently:

      - a shared edited file, or an UNPINNED contract_group  (undirected: they
        must not run at once, but either order is fine). A declared
        `shared_files` entry is no edge BETWEEN MSPs. Inside one MSP it still is,
        because that MSP's clusters share ONE worktree: two agents editing one
        file in one tree at once is a race no merge reconciles.
      - a declared `after` edge                              (directed: one
        genuinely needs the other's output)

    Both are satisfied by the same primitive - one agent, sequential - so both
    are edges here. Independent leaves come out as clusters of one, which is the
    common case and the best one.

    An `after` edge whose endpoints land in DIFFERENT clusters (a diamond, or a
    dependency across MSPs) stays a dispatch edge; see `cluster_after`."""
    parent = {it["name"]: it["name"] for it in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    is_shared = shared_file_matcher(shared_files)
    msp_of = {}
    for group in msp_items(items, shared_files):
        for n in group:
            msp_of[n] = group[0]

    pinned = _pinned_contract_groups(items)
    owner, group_owner = {}, {}
    by_name = {it["name"]: it for it in items}
    for it in items:
        for f in it["files"]:
            # a shared file only collides with leaves of the SAME MSP
            key = (f, msp_of[it["name"]]) if is_shared(f) else f
            if key in owner:
                union(it["name"], owner[key])
            else:
                owner[key] = it["name"]
        g = it.get("contract_group")
        if g and g not in pinned:
            if g in group_owner:
                union(it["name"], group_owner[g])
            else:
                group_owner[g] = it["name"]

    # A directed edge fuses only where fusing COSTS nothing: a true chain link,
    # one producer with one consumer. Fusing a BRANCHING edge would destroy the
    # parallelism it exists to enable - a pinned contract is exactly one
    # producer with two consumers, and the whole point of pinning is that the
    # two halves then run at once. Branching edges stay dispatch edges.
    # Cross-MSP edges never fuse either: that would collapse two PRs into one.
    consumers = defaultdict(set)
    producers = defaultdict(set)
    for it in items:
        for dep in (it.get("after") or []):
            if dep in by_name:
                consumers[dep].add(it["name"])
                producers[it["name"]].add(dep)
    for it in items:
        n = it["name"]
        for dep in producers[n]:
            same_msp = msp_of.get(dep) == msp_of.get(n)
            chain_link = len(consumers[dep]) == 1 and len(producers[n]) == 1
            if same_msp and chain_link:
                union(n, dep)

    groups = defaultdict(list)
    for it in items:
        groups[find(it["name"])].append(it["name"])
    return list(groups.values())


def cluster_after(items, clusters):
    """Per cluster, the OTHER clusters whose build must complete before it
    starts - the `after` edges whose endpoints fell in different clusters.

    Carried by the CLUSTER that needs it, never by its MSP: if one of B's five
    leaves depends on A, that leaf's cluster waits and B's other four start
    immediately. Gating a whole MSP would be a barrier at MSP scope, which is
    the error waves made one level up."""
    cid = {}
    for i, members in enumerate(clusters):
        for n in members:
            cid[n] = i
    out = {i: set() for i in range(len(clusters))}
    for it in items:
        mine = cid[it["name"]]
        for dep in (it.get("after") or []):
            if dep in cid and cid[dep] != mine:
                out[mine].add(cid[dep])
    return {i: sorted(v) for i, v in out.items() if v}


def msp_rank(items, msps):
    """Where each MSP (by index into `msps`) sits in ONE total order: the order
    to integrate them in.

    Dependency order first - an MSP follows every MSP that holds a producer of
    one of its leaves, which is a per-MSP fact, not a per-leaf one - then the same
    critical-path priority the schedule uses (longest remaining chain first), then
    input order, so the answer is deterministic.

    Item-level `after` is acyclic, but two MSPs can each hold a producer of the
    other. That is not an error here: its members keep the best position the sort
    gives them, and the order only has to be repeatable."""
    msp_of = {n: i for i, g in enumerate(msps) for n in g}
    chain = downstream_cost(items, {it["name"]: item_cost(it) for it in items})
    priority = {i: max(chain[n] for n in g) for i, g in enumerate(msps)}
    producers, consumers = defaultdict(set), defaultdict(set)
    for it in items:
        for dep in (it.get("after") or []):
            a, b = msp_of[dep], msp_of[it["name"]]
            if a != b:
                producers[b].add(a)
                consumers[a].add(b)
    floor = {i: 0 for i in range(len(msps))}
    waiting = {i: len(producers[i]) for i in floor}
    queue = [i for i in floor if not waiting[i]]
    qi = 0
    while qi < len(queue):
        i = queue[qi]
        qi += 1
        for c in consumers[i]:
            floor[c] = max(floor[c], floor[i] + 1)
            waiting[c] -= 1
            if not waiting[c]:
                queue.append(c)
    ranked = sorted(floor, key=lambda i: (floor[i], -priority[i], i))
    return {m: pos for pos, m in enumerate(ranked)}


def integration_order(items, msps, shared_files):
    """For each shared file that TWO OR MORE MSPs edit, those MSPs (indices into
    `msps`) in the order to integrate them: merge or rebase them in this order,
    and at each step READ the hunks both sides changed in that file. The edits are
    expected to merge with a trivial keep-both; the order makes the one place
    they might not a fixed, repeatable walk instead of whoever merges first."""
    is_shared = shared_file_matcher(shared_files)
    msp_of = {n: i for i, g in enumerate(msps) for n in g}
    editors = defaultdict(set)
    for it in items:
        for f in it["files"]:
            if is_shared(f):
                editors[f].add(msp_of[it["name"]])
    multi = {f: m for f, m in editors.items() if len(m) > 1}
    if not multi:
        return {}
    rank = msp_rank(items, msps)
    return {f: sorted(multi[f], key=rank.__getitem__) for f in sorted(multi)}


def shared_file_candidates(items, shared_files, min_items=3, cap=20):
    """ADVICE, never applied: undeclared files that, declared shared, would split
    the batch into more MSPs. fanout cannot tell edits in disjoint regions from
    edits to one shared contract, and declaring the second kind turns one MSP into
    two PRs that collide, so it only suggests; the caller reads the predicted
    edits and decides.

    The walk is CUMULATIVE, because a real batch is fused by several such files at
    once and no one of them alone splits anything. Files `min_items` or more leaves
    predict, most-predicted first (then path), are added one at a time to a trial
    declared set on top of `shared_files`, recomputing the MSP count after each.
    Reported: that walk up to and including the LAST step that raised the count,
    capped at `cap`. None when no step raises it."""
    is_shared = shared_file_matcher(shared_files)
    count = defaultdict(int)
    for it in items:
        for f in set(it["files"]):
            if not is_shared(f):
                count[f] += 1
    walk = sorted((f for f, n in count.items() if n >= min_items),
                  key=lambda f: (-count[f], f))
    msps_now = prev = len(msp_items(items, shared_files))
    trial, steps, last = list(shared_files), [], 0
    for f in walk:
        trial.append(f)
        after = len(msp_items(items, trial))
        steps.append({"file": f, "items": count[f], "msps_after": after})
        if after > prev:
            last = len(steps)
        prev = after
    if not last:
        return None
    return {"msps_now": msps_now, "files": steps[:min(last, cap)]}


def _conflict_adjacency(items, shared_files=None):
    """name -> set of names it MUST serialize with: shared edited file OR shared
    contract_group (the same keys cluster_items unions on, kept pairwise here so
    waves can see WHICH items inside a cluster actually conflict). A declared
    shared file is no conflict."""
    is_shared = shared_file_matcher(shared_files)
    names = [it["name"] for it in items]
    files = {it["name"]: {f for f in it["files"] if not is_shared(f)}
             for it in items}
    group = {it["name"]: it.get("contract_group") for it in items}
    adj = {n: set() for n in names}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if files[a] & files[b] or (group[a] and group[a] == group[b]):
                adj[a].add(b)
                adj[b].add(a)
    return adj


def _after_edges(items):
    """Validated producer->consumer edges from the optional per-item `after`
    list ("this item starts only after the named items INTEGRATE"). Directional
    on purpose: unlike contract_group it does NOT merge items into one owner -
    two consumers of one producer stay parallel with each other."""
    names = {it["name"] for it in items}
    after = {it["name"]: list(it.get("after") or []) for it in items}
    unknown = {d for deps in after.values() for d in deps if d not in names}
    if unknown:
        raise ValueError("unknown `after` reference(s): %s" % sorted(unknown))
    return after


def item_cost(item):
    """Relative size of an item, for makespan-aware scheduling. An explicit
    `cost` wins; otherwise the edited-file count - coarse, but it separates a
    one-line leaf from a forty-file one, which input order never does."""
    c = item.get("cost")
    if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0:
        return float(c)
    return float(len(item.get("files") or [])) or 1.0


def downstream_cost(items, cost):
    """Longest remaining-work path from each item through its `after` consumers
    (its critical path). Scheduling the largest first is what shortens the
    MAKESPAN: wave COUNT is not wall-clock - a wave costs its slowest member, so
    an item with a long chain behind it must not be the one that starts late.
    Iterative (a deep chain must not blow the stack); a cycle leaves the base
    cost in place, and global_waves raises on it separately."""
    after = _after_edges(items)
    names = list(after)
    consumers, outdeg = defaultdict(list), {n: 0 for n in names}
    for n, deps in after.items():
        for d in deps:
            consumers[d].append(n)
            outdeg[d] += 1
    dc = {n: cost.get(n, 1.0) for n in names}
    queue = [n for n in names if outdeg[n] == 0]  # sinks first
    qi = 0
    while qi < len(queue):
        n = queue[qi]
        qi += 1
        for p in after[n]:  # p produces for n -> p carries n's chain behind it
            dc[p] = max(dc[p], cost.get(p, 1.0) + dc[n])
            outdeg[p] -= 1
            if outdeg[p] == 0:
                queue.append(p)
    return dc


def global_waves(items, adj, order_index, priority=None):
    """ONE global execution schedule over all items. Items in one wave are
    mutually conflict-free (no shared file, no shared contract_group) and have
    no `after` path between them -> run concurrently; each wave starts from the
    INTEGRATED result of the waves before it (merge/rebase between waves, or
    one owner stepping through). `after` gives a topological floor (consumers
    never before producers); above the floor, greedy coloring hub-first: the
    most-conflicted item (the shared spine, e.g. the models.py contract) lands
    early so producers integrate before consumers fan out. Deterministic:
    dependency floor asc, `priority` desc (the critical path from
    downstream_cost, when supplied - longest remaining chain starts earliest),
    conflict degree desc, then input order. Raises ValueError on an unknown
    `after` name or a dependency cycle."""
    after = _after_edges(items)
    names = [it["name"] for it in items]
    consumers = defaultdict(list)
    indeg = {n: len(after[n]) for n in names}
    for n, deps in after.items():
        for d in deps:
            consumers[d].append(n)
    floor = {n: 0 for n in names}
    queue = [n for n in names if indeg[n] == 0]
    qi = 0
    while qi < len(queue):
        n = queue[qi]
        qi += 1
        for c in consumers[n]:
            floor[c] = max(floor[c], floor[n] + 1)
            indeg[c] -= 1
            if indeg[c] == 0:
                queue.append(c)
    if qi != len(names):
        cyc = sorted(n for n in names if indeg[n] > 0)
        raise ValueError("`after` cycle involving: %s" % cyc)
    members = set(names)
    priority = priority or {}
    verts = sorted(names, key=lambda n: (floor[n],
                                         -priority.get(n, 0.0),
                                         -len(adj.get(n, set()) & members),
                                         order_index[n]))
    wave_of = {}
    for v in verts:
        used = {wave_of[u] for u in adj.get(v, set()) if u in wave_of}
        w = max([floor[v]] + [wave_of[p] + 1 for p in after[v] if p in wave_of])
        while w in used:
            w += 1
        wave_of[v] = w
    n_waves = max(wave_of.values()) + 1 if wave_of else 0
    waves = [[] for _ in range(n_waves)]
    for v in names:
        waves[wave_of[v]].append(v)
    # WITHIN a wave, dispatch order still matters: a consumer's concurrency is
    # capped, so a wave wider than the cap queues - hand out the long poles
    # first or they straggle at the end and set the wave's cost.
    for w in waves:
        w.sort(key=lambda n: (-priority.get(n, 0.0),
                              -len(adj.get(n, set()) & members),
                              order_index[n]))
    return [w for w in waves if w]


def _after_connected(items):
    """Frozenset pairs with an `after` PATH between them (either direction) -
    their order is DECLARED, so they need no coupling_review verdict."""
    after = _after_edges(items)
    names = list(after)
    reach = {}
    for n in names:
        seen, stack = set(), list(after[n])
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            stack.extend(after[p])
        reach[n] = seen
    return {frozenset((a, b)) for a in names for b in reach[a]}


# ── trajectory memory (optional, additive) ──────────────────────────────────

def load_trajectories(path):
    """Read the append-only JSONL store; exclude superseded entries. A missing or
    unreadable file -> [] (the plan degrades to the marker-only path, no error)."""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return []
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # skip a corrupt line, don't fail the whole read
    superseded = {e.get("supersedes") for e in entries if e.get("supersedes")}
    return [e for e in entries if e.get("id") not in superseded]


def _basename(p):
    return p.rsplit("/", 1)[-1]


def _ref_matches_item(ref, item):
    """Does a free-text reference (a trajectory surface / file / regressed string)
    point at this item? Path-suffix match on an edited file first (precise), then
    a basename / filestem / item-name substring (catches surface-only entries)."""
    if not ref:
        return False
    r = str(ref).lower()
    for f in item["files"]:
        if _paths_match(str(ref), f):
            return True
        bn = _basename(f).lower()
        if bn and bn in r:
            return True
        stem = bn.rsplit(".", 1)[0]
        if len(stem) >= 4 and stem in r:
            return True
    nm = item["name"].lower()
    return len(nm) >= 4 and nm in r


def _entry_matches_item(entry, item):
    """Is this trajectory entry about this work-item? Edited-file overlap
    (precise) OR the entry's surface/tags reference one of the item's files or
    its name (fallback for entries whose surface is prose)."""
    for ef in (entry.get("files") or []):
        for itf in item["files"]:
            if _paths_match(str(ef), itf):
                return True
    hay = (entry.get("surface") or "") + " " + " ".join(entry.get("tags") or [])
    return _ref_matches_item(hay, item)


def _entry_regresses_item(entry, target_item):
    """Did fixing this entry's surface break the target item's surface? (the
    structured `regressed` list - a recorded 'fixing A broke B')."""
    return any(_ref_matches_item(r, target_item) for r in (entry.get("regressed") or []))


def history_tier_bump(item, trajectories):
    """A surface with a bad track record is high-risk regardless of path markers.
    Returns (bump?, reason). Bumps on a recorded revert, a speculative ship, a
    caused-regression, or >=2 prior wrong-surface traps on the matched surface."""
    matched = [e for e in trajectories if _entry_matches_item(e, item)]
    if not matched:
        return False, ""
    reverts = sum(1 for e in matched if e.get("outcome") == "reverted")
    spec = sum(1 for e in matched if e.get("outcome") == "speculative")
    regressed = sum(1 for e in matched if (e.get("regressed") or []))
    traps = sum(1 for e in matched if (e.get("what_failed") or []))
    parts = []
    if reverts:
        parts.append(f"{reverts} reverted")
    if spec:
        parts.append(f"{spec} speculative")
    if regressed:
        parts.append(f"{regressed} caused-regression")
    if traps >= 2:
        parts.append(f"{traps} prior traps")
    return bool(parts), ", ".join(parts)


# ── coupling + tier ─────────────────────────────────────────────────────────

def _migration_apps(file_paths):
    """App dirs whose migrations/ a set of files touches. Two file-DISJOINT items
    that each ADD a migration to the SAME app collide at the same migration number
    when built in parallel (two 0089_* leaves -> the renumber-on-rebase tax) - a
    serialize signal that file-overlap clustering MISSES, because the new migration
    files have different names and so never register as a shared file. Frameworks
    with a per-app sequentially-numbered migration dir (Django, Rails db/migrate,
    etc.) all share this hazard; the key is the path segment before `migrations/`."""
    apps = set()
    for f in file_paths:
        norm = f.replace("\\", "/")
        if "migrations/" in norm and norm.endswith(".py"):
            apps.add(norm.split("migrations/")[0].rstrip("/"))  # '' == repo-root migrations dir
    return apps


def coupling_review(items, adj, risk_markers, trajectories=None,
                    shared_files=None):
    """For each file-disjoint, NOT-co-clustered pair, surface soft coupling
    signals that warrant an explicit parallelize-vs-serialize verdict before
    dispatch (the ORCHESTRATOR renders the verdict; this flags + defaults only):
      - import-adjacent:        their files are one hop apart in the graph
      - shared-risk-marker:<M>: the SAME risk-marker matches a file in both
      - regression-history:     trajectory memory records a fix on one surface
                                having broken the other (default 'serialize')
      - same-migration-app:<A>: both add a migration to the same app's migrations/
                                dir -> parallel builds collide on the migration
                                number (default 'serialize')
      - shared-file:<path>:     they overlap on a DECLARED shared file (one signal
                                per such file); the overlap did not fuse them, so
                                the verdict is whether the two regions are really
                                disjoint. Never decides the default on its own.
    default 'serialize' when they share a risk-marker, have a recorded regression,
    or would collide on a migration number (likely halves of one contract / known
    to break each other / a guaranteed rebase conflict); else 'parallel'.
    Signal-free pairs are omitted (auto-parallel)."""
    is_shared = shared_file_matcher(shared_files)
    names = [it["name"] for it in items]
    by_name = {it["name"]: it for it in items}
    files = {it["name"]: set(it["files"]) for it in items}
    adj_keys = list(adj)
    gfiles = {n: _item_graph_files(files[n], adj_keys) for n in names}
    matched = ({n: [e for e in trajectories if _entry_matches_item(e, by_name[n])] for n in names}
               if trajectories else {n: [] for n in names})
    co = set()
    for c in cluster_items(items, shared_files):
        for i in range(len(c)):
            for j in range(i + 1, len(c)):
                co.add(frozenset((c[i], c[j])))
    out = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            overlap = files[a] & files[b]
            if frozenset((a, b)) in co or any(not is_shared(f) for f in overlap):
                continue
            signals = []
            if any(bf in adj.get(af, ()) for af in gfiles[a] for bf in gfiles[b]):
                signals.append("import-adjacent")
            shared = sorted({m for m in risk_markers
                             if any(marker_matches(f, m) for f in files[a])
                             and any(marker_matches(f, m) for f in files[b])})
            signals += ["shared-risk-marker:" + m for m in shared]
            regression = (any(_entry_regresses_item(e, by_name[b]) for e in matched[a])
                          or any(_entry_regresses_item(e, by_name[a]) for e in matched[b]))
            if regression:
                signals.append("regression-history")
            mig = sorted(_migration_apps(files[a]) & _migration_apps(files[b]))
            signals += ["same-migration-app:" + (m or "<root>") for m in mig]
            signals += ["shared-file:" + f for f in sorted(overlap)]
            if signals:
                out.append({"pair": [a, b], "signals": signals,
                            "default": "serialize" if (shared or regression or mig) else "parallel"})
    return out


_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+")


def _path_words(path):
    """The words in a path, split on separators AND camelCase, lowercased.

    `app/types/AuthResponse.ts` -> {app, types, auth, response, ts}
    `app/(unauthenticated)/x`   -> {app, unauthenticated, x}

    The second one is the whole point: "unauthenticated" is one word and does
    NOT contain the word "auth", even though it contains the substring."""
    return {w.lower() for part in re.split(r"[^A-Za-z0-9]+", path) if part
            for w in _WORD.findall(part)}


def marker_matches(path, marker):
    """Does a risk marker apply to this path?

    Raw substring matching was wrong in both directions at once: marker `auth`
    fired on `app/(unauthenticated)/forgotPassword/page.tsx` (a copy change sent
    to the expensive model) and missed `app/types/AuthResponse.ts` (auth code
    sent to the cheap one).

    So: a plain marker matches a WORD of the path, case-insensitively. A marker
    containing any separator (`api/auth`, `.sql`) is meant as a path fragment and
    keeps case-insensitive substring behaviour, since that is the only thing it
    could mean."""
    m = marker.strip().lower()
    if not m:
        return False
    if not m.isalnum():
        return m in path.lower()
    return m in _path_words(path)


def tier_for(file_paths, risk_markers, complexity=None):
    """Two axes, because blast radius alone mis-routes in both directions: a
    one-word copy change under a marked path comes out `top`, and a hard
    refactor in an unmarked one comes out `cheap`.

                 | low blast radius | high blast radius
      simple     | cheap            | top
      complex    | top              | top

    `cheap` requires BOTH mechanical and low-blast-radius. The asymmetry is
    deliberate: a wrong cheap call costs a rebuild, a wrong top call costs
    tokens.

    complexity is OPTIONAL and comes from recon, which is the only part of the
    system that can judge it. When it is absent this falls back to the
    blast-radius-only behaviour, so a caller that does not supply it is
    unaffected."""
    for f in file_paths:
        if any(marker_matches(f, m) for m in risk_markers):
            return "top"
    if complexity is not None and str(complexity).lower() not in ("simple", "low",
                                                                 "mechanical"):
        return "top"
    return "cheap"


def ready_after(items, waves, shared_files=None):
    """Per item, the items that must INTEGRATE before it can start: its declared
    `after` producers, plus any item it CONFLICTS with that the schedule placed
    earlier. This is the dependency DAG the waves flatten. A consumer that honors
    it can pipeline - start each item the moment ITS predecessors land - instead
    of waiting on a whole-wave barrier, where every item pays for the slowest
    member of the wave before it. Same safety, less idling: an item never starts
    before anything it shares a file (or a contract_group) with."""
    after = _after_edges(items)
    adj = _conflict_adjacency(items, shared_files)
    wave_of = {n: i for i, w in enumerate(waves) for n in w}
    out = {}
    for it in items:
        n = it["name"]
        deps = set(after[n])
        deps |= {m for m in adj.get(n, ())
                 if wave_of.get(m, -1) < wave_of.get(n, 0)}
        out[n] = sorted(deps)
    return out


def context_packs(items, adj, hops=1, cap=40):
    """Per item, the files an agent should READ to do the work: its own edited
    files, plus their graph neighbours out to `hops`. An agent spends most of its
    tokens LOCATING the work - grepping, globbing, opening files to find the edit
    site - not performing it; handing over the read-set removes that search. The
    neighbour list is capped (a hub file would otherwise pull in half the repo)
    and the overflow COUNT is reported rather than silently dropped."""
    packs = {}
    adj_keys = list(adj)
    for it in items:
        own = list(dict.fromkeys(it["files"]))
        anchors = _item_graph_files(set(own), adj_keys) if adj else set()
        seen = set(own) | anchors
        frontier = anchors
        for _ in range(max(0, hops)):
            nxt = set()
            for f in frontier:
                nxt |= adj.get(f, set())
            frontier = nxt - seen
            if not frontier:
                break
            seen |= frontier
        pack = {"edit": own}
        neighbours = sorted(seen - set(own) - anchors)
        if neighbours:
            pack["read"] = neighbours[:cap]
            if len(neighbours) > cap:
                pack["read_truncated"] = len(neighbours) - cap
        packs[it["name"]] = pack
    return packs


def shared_context(packs, waves):
    """Per wave, the files MORE THAN ONE of its items would read. Each agent that
    reads one pays for the same content separately, so the orchestrator can read
    a shared file once and pass a digest instead. Only files with >1 reader
    appear; a wave with no overlap is omitted."""
    out = {}
    for i, w in enumerate(waves):
        counts = defaultdict(int)
        for n in w:
            for f in packs.get(n, {}).get("read", []):
                counts[f] += 1
        shared = sorted(f for f, c in counts.items() if c > 1)
        if shared:
            out[str(i)] = shared
    return out


def coalesce_groups(items, waves, tier, cost, below=2.0, max_size=4, deps=None):
    """Within a wave, small CHEAP-tier items that ONE agent can take together
    instead of one agent each. A subagent costs a fixed spawn + context load
    before it does any work, so several trivial leaves are cheaper merged than
    fanned out - the deliberate inverse of fanning out, and where the tail of a
    long batch actually goes. Safe by construction: same-wave items are already
    mutually conflict-free. `top`-tier items are NEVER merged (they carry their
    own review depth), and this is advisory - the consumer may ignore it.

    Members must also share the SAME predecessors (`deps`): merging items with
    different ones would make the group wait on the UNION, re-introducing the
    barrier that ready_after exists to remove."""
    deps = deps or {}
    out = {}
    for i, w in enumerate(waves):
        small = [n for n in w
                 if tier.get(n) != "top" and cost.get(n, 1.0) <= below]
        by_deps = defaultdict(list)
        for n in small:
            by_deps[tuple(deps.get(n, ()))].append(n)
        groups = []
        for key in sorted(by_deps):
            bucket = by_deps[key]
            groups += [g for g in (bucket[k:k + max_size]
                                   for k in range(0, len(bucket), max_size))
                       if len(g) > 1]
        if groups:
            out[str(i)] = groups
    return out


def verdict_groups(review):
    """coupling_review pairs bucketed by IDENTICAL signal set + default, so the
    orchestrator renders ONE verdict per bucket rather than one per pair. The
    per-pair verdict is the only consumption cost that grows QUADRATICALLY with
    batch size, and it is all top-tier. Grouping keeps the discipline intact -
    every pair is still covered by a rendered verdict - at a fraction of the
    tokens. Ordered biggest bucket first."""
    buckets = {}
    for e in review:
        buckets.setdefault((tuple(e["signals"]), e["default"]), []).append(e["pair"])
    out = [{"signals": list(sig), "default": dflt, "count": len(pairs), "pairs": pairs}
           for (sig, dflt), pairs in buckets.items()]
    out.sort(key=lambda g: (-g["count"], g["signals"]))
    return out


def verify_modes(items, serial_markers):
    """Per item, HOW its verification runs. `serial` - the surface needs the
    orchestrator's own session (e.g. an authenticated UI that a session-less
    agent cannot reach), so those are checked one at a time; `offload` - a
    by-value check a session-less cheap agent can perform, so verification fans
    out the same way the build does. The PROJECT supplies the markers; nothing
    about any surface is baked in here."""
    return {it["name"]: ("serial" if any(m in f for m in serial_markers
                                         for f in it["files"]) else "offload")
            for it in items}


def plan(items, graph_path, risk_markers, trajectories=None,
         serial_verify_markers=None, context_hops=1, context_cap=40,
         coalesce_below=2.0, coalesce_max=4, briefs=True, shared_files=None):
    """graph_path is OPTIONAL (None -> no import-adjacency signals; clustering,
    waves, tiers, and the marker/history coupling signals still compute).

    shared_files is OPTIONAL: path entries (see shared_file_matcher) for files
    many features edit in disjoint regions. An overlap only there fuses nothing;
    the plan then carries `shared_files` (the echo, so a saved plan executes the
    same way) and `integration_order`. Without it the plan is unchanged, apart
    from the advisory `shared_file_candidates`."""
    seen_names, dupes = set(), set()
    for it in items:
        (dupes if it["name"] in seen_names else seen_names).add(it["name"])
    if dupes:
        # Every structure downstream is keyed by name - tiers, packs, state,
        # worktree labels. Two leaves sharing one would silently merge into
        # whichever was written last.
        raise ValueError("duplicate item name(s): %s" % ", ".join(sorted(dupes)))
    if graph_path:
        nodes, links = load_graph(graph_path)
        adj = build_file_coupling(nodes, links)
    else:
        adj = {}
    trajectories = trajectories or []
    shared_files = [e.strip() for e in (shared_files or []) if e and e.strip()]
    tier, tier_notes = {}, {}
    for it in items:
        t = tier_for(it["files"], risk_markers, it.get("complexity"))
        if t != "top" and trajectories:
            bump, reason = history_tier_bump(it, trajectories)
            if bump:
                t = "top"
                tier_notes[it["name"]] = "history: " + reason
        tier[it["name"]] = t
    conflict_adj = _conflict_adjacency(items, shared_files)
    order_index = {it["name"]: i for i, it in enumerate(items)}
    decided = _after_connected(items)
    review = [p for p in coupling_review(items, adj, risk_markers, trajectories,
                                         shared_files)
              if frozenset(p["pair"]) not in decided]
    cost = {it["name"]: item_cost(it) for it in items}
    waves = global_waves(items, conflict_adj, order_index,
                         downstream_cost(items, cost))
    packs = context_packs(items, adj, context_hops, context_cap)
    deps = ready_after(items, waves, shared_files)
    msps = msp_items(items, shared_files)
    # Each cluster's members are stored in the order its agent must walk them.
    # Carrying the order IN the cluster is what stops a second consumer having
    # to re-derive it from a schedule - and the schedule is not emitted.
    seq = {n: i for i, n in enumerate(n for w in waves for n in w)}
    clusters = [sorted(c, key=lambda n: seq.get(n, len(seq)))
                for c in cluster_items(items, shared_files)]
    result = {
        "msps": msps,
        "clusters": clusters,
        "cluster_after": cluster_after(items, clusters),
        "coupling_review": review,
        "tier": tier,
        "verify_mode": verify_modes(items, serial_verify_markers or []),
        "context_packs": packs,
    }
    if tier_notes:  # only present when history actually bumped something
        result["tier_notes"] = tier_notes
    if shared_files:  # only present when the caller declared any
        result["shared_files"] = shared_files
        order = integration_order(items, msps, shared_files)
        if order:
            result["integration_order"] = order
    candidates = shared_file_candidates(items, shared_files)
    if candidates:  # advice only: nothing in the plan is computed from it
        result["shared_file_candidates"] = candidates
    for key, value in (("verdict_groups", verdict_groups(review)),
                       ("shared_context", shared_context(packs, waves)),
                       ("coalesce", coalesce_groups(items, waves, tier, cost,
                                                    coalesce_below, coalesce_max,
                                                    deps))):
        if value:  # omit empty sections rather than pad the plan
            result[key] = value
    # The brief for every cluster, in the plan itself. --exec is only ONE of the
    # two consumers: an orchestrator that spawns its own subagents needs the
    # same thing, and if it has to reconstruct it, the two paths drift and the
    # hand-dispatched agents are the ones told less.
    if briefs:
      by_name = {it["name"]: it for it in items}
      msp_index = {}
      for i, group in enumerate(msps):
          for n in group:
              msp_index[n] = i
      order = [n for w in waves for n in w]
      edges = result["cluster_after"]
      built = []
      for i, members in enumerate(clusters):
          ctier = "top" if any(tier.get(n) == "top" for n in members) else "cheap"
          built.append({
              "cluster": i,
              "label": members[0] if len(members) == 1 else "cluster-%d" % i,
              "msp": msp_index.get(members[0]),
              "leaves": members,
              "tier": ctier,
              "after_clusters": edges.get(i, []),
              "prompt": render_cluster_prompt(members, by_name, packs, ctier,
                                              order, None, RETURN_CONTRACT),
          })
      result["cluster_briefs"] = built

    # An item with no `task` dispatches an agent whose entire brief is a NAME.
    # That is a plan defect, and a silent one - the run looks normal and the
    # work is guesswork. Name them so the caller fixes the items, not the plan.
    thin = sorted(it["name"] for it in items
                  if not (it.get("task") or it.get("text")))
    if thin:
        result["underspecified"] = thin

    # An item with NO predicted files collides with nothing, so it looks safely
    # parallel with everything - which is exactly what an item recon failed on
    # looks like too. The plan cannot tell those apart, so it says so rather
    # than quietly treating a failure as a green light.
    blind = sorted(it["name"] for it in items if not it.get("files"))
    if blind:
        result["unpredicted"] = blind
    result["plan_id"] = plan_id(result, items)
    return result


def reconcile(items, clusters, actual_files, shared_files=None):
    """Check the prediction the whole plan rests on.

    v2 derives merge safety from files recon PREDICTED, which is a guess. This
    compares it against what each cluster actually changed (`files_changed` in
    the return contract) and reports the misses that matter.

    A miss inside the item's own MSP is noise - the file was already inside a
    unit that ships together. A miss that lands in ANOTHER MSP's file set means
    two MSPs were not disjoint after all and the plan parallelized a real
    collision. That is the finding; it is reported loudly rather than inferred
    later from a merge conflict.

    The exception is a DECLARED shared file (`shared_files`): several MSPs edit
    it on purpose and integrate in `integration_order`, so a cross-MSP touch of
    one is reported as severity `shared-file` - with the order to integrate in -
    and is neither a collision nor a reason to fail the run."""
    is_shared = shared_file_matcher(shared_files)
    msps = msp_items(items, shared_files)
    msp_of, msp_files = {}, defaultdict(set)
    by_name = {it["name"]: it for it in items}
    for group in msps:
        for n in group:
            msp_of[n] = group[0]
    for it in items:
        msp_files[msp_of[it["name"]]] |= set(it["files"])

    cluster_of = {}
    for i, members in enumerate(clusters):
        for n in members:
            cluster_of[n] = i

    findings, clean = [], True
    for name, changed in sorted(actual_files.items()):
        it = by_name.get(name)
        if it is None:
            continue
        predicted, mine = set(it["files"]), msp_of[name]
        for f in sorted(set(changed) - predicted):
            collided = sorted(m for m, fs in msp_files.items()
                              if m != mine and f in fs)
            if collided and is_shared(f):
                findings.append({
                    "item": name, "file": f, "severity": "shared-file",
                    "msp": mine, "also_in_msps": collided,
                    "integration_order": _named_order(items, msps, [mine] + collided),
                    "detail": "expected overlap on a declared shared file, not a "
                              "plan error: integrate these MSPs in this order and "
                              "read the hunks both sides changed in this file",
                })
            elif collided:
                clean = False
                findings.append({
                    "item": name, "file": f, "severity": "collision",
                    "msp": mine, "also_in_msps": collided,
                    "detail": "recon did not predict this file, and it belongs "
                              "to another MSP - those MSPs were not disjoint",
                })
            else:
                findings.append({
                    "item": name, "file": f, "severity": "noise",
                    "msp": mine,
                    "detail": "unpredicted, but inside this item's own MSP",
                })
    out = {"clean": clean, "findings": findings,
           "collisions": sum(1 for f in findings
                             if f["severity"] == "collision")}
    overlaps = sum(1 for f in findings if f["severity"] == "shared-file")
    if overlaps:  # absent unless a declared shared file was actually crossed
        out["shared_overlaps"] = overlaps
    return out


def _named_order(items, msps, names):
    """MSPs given by name (the first leaf, as reconcile names them) put in
    integration order."""
    index = {g[0]: i for i, g in enumerate(msps)}
    rank = msp_rank(items, msps)
    return sorted(set(names), key=lambda n: rank[index[n]])


# ── runner (optional: EXECUTE the plan instead of only printing it) ─────────
#
# Without this, a plan is advice an agent may quietly ignore - and the usual way
# it is ignored is by running a parallel plan serially, which looks identical in
# the transcript and loses the entire speed win. Dispatching from the plan makes
# adherence true by construction rather than by hope, and it is what lets a
# runtime with no subagent primitive (a plain CLI agent) still fan out: spawning
# becomes a SUBPROCESS concern, which every runtime has.


def plan_id(plan_obj, items):
    """Bind the reviewed plan to its ordered inputs, even with --no-briefs."""
    # Recon diagnostics are attached after planning. JSON turns integer
    # cluster indexes into strings, so sort those keys the same way on reload.
    body = {k: v for k, v in plan_obj.items() if k not in ("plan_id", "recon")}
    body["cluster_after"] = {str(k): v for k, v in body["cluster_after"].items()}
    return hashlib.sha256(
        json.dumps([items, body], sort_keys=True).encode("utf-8")).hexdigest()[:12]


# What a worker must hand back. A caller's context grows by whatever its workers
# RETURN, so an unbounded prose report is the single biggest source of bloat in a
# long run - and the part nobody notices, because each individual report looks
# reasonable. A fixed, small schema caps it by construction.
RETURN_CONTRACT = (
    'When finished, print ONE line of JSON and nothing after it:\n'
    '{"item":"<name>","status":"ok"|"failed","files_changed":["path",...],'
    '"notes":"<=200 chars"}\n'
    'Keep it short. Anything outside that line is recorded but not read back.'
)


def render_prompt(item, pack, tier, template=None, contract=RETURN_CONTRACT):
    """The self-contained prompt for ONE item. A spawned process is a FRESH
    session - it inherits no conversation - so everything needed must be in
    here. This is what context_packs buys: the agent is TOLD what to edit and
    what to read rather than spending its tokens finding out."""
    edit = ", ".join(pack.get("edit", []) or item.get("files", []))
    read = ", ".join(pack.get("read", []))
    if template:
        for key, val in (("{name}", item["name"]), ("{task}", item.get("task", "")),
                         ("{edit}", edit), ("{read}", read), ("{tier}", tier),
                         ("{contract}", contract or "")):
            template = template.replace(key, val)
        return template
    lines = ["Task: " + (item.get("task") or item["name"])]
    if edit:
        lines.append("Edit ONLY these files: " + edit)
    if read:
        lines.append("Read for context, do not edit: " + read)
    lines.append("Other agents are working in this tree RIGHT NOW on disjoint "
                 "files. Touching anything outside the edit list will collide "
                 "with them.")
    if contract:
        lines.append("")
        lines.append(contract)
    return "\n".join(lines)


def parse_return(text):
    """The worker's structured line, if it produced one: the LAST line that parses
    as a JSON object. Everything else it printed stays in the log file and out of
    the caller's context."""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def parse_returns(text):
    """Every structured line a worker produced, oldest first.

    A cluster agent owns SEVERAL leaves and reports one line each, so the
    single-line reader is not enough. Kept separate from `parse_return` rather
    than changing its return type, because callers depend on that shape."""
    out = []
    for line in (text or "").strip().splitlines():
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
    return out


RECON_CONTRACT = """You are doing RECON for a parallel build planner. You write NO code.

Read the request below and return the work-items it decomposes into. Return ONE
line of JSON and nothing after it:

{"items":[{ ... }, ...]}

Each item is one LEAF - the smallest piece one agent can build in one sitting:

  name            short kebab-case id, unique
  task            what to DO, specific enough for an agent with NO other
                  context to act on. This is the entire brief it will get.
  files           every file the work will EDIT. Include whatever this project
                  makes new work register itself in - the file that lists,
                  exports, wires or enumerates things of that kind. Nothing in
                  the request will mention it, and it is the file two unrelated
                  additions most often collide in. Find it by looking at how an
                  EXISTING thing of the same kind is hooked up, rather than by
                  guessing a name: whatever that one had to touch, yours will
                  too.
  file_notes      {path: what changes in that file}, for each file above
  type            fix | feature | port | design | sweep | contract
  complexity      simple  (mechanical, fully specified)
                | complex (needs judgement, unfamiliar, or easy to get wrong)
  acceptance      one observable that proves it works
  after           names of items that must be BUILT first (optional)
  contract_group  shared id for two halves of one interface (optional)

Rules that decide the plan, so get them right:

- SPLIT the request into independent leaves wherever you honestly can - leaves
  that do not depend on each other run in parallel. Never fake independence: a
  dependency you can see belongs in `after`, where it costs one sequential step
  instead of a wrong build.
- `files` is what merge safety is computed from. Two leaves that edit one file
  are forced to one agent, so an under-predicted list is the one error that
  breaks the plan rather than slowing it.
- Two halves of one interface (an endpoint and its caller) share a
  `contract_group`. If you also emit a `type: contract` leaf they both declare
  `after`, they build in PARALLEL against a pinned shape; without it they are
  serialized under one agent.

HOW TO FIND THE FILES - in this order, and stop at the first that answers:

  1. THE GRAPH. If a graphify graph.json is named below, query it FIRST. It
     already knows what renders a surface, what imports what, and which other
     files sit next to the one you found. Guessing when the graph is there is
     the most expensive mistake available to you: an under-predicted file list
     is what makes the planner run two colliding leaves in parallel.
  2. THE CODEBASE. No graph, or the graph does not cover it - grep for the
     surface the request names: the label, the route, the component, the
     column. Follow the imports out from what you hit.
  3. THE STRUCTURE. Net-new work has nothing to grep, because the thing does
     not exist yet. Read the directory and module layout and place the work
     where its neighbours live - then add the registries that neighbours are
     registered in."""


def _recon_source_line(graph_path):
    if graph_path and os.path.exists(graph_path):
        return ("A graphify graph IS available at %s - query it FIRST, before "
                "grepping. It is the difference between a predicted file list "
                "and a guessed one." % graph_path)
    return ("No graphify graph is available, so fall back to the codebase: grep "
            "for the surface the request names, then follow imports; for net-new "
            "work read the directory structure and place it beside its "
            "neighbours.")


def render_recon_prompt(ask, graph_path=None, template=None,
                        contract=RECON_CONTRACT):
    """The brief for ONE recon worker. Recon is the step that turns a plain ask
    into items, and it is the only part of the system that can: mapping "add a
    resolved filter" onto a file list is semantic, which no amount of stdlib
    gets you. It runs as a subprocess for the same reason `--exec` does - the
    LLM stays outside the tool."""
    source = _recon_source_line(graph_path)
    if template:
        return (template.replace("{ask}", ask)
                        .replace("{graph}", graph_path or "")
                        .replace("{source}", source)
                        .replace("{contract}", contract or ""))
    return "%s\n\n%s\n\nRequest:\n%s" % (contract, source, ask)


def run_recon(asks, exec_template, concurrency=4, cwd=None, poll=0.2,
              run_dir=None, prompt_template=None, contract=RECON_CONTRACT,
              graph_path=None):
    """Turn plain text asks into items, one worker per ask, in parallel.

    Returns (items, report). Asks are independent - MSP fusing is mechanical and
    happens afterwards on the merged item list - so nothing here has to be
    ordered. A worker that returns nothing usable is reported rather than
    silently dropped: a missing ask is a missing PR."""
    items, report, running = [], [], {}
    pending = list(enumerate(asks))
    seen = set()
    # Worker output ALWAYS goes to a file, even with no run_dir: the structured
    # line has to be read back, and an unread PIPE deadlocks a chatty worker
    # once the buffer fills.
    scratch = None if run_dir else tempfile.mkdtemp(prefix="fanout-recon-")
    tmp = os.path.join(run_dir, "recon") if run_dir else scratch
    os.makedirs(tmp, exist_ok=True)

    def collect(idx, ask, proc, handles, out_path):
        for h in handles:
            h.close()
        text = ""
        if out_path:
            try:
                with open(out_path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                pass
        parsed = parse_returns(text)
        structured = [line for line in text.splitlines() if line.lstrip().startswith(("{", "["))]
        got = parsed[0].get("items") if len(parsed) == len(structured) == 1 else []
        if not isinstance(got, list):
            got = []
        kept = []
        for it in got:
            if (not isinstance(it, dict) or not isinstance(it.get("name"), str)
                    or not it["name"].strip() or not isinstance(it.get("files"), list)
                    or not it["files"] or any(not isinstance(f, str) or not f for f in it["files"])):
                continue
            name = str(it["name"])
            while name in seen:                      # two asks can pick one name
                name += "-2"
            it["name"], seen_add = name, seen.add(name)
            kept.append(it)
        items.extend(kept)
        entry = {"ask": ask, "items": [i["name"] for i in kept],
                 "exit": proc.returncode}
        if not kept:
            entry["error"] = ("recon returned no usable items - this ask "
                              "produced no work and no PR")
        elif proc.returncode or len(got) != len(kept) or len(parsed) != 1:
            entry["error"] = "recon failed or returned an ambiguous or partial report"
        report.append(entry)

    while pending or running:
        for idx in [i for i, (p, _, _, _, _) in running.items() if p.poll() is not None]:
            proc, ask, handles, out_path, _ = running.pop(idx)
            collect(idx, ask, proc, handles, out_path)
        while pending and len(running) < concurrency:
            idx, ask = pending.pop(0)
            prompt = render_recon_prompt(ask, graph_path, prompt_template,
                                         contract)
            argv = build_argv(exec_template, prompt,
                              {"name": "recon-%d" % idx, "files": []},
                              tier="top", cluster="recon-%d" % idx, msp="")
            env = dict(os.environ, FANOUT_RECON="1", FANOUT_ASK=ask,
                       FANOUT_GRAPH=graph_path or "")
            out_path = os.path.join(tmp, "ask-%d.out" % idx)
            out = open(out_path, "w", encoding="utf-8")
            err = open(os.path.join(tmp, "ask-%d.err" % idx), "w", encoding="utf-8")
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err)
            running[idx] = (proc, ask, [out, err], out_path, time.time())
        if running:
            time.sleep(poll)
    if scratch:
        shutil.rmtree(scratch, ignore_errors=True)

    # Recon workers run one per ask and cannot see each other's leaf names, so an
    # `after` naming another ask's work is a GUESS. A bad guess must not abort the
    # batch - dropping the edge costs parallelism on one item; raising costs every
    # PR in the run. Report each drop; a silent one would look like a plan.
    known = {i["name"] for i in items}
    for it in items:
        bad = [d for d in (it.get("after") or []) if d not in known]
        if bad:
            it["after"] = [d for d in it["after"] if d in known]
            report.append({"item": it["name"], "dropped_after": bad,
                           "error": "recon named producers that do not exist in "
                                    "this work-set; the edges were dropped"})
    return items, report


def _git(args, cwd=None, check=True):
    proc = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True,
                          text=True)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args),
                                                  (proc.stderr or "").strip()))
    return proc.stdout.strip()


def _slug(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-").lower() or "msp"


def prepare_worktrees(msps, base, root, repo=None, prefix="fanout/"):
    """One git worktree per MSP, each on its own branch off `base`.

    Parallel MSPs cannot share a working tree once they are on separate
    branches, and one branch per MSP is what makes one PR per MSP possible. The
    clusters INSIDE an MSP do share its tree - they are file-disjoint by
    construction, which is the property the whole plan is built on.

    Returns {msp index: {"path", "branch"}}."""
    os.makedirs(root, exist_ok=True)
    out, taken = {}, set()
    for i, members in enumerate(msps):
        label = _slug(members[0] if len(members) == 1 else "msp-%d" % i)
        # Slugging is lossy: `api/users` and `api-users` both become
        # `api-users`. Two MSPs sharing one worktree path would have them
        # editing each other's files on one branch - the exact thing MSPs
        # exist to prevent - so disambiguate rather than collide.
        if label in (".", ".."):
            raise ValueError("invalid worktree label")
        while label in taken:
            label = "%s-%d" % (label, i)
        taken.add(label)
        branch, path = prefix + label, os.path.join(root, label)
        if not os.path.exists(path):
            # A second run after a tree was cleaned up may find
            # the branch already there. Reuse it instead of failing: `-b` on an
            # existing branch is an error, and refusing to start is the wrong
            # answer when the work is sitting on that branch.
            exists = subprocess.run(["git", "rev-parse", "--verify", "--quiet",
                                     "refs/heads/" + branch],
                                    cwd=repo, capture_output=True).returncode == 0
            if exists:
                _git(["worktree", "add", path, branch], cwd=repo)
            else:
                _git(["worktree", "add", "-b", branch, path, base], cwd=repo)
        out[i] = {"path": path, "branch": branch, "label": label}
    return out


def _snapshot(root, run_dir=None, tree=None):
    """Fingerprint the diff (or a small scratch directory) for one cluster."""
    if tree:
        if (_git(["rev-parse", "HEAD"], cwd=root) != tree["base"]
                or _git(["branch", "--show-current"], cwd=root) != tree["branch"]
                or os.path.realpath(_git(["rev-parse", "--show-toplevel"], cwd=root))
                != os.path.realpath(root)):
            raise RuntimeError("stale or unexpected worktree, branch or HEAD")
        git_dir = _git(["rev-parse", "--absolute-git-dir"], cwd=root)
        if any(os.path.exists(os.path.join(git_dir, flag)) for flag in
               ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")):
            raise RuntimeError("unfinished Git integration")
        status = subprocess.check_output(
            ["git", "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"],
            cwd=root)
        paths = []
        for record in status.split(b"\0"):
            if record:
                if record[:2] in (b"AA", b"DD") or b"U" in record[:2]:
                    raise RuntimeError("unresolved Git conflict")
                if record[:1] not in (b" ", b"?"):
                    raise RuntimeError("worker left staged changes")
                paths.append(os.fsdecode(record[3:]))
    else:
        paths = []
        skip = os.path.realpath(run_dir) if run_dir else None
        def fail(exc):
            raise exc
        for directory, dirs, files in os.walk(root, onerror=fail):
            for name in list(dirs):
                path = os.path.join(directory, name)
                if name == ".git" or os.path.realpath(path) == skip:
                    dirs.remove(name)
                elif os.path.islink(path):
                    dirs.remove(name)
                    files.append(name)
            paths.extend(os.path.relpath(os.path.join(directory, f), root) for f in files)

    result = {}
    for name in paths:
        path = os.path.join(root, name)
        if os.path.islink(path):
            result[name] = ("link", os.readlink(path))
        elif os.path.isfile(path):
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(131072), b""):
                    h.update(block)
            result[name] = (os.stat(path).st_mode, h.digest())
        elif not os.path.lexists(path):
            result[name] = "deleted"
        else:
            raise RuntimeError("unsupported changed path: " + name)
    return result


def _reports(text, members):
    """Reject ambiguous JSON and require exactly one bounded result per leaf."""
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate result key")
        return dict(pairs)

    reports = []
    for line in text.splitlines():
        if not line.lstrip().startswith(("{", "[")):
            continue
        r = json.loads(line, object_pairs_hook=unique)
        if not isinstance(r, dict) or set(r) != {"item", "status", "files_changed", "notes"}:
            raise ValueError("unexpected report shape")
        files = r["files_changed"]
        if (not isinstance(r["notes"], str) or len(r["notes"]) > 200
                or r["status"] not in ("ok", "failed") or not isinstance(files, list)
                or any(not isinstance(f, str) or not f or os.path.isabs(f)
                       or ".." in f.split("/") or os.path.normpath(f) != f for f in files)
                or len(files) != len(set(files))):
            raise ValueError("invalid worker report")
        reports.append(r)
    if [r["item"] for r in reports] != members:
        raise ValueError("reports must match planned leaves exactly, in order")
    return reports


def cluster_order(clusters, edges, items):
    """Dispatch priority: whatever unblocks the most work goes first.

    Ranked by how many clusters wait on it (transitively), then by size. A
    cluster nothing depends on can start any time; one that three others are
    waiting for should not be sitting in the queue behind it."""
    cost = {it["name"]: item_cost(it) for it in items}
    waiters = defaultdict(set)
    for cid, deps in (edges or {}).items():
        for d in deps:
            waiters[int(d)].add(int(cid))
    # transitive: a cluster also unblocks whatever ITS waiters unblock
    def downstream(i, seen=None):
        seen = seen if seen is not None else set()
        for w in waiters.get(i, ()):
            if w not in seen:
                seen.add(w)
                downstream(w, seen)
        return seen
    ranked = sorted(
        range(len(clusters)),
        key=lambda i: (-len(downstream(i)),
                       -sum(cost.get(n, 1) for n in clusters[i]), i))
    return ranked


def render_cluster_prompt(members, by_name, packs, tier, order,
                          template=None, contract=None):
    """The self-contained brief for ONE cluster - the JSON spec the agent works
    from.

    A cluster is the unit one agent owns: it may hold several leaves, and it
    walks them in `order` because a later leaf can depend on an earlier one. A
    spawned process inherits no conversation, so the whole brief has to be here.
    The leaf list is emitted as JSON rather than prose so a non-LLM worker (a
    script, a wrapper) can consume the same dispatch."""
    seq = [n for n in order if n in members] + [n for n in members if n not in order]
    leaves = []
    for n in seq:
        item = by_name.get(n, {"name": n, "files": []})
        pack = packs.get(n, {})
        edit = pack.get("edit") or item.get("files", [])
        leaf = {"name": n,
                "task": item.get("task") or item.get("text") or n,
                "edit": edit,
                "read": pack.get("read", [])}
        if item.get("acceptance"):
            leaf["acceptance"] = item["acceptance"]
        # Per-file intent, when recon supplied it. `edit` says WHICH files; for a
        # leaf spanning more than a couple, that leaves the agent to infer what
        # each one is for. Recon already looked at them, so it can say.
        notes = {f: v for f, v in (item.get("file_notes") or {}).items() if f in edit}
        if notes:
            leaf["file_notes"] = notes
        leaves.append(leaf)
    spec = json.dumps({"leaves": leaves}, indent=2)
    if template:
        for key, val in (("{cluster}", ", ".join(seq)), ("{spec}", spec),
                         ("{tier}", tier), ("{contract}", contract or "")):
            template = template.replace(key, val)
        return template
    lines = []
    if len(seq) == 1:
        lines.append("Task: " + leaves[0]["task"])
    else:
        lines.append("You own %d related pieces of work. Do them IN THE ORDER "
                     "GIVEN - a later one may build on an earlier one." % len(seq))
    lines.append("")
    lines.append(spec)
    lines.append("")
    lines.append("Edit ONLY the files listed under `edit`. Other agents are "
                 "working in this tree RIGHT NOW on disjoint files; touching "
                 "anything outside your edit lists will collide with them.")
    if contract:
        lines.append("")
        if len(seq) > 1:
            lines.append("Emit ONE such line PER LEAF, in order:")
        lines.append(contract)
    return "\n".join(lines)


def build_argv(exec_template, prompt, item, tier="", cluster="", msp="",
               model=""):
    """argv WITHOUT a shell: split the template FIRST, then substitute into the
    resulting tokens, so a prompt containing quotes, newlines, backticks or
    semicolons lands as ONE argument and can never be re-read as shell syntax.

    `{tier}` and `{model}` exist so the SPAWN COMMAND can ACT on the tier rather
    than merely mention it. Tiering saves nothing unless something routes on it,
    and the routing knob is the command line. `{tier}` substitutes `top`/`cheap`,
    which are not model names - `{model}` substitutes whatever `--tier-models`
    maps that tier to, which is the usable one:

        --exec 'agent --model {model} -p {prompt}' --tier-models top=opus,cheap=sonnet

    Without this every cluster ran on one model whatever the plan said, and the
    tier was text the agent could read about itself and not act on."""
    return [tok.replace("{prompt}", prompt)
               .replace("{name}", item["name"])
               .replace("{files}", ",".join(item.get("files", [])))
               .replace("{tier}", tier)
               .replace("{model}", model)
               .replace("{cluster}", str(cluster))
               .replace("{msp}", str(msp))
            for tok in shlex.split(exec_template)]


def _safe(name):
    """Item name as a filename component - an item name is caller-supplied and
    must never escape the run directory."""
    return "".join(c if (c.isalnum() or c in "-_.") else "_" for c in name)[:80] or "item"


def _write_state(run_dir, state):
    """Persist after EVERY completion, not at the end. The point of state on disk
    is that an interrupted run - a crash, a kill, a caller that ran out of room
    and handed over to a fresh one - can be resumed from it. State that is only
    written at the end is exactly the state you do not have when you need it."""
    if not run_dir:
        return
    tmp = os.path.join(run_dir, "state.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, os.path.join(run_dir, "state.json"))  # atomic: never half-written


def load_state(run_dir):
    """Previously recorded item outcomes, for --resume."""
    try:
        with open(os.path.join(run_dir, "state.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def run_plan(plan_obj, items, exec_template, concurrency=4, dry_run=False,
             prompt_template=None, cwd=None, poll=0.2, run_dir=None,
             resume=False, max_output=4000, contract=RETURN_CONTRACT,
             base=None, worktree_root=None, pr_template=None,
             push_remote="origin", branches=True, tier_models=None):
    """Dispatch ONE AGENT PER CLUSTER, unlocking dependents as each finishes.

    The cluster is the unit of work: an agent owns its leaves and walks them in
    order, because everything that must serialize is already inside one cluster.
    So dispatch has no barrier - a cluster with no `cluster_after` edge starts
    immediately whatever MSP it belongs to, and one with an edge starts the
    moment ITS producer finishes, never when an unrelated slow neighbour does.

    Priority goes to whatever unblocks the most work, so a cluster three others
    wait on does not sit behind one nothing depends on.

    A non-zero exit marks the cluster `failed` and its dependents `blocked`;
    independent work keeps going. Nothing is recorded as done because it was
    skipped."""
    by_name = {it["name"]: it for it in items}
    clusters = plan_obj.get("clusters") or [[it["name"]] for it in items]
    edges = {int(k): [int(v) for v in vs]
             for k, vs in (plan_obj.get("cluster_after") or {}).items()}
    packs, tier = plan_obj.get("context_packs", {}), plan_obj.get("tier", {})
    within = plan_obj.get("ready_after", {})
    # clusters arrive already ordered, so there is no schedule to consult
    order = []
    pid = plan_obj.get("plan_id")

    def label(i):
        return clusters[i][0] if len(clusters[i]) == 1 else "cluster-%d" % i

    def cluster_tier(i):
        # the riskiest leaf sets the cluster's tier: one agent does all of them
        return "top" if any(tier.get(n) == "top" for n in clusters[i]) else "cheap"

    briefs = {b["cluster"]: b.get("prompt")
              for b in plan_obj.get("cluster_briefs", []) if b.get("prompt")}

    # One branch per MSP is not an option, it is what "one MSP = one PR" MEANS.
    # Parallel MSPs cannot share a working tree once they are on different
    # branches, so each gets a worktree; the clusters inside an MSP share it,
    # which is safe because they are file-disjoint by construction.
    msps = plan_obj.get("msps") or [[it["name"]] for it in items]
    msp_of = {n: i for i, g in enumerate(msps) for n in g}
    cluster_msp = {i: msp_of.get(m[0], 0) for i, m in enumerate(clusters)}
    trees, msp_results = {}, []
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    if len(by_name) != len(items) or sorted(n for group in clusters for n in group) != sorted(by_name):
        raise ValueError("cluster leaves do not match the work-set")
    if any(set(packs.get(n, {}).get("edit", [])) != set(item.get("files", []))
           for n, item in by_name.items()):
        raise ValueError("saved plan edit lists differ from the work-set")
    if "cluster_after" not in plan_obj or edges != cluster_after(items, clusters):
        raise ValueError("saved plan dependencies differ from the work-set")
    if "cluster_briefs" in plan_obj and any(
            briefs.get(i) != render_cluster_prompt(members, by_name, packs, cluster_tier(i),
                                                    order, None, RETURN_CONTRACT)
            for i, members in enumerate(clusters)):
        raise ValueError("saved plan briefs differ from the work-set")
    if pid != plan_id(plan_obj, items):
        raise ValueError("saved plan or inputs changed, regenerate the plan before dispatch")
    if not dry_run:
        if resume or pr_template or not contract:
            raise ValueError("execution requires fresh work, structured results and manual publication")
        if len({_safe(label(i)) for i in range(len(clusters))}) != len(clusters):
            raise ValueError("ambiguous cluster output names")
        if branches:
            repo_root = _git(["rev-parse", "--show-toplevel"], cwd=cwd)
            ref = _git(["rev-parse", "--verify", "--end-of-options", (base or "HEAD") + "^{commit}"], cwd=cwd)
            trees = prepare_worktrees(msps, ref, worktree_root or
                                      os.path.join(repo_root, ".fanout", "trees"), repo=cwd)
            for tree in trees.values():
                tree["base"] = ref
                if _snapshot(tree["path"], tree=tree):
                    raise RuntimeError("dirty initial worktree: " + tree["path"])
        else:
            # A shared scratch directory has no per-MSP isolation.
            concurrency = 1

    pending = cluster_order(clusters, edges, items)
    status, running, records = {}, {}, []
    state = {"plan_id": pid, "items": {}}
    if run_dir and not dry_run:
        os.makedirs(os.path.join(run_dir, "items"), exist_ok=True)
        with open(os.path.join(run_dir, "plan.json"), "w", encoding="utf-8") as f:
            json.dump(plan_obj, f, indent=2)

    def ok(i):
        if trees and any(cluster_msp[j] == cluster_msp[i] for j in running):
            return False  # one writer per working tree, so changes can be attributed
        return all(status.get(d) == "ok" and (not trees or cluster_msp[d] == cluster_msp[i])
                   for d in edges.get(i, []))

    def doomed(i):
        return any(status.get(d) in ("failed", "blocked") for d in edges.get(i, []))

    snapshots = {}
    while pending or running:
        for i in [i for i, (p, _, _) in running.items() if p.poll() is not None]:
            proc, started, handles = running.pop(i)
            out, err = handles
            err.close()
            m = cluster_msp[i]
            tree = trees.get(m)
            record = {"item": label(i), "cluster": label(i), "items": clusters[i],
                      "tier": cluster_tier(i), "status": "failed", "exit": proc.returncode,
                      "seconds": round(time.time() - started, 2)}
            if run_dir:
                record["output_file"] = out.name
            text = ""
            try:
                with out:
                    out.seek(0)
                    text = out.read()
                returned = _reports(text, clusters[i])
                record["returned"] = returned[-1]
                if len(returned) > 1:
                    record["returns"] = returned
                actual = {r["item"]: r["files_changed"] for r in returned}
                if any(set(paths) - set(packs[name]["edit"]) for name, paths in actual.items()):
                    raise ValueError("worker reported files outside its edit scope")
                if proc.returncode or any(r["status"] != "ok" for r in returned):
                    raise ValueError("worker reported failure or exited nonzero")
                before = snapshots.pop(i)
                after = _snapshot(tree["path"] if tree else cwd or ".", run_dir, tree)
                delta = {f for f in before.keys() | after.keys() if before.get(f) != after.get(f)}
                if delta != {f for files in actual.values() for f in files}:
                    raise ValueError("on-disk changes differ from worker report")
                record["status"] = "ok"
            except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
                record["reason"] = str(exc)[:300]
                if "returned" not in record and text and max_output > 0:
                    record["output_tail"] = text[-max_output:]
            status[i] = record["status"]
            records.append(record)
            state["items"][label(i)] = record
            _write_state(run_dir, state)
            if tree and all(status.get(c) == "ok" for c, mm in cluster_msp.items() if mm == m):
                msp_results.append(dict(tree, msp=tree["label"], status="review-required"))
        for i in [i for i in pending if doomed(i)]:
            pending.remove(i)
            status[i] = "blocked"
            blocked = {"item": label(i), "cluster": label(i),
                       "items": clusters[i], "status": "blocked",
                       "reason": "a predecessor cluster did not succeed"}
            records.append(blocked)
            state["items"][label(i)] = blocked
            _write_state(run_dir, state)
        while len(running) < concurrency:
            nxt = next((i for i in pending if ok(i)), None)
            if nxt is None:
                break
            pending.remove(nxt)
            members = clusters[nxt]
            # Prefer the brief the PLAN already carries, so a hand-dispatching
            # orchestrator and --exec send byte-identical instructions.
            prebuilt = briefs.get(nxt) if not prompt_template else None
            prompt = prebuilt or render_cluster_prompt(
                members, by_name, packs, cluster_tier(nxt), order,
                prompt_template, contract)
            head = by_name.get(members[0], {"name": members[0], "files": []})
            argv = build_argv(exec_template, prompt, head, tier=cluster_tier(nxt),
                              cluster=label(nxt), msp=cluster_msp.get(nxt, ""),
                              model=(tier_models or {}).get(cluster_tier(nxt), ""))
            if dry_run:
                status[nxt] = "ok"
                records.append({"item": label(nxt), "cluster": label(nxt),
                                "items": members, "tier": cluster_tier(nxt),
                                "status": "dry-run", "argv": argv})
            else:
                files = sorted({f for n in members
                                for f in by_name.get(n, {}).get("files", [])})
                tree = trees.get(cluster_msp.get(nxt))
                work_cwd = tree["path"] if tree else cwd
                # Output goes to a FILE, never to the caller's stream: a worker that
                # decides to narrate must not be able to flood whoever is watching.
                # A worker needs to know which cluster it IS to satisfy the return
                # contract; that is in the prompt, but a non-LLM worker (a script,
                # a wrapper) should not have to parse prose to find it.
                env = dict(os.environ, FANOUT_BRANCH=(tree or {}).get("branch", ""),
                           FANOUT_CLUSTER=label(nxt),
                           FANOUT_ITEM=members[0], FANOUT_ITEMS=",".join(members),
                           FANOUT_PLAN_ID=pid, FANOUT_TIER=cluster_tier(nxt),
                           FANOUT_FILES=",".join(files))
                snapshots[nxt] = _snapshot(work_cwd or ".", run_dir, tree)
                if run_dir:
                    stem = os.path.join(run_dir, "items", _safe(label(nxt)))
                    out = open(stem + ".out", "w+", encoding="utf-8")
                    err = open(stem + ".err", "w", encoding="utf-8")
                else:
                    out = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
                    err = tempfile.TemporaryFile()
                proc = subprocess.Popen(argv, cwd=work_cwd, env=env, stdout=out, stderr=err)
                running[nxt] = (proc, time.time(), (out, err))
        if running:
            if not dry_run:
                time.sleep(poll)
        elif pending and not any(ok(i) for i in pending):
            for i in pending:  # unreachable deps: say so, never silently drop
                status[i] = "blocked"
                records.append({"item": label(i), "cluster": label(i),
                                "items": clusters[i], "status": "blocked",
                                "reason": "review and integrate cross-MSP producers, then replan"
                                if trees else "dependencies can no longer be satisfied"})
            pending = []
    counts = defaultdict(int)
    for r in records:
        counts[r["status"]] += 1
    if not dry_run:
        _write_state(run_dir, state)
    result = {"plan_id": pid, "concurrency": concurrency,
              "dispatched": records, "summary": dict(counts)}
    if msp_results:
        result["msps"] = msp_results

    # Check the prediction the whole plan rested on. Recon is an LLM, so the
    # file lists are a guess, and this is the only thing that ever tells you a
    # guess was wrong. Leaving it as a library function nobody calls made the
    # guarantee ("you are told when recon was wrong") true only for a caller
    # who knew to go looking.
    actual = {}
    for rec in records:
        for ret in (rec.get("returns") or ([rec["returned"]] if rec.get("returned")
                                           else [])):
            name, changed = ret.get("item"), ret.get("files_changed")
            if name in by_name and isinstance(changed, list):
                actual[name] = changed
    if actual:
        result["reconcile"] = reconcile(items, clusters, actual,
                                        plan_obj.get("shared_files"))
    if run_dir:
        result["run_dir"] = run_dir
    return result


def main():
    ap = argparse.ArgumentParser(description="Plan a fan-out from a graphify graph.")
    ap.add_argument("--graph", default=None,
                    help="path to graphify graph.json (optional: without it the "
                         "plan loses only the import-adjacency coupling signal)")
    ap.add_argument("--asks", default=None,
                    help="plain text file, ONE ASK PER LINE. With --recon-exec, "
                         "fanout derives the items itself instead of being handed "
                         "them: each ask becomes one or more leaves with a task, "
                         "an edited-file list, a complexity and an acceptance "
                         "line. This is the whole point - the hard step is "
                         "turning an ask into a file list, and it is semantic.")
    ap.add_argument("--recon-exec", dest="recon_template", default=None,
                    help="command template for the recon worker, run once per "
                         "ask, e.g. 'claude -p {prompt}'. Required with --asks.")
    ap.add_argument("--emit-items", default=None,
                    help="with --asks: write the derived items JSON here so it "
                         "can be read (and corrected) before anything is built")
    ap.add_argument("--items", required=False,
                    help='JSON file: [{"name","files":[...],"contract_group"?:"tag",'
                         '"after"?:["producer-item", ...]}]')
    ap.add_argument("--risk-markers", default="",
                    help="comma-separated path substrings that force the top tier")
    ap.add_argument("--shared-files", default="",
                    help="comma-separated files many features edit in DISJOINT "
                         "regions (type registries, test registries, API docs, a "
                         "very large screen component). An overlap ONLY on these "
                         "does not fuse leaves into one MSP, cluster or serialize "
                         "edge; an overlap on any other file fuses as usual. An "
                         "entry matches a path that equals it, ends with '/' + "
                         "entry, or matches it as an fnmatch glob. Never a file "
                         "whose shared lines carry one contract.")
    ap.add_argument("--trajectories", default=DEFAULT_TRAJECTORY_STORE,
                    help="trajectory-kb JSONL store for history-aware tiering + coupling "
                         "(default: the global store; missing file = ignored)")
    ap.add_argument("--no-trajectories", action="store_true",
                    help="ignore trajectory memory (marker-only plan)")
    ap.add_argument("--serial-verify-markers", default="",
                    help="comma-separated path substrings whose leaves must be "
                         "VERIFIED on the orchestrator's own session (e.g. an "
                         "authenticated UI); everything else offloads to a "
                         "session-less checker")
    ap.add_argument("--context-hops", type=int, default=1,
                    help="graph hops to include in each item's read-set "
                         "(0 = edited files only; default 1)")
    ap.add_argument("--max-context-files", type=int, default=40,
                    help="cap on an item's neighbour read-set; the overflow "
                         "count is reported, never silently dropped (default 40)")
    ap.add_argument("--coalesce-below", type=float, default=2.0,
                    help="cheap-tier items at or below this cost may be grouped "
                         "into one agent (0 disables; default 2)")
    ap.add_argument("--coalesce-max", type=int, default=4,
                    help="most items in one coalesced group (default 4)")
    ap.add_argument("--exec", dest="exec_template", default=None,
                    help="EXECUTE the plan: a command template run once per item, "
                         "e.g. 'claude -p {prompt}' or 'codex exec {prompt}'. "
                         "Split into argv BEFORE substitution (no shell). "
                         "Placeholders: {prompt} {name} {files} {tier} {cluster} "
                         "{msp} - use {tier} to route the model, e.g. "
                         "'claude --model {tier} -p {prompt}'. Omit to only print "
                         "the plan.")
    ap.add_argument("--no-briefs", action="store_true",
                    help="omit `cluster_briefs` from the plan. The briefs are "
                         "what a subagent must be TOLD - leaves, files, tasks, "
                         "acceptance - and an orchestrator dispatching its own "
                         "agents needs them, so they are on by default. Drop "
                         "them when you only want the shape of the plan: each "
                         "one carries a full prompt, so they dominate the "
                         "output on a wide batch.")
    ap.add_argument("--base", default=None,
                    help="ref the MSP branches are cut from (default: the "
                         "current branch). One branch per MSP is not optional - "
                         "it is what 'one MSP = one PR' means - so --exec always "
                         "creates them, one worktree each.")
    ap.add_argument("--pr-exec", dest="pr_template", help="retired, publish separately after reviewing the worktrees")
    ap.add_argument("--worktree-root", default=None,
                    help="where the per-MSP worktrees go (default "
                         ".fanout/trees under the repo root)")
    ap.add_argument("--no-push", action="store_true",
                    help="compatibility flag, fanout never publishes")
    ap.add_argument("--no-branches", action="store_true",
                    help="escape hatch: run every cluster in ONE working tree "
                         "with no branches and no PRs. Only for a scratch repo "
                         "or a non-git directory.")
    ap.add_argument("--tier-models", default="",
                    help="map each tier to a model, e.g. "
                         "'top=opus,cheap=sonnet'. Substituted into --exec as "
                         "{model}. Without it every cluster runs on whatever "
                         "model your agent defaults to, and the tiering saves "
                         "nothing - the plan says which work is cheap, but "
                         "nothing routes on it.")
    ap.add_argument("--concurrency", type=int, default=4,
                    help="most items dispatched at once (default 4)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --exec: show the dispatch order and argv, spawn nothing")
    ap.add_argument("--recon-prompt-template", default=None,
                    help="override the recon brief; placeholders {ask} {contract}")
    ap.add_argument("--prompt-template", default=None,
                    help="override the per-item prompt; placeholders {name} {task} "
                         "{edit} {read} {tier}")
    ap.add_argument("--plan-file", default=None,
                    help="with --exec: execute this saved plan instead of "
                         "recomputing one (plan, review it, then run it)")
    ap.add_argument("--run-log", default=None,
                    help="with --exec: write the dispatch record as JSONL, so what "
                         "ACTUALLY ran can be checked against the plan")
    ap.add_argument("--run-dir", default=None,
                    help="with --exec: keep the run's STATE on disk here (plan.json, "
                         "state.json, items/<name>.out). Default .fanout/<plan_id>. "
                         "State is written after every completion, so an interrupted "
                         "run can be inspected before replanning.")
    ap.add_argument("--no-run-dir", action="store_true",
                    help="do not persist run state (worker output goes to a "
                         "temporary file)")
    ap.add_argument("--resume", action="store_true",
                    help="retired, inspect the prior state and replan")
    ap.add_argument("--max-output-bytes", type=int, default=4000,
                    help="how much of a worker's raw output to keep in the record "
                         "when it returned no structured line (default 4000)")
    ap.add_argument("--no-return-contract", action="store_true",
                    help="retired, execution requires structured results")
    args = ap.parse_args()
    if args.exec_template and not args.dry_run and (args.pr_template or args.resume or args.no_return_contract):
        ap.error("execution requires fresh work, structured results and manual publication")
    if args.concurrency < 1:
        ap.error("--concurrency must be positive")
    if not args.items and not args.asks:
        ap.error("give --items, or --asks with --recon-exec")
    if args.asks and not args.recon_template:
        ap.error("--asks needs --recon-exec: deriving items from plain text is "
                 "an LLM job, and fanout runs it as a subprocess rather than "
                 "doing it itself")
    recon_report = None
    if args.asks:
        with open(args.asks, encoding="utf-8") as f:
            asks = [line.strip() for line in f if line.strip()]
        items, recon_report = run_recon(asks, args.recon_template,
                                        args.concurrency,
                                        run_dir=args.run_dir,
                                        prompt_template=args.recon_prompt_template,
                                        graph_path=args.graph)
        if not items or any(row.get("error") or row.get("exit") for row in recon_report):
            print(json.dumps({"recon": recon_report,
                              "error": "recon incomplete, correct all asks before planning"}, indent=2))
            raise SystemExit(1)
        if args.emit_items:
            with open(args.emit_items, "w", encoding="utf-8") as f:
                json.dump(items, f, indent=2)
    else:
        with open(args.items, encoding="utf-8") as f:
            items = json.load(f)
    markers = [m for m in args.risk_markers.split(",") if m]
    serial_markers = [m for m in args.serial_verify_markers.split(",") if m]
    shared = [e.strip() for e in args.shared_files.split(",") if e.strip()]
    trajectories = [] if args.no_trajectories else load_trajectories(args.trajectories)
    if args.plan_file:
        with open(args.plan_file, encoding="utf-8") as f:
            computed = json.load(f)
    else:
        computed = plan(items, args.graph, markers, trajectories,
                        serial_markers, args.context_hops,
                        args.max_context_files, args.coalesce_below,
                        args.coalesce_max, briefs=not args.no_briefs,
                        shared_files=shared)
    if recon_report is not None:
        computed["recon"] = recon_report
    if not args.exec_template:
        print(json.dumps(computed, indent=2))
        return
    tier_models = {}
    for pair in (p for p in args.tier_models.split(",") if p.strip()):
        if "=" not in pair:
            ap.error("--tier-models wants tier=model pairs, e.g. "
                     "'top=opus,cheap=sonnet' (got %r)" % pair)
        k, v = pair.split("=", 1)
        tier_models[k.strip()] = v.strip()
    # A {model} template with an unmapped tier would silently run that cluster
    # on the agent's default - the exact failure tiering exists to prevent. Say
    # so instead.
    if args.exec_template and "{model}" in args.exec_template:
        used = {b["tier"] for b in computed.get("cluster_briefs", [])} or \
               set(computed.get("tier", {}).values())
        missing = sorted(used - set(tier_models))
        if missing:
            ap.error("--exec uses {model} but --tier-models has no entry for: %s"
                     % ", ".join(missing))
    run_dir = None
    if not args.no_run_dir and not args.dry_run:
        run_dir = args.run_dir or os.path.join(
            ".fanout", computed.get("plan_id") or plan_id(computed, items))
    result = run_plan(computed, items, args.exec_template, args.concurrency,
                      args.dry_run, args.prompt_template, run_dir=run_dir,
                      resume=args.resume, max_output=args.max_output_bytes,
                      contract=None if args.no_return_contract else RETURN_CONTRACT,
                      base=args.base, worktree_root=args.worktree_root,
                      pr_template=args.pr_template,
                      push_remote=None if args.no_push else "origin",
                      branches=not args.no_branches, tier_models=tier_models)
    if args.run_log:
        with open(args.run_log, "w", encoding="utf-8") as f:
            for record in result["dispatched"]:
                f.write(json.dumps(dict(record, plan_id=result["plan_id"])) + "\n")
    print(json.dumps(result, indent=2))
    # a failed or blocked item must not exit 0 - a green exit is a claim
    if result["summary"].get("failed") or result["summary"].get("blocked"):
        raise SystemExit(1)
    # nor may a cross-MSP collision: every cluster succeeded, and the PLAN was
    # still wrong - two MSPs were not disjoint and ran in parallel anyway. That
    # is the failure this tool exists to prevent, so it cannot exit 0. A touch
    # of a DECLARED shared file is reported as `shared_overlaps`, not counted
    # here: those MSPs overlap on purpose and integrate in a stated order.
    if result.get("reconcile", {}).get("collisions"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
