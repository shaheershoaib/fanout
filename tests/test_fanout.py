import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fanout as fp


OK_WORKER = shlex.join([sys.executable, "-c", "import os, json; print(json.dumps(dict("
                        "item=os.environ['FANOUT_ITEM'],status='ok',files_changed=[],notes='ok')))"])


class FanoutPlanTests(unittest.TestCase):
    def test_cluster_items_groups_shared_files(self):
        items = [
            {"name": "A", "files": ["x.py"]},
            {"name": "B", "files": ["x.py", "y.py"]},   # shares x.py with A
            {"name": "C", "files": ["z.py"]},           # disjoint
        ]
        clusters = sorted(sorted(c) for c in fp.cluster_items(items))
        self.assertEqual(clusters, [["A", "B"], ["C"]])

    def test_cluster_items_groups_contract_group(self):
        # File-disjoint but declared as halves of one contract -> serialize together.
        items = [
            {"name": "svc", "files": ["services/billing_export.py"], "contract_group": "billing-split"},
            {"name": "view", "files": ["views_billing_export.py"], "contract_group": "billing-split"},
            {"name": "other", "files": ["unrelated.tsx"]},
        ]
        clusters = sorted(sorted(c) for c in fp.cluster_items(items))
        self.assertEqual(clusters, [["other"], ["svc", "view"]])

    def test_paths_match_suffix_boundary(self):
        self.assertTrue(fp._paths_match("backend/app/services/billing.py", "app/services/billing.py"))
        self.assertTrue(fp._paths_match("a/b.py", "b.py"))
        self.assertTrue(fp._paths_match("x.py", "x.py"))
        self.assertFalse(fp._paths_match("xapp/s.py", "app/s.py"))  # not a /-boundary suffix
        self.assertFalse(fp._paths_match("a.py", "b.py"))

    def test_coupling_review_import_adjacent_defaults_parallel(self):
        items = [{"name": "A", "files": ["pkg/a.py"]}, {"name": "B", "files": ["pkg/b.py"]}]
        adj = {"pkg/a.py": {"pkg/b.py"}, "pkg/b.py": {"pkg/a.py"}}
        out = fp.coupling_review(items, adj, [])
        self.assertEqual(out[0]["pair"], ["A", "B"])
        self.assertIn("import-adjacent", out[0]["signals"])
        self.assertEqual(out[0]["default"], "parallel")

    def test_coupling_review_shared_risk_marker_defaults_serialize(self):
        items = [{"name": "A", "files": ["ledger_amounts.py"]}, {"name": "B", "files": ["payout_amounts.py"]}]
        out = fp.coupling_review(items, {}, ["_amounts"])
        self.assertEqual(out[0]["default"], "serialize")
        self.assertIn("shared-risk-marker:_amounts", out[0]["signals"])

    def test_coupling_review_same_migration_app_defaults_serialize(self):
        # File-disjoint leaves (different migration filenames) that both add a
        # migration to the SAME app collide on the number -> serialize signal.
        items = [
            {"name": "A", "files": ["app/modules/onboarding/migrations/0089_audit.py"]},
            {"name": "B", "files": ["app/modules/onboarding/migrations/0089_churn.py"]},
        ]
        out = fp.coupling_review(items, {}, [])
        self.assertEqual(out[0]["default"], "serialize")
        self.assertIn("same-migration-app:app/modules/onboarding", out[0]["signals"])

    def test_coupling_review_migrations_in_different_apps_stay_parallel(self):
        items = [
            {"name": "A", "files": ["apps/billing/migrations/0089_x.py"]},
            {"name": "B", "files": ["apps/customers/migrations/0089_y.py"]},
        ]
        out = fp.coupling_review(items, {}, [])
        self.assertEqual(out, [])  # different apps -> no collision, signal-free

    def test_coupling_review_omits_signal_free_and_co_clustered(self):
        items = [
            {"name": "A", "files": ["a.tsx"]},
            {"name": "B", "files": ["b.tsx"]},                              # A/B signal-free
            {"name": "C", "files": ["c.py"], "contract_group": "g"},
            {"name": "D", "files": ["d.py"], "contract_group": "g"},        # C/D already serialized
        ]
        out = fp.coupling_review(items, {}, [])
        self.assertEqual(out, [])

    def test_tier_for_uses_supplied_markers(self):
        self.assertEqual(fp.tier_for(["x/billing.py"], ["billing.py"]), "top")
        self.assertEqual(fp.tier_for(["app/api/c/route.ts"], ["/route.ts"]), "top")
        self.assertEqual(fp.tier_for(["features/cell.tsx"], ["billing.py"]), "cheap")
        self.assertEqual(fp.tier_for(["anything.py"], []), "cheap")

    def test_build_file_coupling_ignores_same_file_edges(self):
        nodes = {"n1": {"source_file": "a.py"}, "n2": {"source_file": "a.py"},
                 "n3": {"source_file": "b.py"}}
        links = [{"source": "n1", "target": "n2"}, {"source": "n1", "target": "n3"}]
        adj = fp.build_file_coupling(nodes, links)
        self.assertEqual(adj["a.py"], {"b.py"})
        self.assertEqual(adj["b.py"], {"a.py"})


class WavesTests(unittest.TestCase):
    """Waves: ONE GLOBAL schedule over all items. Items in one wave are
    mutually conflict-free (no shared file, no shared contract_group) AND have
    no `after` dependency between them -> run concurrently; each wave starts
    from the integrated result of the waves before it. Clusters stay the
    merge-safety grouping (MSP boundaries); waves are the execution order."""

    def _waves(self, items):
        adj = fp._conflict_adjacency(items)
        order = {it["name"]: i for i, it in enumerate(items)}
        return fp.global_waves(items, adj, order)

    def test_chain_hub_goes_first_then_leaves_fan_out(self):
        # A-B share f1, B-C share f2: B is the hub -> wave 1 = [B], then A, C.
        items = [
            {"name": "A", "files": ["f1.py"]},
            {"name": "B", "files": ["f1.py", "f2.py"]},
            {"name": "C", "files": ["f2.py"]},
        ]
        self.assertEqual(self._waves(items), [["B"], ["A", "C"]])

    def test_clique_degenerates_to_singleton_waves_in_input_order(self):
        items = [
            {"name": "A", "files": ["models.py"]},
            {"name": "B", "files": ["models.py"]},
            {"name": "C", "files": ["models.py"]},
        ]
        self.assertEqual(self._waves(items), [["A"], ["B"], ["C"]])

    def test_contract_group_conflicts_without_shared_files(self):
        items = [
            {"name": "svc", "files": ["services/x.py"], "contract_group": "g"},
            {"name": "view", "files": ["views/y.py"], "contract_group": "g"},
        ]
        self.assertEqual(self._waves(items), [["svc"], ["view"]])

    def test_after_orders_consumers_behind_producer_but_parallel_together(self):
        # The S4 case: BE produces an API field; FE1 + FE2 consume it. All
        # file-disjoint. contract_group would force BE->FE1->FE2 fully serial;
        # `after` must yield [[BE], [FE1, FE2]] - consumers fan out together.
        items = [
            {"name": "BE", "files": ["api/views.py"]},
            {"name": "FE1", "files": ["app/a.tsx"], "after": ["BE"]},
            {"name": "FE2", "files": ["app/b.tsx"], "after": ["BE"]},
        ]
        self.assertEqual(self._waves(items), [["BE"], ["FE1", "FE2"]])

    def test_after_composes_with_conflicts(self):
        # D after C, and D shares a file with E: D must land after C AND never
        # share a wave with E.
        items = [
            {"name": "C", "files": ["c.py"]},
            {"name": "D", "files": ["shared.py"], "after": ["C"]},
            {"name": "E", "files": ["shared.py"]},
        ]
        waves = self._waves(items)
        wave_of = {n: i for i, w in enumerate(waves) for n in w}
        self.assertGreater(wave_of["D"], wave_of["C"])
        self.assertNotEqual(wave_of["D"], wave_of["E"])

    def test_after_unknown_name_raises(self):
        items = [{"name": "A", "files": ["a.py"], "after": ["nope"]}]
        with self.assertRaises(ValueError):
            self._waves(items)

    def test_after_cycle_raises(self):
        items = [
            {"name": "A", "files": ["a.py"], "after": ["B"]},
            {"name": "B", "files": ["b.py"], "after": ["A"]},
        ]
        with self.assertRaises(ValueError):
            self._waves(items)

    def test_plan_emits_msps_and_clusters_not_waves(self):
        import tempfile
        items = [
            {"name": "A", "files": ["f1.py"]},
            {"name": "B", "files": ["f1.py", "f2.py"]},
            {"name": "C", "files": ["f2.py"]},
            {"name": "solo", "files": ["elsewhere.tsx"]},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as g:
            json.dump({"nodes": [], "links": []}, g)
            graph_path = g.name
        try:
            out = fp.plan(items, graph_path, [])
        finally:
            os.unlink(graph_path)
        self.assertNotIn("waves", out)          # not emitted: ordering is internal
        self.assertNotIn("ready_after", out)
        flat = [n for c in out["clusters"] for n in c]
        self.assertEqual(sorted(flat), sorted(it["name"] for it in items))
        self.assertIn(["solo"], out["clusters"])   # no conflicts -> cluster of one
        # two items sharing a file are never in DIFFERENT clusters
        files = {it["name"]: set(it["files"]) for it in items}
        where = {n: i for i, c in enumerate(out["clusters"]) for n in c}
        for a in files:
            for b in files:
                if a < b and files[a] & files[b]:
                    self.assertEqual(where[a], where[b],
                                     f"{a} and {b} share a file, different clusters")

    def test_plan_works_without_graph_and_drops_decided_pairs(self):
        # --graph is optional: clustering/waves/tiers still compute; and a
        # pair with a declared `after` path is a DECIDED order, so it must
        # not reappear in coupling_review.
        items = [
            {"name": "BE", "files": ["ledger_api.py"]},
            {"name": "FE", "files": ["ledger_ui.tsx"], "after": ["BE"]},
        ]
        out = fp.plan(items, None, ["ledger"], trajectories=[])
        # separate MSPs (no shared file, no contract group), so the chain does
        # NOT fuse - a cluster cannot span two MSPs. It stays a dispatch edge.
        self.assertEqual([sorted(c) for c in out["clusters"]], [["BE"], ["FE"]])
        self.assertEqual(out["cluster_after"], {1: [0]})
        pairs = [set(p["pair"]) for p in out["coupling_review"]]
        self.assertNotIn({"BE", "FE"}, pairs)


class ExecutionCostTests(unittest.TestCase):
    """The additive outputs: they must cut wall-clock/tokens without ever
    loosening the merge-safety guarantee clustering provides."""

    def test_item_cost_prefers_explicit_then_file_count(self):
        self.assertEqual(fp.item_cost({"name": "A", "files": ["a"], "cost": 9}), 9.0)
        self.assertEqual(fp.item_cost({"name": "A", "files": ["a", "b"]}), 2.0)
        self.assertEqual(fp.item_cost({"name": "A", "files": []}), 1.0)
        # a bool is not a cost (True == 1 in Python; it must not be read as one)
        self.assertEqual(fp.item_cost({"name": "A", "files": ["a", "b"], "cost": True}), 2.0)

    def test_downstream_cost_is_the_longest_chain_not_the_local_size(self):
        items = [{"name": "P", "files": ["p.py"], "cost": 1},
                 {"name": "M", "files": ["m.py"], "cost": 1, "after": ["P"]},
                 {"name": "L", "files": ["l.py"], "cost": 1, "after": ["M"]},
                 {"name": "BIG", "files": ["b.py"], "cost": 2}]
        dc = fp.downstream_cost(items, {i["name"]: fp.item_cost(i) for i in items})
        self.assertEqual(dc["P"], 3.0)    # P -> M -> L
        self.assertEqual(dc["BIG"], 2.0)  # big but nothing behind it
        self.assertGreater(dc["P"], dc["BIG"])  # chain beats raw size

    def test_critical_path_orders_the_chain_head_before_a_bigger_leaf(self):
        """Both are wave-0 eligible. HEAD is small but carries a 3-deep chain;
        BIG is a fatter single job with nothing behind it. The longer POLE wins,
        and a chain counts its whole remaining depth - so HEAD dispatches first.
        (Were BIG's own cost > the whole chain, BIG would rightly go first.)"""
        items = [{"name": "BIG", "files": ["b.py"], "cost": 2, "task": "t"},
                 {"name": "HEAD", "files": ["h.py"], "cost": 1, "task": "t"},
                 {"name": "MID", "files": ["m.py"], "after": ["HEAD"], "task": "t"},
                 {"name": "TAIL", "files": ["t.py"], "after": ["MID"], "task": "t"}]
        pl = fp.plan(items, None, [], trajectories=[])
        res = fp.run_plan(pl, items, "true", dry_run=True, branches=False)
        order = [r["cluster"] for r in res["dispatched"]]
        self.assertLess(order.index("HEAD"), order.index("BIG"))

    def test_a_conflict_becomes_one_agent_and_nothing_else_waits(self):
        """A and B collide, so they are ONE cluster walked by one agent - no
        waiting involved. SLOW is unrelated and starts immediately."""
        items = [{"name": "A", "files": ["a.py"]},
                 {"name": "SLOW", "files": ["s.py"]},
                 {"name": "B", "files": ["a.py"]}]  # conflicts with A only
        out = fp.plan(items, None, [], trajectories=[])
        clusters = [sorted(c) for c in out["clusters"]]
        self.assertIn(["A", "B"], clusters)
        self.assertIn(["SLOW"], clusters)
        self.assertEqual(out["cluster_after"], {})   # nothing waits on anything

    def test_declared_producers_become_cluster_edges(self):
        items = [{"name": "BE", "files": ["api.py"]},
                 {"name": "FE1", "files": ["a.tsx"], "after": ["BE"]},
                 {"name": "FE2", "files": ["b.tsx"], "after": ["BE"]}]
        out = fp.plan(items, None, [], trajectories=[])
        clusters, edges = out["clusters"], out["cluster_after"]
        idx = {c[0]: i for i, c in enumerate(clusters)}
        self.assertEqual(edges[idx["FE1"]], [idx["BE"]])
        self.assertEqual(edges[idx["FE2"]], [idx["BE"]])
        self.assertNotIn(idx["FE1"], edges[idx["FE2"]])  # consumers stay parallel

    def test_context_pack_carries_edit_set_and_graph_neighbours(self):
        adj = {"app/svc.py": {"app/models.py"}, "app/models.py": {"app/svc.py"}}
        packs = fp.context_packs([{"name": "A", "files": ["app/svc.py"]}], adj)
        self.assertEqual(packs["A"]["edit"], ["app/svc.py"])
        self.assertIn("app/models.py", packs["A"]["read"])

    def test_context_pack_reports_truncation_instead_of_hiding_it(self):
        adj = {"hub.py": {"n%d.py" % i for i in range(10)}}
        packs = fp.context_packs([{"name": "A", "files": ["hub.py"]}], adj, cap=3)
        self.assertEqual(len(packs["A"]["read"]), 3)
        self.assertEqual(packs["A"]["read_truncated"], 7)

    def test_context_pack_works_without_a_graph(self):
        packs = fp.context_packs([{"name": "A", "files": ["a.py"]}], {})
        self.assertEqual(packs["A"], {"edit": ["a.py"]})

    def test_shared_context_lists_only_files_two_items_would_both_read(self):
        packs = {"A": {"edit": ["a.py"], "read": ["shared.py", "onlyA.py"]},
                 "B": {"edit": ["b.py"], "read": ["shared.py"]}}
        out = fp.shared_context(packs, [["A", "B"]])
        self.assertEqual(out["0"], ["shared.py"])

    def test_coalesce_groups_small_cheap_items_and_never_top_tier(self):
        items = [{"name": n, "files": ["%s.py" % n]} for n in ("a", "b", "c")]
        items.append({"name": "risky", "files": ["auth/x.py"]})
        waves = [["a", "b", "c", "risky"]]
        tier = {"a": "cheap", "b": "cheap", "c": "cheap", "risky": "top"}
        cost = {n: 1.0 for n in ("a", "b", "c", "risky")}
        out = fp.coalesce_groups(items, waves, tier, cost)
        self.assertEqual(out["0"], [["a", "b", "c"]])
        self.assertNotIn("risky", [n for g in out["0"] for n in g])

    def test_coalesce_skips_a_lone_item_and_respects_max_size(self):
        waves = [["a", "b", "c"]]
        tier = {n: "cheap" for n in "abc"}
        cost = {n: 1.0 for n in "abc"}
        self.assertEqual(fp.coalesce_groups([], waves, tier, cost, max_size=2)["0"],
                         [["a", "b"]])  # the odd one out is left to run alone
        self.assertEqual(fp.coalesce_groups([], [["a"]], tier, cost), {})

    def test_coalesce_never_merges_across_different_predecessors(self):
        """Merging items with different deps would make the group wait on the
        UNION - the barrier ready_after exists to remove."""
        waves = [["a", "b"]]
        tier = {"a": "cheap", "b": "cheap"}
        cost = {"a": 1.0, "b": 1.0}
        deps = {"a": ["P1"], "b": ["P2"]}
        self.assertEqual(fp.coalesce_groups([], waves, tier, cost, deps=deps), {})
        same = {"a": ["P1"], "b": ["P1"]}
        self.assertEqual(fp.coalesce_groups([], waves, tier, cost, deps=same)["0"],
                         [["a", "b"]])

    def test_verdict_groups_collapse_identical_signals(self):
        review = [{"pair": ["a", "b"], "signals": ["shared-risk-marker:auth"], "default": "serialize"},
                  {"pair": ["c", "d"], "signals": ["shared-risk-marker:auth"], "default": "serialize"},
                  {"pair": ["e", "f"], "signals": ["import-adjacent"], "default": "parallel"}]
        groups = fp.verdict_groups(review)
        self.assertEqual(len(groups), 2)          # 3 pairs -> 2 renderings
        self.assertEqual(groups[0]["count"], 2)   # biggest bucket first
        self.assertEqual(sum(g["count"] for g in groups), 3)  # no pair dropped

    def test_verify_mode_splits_serial_surfaces_from_offloadable(self):
        items = [{"name": "ui", "files": ["src/pages/Admin.tsx"]},
                 {"name": "calc", "files": ["app/services/total.py"]}]
        modes = fp.verify_modes(items, ["src/pages/"])
        self.assertEqual(modes["ui"], "serial")
        self.assertEqual(modes["calc"], "offload")

    def test_new_outputs_do_not_change_clustering_or_tiers(self):
        """The safety guarantee is unchanged: same clusters, same tiers."""
        items = [{"name": "A", "files": ["x.py"]},
                 {"name": "B", "files": ["x.py"]},
                 {"name": "C", "files": ["auth/y.py"]}]
        out = fp.plan(items, None, ["auth/"])
        self.assertEqual(sorted(sorted(c) for c in out["clusters"]),
                         [["A", "B"], ["C"]])
        self.assertEqual(out["tier"], {"A": "cheap", "B": "cheap", "C": "top"})

    def test_empty_sections_are_omitted_not_padded(self):
        out = fp.plan([{"name": "A", "files": ["a.py"]}], None, [])
        for key in ("verdict_groups", "shared_context", "coalesce"):
            self.assertNotIn(key, out)


class RunnerTests(unittest.TestCase):
    """The runner turns a plan from advice into execution. Its job is DISPATCH
    (order, concurrency, dependencies) - never a claim about the work's quality."""

    ITEMS = [{"name": "P", "files": ["p.py"], "task": "build the endpoint"},
             {"name": "C1", "files": ["c1.tsx"], "after": ["P"]},
             {"name": "C2", "files": ["c2.tsx"], "after": ["P"]}]

    def test_build_argv_cannot_be_reinterpreted_as_shell(self):
        """A prompt full of metacharacters must stay ONE argument."""
        nasty = 'fix "it"; rm -rf /; `whoami` $(id) && echo\nnewline'
        argv = fp.build_argv("agent exec {prompt}", nasty, {"name": "A", "files": []})
        self.assertEqual(argv[:2], ["agent", "exec"])
        self.assertEqual(argv[2], nasty)   # intact, and a single argv element
        self.assertEqual(len(argv), 3)     # nothing split into extra tokens

    def test_argv_carries_the_tier_so_the_spawn_can_route_on_it(self):
        """Tiering saves nothing unless something ROUTES on it, and the routing knob
        is the command line. Before this, {tier} reached the prompt only - the agent
        could read about its tier and not be selected by it."""
        argv = fp.build_argv("agent --model {tier} -p {prompt}", "do it",
                             {"name": "A", "files": []}, tier="cheap")
        self.assertEqual(argv, ["agent", "--model", "cheap", "-p", "do it"])

    def test_argv_carries_cluster_and_msp(self):
        argv = fp.build_argv("agent --tag {cluster}/{msp} -p {prompt}", "x",
                             {"name": "A", "files": []}, cluster="c3", msp=2)
        self.assertIn("c3/2", argv)

    def test_unsupplied_placeholders_collapse_to_empty_not_literal(self):
        """A template asking for a tier that was never supplied must not pass the
        literal string '{tier}' to the agent as if it were a model name."""
        argv = fp.build_argv("agent --model {tier} -p {prompt}", "x",
                             {"name": "A", "files": []})
        self.assertNotIn("{tier}", argv)

    def test_tier_substitution_cannot_inject_extra_argv(self):
        """The same guarantee the prompt has: a value lands as ONE token."""
        argv = fp.build_argv("agent --model {tier} -p {prompt}", "x",
                             {"name": "A", "files": []},
                             tier="a b; rm -rf /")
        self.assertEqual(argv[2], "a b; rm -rf /")
        self.assertEqual(len(argv), 5)

    def test_render_prompt_is_self_contained(self):
        """A spawned process inherits no conversation."""
        pack = {"edit": ["a.py"], "read": ["b.py"]}
        out = fp.render_prompt(self.ITEMS[0], pack, "top")
        self.assertIn("build the endpoint", out)
        self.assertIn("a.py", out)
        self.assertIn("b.py", out)
        self.assertIn("disjoint", out)  # warns against straying outside its files

    def test_dry_run_dispatches_producers_before_consumers(self):
        plan_obj = fp.plan(self.ITEMS, None, [])
        res = fp.run_plan(plan_obj, self.ITEMS, "true {prompt}", dry_run=True)
        order = [r["item"] for r in res["dispatched"]]
        self.assertLess(order.index("P"), order.index("C1"))
        self.assertLess(order.index("P"), order.index("C2"))
        self.assertEqual(res["summary"]["dry-run"], 3)

    def test_failure_blocks_dependents_but_not_independent_work(self):
        items = self.ITEMS + [{"name": "SOLO", "files": ["s.py"]}]
        plan_obj = fp.plan(items, None, [])
        # `false` exits non-zero for every item; SOLO still gets its own attempt
        res = fp.run_plan(plan_obj, items, "false", branches=False, concurrency=2)
        by_item = {r["item"]: r for r in res["dispatched"]}
        self.assertEqual(by_item["P"]["status"], "failed")
        self.assertEqual(by_item["C1"]["status"], "blocked")
        self.assertEqual(by_item["C2"]["status"], "blocked")
        self.assertEqual(by_item["SOLO"]["status"], "failed")  # attempted, not skipped
        self.assertNotIn("ok", res["summary"])

    def test_successful_run_marks_every_item_ok(self):
        plan_obj = fp.plan(self.ITEMS, None, [])
        res = fp.run_plan(plan_obj, self.ITEMS, OK_WORKER, branches=False, concurrency=3)
        self.assertEqual(res["summary"]["ok"], 3)
        self.assertTrue(all(r["exit"] == 0 for r in res["dispatched"]))

    def test_run_log_ties_back_to_the_plan_it_executed(self):
        plan_obj = fp.plan(self.ITEMS, None, [])
        res = fp.run_plan(plan_obj, self.ITEMS, OK_WORKER, branches=False, concurrency=3)
        self.assertEqual(res["plan_id"], plan_obj["plan_id"])

    def test_plan_id_is_stable_and_changes_with_the_plan(self):
        a = fp.plan(self.ITEMS, None, [])
        self.assertEqual(a["plan_id"], fp.plan(self.ITEMS, None, [])["plan_id"])
        b = fp.plan(self.ITEMS, None, ["p.py"])  # different tiers -> different plan
        self.assertNotEqual(a["plan_id"], b["plan_id"])


class BoundedReturnAndStateTests(unittest.TestCase):
    """Two levers against caller-context bloat: workers return a SMALL fixed
    shape, and the run's state lives on DISK so nobody has to hold it."""

    ITEMS = [{"name": "A", "files": ["a.py"]},
             {"name": "B", "files": ["b.py"], "after": ["A"]}]

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_prompt_carries_the_return_contract(self):
        out = fp.render_prompt({"name": "A", "files": ["a.py"]}, {}, "cheap")
        self.assertIn("ONE line of JSON", out)
        self.assertIn('"files_changed"', out)

    def test_contract_can_be_disabled(self):
        out = fp.render_prompt({"name": "A", "files": ["a.py"]}, {}, "cheap", contract=None)
        self.assertNotIn("ONE line of JSON", out)

    def test_parse_return_takes_the_last_json_line_and_ignores_narration(self):
        text = ('Thinking about it...\nI edited some files.\n'
                '{"item":"A","status":"ok","files_changed":["a.py"]}')
        self.assertEqual(fp.parse_return(text)["item"], "A")
        self.assertIsNone(fp.parse_return("no json at all"))
        self.assertIsNone(fp.parse_return('{"broken": '))

    def test_worker_output_goes_to_disk_and_the_record_stays_small(self):
        plan_obj = fp.plan(self.ITEMS, None, [])
        noisy = 'printf "%s\\n" $(seq 1 500); ' + OK_WORKER
        res = fp.run_plan(plan_obj, self.ITEMS, "bash -c %s" % shlex.quote(noisy),
                          concurrency=2, branches=False, run_dir=self.dir)
        rec = next(r for r in res["dispatched"] if r["item"] == "A")
        self.assertEqual(rec["returned"]["status"], "ok")   # structured half kept
        self.assertNotIn("output_tail", rec)                # bulk NOT in the record
        self.assertTrue(os.path.exists(rec["output_file"])) # bulk IS on disk
        self.assertGreater(os.path.getsize(rec["output_file"]), 1000)

    def test_unstructured_output_is_truncated_not_dropped(self):
        plan_obj = fp.plan([self.ITEMS[0]], None, [])
        res = fp.run_plan(plan_obj, [self.ITEMS[0]],
                          "bash -c %s" % shlex.quote('printf "%s\\n" $(seq 1 900)'),
                          branches=False, run_dir=self.dir, max_output=200)
        rec = res["dispatched"][0]
        self.assertLessEqual(len(rec["output_tail"]), 200)
        self.assertTrue(os.path.exists(rec["output_file"]))

    def test_state_is_written_to_disk_with_the_plan(self):
        plan_obj = fp.plan(self.ITEMS, None, [])
        fp.run_plan(plan_obj, self.ITEMS, OK_WORKER, branches=False, run_dir=self.dir)
        self.assertTrue(os.path.exists(os.path.join(self.dir, "plan.json")))
        state = fp.load_state(self.dir)
        self.assertEqual(state["plan_id"], plan_obj["plan_id"])
        self.assertEqual(state["items"]["A"]["status"], "ok")

    def test_resume_does_not_trust_an_old_ok_record(self):
        pl = fp.plan(self.ITEMS, None, [])
        fp.run_plan(pl, self.ITEMS, OK_WORKER, branches=False, run_dir=self.dir)
        with self.assertRaises(ValueError):
            fp.run_plan(pl, self.ITEMS, "false", branches=False, run_dir=self.dir, resume=True)

    def test_resume_refuses_a_different_plan(self):
        """Prior results describe a different work-set; reusing them would report
        work as done that this plan never ran."""
        fp.run_plan(fp.plan(self.ITEMS, None, []), self.ITEMS, OK_WORKER, branches=False, run_dir=self.dir)
        changed = [{"name": "A", "files": ["a.py"]}, {"name": "C", "files": ["c.py"]}]
        with self.assertRaises(ValueError):
            fp.run_plan(fp.plan(changed, None, []), changed, "true",
                        run_dir=self.dir, resume=True)

    def test_worker_is_told_which_item_it_is(self):
        """A script worker must not have to parse the prompt to identify itself."""
        plan_obj = fp.plan([self.ITEMS[0]], None, [])
        res = fp.run_plan(plan_obj, [self.ITEMS[0]], OK_WORKER,
                          branches=False, run_dir=self.dir)
        self.assertEqual(res["dispatched"][0]["returned"]["item"], "A")

    def test_item_name_cannot_escape_the_run_directory(self):
        self.assertNotIn("/", fp._safe("../../etc/passwd"))
        self.assertTrue(fp._safe("../../etc/passwd"))




class V2Planner(unittest.TestCase):
    """MSPs vs clusters, the two-axis tier, and reconcile."""

    def test_msp_fuses_on_shared_file_cluster_follows(self):
        items = [{"name": "a", "files": ["x.py"]}, {"name": "b", "files": ["x.py"]}]
        self.assertEqual([sorted(g) for g in fp.msp_items(items)], [["a", "b"]])
        self.assertEqual([sorted(c) for c in fp.cluster_items(items)], [["a", "b"]])

    def test_disjoint_items_are_clusters_of_one(self):
        items = [{"name": "a", "files": ["x.py"]}, {"name": "b", "files": ["y.py"]}]
        self.assertEqual(sorted(len(c) for c in fp.cluster_items(items)), [1, 1])

    def test_pinned_contract_splits_into_parallel_clusters(self):
        """One MSP (contract_group), three clusters: the pin exists so the two
        halves run at once."""
        items = [
            {"name": "iface", "files": ["schema.json"], "type": "contract",
             "contract_group": "login"},
            {"name": "be", "files": ["api.py"], "contract_group": "login",
             "after": ["iface"]},
            {"name": "fe", "files": ["ui.tsx"], "contract_group": "login",
             "after": ["iface"]},
        ]
        self.assertEqual(len(fp.msp_items(items)), 1)
        clusters = fp.cluster_items(items)
        self.assertEqual(len(clusters), 3, clusters)
        # be and fe both wait on iface's cluster, and on nothing else
        edges = fp.cluster_after(items, clusters)
        self.assertEqual(len(edges), 2)
        self.assertTrue(all(len(v) == 1 for v in edges.values()))

    def test_unpinned_contract_serializes_under_one_owner(self):
        items = [
            {"name": "be", "files": ["api.py"], "contract_group": "login"},
            {"name": "fe", "files": ["ui.tsx"], "contract_group": "login"},
        ]
        self.assertEqual([sorted(c) for c in fp.cluster_items(items)], [["be", "fe"]])

    def test_cross_msp_chain_does_not_fuse(self):
        """A cluster cannot span two MSPs, so even a plain a->b chain in two
        MSPs stays two clusters joined by a dispatch edge."""
        chain = [{"name": "a", "files": ["x.py"]},
                 {"name": "b", "files": ["y.py"], "after": ["a"]}]
        clusters = fp.cluster_items(chain)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(len(fp.cluster_after(chain, clusters)), 1)

    def test_single_consumer_pin_fuses_but_branching_pin_does_not(self):
        """Pinning buys parallelism only when there are two halves to run at
        once. With one consumer there is nothing to parallelize, so the chain
        link fuses; with two, the halves stay separate."""
        one = [
            {"name": "iface", "files": ["s.json"], "type": "contract",
             "contract_group": "g"},
            {"name": "be", "files": ["api.py"], "contract_group": "g",
             "after": ["iface"]},
        ]
        self.assertEqual(len(fp.cluster_items(one)), 1)
        two = one + [{"name": "fe", "files": ["ui.tsx"], "contract_group": "g",
                      "after": ["iface"]}]
        self.assertEqual(len(fp.cluster_items(two)), 3)

    def test_cross_msp_edge_is_carried_by_the_cluster_not_the_msp(self):
        """One of B's leaves depends on A; B's other leaf must not wait."""
        items = [
            {"name": "a", "files": ["a.py"]},
            {"name": "b_dep", "files": ["b1.py", "shared.py"], "after": ["a"]},
            {"name": "b_free", "files": ["b2.py", "shared.py"]},
        ]
        clusters = fp.cluster_items(items)
        edges = fp.cluster_after(items, clusters)
        waiting = [i for i in range(len(clusters)) if i in edges]
        self.assertEqual(len(waiting), 1)
        # the waiting cluster is the one holding b_dep; a's cluster is free
        self.assertIn("b_dep", clusters[waiting[0]])

    def test_tier_two_axes(self):
        self.assertEqual(fp.tier_for(["api/auth/x.py"], ["auth"], "simple"), "top")
        self.assertEqual(fp.tier_for(["web/copy.ts"], ["auth"], "complex"), "top")
        self.assertEqual(fp.tier_for(["web/copy.ts"], ["auth"], "simple"), "cheap")

    def test_tier_without_complexity_is_unchanged(self):
        self.assertEqual(fp.tier_for(["web/copy.ts"], ["auth"]), "cheap")
        self.assertEqual(fp.tier_for(["api/auth/x.py"], ["auth"]), "top")

    def test_reconcile_flags_only_cross_msp_misses(self):
        items = [{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"]}]
        clusters = fp.cluster_items(items)
        noise = fp.reconcile(items, clusters, {"a": ["a.py", "a_helper.py"]})
        self.assertTrue(noise["clean"])
        self.assertEqual(noise["collisions"], 0)
        hit = fp.reconcile(items, clusters, {"a": ["a.py", "b.py"]})
        self.assertFalse(hit["clean"])
        self.assertEqual(hit["collisions"], 1)
        self.assertEqual(hit["findings"][0]["severity"], "collision")

    def test_plan_emits_the_v2_keys(self):
        items = [{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"]}]
        pl = fp.plan(items, None, ["auth"], trajectories=[])
        for key in ("msps", "clusters", "plan_id", "tier"):
            self.assertIn(key, pl)


class MarkerMatching(unittest.TestCase):
    """Substring matching was wrong in both directions on the same run."""

    def test_marker_does_not_fire_inside_a_longer_word(self):
        self.assertFalse(fp.marker_matches(
            "app/(unauthenticated)/forgotPassword/page.tsx", "auth"))

    def test_marker_fires_on_a_camelcase_word(self):
        self.assertTrue(fp.marker_matches("app/types/AuthResponse.ts", "auth"))

    def test_marker_fires_on_a_path_segment(self):
        self.assertTrue(fp.marker_matches("app/auth/api/route.ts", "auth"))

    def test_marker_is_case_insensitive_both_ways(self):
        self.assertTrue(fp.marker_matches("app/AUTH/x.ts", "auth"))
        self.assertTrue(fp.marker_matches("app/auth/x.ts", "AUTH"))

    def test_path_shaped_marker_keeps_substring_behaviour(self):
        self.assertTrue(fp.marker_matches("src/api/auth/login.py", "api/auth"))
        self.assertFalse(fp.marker_matches("src/api/users/x.py", "api/auth"))
        self.assertTrue(fp.marker_matches("db/0001_init.sql", ".sql"))

    def test_tier_uses_it(self):
        self.assertEqual(
            fp.tier_for(["app/(unauthenticated)/forgotPassword/page.tsx"],
                        ["auth"]), "cheap")
        self.assertEqual(fp.tier_for(["app/types/AuthResponse.ts"], ["auth"]),
                         "top")


class ClusterDispatch(unittest.TestCase):
    """One agent per cluster; dependents unlock as producers finish."""

    def _plan(self, items):
        return fp.plan(items, None, [], trajectories=[])

    def test_one_dispatch_per_cluster_not_per_item(self):
        items = [{"name": "a", "files": ["x.py"], "task": "do a"},
                 {"name": "b", "files": ["x.py"], "task": "do b"},
                 {"name": "c", "files": ["y.py"], "task": "do c"}]
        pl = self._plan(items)
        res = fp.run_plan(pl, items, "true", dry_run=True)
        self.assertEqual(len(res["dispatched"]), 2)   # a+b share x.py -> one agent

    def test_cluster_prompt_lists_every_leaf_with_its_files(self):
        items = [{"name": "a", "files": ["x.py"], "task": "do a"},
                 {"name": "b", "files": ["x.py"], "task": "do b"}]
        pl = self._plan(items)
        prompt = fp.render_cluster_prompt(
            pl["clusters"][0], {i["name"]: i for i in items},
            pl["context_packs"], "cheap", [], None, fp.RETURN_CONTRACT)
        self.assertIn("do a", prompt)
        self.assertIn("do b", prompt)
        self.assertIn("x.py", prompt)
        self.assertIn("ORDER", prompt)          # multi-leaf ordering instruction

    def test_file_notes_reach_the_agent(self):
        items = [{"name": "a", "files": ["x.py", "y.py"], "task": "do a",
                  "file_notes": {"x.py": "add the endpoint", "z.py": "not mine"}}]
        prompt = fp.render_cluster_prompt(
            ["a"], {i["name"]: i for i in items}, {}, "cheap", [], None, None)
        self.assertIn("add the endpoint", prompt)
        self.assertNotIn("not mine", prompt)     # notes outside `edit` are dropped

    def test_dependent_cluster_waits_and_siblings_do_not(self):
        items = [{"name": "a", "files": ["a.py"], "task": "t"},
                 {"name": "b", "files": ["b.py"], "task": "t", "after": ["a"]},
                 {"name": "free", "files": ["c.py"], "task": "t"}]
        pl = self._plan(items)
        res = fp.run_plan(pl, items, "true", dry_run=True)
        order = [r["cluster"] for r in res["dispatched"]]
        self.assertLess(order.index("a"), order.index("b"))
        self.assertEqual(len(order), 3)

    def test_failed_cluster_blocks_only_its_dependents(self):
        items = [{"name": "a", "files": ["a.py"], "task": "t"},
                 {"name": "b", "files": ["b.py"], "task": "t", "after": ["a"]},
                 {"name": "free", "files": ["c.py"], "task": "t"}]
        pl = self._plan(items)
        res = fp.run_plan(pl, items, "false", branches=False)     # every worker exits non-zero
        by = {r["cluster"]: r for r in res["dispatched"]}
        self.assertEqual(by["a"]["status"], "failed")
        self.assertEqual(by["b"]["status"], "blocked")
        self.assertEqual(by["free"]["status"], "failed")   # ran, did not wait

    def test_cluster_tier_is_the_riskiest_leaf(self):
        """One agent does every leaf in the cluster, so the cluster runs at the
        tier of its riskiest member - not the average, and not the first."""
        items = [{"name": "safe", "files": ["copy.ts"], "task": "t"},
                 {"name": "risky", "files": ["copy.ts", "api/auth/x.py"],
                  "task": "t"}]
        pl = fp.plan(items, None, ["auth"], trajectories=[])
        self.assertEqual(pl["tier"]["safe"], "cheap")
        res = fp.run_plan(pl, items, "true", dry_run=True)
        self.assertEqual(len(res["dispatched"]), 1)
        self.assertEqual(res["dispatched"][0]["tier"], "top")

    def test_underspecified_items_are_named(self):
        items = [{"name": "a", "files": ["x.py"]},
                 {"name": "b", "files": ["y.py"], "task": "do b"}]
        pl = self._plan(items)
        self.assertEqual(pl["underspecified"], ["a"])

    def test_multi_leaf_returns_are_all_kept(self):
        self.assertEqual(len(fp.parse_returns('{"a":1}\nnoise\n{"b":2}')), 2)


class Recon(unittest.TestCase):
    """Deriving items from plain asks - the step that makes fanout usable
    without the caller doing the hard part first."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.stub = os.path.join(self.tmp, "stub.py")
        with open(self.stub, "w") as f:
            f.write(
                "import sys, json\n"
                "ask = sys.argv[1]\n"
                "if 'UNANSWERABLE' in ask:\n"
                "    print('I could not work that out'); raise SystemExit(0)\n"
                "print(json.dumps({'items': [\n"
                "  {'name': 'be', 'task': 'build the endpoint',\n"
                "   'files': ['api/x.py'], 'complexity': 'complex',\n"
                "   'acceptance': 'returns 200'},\n"
                "  {'name': 'fe', 'task': 'build the form',\n"
                "   'files': ['web/x.tsx'], 'complexity': 'simple'}]}))\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _exec(self):
        return "%s %s {prompt}" % (shlex.quote(sys.executable),
                                   shlex.quote(self.stub))

    def test_one_ask_becomes_several_items(self):
        items, report = fp.run_recon(["add a login form"], self._exec())
        self.assertEqual(sorted(i["name"] for i in items), ["be", "fe"])
        self.assertEqual(report[0]["items"], ["be", "fe"])

    def test_recon_diagnostics_are_separate_from_the_report(self):
        with open(self.stub, "a") as worker:
            worker.write("print('[INFO] done', file=sys.stderr)\n")
        items, report = fp.run_recon(["login"], self._exec(), run_dir=self.tmp)
        self.assertEqual([i["name"] for i in items], ["be", "fe"])
        self.assertNotIn("error", report[0])
        with open(os.path.join(self.tmp, "recon", "ask-0.err")) as diagnostics:
            self.assertEqual(diagnostics.read().strip(), "[INFO] done")

    def test_derived_items_carry_the_brief_into_the_plan(self):
        items, _ = fp.run_recon(["add a login form"], self._exec())
        pl = fp.plan(items, None, [], trajectories=[])
        self.assertNotIn("underspecified", pl)          # recon supplied tasks
        self.assertEqual(pl["tier"]["be"], "top")       # complexity axis applied
        self.assertEqual(pl["tier"]["fe"], "cheap")
        prompt = fp.render_cluster_prompt(
            ["be"], {i["name"]: i for i in items}, pl["context_packs"],
            "top", [], None, None)
        self.assertIn("build the endpoint", prompt)
        self.assertIn("returns 200", prompt)

    def test_name_collisions_across_asks_are_kept_distinct(self):
        items, _ = fp.run_recon(["one", "two"], self._exec(), concurrency=2)
        self.assertEqual(len(items), 4)
        self.assertEqual(len(set(i["name"] for i in items)), 4)

    def test_an_ask_that_yields_nothing_is_reported_not_dropped(self):
        items, report = fp.run_recon(["UNANSWERABLE"], self._exec())
        self.assertEqual(items, [])
        self.assertIn("error", report[0])

    def test_graph_is_named_in_the_brief_when_present(self):
        g = os.path.join(self.tmp, "graph.json")
        open(g, "w").write("{}")
        with_graph = fp.render_recon_prompt("x", g)
        self.assertIn(g, with_graph)
        self.assertIn("query it FIRST", with_graph)
        without = fp.render_recon_prompt("x", None)
        self.assertIn("No graphify graph", without)
        self.assertIn("grep", without)


class ClusterBriefs(unittest.TestCase):
    """The plan carries what a subagent must be told, so an orchestrator that
    dispatches its own agents sends the same thing --exec would."""

    def test_plan_carries_a_brief_per_cluster(self):
        items = [{"name": "a", "files": ["x.py"], "task": "do a",
                  "acceptance": "a works"},
                 {"name": "b", "files": ["y.py"], "task": "do b",
                  "after": ["a"]}]
        pl = fp.plan(items, None, [], trajectories=[])
        briefs = pl["cluster_briefs"]
        self.assertEqual(len(briefs), len(pl["clusters"]))
        for b in briefs:
            self.assertTrue(b["prompt"])
            self.assertIn("msp", b)
            self.assertIn(b["tier"], ("top", "cheap"))
        a = next(b for b in briefs if b["leaves"] == ["a"])
        self.assertIn("do a", a["prompt"])
        self.assertIn("a works", a["prompt"])
        b = next(x for x in briefs if x["leaves"] == ["b"])
        self.assertEqual(b["after_clusters"], [a["cluster"]])

    def test_exec_sends_the_plans_brief_verbatim(self):
        items = [{"name": "a", "files": ["x.py"], "task": "do a"}]
        pl = fp.plan(items, None, [], trajectories=[])
        res = fp.run_plan(pl, items, "true {prompt}", dry_run=True)
        sent = res["dispatched"][0]["argv"][-1]
        self.assertEqual(sent, pl["cluster_briefs"][0]["prompt"])

    def test_briefs_can_be_switched_off(self):
        items = [{"name": "a", "files": ["x.py"], "task": "do a"}]
        self.assertIn("cluster_briefs", fp.plan(items, None, [], trajectories=[]))
        off = fp.plan(items, None, [], trajectories=[], briefs=False)
        self.assertNotIn("cluster_briefs", off)
        # and --exec still works without them, by rendering its own
        res = fp.run_plan(off, items, "true {prompt}", dry_run=True)
        self.assertIn("do a", res["dispatched"][0]["argv"][-1])

    def test_brief_names_the_msp_each_cluster_belongs_to(self):
        items = [{"name": "iface", "files": ["s.json"], "type": "contract",
                  "contract_group": "g", "task": "t"},
                 {"name": "be", "files": ["api.py"], "contract_group": "g",
                  "after": ["iface"], "task": "t"},
                 {"name": "fe", "files": ["ui.tsx"], "contract_group": "g",
                  "after": ["iface"], "task": "t"}]
        pl = fp.plan(items, None, [], trajectories=[])
        msps = {b["msp"] for b in pl["cluster_briefs"]}
        self.assertEqual(len(msps), 1)        # three clusters, one MSP, one PR
        self.assertEqual(len(pl["cluster_briefs"]), 3)


class BranchPerMSP(unittest.TestCase):
    """One branch per MSP is what "one MSP = one PR" means, so --exec does it
    without being asked."""

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self._g(["init", "-q", "-b", "main", "."])
        for path in ("api/x.py", "web/y.tsx", "docs/d.md"):
            full = os.path.join(self.repo, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            open(full, "w").write("seed\n")
        self._g(["add", "-A"])
        self._g(["-c", "user.email=t@t", "-c", "user.name=t",
                 "commit", "-qm", "init"])
        self.worker = os.path.join(self.repo, "w.py")
        open(self.worker, "w").write(
            "import os, json, pathlib\n"
            "for f in os.environ.get('FANOUT_FILES','').split(','):\n"
            "    if f:\n"
            "        p = pathlib.Path(f); p.parent.mkdir(parents=True, exist_ok=True)\n"
            "        p.write_text('edited\\n')\n"
            "for name in os.environ['FANOUT_ITEMS'].split(','):\n"
            "    files = os.environ['FANOUT_FILES'].split(',')\n"
            "    if name == 'b': files = ['docs/d.md'] if 'docs/d.md' in files else files\n"
            "    print(json.dumps(dict(item=name, status='ok',files_changed=files,notes='d')))\n")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _g(self, args):
        return subprocess.run(["git"] + args, cwd=self.repo,
                              capture_output=True, text=True)

    def _run(self, items, **kw):
        pl = fp.plan(items, None, [], trajectories=[])
        return pl, fp.run_plan(pl, items, "%s %s" % (sys.executable, self.worker),
                               cwd=self.repo, push_remote=None, **kw)

    def test_zero_exit_is_not_success_without_a_valid_report(self):
        items = [{"name": "a", "files": ["api/x.py"]},
                 {"name": "b", "files": ["docs/d.md"], "after": ["a"]}]
        pl = fp.plan(items, None, [], trajectories=[])
        valid = dict(item="a", status="ok", files_changed=[], notes="ok")
        for lines in [[], ["{"], [dict(valid, status="failed")], [dict(valid, item="wrong")],
                      [valid, valid], [dict(valid, files_changed="wrong")],
                      [dict(valid, files_changed=["rogue.py"])], [valid, "{"]]:
            with open(self.worker, "w") as w:
                w.write("print(%r)\n" % "\n".join(json.dumps(x) if isinstance(x, dict)
                                                     else x for x in lines))
            res = fp.run_plan(pl, items, "%s %s" % (sys.executable, self.worker),
                              cwd=self.repo, poll=0.01, branches=False)
            self.assertEqual(res["summary"], {"failed": 1, "blocked": 1}, lines)

    def test_cli_zero_exit_negative_controls_and_dependent_dispatch(self):
        items = [{"name": "a", "files": ["api/x.py"]},
                 {"name": "b", "files": ["docs/d.md"], "after": ["a"]}]
        path = os.path.join(self.repo, "items.json")
        with open(path, "w") as f:
            json.dump(items, f)
        for cmd in ("true", "echo " + shlex.quote(json.dumps(dict(
                item="a", status="failed", files_changed=[], notes="error")))):
            r = subprocess.run([sys.executable, fp.__file__, "--items", path, "--exec", cmd,
                                "--no-branches", "--no-run-dir", "--no-trajectories"],
                               cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertEqual(json.loads(r.stdout)["summary"], {"failed": 1, "blocked": 1})

    def test_worktree_detects_an_unreported_write(self):
        with open(self.worker, "a") as w:
            w.write("pathlib.Path('unexpected.txt').write_text('oops')\n")
        _, res = self._run([{"name": "a", "files": ["api/x.py"]},
                            {"name": "b", "files": ["docs/d.md"], "after": ["a"]}])
        self.assertEqual(res["summary"], {"failed": 1, "blocked": 1})
        self.assertFalse(res.get("msps"))

    def test_worker_must_leave_changes_unstaged(self):
        with open(self.worker, "a") as w:
            w.write("import subprocess\nsubprocess.run(['git','add','api/x.py'],check=True)\n")
        _, res = self._run([{"name": "a", "files": ["api/x.py"]}])
        self.assertEqual(res["summary"], {"failed": 1})
        self.assertIn("staged", res["dispatched"][0]["reason"])

    def test_partial_recon_never_dispatches(self):
        with open(os.path.join(self.repo, "asks.txt"), "w") as f:
            f.write("a\nb\n")
        for failure in ("sys.exit(1)", "print('{}')", "leaf['after']=['unknown']"):
            with open(self.worker, "w") as w:
                w.write("import os,json,sys\nname=os.environ['FANOUT_ASK']\n"
                        "leaf=dict(name=name, files=[name+'.py'])\n"
                        "if name=='b': " + failure + "\nprint(json.dumps(dict(items=[leaf])))\n")
            r = subprocess.run([sys.executable, fp.__file__, "--asks", "asks.txt",
                                "--recon-exec", shlex.join([sys.executable, self.worker]),
                                "--exec", "touch dispatched", "--no-branches", "--no-trajectories"],
                               cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertFalse(os.path.exists(os.path.join(self.repo, "dispatched")))

    def test_each_msp_gets_its_own_branch_and_worktree(self):
        items = [{"name": "a", "files": ["api/x.py"], "task": "t"},
                 {"name": "b", "files": ["web/y.tsx"], "task": "t"}]
        _, res = self._run(items)
        branches = self._g(["branch", "--list", "fanout/*"]).stdout
        self.assertIn("fanout/a", branches)
        self.assertIn("fanout/b", branches)
        self.assertEqual(len(res["msps"]), 2)
        for m in res["msps"]:
            self.assertEqual(m["status"], "review-required")
            self.assertEqual(self._g(["rev-parse", m["branch"]]).stdout,
                             self._g(["rev-parse", "main"]).stdout)
            self.assertTrue(self._g(["-C", m["path"], "status", "--porcelain"]).stdout)

    def test_clusters_of_one_msp_share_that_msps_tree(self):
        items = [{"name": "a", "files": ["api/x.py"], "task": "t"},
                 {"name": "b", "files": ["docs/d.md"], "task": "t", "msp": "bundle"},
                 {"name": "c", "files": ["api/x.py"], "task": "t", "msp": "bundle"}]
        pl, res = self._run(items)
        self.assertEqual(len(pl["msps"]), 1)          # `msp` field fused them
        self.assertEqual(len(res["msps"]), 1)         # one branch, one PR
        self.assertGreater(len(pl["clusters"]), 1)    # separate workers, one writer at a time

    def test_a_failed_cluster_prevents_the_review_handoff(self):
        items = [{"name": "a", "files": ["api/x.py"], "task": "t"},
                 {"name": "b", "files": ["web/y.tsx"], "task": "t"}]
        pl = fp.plan(items, None, [], trajectories=[])
        res = fp.run_plan(pl, items, "false", cwd=self.repo, push_remote=None)
        self.assertEqual(res.get("msps", []), [])     # nothing committed
        self.assertEqual(res["summary"].get("failed"), 2)

    def test_cross_msp_consumer_waits_for_integration(self):
        items = [{"name": "producer", "files": ["api/x.py"]},
                 {"name": "consumer", "files": ["web/y.tsx"], "after": ["producer"]}]
        _, res = self._run(items)
        self.assertEqual(res["summary"], {"ok": 1, "blocked": 1})
        self.assertEqual(res["msps"][0]["msp"], "producer")

    def test_rerun_reuses_an_existing_branch(self):
        """A clean branch at the base commit can be reused after removing its worktree."""
        self._g(["branch", "fanout/a"])
        trees = fp.prepare_worktrees([["a"]], "main",
                                     os.path.join(self.repo, ".fanout", "t"),
                                     repo=self.repo)
        self.assertTrue(os.path.isdir(trees[0]["path"]))
        self.assertEqual(trees[0]["branch"], "fanout/a")

    def test_dirty_or_unavailable_worktree_cannot_fall_back_to_shared(self):
        items = [{"name": "a", "files": ["api/x.py"]}]
        self._run(items)
        with self.assertRaises(RuntimeError):
            self._run(items)
        with self.assertRaises(RuntimeError):
            self._run(items, base="missing-ref")

    def test_labels_that_slug_alike_get_separate_worktrees(self):
        """`api/users` and `api-users` both slug to `api-users`. Sharing one
        tree would put two MSPs on one branch editing each other's files."""
        trees = fp.prepare_worktrees([["api/users"], ["api-users"]], "main",
                                     os.path.join(self.repo, ".fanout", "s"),
                                     repo=self.repo)
        self.assertEqual(len({v["path"] for v in trees.values()}), 2)

    def test_no_branches_escape_hatch_uses_one_tree(self):
        items = [{"name": "a", "files": ["api/x.py"], "task": "t"}]
        _, res = self._run(items, branches=False)
        self.assertNotIn("msps", res)
        self.assertEqual(self._g(["branch", "--list", "fanout/*"]).stdout.strip(), "")

    def test_declared_msp_can_only_merge_never_split(self):
        """Two leaves sharing a file stay one MSP even when recon labels them
        differently - a wrong label must not be able to break merge safety."""
        items = [{"name": "a", "files": ["api/x.py"], "msp": "one"},
                 {"name": "b", "files": ["api/x.py"], "msp": "two"}]
        self.assertEqual(len(fp.msp_items(items)), 1)


class TierRouting(unittest.TestCase):
    """Tiering saves nothing unless the SPAWN COMMAND routes on it."""

    def _items(self):
        return [{"name": "risky", "files": ["api/auth/x.py"], "task": "t"},
                {"name": "trivial", "files": ["web/copy.ts"], "task": "t"}]

    def test_model_placeholder_resolves_per_cluster(self):
        items = self._items()
        pl = fp.plan(items, None, ["auth"], trajectories=[])
        res = fp.run_plan(pl, items, "agent --model {model} -p {prompt}",
                          dry_run=True, branches=False,
                          tier_models={"top": "opus", "cheap": "sonnet"})
        got = {r["cluster"]: r["argv"][r["argv"].index("--model") + 1]
               for r in res["dispatched"]}
        self.assertEqual(got["risky"], "opus")
        self.assertEqual(got["trivial"], "sonnet")

    def test_tier_placeholder_is_populated_not_blank(self):
        items = self._items()
        pl = fp.plan(items, None, ["auth"], trajectories=[])
        res = fp.run_plan(pl, items, "agent --tier {tier} -p {prompt}",
                          dry_run=True, branches=False)
        tiers = {r["cluster"]: r["argv"][r["argv"].index("--tier") + 1]
                 for r in res["dispatched"]}
        self.assertEqual(tiers["risky"], "top")
        self.assertEqual(tiers["trivial"], "cheap")

    def test_unmapped_tier_leaves_the_model_empty_rather_than_guessing(self):
        items = self._items()
        pl = fp.plan(items, None, ["auth"], trajectories=[])
        res = fp.run_plan(pl, items, "agent --model {model}", dry_run=True,
                          branches=False, tier_models={"top": "opus"})
        blank = [r for r in res["dispatched"] if r["cluster"] == "trivial"]
        self.assertEqual(blank[0]["argv"][-1], "")


class BriefParity(unittest.TestCase):
    """Every dispatch path must send the SAME brief. If they can differ, the
    hand-dispatched agents are the ones told less, and nobody finds out."""

    ITEMS = [{"name": "A", "files": ["f1.py"], "task": "do A"},
             {"name": "B", "files": ["f1.py", "f2.py"], "task": "do B"},
             {"name": "C", "files": ["f2.py"], "task": "do C"}]

    def test_clusters_carry_their_own_walk_order(self):
        pl = fp.plan(self.ITEMS, None, [], trajectories=[])
        self.assertEqual(pl["clusters"], [["B", "A", "C"]])   # hub first

    def test_exec_matches_the_brief_with_and_without_briefs_emitted(self):
        with_b = fp.plan(self.ITEMS, None, [], trajectories=[])
        without = fp.plan(self.ITEMS, None, [], trajectories=[], briefs=False)
        a = fp.run_plan(with_b, self.ITEMS, "x {prompt}", dry_run=True,
                        branches=False)["dispatched"][0]["argv"][-1]
        b = fp.run_plan(without, self.ITEMS, "x {prompt}", dry_run=True,
                        branches=False)["dispatched"][0]["argv"][-1]
        self.assertEqual(a, with_b["cluster_briefs"][0]["prompt"])
        self.assertEqual(a, b)

    def test_leaf_order_survives_into_the_prompt(self):
        pl = fp.plan(self.ITEMS, None, [], trajectories=[])
        prompt = pl["cluster_briefs"][0]["prompt"]
        self.assertLess(prompt.index('"B"'), prompt.index('"A"'))


class ReconOutputIsUntrusted(unittest.TestCase):
    """Recon is an LLM running one worker per ask. Its output is a guess, and
    the planner must survive a bad one without losing the whole batch."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _worker(self, body):
        path = os.path.join(self.tmp, "s.py")
        open(path, "w").write(body)
        return "%s %s {prompt}" % (shlex.quote(sys.executable), shlex.quote(path))

    def test_an_invented_after_drops_the_edge_not_the_batch(self):
        """Workers cannot see each other's leaf names, so a cross-ask `after`
        is a guess. Raising on it would cost every PR in the run."""
        tpl = self._worker(
            "import json\nprint(json.dumps({'items':[{'name':'x','task':'t',"
            "'files':['a.py'],'after':['ghost']}]}))\n")
        items, report = fp.run_recon(["do a thing"], tpl)
        self.assertEqual(items[0]["after"], [])
        self.assertTrue(any("dropped_after" in r for r in report))
        fp.plan(items, None, [], trajectories=[])   # and the plan still builds

    def test_an_item_with_no_predicted_files_is_named(self):
        """No files means it collides with nothing, so it looks safely parallel
        with everything - which is also what a recon failure looks like."""
        pl = fp.plan([{"name": "a", "files": [], "task": "t"},
                      {"name": "b", "files": ["y.py"], "task": "t"}],
                     None, [], trajectories=[])
        self.assertEqual(pl["unpredicted"], ["a"])

    def test_duplicate_names_are_rejected(self):
        with self.assertRaises(ValueError):
            fp.plan([{"name": "a", "files": ["x.py"]},
                     {"name": "a", "files": ["y.py"]}], None, [], trajectories=[])

    def test_a_cycle_is_refused_rather_than_planned(self):
        with self.assertRaises(ValueError):
            fp.plan([{"name": "a", "files": ["x.py"], "after": ["b"]},
                     {"name": "b", "files": ["y.py"], "after": ["a"]}],
                    None, [], trajectories=[])


class ReconcileRunsAutomatically(unittest.TestCase):
    """The prediction check has to happen without being asked, or the promise
    that you are told when recon was wrong only holds for someone who already
    suspected it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.worker = os.path.join(self.tmp, "w.py")
        open(self.worker, "w").write(
            "import os, json\n"
            "c = os.environ['FANOUT_CLUSTER']\n"
            "mine = [f for f in os.environ.get('FANOUT_FILES','').split(',') if f]\n"
            "touched = mine + (['b/f.py'] if c == 'one' else [])\n"
            "print(json.dumps({'item': c, 'status':'ok',"
            " 'files_changed': touched, 'notes':'d'}))\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_run_reports_reconcile_without_being_asked(self):
        items = [{"name": "one", "files": ["a/f.py"], "task": "t"},
                 {"name": "two", "files": ["b/f.py"], "task": "t"}]
        pl = fp.plan(items, None, [], trajectories=[])
        res = fp.run_plan(pl, items, "%s %s" % (sys.executable, self.worker),
                          run_dir=os.path.join(self.tmp, "rd"), branches=False,
                          push_remote=None)
        rc = res["reconcile"]
        self.assertFalse(rc["clean"])
        self.assertEqual(rc["collisions"], 1)
        hit = [f for f in rc["findings"] if f["severity"] == "collision"][0]
        self.assertEqual((hit["item"], hit["file"]), ("one", "b/f.py"))


TYPES = "packages/contract/src/types.ts"
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


class SharedFilesPlanning(unittest.TestCase):
    """`--shared-files`: files many features append to, in disjoint regions. An
    overlap that is ONLY on those must not fuse two features into one PR - the
    edits merge with a trivial keep-both - while any other overlap fuses as ever."""

    SHARED = ["types.ts"]

    def two(self, extra_a=(), extra_b=()):
        return [{"name": "a", "files": ["feat/a.ts", TYPES, *extra_a]},
                {"name": "b", "files": ["feat/b.ts", TYPES, *extra_b]}]

    def test_overlap_only_on_a_shared_file_does_not_fuse(self):
        items = self.two()
        self.assertEqual([sorted(g) for g in fp.msp_items(items)], [["a", "b"]])  # today
        out = fp.plan(items, None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual(sorted(sorted(g) for g in out["msps"]), [["a"], ["b"]])
        self.assertEqual(sorted(sorted(c) for c in out["clusters"]), [["a"], ["b"]])
        self.assertEqual(out["cluster_after"], {})   # no serialize edge either
        self.assertEqual(len(out["cluster_briefs"]), 2)

    def test_the_pair_is_flagged_for_a_verdict_and_defaults_parallel(self):
        out = fp.plan(self.two(), None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual(out["coupling_review"], [
            {"pair": ["a", "b"], "signals": ["shared-file:" + TYPES],
             "default": "parallel"}])

    def test_one_signal_per_shared_file_they_share(self):
        extra = ("docs/API.md",)
        out = fp.plan(self.two(extra, extra), None, [], trajectories=[],
                      shared_files=["types.ts", "API.md"])
        self.assertEqual(out["coupling_review"][0]["signals"],
                         ["shared-file:docs/API.md", "shared-file:" + TYPES])

    def test_another_signal_that_says_serialize_still_wins(self):
        items = [{"name": "a", "files": ["app/billing/a.py", TYPES]},
                 {"name": "b", "files": ["app/billing/b.py", TYPES]}]
        out = fp.plan(items, None, ["billing"], trajectories=[],
                      shared_files=self.SHARED)
        (entry,) = out["coupling_review"]
        self.assertEqual(entry["signals"],
                         ["shared-risk-marker:billing", "shared-file:" + TYPES])
        self.assertEqual(entry["default"], "serialize")

    def test_overlap_on_a_non_shared_file_still_fuses(self):
        items = self.two(("lib/x.ts",), ("lib/x.ts",))
        out = fp.plan(items, None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual([sorted(g) for g in out["msps"]], [["a", "b"]])
        self.assertEqual([sorted(c) for c in out["clusters"]], [["a", "b"]])
        self.assertEqual(out["coupling_review"], [])   # co-clustered: no verdict due

    def test_a_shared_file_does_not_unfuse_a_pair_another_file_fuses(self):
        """Three leaves: a-b share a real file, b-c only a shared one."""
        items = [{"name": "a", "files": ["lib/x.ts"]},
                 {"name": "b", "files": ["lib/x.ts", TYPES]},
                 {"name": "c", "files": [TYPES]}]
        out = fp.plan(items, None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual(sorted(sorted(g) for g in out["msps"]), [["a", "b"], ["c"]])

    def test_contract_group_and_after_are_unchanged(self):
        items = [{"name": "svc", "files": ["s.py", TYPES], "contract_group": "g"},
                 {"name": "view", "files": ["v.py"], "contract_group": "g"},
                 {"name": "late", "files": ["l.py", TYPES], "after": ["svc"]}]
        out = fp.plan(items, None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual(sorted(sorted(g) for g in out["msps"]),
                         [["late"], ["svc", "view"]])
        self.assertEqual(sorted(sorted(c) for c in out["clusters"]),
                         [["late"], ["svc", "view"]])
        cid = {n: i for i, c in enumerate(out["clusters"]) for n in c}
        self.assertEqual(out["cluster_after"], {cid["late"]: [cid["svc"]]})

    def test_leaves_of_one_msp_still_share_one_cluster_on_a_shared_file(self):
        """A declared `msp` puts leaves in ONE worktree. Two agents editing one
        file in one tree at once is a race no merge will ever reconcile, so the
        relaxation applies BETWEEN MSPs only."""
        items = [{"name": "a", "files": ["a.ts", TYPES], "msp": "feature"},
                 {"name": "b", "files": ["b.ts", TYPES], "msp": "feature"}]
        out = fp.plan(items, None, [], trajectories=[], shared_files=self.SHARED)
        self.assertEqual([sorted(g) for g in out["msps"]], [["a", "b"]])
        self.assertEqual([sorted(c) for c in out["clusters"]], [["a", "b"]])

    def test_entries_match_by_equality_suffix_or_glob(self):
        m = fp.shared_file_matcher(["API.md", "lib/api/memory.ts", "docs/*.md",
                                    "packages/*/src/types.ts"])
        self.assertTrue(m("API.md"))                       # equal
        self.assertTrue(m("apps/web/API.md"))              # ends with "/" + entry
        self.assertTrue(m("apps/web/lib/api/memory.ts"))   # multi-segment suffix
        self.assertTrue(m("docs/guide.md"))                # glob
        self.assertTrue(m("packages/contract/src/types.ts"))   # glob, mid-path star
        self.assertFalse(m("MY_API.md"))                   # not on a "/" boundary
        self.assertFalse(m("lib/api/memory.tsx"))
        self.assertFalse(m("other/guide.md"))
        self.assertFalse(m("packages/contract/src/other.ts"))

    def test_a_path_with_glob_characters_matches_literally(self):
        """Next.js route segments are `[claimId]` and `(internal)`; the glob
        reading of those must not stop the literal path matching itself."""
        route = "app/(internal)/crm/[claimId]/ClaimDetailView.tsx"
        m = fp.shared_file_matcher([route])
        self.assertTrue(m(route))
        self.assertTrue(m("apps/web/" + route))

    def test_no_entries_means_nothing_is_shared(self):
        for empty in (None, [], ["", "  "]):
            self.assertFalse(fp.shared_file_matcher(empty)("anything.ts"))

    def test_a_planned_run_echoes_the_entries_and_a_plain_one_does_not(self):
        on = fp.plan(self.two(), None, [], trajectories=[], shared_files=[" types.ts "])
        self.assertEqual(on["shared_files"], ["types.ts"])
        off = fp.plan(self.two(), None, [], trajectories=[])
        self.assertNotIn("shared_files", off)
        self.assertNotIn("integration_order", off)


class IntegrationOrder(unittest.TestCase):
    """Parallel build, serial integration: for every shared file two or more MSPs
    edit, the order to merge them in. Each entry is an MSP index into `msps`."""

    API = "docs/API.md"

    def order(self, items, shared=("types.ts", "API.md"), **kw):
        out = fp.plan(items, None, [], trajectories=[], shared_files=list(shared), **kw)
        named = {f: ["+".join(sorted(out["msps"][i])) for i in idx]
                 for f, idx in out.get("integration_order", {}).items()}
        return out, named

    def test_each_shared_file_two_msps_edit_gets_an_ordered_list(self):
        items = [{"name": "a", "files": ["a.ts", TYPES, self.API], "cost": 3},
                 {"name": "b", "files": ["b.ts", TYPES]},
                 {"name": "c", "files": ["c.ts", self.API]},
                 {"name": "d", "files": ["d.ts", "docs/only-d.md"]}]
        out, named = self.order(items, shared=("types.ts", "API.md", "only-d.md"))
        self.assertEqual(named, {self.API: ["a", "c"], TYPES: ["a", "b"]})
        self.assertEqual(list(out["integration_order"]), sorted(out["integration_order"]))
        self.assertTrue(all(isinstance(i, int)
                            for v in out["integration_order"].values() for i in v))

    def test_a_shared_file_only_one_msp_edits_is_not_listed(self):
        items = [{"name": "a", "files": ["a.ts", TYPES]}, {"name": "b", "files": ["b.ts"]}]
        out, named = self.order(items)
        self.assertNotIn("integration_order", out)

    def test_two_leaves_of_one_msp_count_once(self):
        items = [{"name": "a1", "files": ["a1.ts", TYPES], "msp": "A"},
                 {"name": "a2", "files": ["a2.ts", "a1.ts"], "msp": "A"},
                 {"name": "b", "files": ["b.ts", TYPES]}]
        out, named = self.order(items)
        self.assertEqual(sorted(named[TYPES]), ["a1+a2", "b"])

    def test_dependency_order_comes_first(self):
        """The consumer is listed FIRST and is the bigger leaf, so both input
        order and size say consumer-first; the `after` edge says otherwise."""
        items = [{"name": "consumer", "files": ["c.ts", TYPES], "cost": 9,
                  "after": ["producer"]},
                 {"name": "producer", "files": ["p.ts", TYPES], "cost": 1}]
        out, named = self.order(items)
        self.assertEqual(named[TYPES], ["producer", "consumer"])

    def test_dependency_order_is_per_msp_not_per_leaf(self):
        """MSP A holds a big free leaf AND a leaf that waits on B, so A's own
        priority beats B's - yet A cannot integrate before the MSP it waits on."""
        items = [{"name": "a1", "files": ["a1.ts", TYPES], "cost": 100, "msp": "A"},
                 {"name": "a2", "files": ["a2.ts"], "msp": "A", "after": ["b1"]},
                 {"name": "b1", "files": ["b1.ts", TYPES], "cost": 1}]
        out, named = self.order(items)
        self.assertEqual(named[TYPES], ["b1", "a1+a2"])

    def test_then_the_critical_path_orders_independent_msps(self):
        items = [{"name": "short", "files": ["s.ts", TYPES], "cost": 1},
                 {"name": "long", "files": ["l.ts", TYPES], "cost": 5},
                 {"name": "chain-head", "files": ["h.ts", TYPES], "cost": 1},
                 {"name": "chain-tail", "files": ["t.ts"], "cost": 8,
                  "after": ["chain-head"]}]
        _, named = self.order(items)
        self.assertEqual(named[TYPES], ["chain-head", "long", "short"])

    def test_ties_fall_back_to_input_order_and_the_plan_is_repeatable(self):
        items = [{"name": n, "files": [n + ".ts", TYPES]} for n in "xyz"]
        out, named = self.order(items, shared=("types.ts",))
        self.assertEqual(named[TYPES], ["x", "y", "z"])
        again = fp.plan(items, None, [], trajectories=[], shared_files=["types.ts"])
        self.assertEqual(again["integration_order"], out["integration_order"])
        self.assertEqual(again["plan_id"], out["plan_id"])

    def test_a_cycle_between_msps_is_ordered_not_fatal(self):
        """Item-level `after` is acyclic, but each MSP can hold a producer of the
        other. That is a plan worth warning about, not one worth crashing on."""
        items = [{"name": "a1", "files": ["a1.ts", TYPES], "msp": "A", "after": ["b1"]},
                 {"name": "a2", "files": ["a2.ts"], "msp": "A"},
                 {"name": "b1", "files": ["b1.ts", TYPES], "msp": "B"},
                 {"name": "b2", "files": ["b2.ts"], "msp": "B", "after": ["a2"]}]
        _, named = self.order(items)
        self.assertEqual(sorted(named[TYPES]), ["a1+a2", "b1+b2"])

    def test_a_glob_entry_lists_every_concrete_file_it_matched(self):
        items = [{"name": "a", "files": ["docs/one.md", "docs/two.md"]},
                 {"name": "b", "files": ["docs/one.md"]},
                 {"name": "c", "files": ["docs/two.md"]}]
        _, named = self.order(items, shared=("docs/*.md",))
        self.assertEqual(named, {"docs/one.md": ["a", "b"], "docs/two.md": ["a", "c"]})

    def test_overlap_on_a_real_file_still_fuses_into_one_entry(self):
        items = [{"name": "a", "files": ["lib/x.ts", TYPES]},
                 {"name": "b", "files": ["lib/x.ts", TYPES]},
                 {"name": "c", "files": ["c.ts", TYPES]}]
        _, named = self.order(items)
        self.assertEqual(named[TYPES], ["a+b", "c"])

    def test_without_the_flag_there_is_no_order(self):
        items = [{"name": "a", "files": [TYPES]}, {"name": "b", "files": [TYPES]}]
        self.assertNotIn("integration_order", fp.plan(items, None, [], trajectories=[]))


class SharedFilesExec(unittest.TestCase):
    """`--exec` fails a run whose MSPs collide on a file recon did not predict.
    On a DECLARED shared file that overlap is expected: it is reported with the
    order to integrate in, and the run does not fail."""

    ITEMS = [{"name": "one", "files": ["a/f.py"], "task": "t"},
             {"name": "two", "files": ["b/f.py"], "task": "t"},
             {"name": "three", "files": ["c/f.py"], "task": "t"},
             {"name": "four", "files": ["d/f.py"], "task": "t"}]

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def worker(self, extra):
        """A fake worker that reports its own files plus `extra[cluster]`."""
        path = os.path.join(self.tmp, "w.py")
        with open(path, "w") as f:
            f.write("import os, json\n"
                    "extra = %r\n"
                    "c = os.environ['FANOUT_CLUSTER']\n"
                    "mine = [f for f in os.environ.get('FANOUT_FILES','').split(',') if f]\n"
                    "for f in mine + extra.get(c, []):\n"
                    "    os.makedirs(os.path.dirname(f),exist_ok=True)\n"
                    "    with open(f, 'a') as out: out.write(c)\n"
                    "print(json.dumps({'item': c, 'status': 'ok',"
                    " 'files_changed': mine + extra.get(c, []), 'notes': 'd'}))\n" % extra)
        return "%s %s" % (sys.executable, path)

    def run_it(self, extra, shared=None, items=None):
        items = items or self.ITEMS
        pl = fp.plan(items, None, [], trajectories=[], shared_files=shared)
        return fp.run_plan(pl, items, self.worker(extra), branches=False, cwd=self.tmp,
                           push_remote=None, run_dir=os.path.join(self.tmp, "rd"))

    def cli(self, extra, *flags, items=None):
        items_path = os.path.join(self.tmp, "items.json")
        with open(items_path, "w") as f:
            json.dump(items or self.ITEMS, f)
        return subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(fp.__file__), "fanout.py"),
             "--items", items_path, "--no-trajectories", "--no-branches",
             "--exec", self.worker(extra), "--run-dir", os.path.join(self.tmp, "rd")]
            + list(flags), capture_output=True, text=True, cwd=self.tmp)

    def test_without_the_flag_a_cross_msp_touch_is_a_collision(self):
        rc = self.run_it({"one": ["b/f.py"]})["reconcile"]
        self.assertFalse(rc["clean"])
        self.assertEqual(rc["collisions"], 1)
        self.assertNotIn("shared_overlaps", rc)

    def test_changed_items_cannot_widen_a_saved_brief(self):
        pl = fp.plan(self.ITEMS, None, [], trajectories=[])
        items = [dict(self.ITEMS[0], files=["z/f.py"]), *self.ITEMS[1:]]
        with self.assertRaisesRegex(ValueError, "edit"):
            fp.run_plan(pl, items, self.worker({}), cwd=self.tmp, branches=False)

    def test_saved_plan_rejects_changed_intent_before_launch(self):
        items = self.ITEMS[:2]
        for briefs in (False, True):
            saved = json.loads(json.dumps(fp.plan(items, None, [], briefs=briefs)))
            for change in ({"task": "replacement"}, {"acceptance": "new criterion"},
                           {"after": ["two"]}, {"complexity": "complex"},
                           {"file_notes": {"a/f.py": "new requirement"}}):
                with self.subTest(briefs=briefs, change=change):
                    updated = [dict(items[0], **change), items[1]]
                    with self.assertRaisesRegex(ValueError, "saved plan"):
                        fp.run_plan(saved, updated, "touch launched", branches=False,
                                    poll=0.001, cwd=self.tmp)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "launched")))

    def test_saved_plan_rejects_changed_brief_or_dependency(self):
        items = [self.ITEMS[0], dict(self.ITEMS[1], after=["one"])]
        for key in ("prompt", "cluster_after"):
            saved = json.loads(json.dumps(fp.plan(items, None, [])))
            if key == "prompt":
                saved["cluster_briefs"][0]["prompt"] = "old task"
            else:
                saved["cluster_after"] = {}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "saved plan"):
                fp.run_plan(saved, items, "touch launched", branches=False,
                            poll=0.001, cwd=self.tmp)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "launched")))

    def test_saved_plan_roundtrip_with_recon_and_double_digit_cluster_indexes(self):
        items = [{"name": str(i), "files": [str(i)], "task": "work",
                  "after": ["0"] if i else []} for i in range(12)]
        for briefs in (False, True):
            saved = json.loads(json.dumps(fp.plan(items, None, [], briefs=briefs)))
            saved["recon"] = [{"ask": "original request", "exit": 0}]
            res = fp.run_plan(saved, items, OK_WORKER, cwd=self.tmp, branches=False,
                              poll=0.001)
            self.assertEqual(res["summary"], {"ok": 12})

    def test_only_planned_shared_edits_are_allowed(self):
        planned = [dict(self.ITEMS[0], files=["a/f.py", "b/f.py"]), *self.ITEMS[1:]]
        self.assertEqual(self.run_it({}, ["b/f.py"], planned)["summary"], {"ok": 4})
        self.assertEqual(self.run_it({"one": ["b/f.py"]}, ["b/f.py"])["summary"],
                         {"ok": 3, "failed": 1})

    def test_a_collision_only_on_a_shared_file_is_an_expected_overlap(self):
        res = self.run_it({"one": ["b/f.py"]}, shared=["b/f.py"])
        rc = res["reconcile"]
        self.assertTrue(rc["clean"])
        self.assertEqual(rc["collisions"], 0)
        self.assertEqual(rc["shared_overlaps"], 1)
        (hit,) = rc["findings"]
        self.assertEqual((hit["item"], hit["file"], hit["severity"]),
                         ("one", "b/f.py", "shared-file"))
        self.assertEqual(hit["integration_order"], ["one", "two"])
        self.assertEqual(res["summary"], {"ok": 3, "failed": 1})

    def test_the_overlap_carries_the_plans_integration_order(self):
        """The MSP that touched the file without predicting it is ordered
        against the one that did, by the same rule the plan uses: the producer
        integrates first even though the consumer is listed first."""
        items = [{"name": "consumer", "files": ["b/f.py"], "task": "t",
                  "after": ["producer"]},
                 {"name": "producer", "files": ["a/f.py"], "task": "t"}]
        rc = self.run_it({"producer": ["b/f.py"]}, shared=["b/f.py"],
                         items=items)["reconcile"]
        (hit,) = rc["findings"]
        self.assertEqual((hit["msp"], hit["also_in_msps"]), ("producer", ["consumer"]))
        self.assertEqual(hit["integration_order"], ["producer", "consumer"])

    def test_a_collision_on_any_other_file_still_fails_beside_a_shared_one(self):
        rc = self.run_it({"one": ["b/f.py"], "three": ["d/f.py"]},
                         shared=["b/f.py"])["reconcile"]
        self.assertFalse(rc["clean"])
        self.assertEqual(rc["collisions"], 1)
        self.assertEqual(rc["shared_overlaps"], 1)
        sev = {f["file"]: f["severity"] for f in rc["findings"]}
        self.assertEqual(sev, {"b/f.py": "shared-file", "d/f.py": "collision"})

    def test_an_unpredicted_shared_file_nobody_else_edits_is_still_noise(self):
        rc = self.run_it({"one": ["a/new.py"]}, shared=["a/new.py"])["reconcile"]
        self.assertEqual([f["severity"] for f in rc["findings"]], ["noise"])
        self.assertNotIn("shared_overlaps", rc)

    def test_a_saved_plan_remembers_its_shared_files(self):
        """--plan-file executes a plan computed earlier, possibly by someone who
        no longer has the flag to hand."""
        pl = fp.plan(self.ITEMS, None, [], trajectories=[], shared_files=["b/f.py"])
        saved = json.loads(json.dumps(pl))
        res = fp.run_plan(saved, self.ITEMS, self.worker({"one": ["b/f.py"]}),
                          branches=False, push_remote=None, cwd=self.tmp,
                          run_dir=os.path.join(self.tmp, "rd"))
        self.assertEqual(res["reconcile"]["collisions"], 0)
        self.assertEqual(res["reconcile"]["shared_overlaps"], 1)

    def test_cli_rejects_unplanned_edits_even_in_shared_files(self):
        touch_shared = {"one": ["b/f.py"]}
        self.assertEqual(self.cli(touch_shared).returncode, 1)               # today
        unplanned = self.cli(touch_shared, "--shared-files", "f.py,b/f.py")
        self.assertEqual(unplanned.returncode, 1)
        out = json.loads(unplanned.stdout)
        self.assertEqual(out["reconcile"]["shared_overlaps"], 1)
        self.assertEqual(out["reconcile"]["findings"][0]["integration_order"],
                         ["one", "two"])
        bad = self.cli({"one": ["b/f.py"], "three": ["d/f.py"]},
                       "--shared-files", "b/f.py")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(json.loads(bad.stdout)["reconcile"]["collisions"], 1)

    def test_a_dry_run_has_nothing_to_reconcile_and_does_not_fail(self):
        pl = fp.plan(self.ITEMS, None, [], trajectories=[], shared_files=["b/f.py"])
        res = fp.run_plan(pl, self.ITEMS, "true {prompt}", dry_run=True)
        self.assertEqual(res["summary"]["dry-run"], 4)
        self.assertNotIn("reconcile", res)


class SharedFileCandidates(unittest.TestCase):
    """Advice, never applied: which undeclared files, declared shared one after
    another, would split the batch into more MSPs. The walk is CUMULATIVE because
    a real batch is fused by several such files at once, and no one of them alone
    splits anything."""

    def plan(self, items, shared=None):
        return fp.plan(items, None, [], trajectories=[], shared_files=shared)

    def three(self, *files):
        return [{"name": n, "files": [n + ".ts", *files]} for n in "abc"]

    def test_two_files_that_each_fuse_the_same_three_items(self):
        items = self.three("reg.ts", "doc.md")
        for f in ("reg.ts", "doc.md"):   # neither alone splits anything
            self.assertEqual(len(fp.msp_items(items, [f])), 1)
        out = self.plan(items)
        self.assertEqual(out["shared_file_candidates"], {"msps_now": 1, "files": [
            {"file": "doc.md", "items": 3, "msps_after": 1},
            {"file": "reg.ts", "items": 3, "msps_after": 3}]})
        self.assertEqual([sorted(g) for g in out["msps"]], [["a", "b", "c"]])  # advice only
        self.assertEqual([sorted(c) for c in out["clusters"]], [["a", "b", "c"]])

    def test_a_file_only_two_items_predict_is_never_walked(self):
        pair = [{"name": "x", "files": ["x.ts", "pair.ts"]},
                {"name": "y", "files": ["y.ts", "pair.ts"]}]
        self.assertNotIn("shared_file_candidates", self.plan(pair))
        out = self.plan(self.three("reg.ts") + pair)
        self.assertEqual(out["shared_file_candidates"], {"msps_now": 2, "files": [
            {"file": "reg.ts", "items": 3, "msps_after": 4}]})

    def test_a_declared_file_is_never_walked(self):
        items = self.three("reg.ts", "doc.md")
        out = self.plan(items, shared=["doc.md"])
        self.assertEqual(out["shared_file_candidates"], {"msps_now": 1, "files": [
            {"file": "reg.ts", "items": 3, "msps_after": 3}]})
        self.assertNotIn("shared_file_candidates",
                         self.plan(items, shared=["doc.md", "reg.ts"]))

    def test_a_walk_where_no_step_raises_the_count_emits_no_key(self):
        chained = [{"name": "a", "files": ["reg.ts", "ab.py"]},
                   {"name": "b", "files": ["reg.ts", "ab.py", "bc.py"]},
                   {"name": "c", "files": ["reg.ts", "bc.py"]}]
        grouped = [dict(it, contract_group="g") for it in self.three("reg.ts")]
        for items in (chained, grouped):
            out = self.plan(items)
            self.assertNotIn("shared_file_candidates", out)
            self.assertEqual(len(out["msps"]), 1)

    def test_the_prefix_stops_at_the_last_raising_step(self):
        def group(names, f, **kw):
            return [dict({"name": n, "files": [n + ".py", f]}, **kw) for n in names]
        items = (group("pqrs", "x.reg")                        # 4 items: walked first
                 + group("abc", "a.reg")
                 + group("ghi", "m.reg", contract_group="g")   # fused anyway: no raise
                 + group("def", "q.reg")
                 + group("uvw", "z.reg", contract_group="h"))  # trailing, no raise
        out = self.plan(items)
        self.assertEqual(out["shared_file_candidates"], {"msps_now": 5, "files": [
            {"file": "x.reg", "items": 4, "msps_after": 8},
            {"file": "a.reg", "items": 3, "msps_after": 10},
            {"file": "m.reg", "items": 3, "msps_after": 10},
            {"file": "q.reg", "items": 3, "msps_after": 12}]})

    def test_the_prefix_is_capped_at_twenty(self):
        items = [{"name": "%s-%02d" % (n, k), "files": ["%s-%02d.py" % (n, k),
                                                       "f%02d.ts" % k]}
                 for k in range(21) for n in "abc"]
        files = self.plan(items)["shared_file_candidates"]["files"]
        self.assertEqual(len(files), 20)
        self.assertEqual([e["file"] for e in files], ["f%02d.ts" % k for k in range(20)])
        self.assertEqual(files[-1]["msps_after"], 21 + 2 * 20)


class NoSharedFilesIsUnchanged(unittest.TestCase):
    """Without the flag the plan is what it was before the feature existed. The
    golden file was produced by the pre-feature planner (origin/main at 8de9992).
    Its input has three leaves on `pkg/types.ts`, so the plan has since gained ONE
    advisory key, `shared_file_candidates` (and so a new plan_id); every other byte
    is still the golden one."""

    CANDIDATES = {"msps_now": 9, "files": [
        {"file": "pkg/types.ts", "items": 3, "msps_after": 11}]}

    def unchanged_but_for_candidates(self, got):
        self.assertEqual(got.pop("shared_file_candidates"), self.CANDIDATES)
        self.assertNotEqual(got.pop("plan_id"), self.golden["plan"]["plan_id"])
        want = dict(self.golden["plan"])
        want.pop("plan_id")
        self.assertEqual(json.dumps(got, indent=2), json.dumps(want, indent=2))

    def setUp(self):
        with open(os.path.join(FIXTURES, "plan_without_shared_files.json"),
                  encoding="utf-8") as f:
            self.golden = json.load(f)
        self.tmp = tempfile.mkdtemp()
        self.graph = os.path.join(self.tmp, "graph.json")
        with open(self.graph, "w", encoding="utf-8") as f:
            json.dump(self.golden["graph"], f)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def plan(self, **kw):
        return fp.plan(self.golden["items"], self.graph,
                       self.golden["risk_markers"], trajectories=[], **kw)

    def test_plan_is_the_pre_feature_plan_plus_only_the_candidates(self):
        for kw in ({}, {"shared_files": None}, {"shared_files": []}):
            self.unchanged_but_for_candidates(self.plan(**kw))

    def test_cli_output_is_the_pre_feature_plan_plus_only_the_candidates(self):
        items = os.path.join(self.tmp, "items.json")
        with open(items, "w", encoding="utf-8") as f:
            json.dump(self.golden["items"], f)
        proc = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(fp.__file__), "fanout.py"),
             "--items", items, "--graph", self.graph, "--no-trajectories",
             "--risk-markers", ",".join(self.golden["risk_markers"])],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = json.loads(proc.stdout)
        self.assertEqual(proc.stdout, json.dumps(got, indent=2) + "\n")
        self.unchanged_but_for_candidates(got)

    def test_a_flag_that_matches_nothing_changes_only_its_own_echo(self):
        got = json.loads(json.dumps(self.plan(shared_files=["no-such-file.ts"])))
        self.assertEqual(got.pop("shared_files"), ["no-such-file.ts"])
        self.unchanged_but_for_candidates(got)


if __name__ == "__main__":
    unittest.main()
