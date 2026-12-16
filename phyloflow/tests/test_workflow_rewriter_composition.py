import ast
import json
from configparser import ConfigParser
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from phyloflow_ai.builder.workflow_rewriter import (
    CompositionProfile,
    CompositionProfileRegistry,
    DynamicCompositionPlanner,
    ExistingWorkflowSmokeRunner,
    ExistingWorkflowRewriter,
    ProjectIndex,
    ScientificInterfaceGapError,
    ScientificInterfaceIndex,
    SmokePlan,
    ToolCatalog,
    ArtifactCompositionPlanner,
    TransformationSynthesizer,
    runtime_adapter_for,
)
from phyloflow_ai.builder.workflow_rewriter.composition import (
    validate_prompt_for_profile,
)
from phyloflow_ai.builder.workflow_rewriter.source_header import compact_source_header
from phyloflow_ai.builder.workflow_rewriter.execution_plan import (
    attach_execution_plan, build_execution_plan, task_edges,
)
from phyloflow_ai.builder.workflow_rewriter.local_decorators import restore_local_decorators
from phyloflow_ai.builder.workflow_rewriter.parsl_orchestration import (
    render_scientific_branch, render_workflow,
)


class CompositionProfileTests(unittest.TestCase):
    def test_runtime_adapter_uses_the_parsl_file_module_in_generated_apps(self):
        source = (
            "def prepare():\n"
            "    from parsl.data_provider.file import File\n"
            "    return File('result')\n"
        )
        result = runtime_adapter_for("phyloflow-docker").normalize("apps.py", source)
        self.assertEqual(result.content, source.replace(".file import", ".files import"))
        self.assertEqual(result.transformations[0].rule, "parsl_file_module")

    def test_runtime_quotes_return_annotation_for_later_local_class(self):
        source = (
            "class Factory:\n"
            "    def build(self) -> BioConfig:\n"
            "        return BioConfig()\n\n"
            "class BioConfig:\n"
            "    pass\n"
        )
        result = runtime_adapter_for("phyloflow-docker").normalize("bioconfig.py", source)
        self.assertIn("-> 'BioConfig'", result.content)
        scope = {}
        exec(compile(result.content, "bioconfig.py", "exec"), scope)
        self.assertIsInstance(scope["Factory"]().build(), scope["BioConfig"])

    def test_restore_local_decorator_moves_definition_before_use(self):
        decorator = "class wrapper:\n    def __new__(cls, fn):\n        return fn\n"
        caller = "@wrapper\nclass Loader:\n    pass\n"
        restored = restore_local_decorators(
            caller + "\n" + decorator, decorator + "\n" + caller,
            {"Loader": ["wrapper"]},
        )
        self.assertEqual(restored.count("class wrapper:"), 1)
        self.assertLess(restored.index("class wrapper:"), restored.index("@wrapper"))
        exec(compile(restored, "loader.py", "exec"), {})

    def test_rewriter_retains_and_restores_source_local_decorator(self):
        decorator = "class wrapper:\n    def __new__(cls, fn):\n        return fn\n\n"
        generated = "@wrapper\nclass Loader:\n    pass\n"
        original = decorator + generated
        value = {
            "id": "local_decorator", "display_name": "Local decorator",
            "steps": [], "required_roles": [], "output_paths": ["loader.py"],
            "file_contracts": {"loader.py": {
                "required_functions": ["Loader"],
                "forbidden_functions": ["wrapper"],
            }},
        }
        index = ProjectIndex(root=Path("."), files=(
            ProjectIndex._inspect("loader.py", original, len(original)),
        ), skipped=())
        DynamicCompositionPlanner._retain_local_decorator_dependencies(value, index)
        profile = CompositionProfile.from_dict(value)
        contract = profile.file_contracts["loader.py"]
        self.assertEqual(contract["required_functions"], ["Loader", "wrapper"])
        self.assertEqual(contract["forbidden_functions"], [])
        with self.assertRaisesRegex(ValueError, "missing composition definitions.*wrapper"):
            ExistingWorkflowRewriter._validate_content("loader.py", generated, profile)
        with self.assertRaisesRegex(ValueError, "define local decorators before Loader.*wrapper"):
            ExistingWorkflowRewriter._validate_content("loader.py", generated + decorator, profile)
        with tempfile.TemporaryDirectory() as folder:
            rewriter = ExistingWorkflowRewriter(workspace=folder, llm_generate=None)
            prepared = rewriter._normalize_for_composition(
                "loader.py", generated, profile, Path(folder), sources={"loader.py": original},
            )
        self.assertEqual(prepared, original)
        ExistingWorkflowRewriter._validate_content("loader.py", prepared, profile)
        exec(compile(prepared, "loader.py", "exec"), {})

    def test_source_orchestration_prefers_a_valid_plan_and_keeps_legacy_fallback(self):
        profile = CompositionProfile.from_dict({
            "id": "plan_rollout", "display_name": "Plan rollout",
            "steps": [], "required_roles": [], "output_paths": ["main.py"],
            "project_contract": {"execution_plan": {"schema_version": 1}},
            "file_contracts": {"main.py": {"required_functions": ["main"]}},
        })
        legacy = "def main(): return 'legacy'\n"

        class CandidateRewriter(ExistingWorkflowRewriter):
            candidate = "def main(): return 'planned'\n"

            @classmethod
            def _compose_source_orchestration(
                cls, relative, sources, composition, *, use_execution_plan=False,
            ):
                return cls.candidate if use_execution_plan else legacy

        provenance = {}
        self.assertEqual(CandidateRewriter._select_source_orchestration(
            "main.py", {}, profile, provenance=provenance
        ), CandidateRewriter.candidate)
        self.assertEqual(provenance["renderer"], "execution_plan_with_source_dispatch")
        CandidateRewriter.candidate = "def wrong(): pass\n"
        self.assertEqual(CandidateRewriter._select_source_orchestration(
            "main.py", {}, profile, provenance=provenance
        ), legacy)
        self.assertEqual(provenance["renderer"], "mrbayes_source_orchestration")

    def test_renderer_pairwise_file_arguments_for_configuration_sweep(self):
        catalog = ToolCatalog()
        contract = catalog.resolve("PhyloNet")
        tasks = [
            {**task, "implementation": {"file": "apps.py", "symbol": task["id"]}}
            for task in contract["execution_tasks"]
        ]
        tasks[1].pop("parsl_throttle")
        plan = build_execution_plan(tasks, {"gene_tree_collection": {"kind": "file"}})
        paths_and_inputs = []

        def prepare(_basedir, _config, hmax, inputs):
            return f"prepared-{hmax}"

        def phylonet(_basedir, _config, input_file, inputs):
            paths_and_inputs.append((Path(input_file).name, inputs))
            return input_file

        namespace = {
            "os": os, "wait_for_all": lambda _: None,
            "apps": SimpleNamespace(setup_phylonet_data=prepare, phylonet=phylonet),
        }
        exec(render_scientific_branch("run", plan), namespace)
        config = SimpleNamespace(
            phylonet_hmax=["0", "2"], phylonet_input="phase.nex", phylonet_dir="phylonet"
        )
        namespace["run"](config, {"dir": "dataset", "tree_method": "RAXML"}, [])
        self.assertEqual(paths_and_inputs, [
            ("RAXML_0_phase.nex", ["prepared-0"]),
            ("RAXML_2_phase.nex", ["prepared-2"]),
        ])
        plan["tasks"][1]["foreach"] = {"config": "different_hmax"}
        with self.assertRaisesRegex(ValueError, "Same-item tasks"):
            render_scientific_branch("run", plan)

    def test_baseline_rendering_preserves_native_astral_bootstraps_and_snaq_inputs(self):
        profile = DynamicCompositionPlanner.bind_profile_execution(
            CompositionProfileRegistry().load()
        )
        plan = profile.project_contract["execution_plan"]
        self.assertEqual(plan["entrypoint"]["branch"], "raxml_snaq")
        tasks = {task["id"]: task for task in plan["tasks"]}
        self.assertEqual(set(tasks), {"raxml", "setup_tree_output", "astral", "snaq"})
        self.assertEqual(tasks["astral"]["inputs"]["bootstrap_trees"]["from"], {
            "task": "setup_tree_output", "output": "bootstraps",
        })
        self.assertEqual(
            tasks["astral"]["outputs"]["bootstrap_manifest"]["path"],
            "{config.astral_dir}/{config.raxml_dir}/BSlistfiles",
        )
        self.assertEqual(task_edges(plan), {
            ("raxml", "setup_tree_output"), ("setup_tree_output", "astral"),
            ("setup_tree_output", "snaq"), ("astral", "snaq"),
        })
        entrypoint = render_workflow(plan, "class CircularList:\n    pass\n")
        compile(entrypoint, "parsl_workflow.py", "exec")

    def test_execution_plan_resolves_ports_and_orders_tasks_without_parsl(self):
        upstream = {
            "id": "collect", "inputs": {},
            "outputs": {"csv": {"artifact": "measurements", "path": "values.csv"}},
        }
        consumer = {
            "id": "summarize", "inputs": {"values": {"artifact": "measurements"}},
            "outputs": {},
        }
        plan = build_execution_plan([consumer, upstream], {})
        self.assertEqual([task["id"] for task in plan["tasks"]], ["collect", "summarize"])
        self.assertEqual(
            plan["tasks"][1]["inputs"]["values"]["from"], {"task": "collect", "output": "csv"}
        )
        with self.assertRaisesRegex(ValueError, "has no producer"):
            build_execution_plan([consumer], {})
        with self.assertRaisesRegex(ValueError, "more than one producer"):
            build_execution_plan([upstream, {**upstream, "id": "also_collect"}], {})
        consumer = {**consumer, "outputs": {"summary": {"artifact": "totals", "path": "totals.txt"}}}
        upstream = {**upstream, "inputs": {"totals": {"artifact": "totals"}}}
        with self.assertRaisesRegex(ValueError, "cyclic"):
            build_execution_plan([upstream, consumer], {})

    def test_generated_legacy_header_is_compact_and_keeps_license_notice(self):
        source = (
            '# -*- coding: utf-8 -*-\n'
            '"""Example module.\n'
            'This module encapsulates all Parsl configuration stuff.\n'
            'GNU General Public License version 3 or any later version.\n'
            'This program is distributed in the hope that it will be useful.\n'
            '"""\n'
            'from __future__ import annotations\n'
            '# COPYRIGHT SECTION\n'
            '__author__ = "Example author"\n'
            '__copyright__ = "Copyright 2021 Example"\n'
            '__email__ = "unused@example.invalid"\n'
            '__version__ = "1.0"\n'
            'def version(): return __version__\n'
        )
        cleaned = compact_source_header(source)
        self.assertNotIn("COPYRIGHT SECTION", cleaned)
        self.assertNotIn("__copyright__", cleaned)
        self.assertNotIn("__email__", cleaned)
        self.assertIn("# Copyright 2021 Example", cleaned)
        self.assertIn("# SPDX-License-Identifier: GPL-3.0-or-later", cleaned)
        self.assertIn("def version(): return __version__", cleaned)
        self.assertEqual(cleaned, compact_source_header(cleaned))
        compile(cleaned, "example.py", "exec")
        ordinary_docstring = '"""Useful documentation."""\ndef f(): pass\n'
        self.assertEqual(compact_source_header(ordinary_docstring), ordinary_docstring)

    def test_native_tree_collections_bind_maxcut_and_both_snaq_inputs(self):
        from phyloflow_ai.builder.workflow_rewriter import quartet_binding

        root = Path(__file__).resolve().parents[2]
        index = ProjectIndex.build(
            root, priority_paths=("apps.py", "parsl_workflow.py"), max_files=2
        )
        for tool in ("RAxML", "IQ-TREE"):
            with self.subTest(tool=tool):
                steps = [
                    {"id": str(i), "tool": name, "role": "scientific"}
                    for i, name in enumerate((tool, "Quartet MaxCut", "SNaQ"))
                ]
                value = {
                    "id": "quartet_route", "display_name": "Quartet route",
                    "steps": steps, "required_roles": [],
                    "file_contracts": {"apps.py": {}, "parsl_workflow.py": {}},
                    "output_paths": ["apps.py", "parsl_workflow.py", "scripts/snaq.jl"],
                    "project_contract": {"artifact_dag": ArtifactCompositionPlanner().plan(steps)},
                    "workload_suffix": ToolCatalog().resolve(tool)["workload"]["value"] + "|MPL",
                }
                quartet_binding.bind_plan(value, index)
                attach_execution_plan(value, ToolCatalog())
                profile = CompositionProfile.from_dict(value)
                binding = profile.project_contract["quartet_binding"]
                source = quartet_binding.render_workflow(
                    (root / "parsl_workflow.py").read_text(encoding="utf-8"),
                    (root / "utils.py").read_text(encoding="utf-8"),
                    binding,
                )
                ExistingWorkflowRewriter._validate_content("parsl_workflow.py", source, profile)
                self.assertNotIn("apps.astral(", source)
                plan = profile.project_contract["execution_plan"]
                rendered = render_workflow(plan, (root / "utils.py").read_text(encoding="utf-8"))
                ExistingWorkflowRewriter._validate_content("parsl_workflow.py", rendered, profile)
                self.assertEqual(
                    plan["entrypoint"]["config_folders"],
                    [binding["collection_config"][0], "quartet_maxcut_dir", "snaq_dir"],
                )
                self.assertEqual(
                    rendered,
                    ExistingWorkflowRewriter._select_source_orchestration(
                        "parsl_workflow.py", {"utils.py": (root / "utils.py").read_text(encoding="utf-8")},
                        profile,
                    ),
                )
                self.assertNotIn("ret_ast", rendered)
                self.assertIn("finally:\n        dfk.cleanup()", rendered)
                snaq_call = next(
                    node for node in ast.walk(ast.parse(rendered))
                    if isinstance(node, ast.Call) and ast.unparse(node.func) == "apps.snaq"
                )
                inputs = next(keyword.value for keyword in snaq_call.keywords if keyword.arg == "inputs")
                self.assertEqual(len(inputs.elts), 2)
                for item in inputs.elts:
                    self.assertIsInstance(item, ast.Subscript)
                    self.assertEqual(item.value.attr, "outputs")
                with self.assertRaisesRegex(ValueError, "setup_qmc_output -> snaq"):
                    ExistingWorkflowRewriter._validate_content(
                        "parsl_workflow.py",
                        source.replace("[cf.outputs[0], initial.outputs[0]]", "[cf.outputs[0]]"),
                        profile,
                    )

    def test_loader_prunes_only_config_for_inactive_tools(self):
        source = (
            "class BioConfig:\n"
            "    mrbayes: str\n"
            "    mbsum: str\n"
            "    def __hash__(self): return hash((self.mrbayes, self.mbsum))\n"
            "class ConfigFactory:\n"
            "    def build_config(self):\n"
            "        cf = self.config\n"
            "        mrbayes = cf['MRBAYES']['MBExecutable']\n"
            "        mbsum = cf['MRBAYES'].get('MbSumExecutable') or cf['BUCKY']['MbSumExecutable']\n"
            "        return BioConfig(mrbayes=mrbayes, mbsum=mbsum)\n"
        )
        profile = CompositionProfile.from_dict({
            "id": "loader_scope", "display_name": "Loader scope",
            "steps": [], "required_roles": [], "output_paths": ["bioconfig.py"],
            "file_contracts": {"bioconfig.py": {"excluded_config_sections": ["BUCKY"]}},
        })
        with self.assertRaisesRegex(ValueError, "excluded.*BUCKY"):
            ExistingWorkflowRewriter._validate_content("bioconfig.py", source, profile)
        pruned = ExistingWorkflowRewriter._prune_unused_config_attributes(source, {"mbsum"})
        self.assertNotIn("mbsum", pruned)
        self.assertIn("cf['MRBAYES']['MBExecutable']", pruned)
        ExistingWorkflowRewriter._validate_content("bioconfig.py", pruned, profile)
        self.assertEqual(
            ExistingWorkflowRewriter._prune_unused_config_attributes(source, set()), source
        )

    def test_artifact_reader_receives_file_future_and_feeds_final_app(self):
        interface = {
            "function": "adapt", "caller": "main.py", "provider": "apps.py",
            "module": "apps", "producer_function": "produce",
            "consumer_function": "consume", "artifact_input_app": "prepare",
            "artifact_input_path_variable": "path",
            "artifact_transformations": [{"plugin_id": "conversion"}],
        }
        profile = CompositionProfile.from_dict({
            "id": "artifact_handoff", "display_name": "Artifact handoff",
            "steps": [], "required_roles": [],
            "role_default_sources": {"workflow_entrypoint": "main.py"},
            "output_paths": ["main.py", "apps.py"],
            "project_contract": {"generated_interfaces": [interface]},
        })
        workflow = (
            "def main():\n"
            "    producer = apps.produce()\n"
            "    adapter = apps.adapt(inputs=[producer], outputs=[file])\n"
            "    prepared = apps.prepare(inputs=[adapter])\n"
            "    return apps.consume(inputs=[prepared])\n"
        )
        normalized = ExistingWorkflowRewriter._normalize_artifact_handoffs(
            "main.py", workflow, profile
        )
        self.assertIn("inputs=[adapter.outputs[0]]", normalized)
        ExistingWorkflowRewriter._validate_content("main.py", normalized, profile)
        with self.assertRaisesRegex(ValueError, "prepare -> consume"):
            ExistingWorkflowRewriter._validate_content(
                "main.py", normalized.replace("inputs=[prepared]", "inputs=[producer]"), profile
            )
        reader = "def prepare(inputs=[]):\n    path = ''\n    return open(path).read()\n"
        bound = ExistingWorkflowRewriter._bind_source_artifact_reader(
            "apps.py", reader, profile
        )
        self.assertIn("path = getattr(inputs[0], 'filepath', inputs[0])", bound)
        ExistingWorkflowRewriter._validate_content("apps.py", bound, profile)

    def test_source_quartet_maxcut_binds_both_snaq_inputs_in_artifact_plan(self):
        planner = ArtifactCompositionPlanner()
        plan = planner.plan([
            {"tool": "RAxML"}, {"tool": "Quartet MaxCut"}, {"tool": "SNaQ"},
        ])
        self.assertEqual(
            [step["plugin_id"] for step in plan["steps"]],
            ["raxml", "aggregate_gene_trees", "quartet_cf", "quartet_maxcut", "snaq"],
        )
        maxcut, snaq = plan["steps"][-2:]
        self.assertEqual(maxcut["produces"], ["species_tree"])
        self.assertEqual(
            set(snaq["consumes"]), {"species_tree", "quartet_concordance_factors"}
        )
        profile = CompositionProfile.from_dict({
            "id": "unbound_qmc", "display_name": "Unbound QMC", "steps": [],
            "required_roles": [], "output_paths": [],
            "project_contract": {"generated_interfaces": [{
                "function": "prepare_raxml_for_quartet_maxcut",
                "artifact_transformations": planner.transformations_between(
                    "RAxML", "Quartet MaxCut", plan
                ),
            }]},
        })
        with self.assertRaisesRegex(ValueError, "no executable binding.*quartet_cf"):
            ExistingWorkflowRewriter._validate_generated_interface_runtimes(profile)

    def test_native_quartet_workflow_uses_source_prerequisites(self):
        plan = ArtifactCompositionPlanner().plan([
            {"tool": "MrBayes"}, {"tool": "BUCKy"},
            {"tool": "Quartet MaxCut"}, {"tool": "SNaQ"},
        ])
        self.assertEqual(plan["status"], "complete")
        self.assertEqual(
            [step["plugin_id"] for step in plan["steps"]],
            ["mrbayes", "mbsum", "bucky", "quartet_maxcut", "snaq"],
        )
        self.assertTrue(plan["steps"][1]["implicit"])

    def test_artifact_planner_builds_mrbayes_astral_snaq_dag(self):
        plan = ArtifactCompositionPlanner().plan([
            {"tool": "MrBayes"}, {"tool": "ASTRAL"}, {"tool": "SNaQ"},
        ])

        self.assertEqual(plan["status"], "complete")
        self.assertEqual(
            [item["plugin_id"] for item in plan["steps"]],
            [
                "mrbayes", "consensus_tree_aggregator", "astral",
                "quartet_cf", "snaq",
            ],
        )
        snaq = plan["steps"][-1]
        self.assertEqual(
            set(snaq["consumes"]),
            {"quartet_concordance_factors", "species_tree"},
        )
        self.assertTrue(plan["steps"][1]["implicit"])
        self.assertTrue(plan["steps"][3]["implicit"])

    def test_artifact_transformations_exclude_an_interleaved_sibling_branch(self):
        planner = ArtifactCompositionPlanner()
        plan = planner.plan([
            {"tool": "MrBayes"}, {"tool": "ASTRAL"}, {"tool": "SNaQ"},
        ])
        # Both steps consume the same collection, so either may be scheduled first.
        astral, quartet_cf = plan["steps"][2:4]
        plan["steps"][2:4] = [quartet_cf, astral]
        transformations = planner.transformations_between("MrBayes", "ASTRAL", plan)
        self.assertEqual(
            [item["plugin_id"] for item in transformations], ["consensus_tree_aggregator"]
        )

    def test_artifact_planner_selects_raxml_aggregator_route(self):
        plan = ArtifactCompositionPlanner().plan([
            {"tool": "RAxML"}, {"tool": "ASTRAL"}, {"tool": "SNaQ"},
        ])

        self.assertEqual(plan["status"], "complete")
        self.assertIn("aggregate_gene_trees", [
            item["plugin_id"] for item in plan["steps"]
        ])
        self.assertNotIn("consensus_tree_aggregator", [
            item["plugin_id"] for item in plan["steps"]
        ])

    def test_artifact_planner_builds_raxml_phylonet_dag(self):
        plan = ArtifactCompositionPlanner().plan([
            {"tool": "RAxML"}, {"tool": "PhyloNet"},
        ])

        self.assertEqual(plan["status"], "complete")
        self.assertEqual(
            [item["plugin_id"] for item in plan["steps"]],
            ["raxml", "aggregate_gene_trees", "phylonet"],
        )

    def test_artifact_planner_builds_iqtree_astral_snaq_dag(self):
        plan = ArtifactCompositionPlanner().plan([
            {"tool": "IQ-TREE"}, {"tool": "ASTRAL"}, {"tool": "SNaQ"},
        ])

        self.assertEqual(plan["status"], "complete")
        self.assertEqual(
            [item["plugin_id"] for item in plan["steps"]],
            ["iqtree", "aggregate_gene_trees", "astral", "quartet_cf", "snaq"],
        )

    def test_contract_slice_removes_forbidden_top_level_functions(self):
        value = CompositionProfileRegistry().load().to_dict()
        value["file_contracts"]["apps.py"] = {
            "forbidden_functions": ["raxml"],
        }
        profile = CompositionProfile.from_dict(value)
        content = (
            "@decorator()\n"
            "def raxml():\n"
            "    return 'excluded'\n\n"
            "def mrbayes():\n"
            "    return 'retained'\n"
        )

        sliced = ExistingWorkflowRewriter._apply_contract_slice(
            "apps.py", content, profile
        )

        self.assertNotIn("def raxml", sliced)
        self.assertNotIn("@decorator", sliced)
        self.assertIn("def mrbayes", sliced)
        compile(sliced, "apps.py", "exec")

    def test_scientific_interface_index_observes_commands_and_parsl_edges(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "import parsl\n\n"
                "@parsl.bash_app()\n"
                "def iqtree(config, input_file, inputs=[]):\n"
                "    return f'{config.iqtree} -s {input_file}'\n\n"
                "@parsl.python_app()\n"
                "def setup_tree_output(inputs=[]):\n"
                "    return 'trees.tre'\n\n"
                "@parsl.bash_app()\n"
                "def astral(config, inputs=[]):\n"
                "    return f'java -jar {config.astral_jar}'\n",
                encoding="utf-8",
            )
            (root / "workflow.py").write_text(
                "import apps\n\n"
                "def run(config):\n"
                "    inferred = apps.iqtree(config, 'gene.phy')\n"
                "    trees = apps.setup_tree_output(inputs=[inferred])\n"
                "    return apps.astral(config, inputs=[trees])\n",
                encoding="utf-8",
            )
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))

        functions = {(item.path, item.name): item for item in index.functions}
        iqtree = functions[("apps.py", "iqtree")]
        self.assertEqual(iqtree.tool_ids, ("iqtree",))
        self.assertIn("iqtree", iqtree.configuration_fields)
        self.assertIn(".phy", {
            suffix for item in index.functions for suffix in item.file_suffixes
        })
        self.assertEqual(
            {(edge.producer, edge.consumer) for edge in index.edges},
            {("iqtree", "setup_tree_output"), ("setup_tree_output", "astral")},
        )
        self.assertTrue(all(edge.status == "observed" for edge in index.edges))

    def test_scientific_interface_index_records_syntax_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))

        self.assertEqual(index.functions, ())
        self.assertEqual(index.parse_errors[0]["path"], "broken.py")

    def test_scientific_interface_observes_generic_argument_flow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "workflow.py").write_text(
                "def produce(): return 'data'\n"
                "def consume(dataset): return dataset\n"
                "def run():\n"
                "    result = produce()\n"
                "    return consume(result)\n",
                encoding="utf-8",
            )
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))

        edge = next(
            item for item in index.edges
            if item.producer == "produce" and item.consumer == "consume"
        )
        self.assertEqual(edge.mechanism, "argument_flow")

    def test_scientific_interface_observes_composition_without_verifying_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def iqtree(inputs=[]): return 'trees'\n"
                "def prepare(inputs=[]): return 'prepared'\n"
                "def astral(inputs=[]): return 'species'\n",
                encoding="utf-8",
            )
            (root / "bioconfig.py").write_text(
                "class ConfigFactory: pass\n", encoding="utf-8"
            )
            (root / "workflow.py").write_text(
                "import apps\nimport bioconfig\n"
                "def run():\n"
                "    trees = apps.iqtree()\n"
                "    ready = apps.prepare(inputs=[trees])\n"
                "    return apps.astral(inputs=[ready])\n",
                encoding="utf-8",
            )
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))
        profile = CompositionProfile.from_dict({
            "id": "iqtree_astral",
            "display_name": "IQ-TREE and ASTRAL",
            "steps": [
                {"id": "trees", "tool": "IQ-TREE", "role": "trees"},
                {
                    "id": "species", "tool": "ASTRAL", "role": "species",
                    "depends_on": ["trees"],
                },
            ],
            "required_roles": [],
            "output_paths": [],
        })

        observed = index.observe_composition(profile)
        verified = index.observe_composition(profile, execution_verified=True)

        self.assertEqual(observed["structural_status"], "complete")
        self.assertEqual(observed["execution_status"], "not_tested")
        self.assertEqual(
            observed["dependencies"][0]["function_path"],
            ["iqtree", "prepare", "astral"],
        )
        self.assertEqual(verified["execution_status"], "verified")

    def test_scientific_interface_reports_unresolved_composition_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def mrbayes(): return 'samples'\n"
                "def astral(): return 'species'\n",
                encoding="utf-8",
            )
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))
        profile = CompositionProfile.from_dict({
            "id": "mrbayes_astral",
            "display_name": "MrBayes and ASTRAL",
            "steps": [
                {"id": "trees", "tool": "MrBayes", "role": "trees"},
                {
                    "id": "species", "tool": "ASTRAL", "role": "species",
                    "depends_on": ["trees"],
                },
            ],
            "required_roles": [],
            "output_paths": [],
        })

        observation = index.observe_composition(
            profile, execution_verified=True
        )

        self.assertEqual(observation["structural_status"], "unresolved")
        self.assertEqual(observation["execution_status"], "not_tested")
        self.assertEqual(
            observation["dependencies"][0]["status"], "unresolved"
        )
        message = str(ScientificInterfaceGapError(observation))
        self.assertIn("No observed source path connects MrBayes", message)
        self.assertIn("Declared outputs from MrBayes", message)
        self.assertIn("consensus_gene_trees (nexus)", message)
        self.assertIn("Required inputs for ASTRAL", message)
        self.assertIn("gene_tree_collection (newick_collection)", message)
        self.assertNotIn("bootstrap_file_manifest", message)
        self.assertIn("source-backed transformation", message)

    def test_scientific_interface_gap_distinguishes_missing_handoff_and_metadata(self):
        observation = {"dependencies": [
            {
                "producer_tool": "IQ-TREE", "producer_step": "trees",
                "consumer_tool": "ASTRAL", "consumer_step": "species",
                "status": "unresolved",
            },
            {
                "producer_tool": "Custom tree builder", "producer_step": "custom",
                "consumer_tool": "ASTRAL", "consumer_step": "species",
                "status": "unresolved",
            },
            {
                "producer_tool": "ASTRAL", "producer_step": "species",
                "consumer_tool": "SNaQ", "consumer_step": "network",
                "status": "observed",
            },
        ]}

        message = str(ScientificInterfaceGapError(observation))

        self.assertIn("The tools declare a shared artifact type", message)
        self.assertIn(
            "Declared outputs from Custom tree builder: no artifact metadata available",
            message,
        )
        self.assertNotIn("SNaQ", message)

    def test_gap_reports_registered_transformation_or_missing_implementation(self):
        dependency = {
            "producer_tool": "MrBayes", "producer_step": "trees",
            "consumer_tool": "ASTRAL", "consumer_step": "species",
            "status": "unresolved",
            "artifact_transformations": [{"plugin_id": "consensus_tree_aggregator"}],
        }
        pending = ScientificInterfaceGapError({"dependencies": [dependency]})
        self.assertIn("Transformation pending", str(pending))
        self.assertTrue(pending.accepts_guidance)

        unsupported = ScientificInterfaceGapError({"steps": [{
            "id": "species", "tool": "ASTRAL", "status": "unresolved",
        }]})
        self.assertIn("Route not supported", str(unsupported))
        self.assertFalse(unsupported.accepts_guidance)

    def test_scientific_interface_preserves_matching_docker_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def iqtree(): return 'trees'\n", encoding="utf-8"
            )
            index = ScientificInterfaceIndex.build(ProjectIndex.build(root))
            profile = CompositionProfile.from_dict({
                "id": "iqtree_only",
                "display_name": "IQ-TREE",
                "steps": [
                    {"id": "trees", "tool": "IQ-TREE", "role": "trees"},
                ],
                "required_roles": [],
                "output_paths": [],
            })
            (root / "result.json").write_text(json.dumps({
                "workflow": "iqtree_only",
                "smoke_test": {"passed": True, "attempt": 2},
            }), encoding="utf-8")

            ExistingWorkflowRewriter._write_scientific_interface_index(
                root, index, profile
            )
            saved = json.loads(
                (root / "scientific_interface_index.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(
            saved["composition_observation"]["execution_status"], "verified"
        )

    def test_profile_to_dict_returns_deep_copies(self):
        profile = CompositionProfileRegistry().load()
        value = profile.to_dict()
        value["file_contracts"]["apps.py"]["preserve"].append("mutated")
        value["runtime_contract"]["config_overrides"].append({"bad": True})

        fresh = profile.to_dict()
        self.assertNotIn("mutated", fresh["file_contracts"]["apps.py"]["preserve"])
        self.assertNotIn({"bad": True}, fresh["runtime_contract"]["config_overrides"])

    def test_project_index_definitions_are_top_level_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "module.py").write_text(
                "def outer():\n"
                "    def inner():\n        return 1\n"
                "    return inner()\n\n"
                "class Service:\n    def method(self):\n        return 2\n",
                encoding="utf-8",
            )
            item = ProjectIndex.build(root).files[0]

        self.assertEqual(set(item.definitions), {"outer", "Service"})

    def test_local_imported_symbols_are_added_to_provider_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "from bioconfig import BioConfig\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "import bioconfig\ndef main():\n    return bioconfig.ConfigFactory()\n",
                encoding="utf-8",
            )
            (root / "bioconfig.py").write_text(
                "class BioConfig: pass\nclass ConfigFactory: pass\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "output_paths": ["apps.py", "main.py", "bioconfig.py"],
            "file_contracts": {
                "bioconfig.py": {"required_functions": ["ConfigFactory"]},
            },
            "project_contract": {
                "local_modules": {"bioconfig": "bioconfig.py"},
            },
        }

        DynamicCompositionPlanner._add_local_import_contracts(value, index)

        self.assertEqual(
            value["file_contracts"]["bioconfig.py"]["required_functions"],
            ["BioConfig", "ConfigFactory"],
        )

    def test_content_validation_rejects_duplicate_top_level_definition(self):
        profile = CompositionProfile.from_dict({
            "id": "duplicates",
            "display_name": "Duplicates",
            "steps": [],
            "required_roles": [],
            "output_paths": ["bioconfig.py"],
            "file_contracts": {"bioconfig.py": {}},
        })

        with self.assertRaisesRegex(ValueError, "repeats top-level definitions"):
            ExistingWorkflowRewriter._validate_content(
                "bioconfig.py",
                "class ConfigFactory: pass\nclass ConfigFactory: pass\n",
                profile,
            )

    def test_exact_baseline_request_rejects_extra_tool_text(self):
        profile = CompositionProfileRegistry().load()
        self.assertTrue(ExistingWorkflowRewriter._is_exact_profile_request(
            "Create a workflow with RAxML, ASTRAL and SNaQ", profile
        ))
        self.assertFalse(ExistingWorkflowRewriter._is_exact_profile_request(
            "Create a workflow with RAxML, ASTRAL, SNaQ and MAFFT", profile
        ))
        self.assertTrue(ExistingWorkflowRewriter._is_exact_profile_request(
            "Create a workflow with raxmlHPC, ASTRAL and PhyloNetworks", profile
        ))
        self.assertFalse(ExistingWorkflowRewriter._is_exact_profile_request(
            "ASTRAL -> raxmlHPC -> SNaQ", profile
        ))

    def test_obsolete_utils_import_is_inlined_before_app_decorators(self):
        profile = CompositionProfile.from_dict({
            "id": "obsolete_utils",
            "display_name": "Obsolete utils",
            "steps": [],
            "required_roles": [],
            "output_paths": ["apps.py"],
            "obsolete_output_paths": ["utils.py"],
        })
        apps = (
            "from utils import app_reuse, Cache\n"
            "@app_reuse(cache=Cache())\n"
            "def task(): return 1\n"
        )
        helpers = (
            "class Cache: pass\n"
            "def tuplify(values): return tuple(values)\n"
            "def app_reuse(cache): return lambda fn: fn\n"
        )
        with self.assertRaisesRegex(ValueError, "excluded.*utils"):
            ExistingWorkflowRewriter._validate_content("apps.py", apps, profile)
        result = ExistingWorkflowRewriter._inline_app_cache(apps, helpers)
        ExistingWorkflowRewriter._validate_content("apps.py", result, profile)
        namespace = {"__name__": "test_apps"}
        exec(result, namespace)
        self.assertEqual(namespace["task"](), 1)

    def test_project_contract_derives_local_python_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks.py").write_text(
                "def infer():\n    return 1\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "import tasks\n\ndef run():\n    return tasks.infer()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        modules, interfaces = DynamicCompositionPlanner._derive_python_links(
            {"tasks.py", "main.py"}, index
        )

        self.assertEqual(modules["tasks"], "tasks.py")
        self.assertIn(
            {"caller": "main.py", "provider": "tasks.py", "module": "tasks"},
            interfaces,
        )

    def test_empty_call_graph_roots_fail_early(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def infer():\n    return 1\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "import apps\n\ndef run():\n    return apps.infer()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "file_contracts": {"apps.py": {}, "main.py": {}},
            "project_contract": {"python_reference_interfaces": [{
                "caller": "main.py", "provider": "apps.py", "module": "apps",
            }]},
        }
        with self.assertRaisesRegex(ValueError, "preserves no function"):
            DynamicCompositionPlanner._add_interface_call_contracts(value, index)

    def test_unqualified_parsl_decorator_matches_contract(self):
        value = CompositionProfileRegistry().load().to_dict()
        value["id"] = "decorator_alias"
        value["output_paths"] = ["tasks.py"]
        value["file_contracts"] = {"tasks.py": {
            "required_functions": ["prepare"],
            "required_function_decorators": {"prepare": ["parsl.python_app"]},
        }}
        profile = CompositionProfile.from_dict(value)

        ExistingWorkflowRewriter._validate_content(
            "tasks.py",
            "from parsl import python_app\n@python_app()\ndef prepare():\n    return 1\n",
            profile,
        )

    def test_tool_catalog_derives_iqtree_phylonet_mp_contract(self):
        response = {
            "id": "iqtree_phylonet",
            "display_name": "IQ-TREE and PhyloNet",
            "steps": [
                {"id": "trees", "tool": "IQ-TREE", "role": "gene_trees", "depends_on": []},
                {"id": "network", "tool": "PhyloNet", "role": "network", "depends_on": ["trees"]},
            ],
            "required_roles": ["configuration", "scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "configuration": "config/default.ini",
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "parsl_workflow.py",
            },
            "output_paths": ["config/default.ini", "apps.py", "parsl_workflow.py"],
            "file_contracts": {
                "config/default.ini": {},
                "apps.py": {
                    "required_functions": ["iqtree", "phylonet"],
                    "forbidden_functions": ["root_tree", "setup_phylonet_data"],
                    "remove": ["root_tree", "setup_phylonet_data"],
                },
                "parsl_workflow.py": {
                    "required_functions": ["iqtree_phylonet"],
                    "preserve": ["iqtree_phylonet"],
                },
            },
            "workload_suffix": "IQTREE|MPL"
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config" / "default.ini").write_text(
                "[IQTREE]\n[PHYLONET]\n", encoding="utf-8"
            )
            (root / "apps.py").write_text(
                "def iqtree(): pass\ndef root_tree(): pass\n"
                "def setup_phylonet_data(): pass\ndef phylonet(): pass\n",
                encoding="utf-8"
            )
            (root / "parsl_workflow.py").write_text(
                "import apps\n"
                "def iqtree_phylonet():\n"
                "    apps.iqtree()\n    apps.root_tree()\n"
                "    apps.setup_phylonet_data()\n    apps.phylonet()\n",
                encoding="utf-8"
            )
            planned = DynamicCompositionPlanner(
                lambda _prompt, _label: json.dumps(response)
            ).plan(
                "Create a workflow with IQ-TREE and PhyloNet",
                ProjectIndex.build(root),
                CompositionProfileRegistry().load(),
            )

        self.assertEqual(planned.profile.workload_suffix, "IQTREE|MP")
        self.assertEqual(
            set(planned.profile.project_contract["required_config_sections"]),
            {"IQTREE", "PHYLONET"},
        )
        overrides = {
            (item["section"], item["option"]): item["value"]
            for item in planned.profile.runtime_contract["config_overrides"]
        }
        self.assertEqual(overrides[("PHYLONET", "PhyloNetExecDir")], "/opt/phylonet")
        self.assertEqual(overrides[("PHYLONET", "PhyloNetJar")], "PhyloNet.jar")
        app_contract = planned.profile.file_contracts["apps.py"]
        self.assertTrue(
            {"root_tree", "setup_phylonet_data"}
            <= set(app_contract["required_functions"])
        )
        self.assertFalse(
            {"root_tree", "setup_phylonet_data"}
            & set(app_contract["forbidden_functions"])
        )
        self.assertTrue(
            {"root_tree", "setup_phylonet_data"}
            <= set(
                planned.profile.file_contracts["parsl_workflow.py"]
                ["allowed_module_calls"]["apps"]
            )
        )

    def test_runtime_adapter_applies_catalog_config_overrides(self):
        contract = {
            "config_overrides": [
                {"section": "PHYLONET", "option": "PhyloNetExecDir", "value": "/opt/phylonet", "scope": "environment"},
                {"section": "PHYLONET", "option": "PhyloNetJar", "value": "PhyloNet.jar", "scope": "environment"},
                {"section": "PHYLONET", "option": "Threads", "value": "2"},
            ]
        }
        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "config/default.ini",
            "[IQTREE]\nThreads = 7\n"
            "[PHYLONET]\nPhyloNetExecDir = /host/tools\n"
            "PhyloNetJar = old.jar\nThreads = 9\n",
            contract,
        )

        self.assertIn("PhyloNetExecDir = /opt/phylonet", result.content)
        self.assertIn("PhyloNetJar = PhyloNet.jar", result.content)
        self.assertIn("[IQTREE]\nThreads = 7", result.content)
        self.assertIn("PhyloNetJar = PhyloNet.jar\nThreads = 9", result.content)
        self.assertIn(
            "composition_config_overrides",
            {item.rule for item in result.transformations},
        )

    def test_runtime_adapter_adds_missing_required_config_section(self):
        contract = {
            "config_overrides": [
                {
                    "section": "BUCKY", "option": "BuckyExecutable",
                    "value": "bucky", "scope": "environment",
                },
                {
                    "section": "BUCKY", "option": "MbSumExecutable",
                    "value": "mbsum", "scope": "environment",
                },
            ]
        }

        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "config/default.ini", "[GENERAL]\nTreeMethod = MRBAYES\n", contract
        )

        self.assertIn("[BUCKY]", result.content)
        self.assertIn("BuckyExecutable = bucky", result.content)
        self.assertIn("MbSumExecutable = mbsum", result.content)

    def test_content_validation_rejects_changed_parsl_decorator(self):
        value = CompositionProfileRegistry().load().to_dict()
        value["file_contracts"]["apps.py"] = {
            "required_functions": ["create_folders"],
            "required_function_decorators": {
                "create_folders": ["parsl.python_app"]
            },
        }
        profile = CompositionProfile.from_dict(value)

        with self.assertRaisesRegex(ValueError, "missing source decorators"):
            ExistingWorkflowRewriter._validate_content(
                "apps.py",
                "import parsl\n@parsl.bash_app()\n"
                "def create_folders():\n    return None\n",
                profile,
            )

    def test_runtime_diagnoses_bash_app_none_as_apps_contract_failure(self):
        stderr = (
            "ValueError: Expected a str for bash_app commandline, "
            "got <class 'NoneType'>"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "apps.py").write_text("", encoding="utf-8")
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(affected, ["apps.py"])
        self.assertEqual(
            summary, "rewritten Parsl app decorator/return contract failure"
        )

    def test_runtime_adapter_preserves_mrbayes_absolute_input_path(self):
        content = (
            "for input_file in datalist:\n"
            "    basename = os.path.basename(input_file)\n"
            "    ret = apps.mrbayes(input_file=basename)\n"
            "    apps.mbsum(input_file = basename, inputs=[ret])\n"
        )
        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "parsl_workflow.py", content
        )

        self.assertEqual(result.content.count("input_file=input_file"), 1)
        self.assertIn("input_file = input_file", result.content)
        self.assertIn(
            "mrbayes_absolute_input_paths",
            {item.rule for item in result.transformations},
        )

    def test_runtime_adapter_restores_create_folders_call(self):
        content = (
            "def prepare_to_run(config):\n"
            "    folder_list = []\n"
            "    r = []\n"
            "    for basedir in config.workload:\n"
            "        folder_list.append(config.mrbayes_dir)\n"
            "    return r\n"
        )
        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "parsl_workflow.py", content
        )

        self.assertIn(
            "        r.append(apps.create_folders("
            "basedir, config, folders=folder_list))\n",
            result.content,
        )
        compile(result.content, "parsl_workflow.py", "exec")
        self.assertIn(
            "create_runtime_folders",
            {item.rule for item in result.transformations},
        )

    def test_runtime_diagnoses_mrbayes_input_path_failure(self):
        stderr = (
            'File "/workspace/project/apps.py", line 222, in mrbayes\n'
            "FileNotFoundError: [Errno 2] No such file or directory: 'NS4A.nex'"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "apps.py").write_text("", encoding="utf-8")
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(set(affected), {"apps.py", "parsl_workflow.py"})
        self.assertEqual(summary, "rewritten MrBayes input path failure")

    def test_runtime_diagnoses_missing_mrbayes_output_folder(self):
        stderr = (
            'File "/workspace/project/apps.py", line 408, in mrbayes\n'
            "    gene_par = open(os.path.join(mb_folder, gene_name), 'w+')\n"
            "FileNotFoundError: [Errno 2] No such file or directory: "
            "'/workspace/project/.smoke_input/mrbayes/C.nex'"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "apps.py").write_text("", encoding="utf-8")
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(affected, ["parsl_workflow.py"])
        self.assertEqual(summary, "rewritten workflow folder setup failure")

    def test_runtime_adapter_uses_short_mrbayes_command_path(self):
        content = (
            "def mrbayes(config, mb_folder, gene_name):\n"
            "    return f\"{config.mrbayes} "
            "{os.path.join(mb_folder, gene_name)}\"\n"
        )
        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "apps.py", content
        )

        self.assertIn(
            'return f"cd {mb_folder} && {config.mrbayes} {gene_name}"',
            result.content,
        )
        self.assertIn(
            "mrbayes_short_command_path",
            {item.rule for item in result.transformations},
        )

    def test_runtime_diagnoses_mrbayes_filename_limit(self):
        stderr = (
            "BashExitFailure: bash_app mrbayes failed with unix exit code 1\n"
            "Maximum allowed length of file name is 99 characters."
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "apps.py").write_text("", encoding="utf-8")
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(affected, ["apps.py"])
        self.assertEqual(summary, "rewritten MrBayes stage failure")

    def test_runtime_diagnoses_missing_pandas_as_container_failure(self):
        stderr = (
            'File "/workspace/project/apps.py", line 504, in setup_qmc_data\n'
            "    import pandas as pd\n"
            "ModuleNotFoundError: No module named 'pandas'"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "apps.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(affected, [])
        self.assertEqual(
            summary,
            "Docker runtime is missing required Python dependency: pandas",
        )

    def test_runtime_diagnoses_nested_parsl_dependency(self):
        stderr = (
            'File "/opt/parsl/dataflow/dependency_resolvers.py", line 47\n'
            "    assert fut.done()\n"
            "AssertionError"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox
            )

        self.assertEqual(affected, ["parsl_workflow.py"])
        self.assertEqual(
            summary, "rewritten workflow nested Parsl dependency failure"
        )

    def test_dynamic_planner_builds_profile_from_indexed_sources(self):
        response = {
            "id": "iqtree_only",
            "display_name": "IQ-TREE",
            "description": "Infer gene trees with IQ-TREE",
            "steps": [{
                "id": "gene_trees", "tool": "IQ-TREE",
                "role": "gene_tree_inference", "depends_on": [],
            }],
            "required_roles": ["scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "main.py",
            },
            "output_paths": ["apps.py", "main.py"],
            "obsolete_output_paths": [],
            "excluded_tools": {
                "raxml": [], "iqtree": ["IQ-TREE"]
            },
            "file_contracts": {
                "apps.py": {"required_functions": ["iqtree"]},
                "main.py": {"required_functions": ["main"]},
            },
            "workload_suffix": "IQTREE|NONE",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def iqtree():\n    return 1\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "def main():\n    return 0\n", encoding="utf-8"
            )
            index = ProjectIndex.build(root)
            scientific_index = ScientificInterfaceIndex.build(index)
            planning_prompts = []

            def generate(prompt, _label):
                planning_prompts.append(prompt)
                return json.dumps(response)

            planned = DynamicCompositionPlanner(generate).plan(
                "Create a workflow with IQ-TREE",
                index,
                CompositionProfileRegistry().load(),
                scientific_interface_index=scientific_index,
            )

        self.assertEqual(planned.profile.profile_id, "iqtree_only")
        self.assertEqual(planned.profile.selected_tools, ("IQ-TREE",))
        self.assertIn("raxml", planned.profile.excluded_tools)
        self.assertNotIn("iqtree", planned.profile.excluded_tools)
        self.assertIn("snaq", planned.profile.excluded_tools)
        bootstrap = next(
            item for item in planned.profile.runtime_contract["config_overrides"]
            if item["section"] == "GENERAL" and item["option"] == "BootStrap"
        )
        self.assertEqual(bootstrap["value"], "1000")
        self.assertEqual(
            planned.profile.runtime_target, "phyloflow-runtime:1.2"
        )
        self.assertIn("SCIENTIFIC INTERFACE INDEX", planning_prompts[0])
        self.assertIn('"authority":"consultative_only"', planning_prompts[0])
        self.assertIn('"name":"iqtree"', planning_prompts[0])

    def test_dynamic_planner_retries_rejected_plan(self):
        response = {
            "id": "iqtree_only",
            "display_name": "IQ-TREE",
            "steps": [{
                "id": "trees", "tool": "IQ-TREE",
                "role": "gene_trees", "depends_on": [],
            }],
            "required_roles": ["scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "main.py",
            },
            "output_paths": ["apps.py", "main.py"],
            "file_contracts": {
                "apps.py": {"required_functions": ["iqtree"]},
                "main.py": {
                    "required_functions": ["main"], "preserve": ["main"],
                },
            },
            "workload_suffix": "IQTREE|NONE",
        }
        calls = []

        def generate(prompt, label):
            calls.append((prompt, label))
            return "not json" if len(calls) == 1 else json.dumps(response)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def iqtree():\n    return 1\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "import apps\n\ndef main():\n    return apps.iqtree()\n",
                encoding="utf-8",
            )
            planned = DynamicCompositionPlanner(generate).plan(
                "Create a workflow with IQ-TREE",
                ProjectIndex.build(root),
                CompositionProfileRegistry().load(),
            )

        self.assertEqual(len(calls), 2)
        self.assertIn("PREVIOUS PLAN WAS REJECTED", calls[1][0])
        self.assertEqual(planned.profile.profile_id, "iqtree_only")

    def test_dynamic_planner_stops_on_unresolved_scientific_interface(self):
        response = {
            "id": "mrbayes_astral",
            "display_name": "MrBayes and ASTRAL",
            "steps": [
                {"id": "trees", "tool": "MrBayes", "role": "trees"},
                {
                    "id": "species", "tool": "ASTRAL", "role": "species",
                    "depends_on": ["trees"],
                },
            ],
            "required_roles": ["scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "main.py",
            },
            "output_paths": ["apps.py", "main.py"],
            "file_contracts": {
                "apps.py": {
                    "required_functions": ["mrbayes", "astral"],
                },
                "main.py": {"required_functions": ["main"]},
            },
            "workload_suffix": "MRBAYES|NONE",
        }
        calls = []
        prompts = []

        def generate(prompt, label):
            calls.append(label)
            prompts.append(prompt)
            return json.dumps(response)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def mrbayes(): return 'samples'\n"
                "def astral(): return 'species'\n",
                encoding="utf-8",
            )
            (root / "main.py").write_text(
                "import apps\n"
                "def main():\n"
                "    apps.mrbayes()\n"
                "    return apps.astral()\n",
                encoding="utf-8",
            )
            project_index = ProjectIndex.build(root)
            scientific_index = ScientificInterfaceIndex.build(project_index)
            automatic = DynamicCompositionPlanner(generate).plan(
                "Create a workflow with MrBayes and ASTRAL",
                project_index,
                CompositionProfileRegistry().load(),
                scientific_interface_index=scientific_index,
            )
            planned = DynamicCompositionPlanner(generate).plan(
                    "Create a workflow with MrBayes and ASTRAL",
                    project_index,
                    CompositionProfileRegistry().load(),
                    scientific_interface_index=scientific_index,
                    planning_guidance=(
                        "Use the existing prepare_astral_trees function."
                    ),
                )

        self.assertEqual(len(calls), 2)
        automatic_interface = automatic.profile.project_contract[
            "generated_interfaces"
        ][0]
        self.assertEqual(
            automatic_interface["provenance"],
            "artifact_catalog_generation",
        )
        self.assertIn(
            "consensus_tree_aggregator",
            automatic_interface["guidance"],
        )
        self.assertIsNone(
            automatic_interface["artifact_transformations"][0][
                "source_template"
            ]
        )
        apps_source = (
            "def prepare_mrbayes_for_astral():\n    return 'invented'\n\n"
            "def astral(basedir, config, inputs=[]):\n"
            "    import os\n"
            "    tree_method = basedir['tree_method']\n"
            "    mapping = basedir['mapping']\n"
            "    astral_dir = config.astral_dir\n"
            "    exec_astral = config.astral\n"
            "    if tree_method == 'RAXML':\n"
            "        tree_output = 'trees'\n"
            "        bs_file = 'bootstraps'\n"
            "        astral_output = 'species'\n"
            "    params = f'-i {tree_output}'\n"
            "    return params\n\n"
            "def snaq(basedir, config, inputs=[]):\n"
            "    import os\n"
            "    work_dir = basedir['dir']\n"
            "    tree_method = basedir['tree_method']\n"
            "    if tree_method == 'MRBAYES':\n"
            "        qmc_output = os.path.join(work_dir, 'qmc.tre')\n"
            "        return f'run {qmc_output}'\n"
            "    else:\n"
            "        return None\n"
        )
        candidate = (
            "@parsl.python_app(executors=['single_partition'])\n"
            "def prepare_mrbayes_for_astral(basedir, config, inputs=[], "
            "outputs=[]):\n"
            "    import glob, os, re\n"
            "    from Bio import Phylo\n"
            "    files = glob.glob(os.path.join(basedir['dir'], "
            "config.mrbayes_dir, '*.con.tre'))\n"
            "    translate = 'translate'\n"
            "    newick = 'newick'\n"
            "    matches = re.findall(r'(?im)^[ \\t]*tree[ \\t]+\\*?[ \\t]*"
            "con_50_majrule[ \\t]*=\\s*([^;]+);', '')\n"
            "    tree = Phylo.read(files[0], newick)\n"
            "    tree.get_terminals()\n"
            "    output = outputs[0].filepath\n"
            "    Phylo.write(tree, output, newick)\n"
            "    return output\n"
        )
        alternative = candidate.replace(
            "(?im)^[ \\t]*tree[ \\t]+\\*?[ \\t]*con_50_majrule[ \\t]*",
            "tree\\s+con_50_majrule\\s*",
        ).replace(", '')", ", '', flags=re.I)")
        TransformationSynthesizer.validate(alternative, automatic_interface)
        misspelled_flag = alternative.replace("flags=re.I)", "flags=re.IGNOREcase)")
        normalized = TransformationSynthesizer.validate(misspelled_flag, automatic_interface)
        self.assertIn("flags=re.IGNORECASE)", normalized)
        self.assertNotIn("re.IGNOREcase", normalized)
        with self.assertRaisesRegex(ValueError, "Python re has no attribute"):
            TransformationSynthesizer.validate(
                alternative.replace("flags=re.I)", "flags=re.UNKNOWN_FLAG)"),
                automatic_interface,
            )
        with self.assertRaisesRegex(ValueError, "No extraction pattern"):
            TransformationSynthesizer.validate(
                candidate.replace("([^;]+)", "(.*)").replace("(?im)", "(?ims)"),
                automatic_interface,
            )
        with self.assertRaisesRegex(ValueError, "get_terminals"):
            TransformationSynthesizer.validate(
                candidate.replace(
                    "    tree.get_terminals()\n",
                    "    # get_terminals is required\n",
                ),
                automatic_interface,
            )
        with tempfile.TemporaryDirectory() as directory:
            internal = Path(directory)
            synthesized = TransformationSynthesizer(
                lambda _prompt, _label: candidate
            ).synthesize_all(
                automatic.profile,
                {"apps.py": apps_source},
                internal,
            )
            self.assertIn("prepare_mrbayes_for_astral", synthesized)
            synthesized["prepare_mrbayes_for_astral"].unlink()
            synthesized = TransformationSynthesizer(
                lambda _prompt, _label: self.fail("Valid saved response should be reused")
            ).synthesize_all(
                automatic.profile, {"apps.py": apps_source}, internal
            )
            self.assertIn("prepare_mrbayes_for_astral", synthesized)
            materialized = ExistingWorkflowRewriter._materialize_plugin_interfaces(
                "apps.py", apps_source, automatic.profile, internal
            )
        self.assertEqual(
            materialized.count("def prepare_mrbayes_for_astral("), 1
        )
        self.assertIn("*.con.tre", materialized)
        self.assertIn("tree.get_terminals()", materialized)
        self.assertNotIn("mbsum_dir", materialized)
        self.assertNotIn("Phylo.parse", materialized)
        self.assertIn("consensus_gene_trees.newick", materialized)
        self.assertIn("-i {tree_output} -o {astral_output}", materialized)
        self.assertIn(
            "astral_tree = os.path.join(work_dir, config.astral_dir, "
            "config.astral_output)",
            materialized,
        )
        self.assertNotIn("qmc_output", materialized)
        compile(materialized, "apps.py", "exec")
        self.assertIn(
            "USER GUIDANCE FOR A PREVIOUS INTERFACE GAP", prompts[1]
        )
        self.assertIn("prepare_astral_trees", prompts[1])
        generated = planned.profile.project_contract["generated_interfaces"]
        self.assertEqual(len(generated), 1)
        self.assertEqual(
            generated[0]["function"], "prepare_mrbayes_for_astral"
        )
        self.assertEqual(
            generated[0]["provenance"], "user_guided_generation"
        )
        self.assertIn(
            "prepare_mrbayes_for_astral",
            planned.profile.file_contracts["apps.py"]["required_functions"],
        )
        refreshed = DynamicCompositionPlanner.refresh(
            planned.profile, project_index, CompositionProfileRegistry().load()
        )
        self.assertEqual(
            refreshed.project_contract["generated_interfaces"], generated
        )
        file_prompt = ExistingWorkflowRewriter._file_prompt(
            "apps.py",
            {
                "path": "apps.py", "role": "scientific_apps",
                "source_files": ["apps.py"], "preserve": [], "remove": [],
                "required_interfaces": [],
            },
            {"files": []},
            {"apps.py": "def mrbayes(): pass\ndef astral(): pass\n"},
            "",
            planned.profile,
            "Create a workflow with MrBayes and ASTRAL",
        )
        self.assertIn("CONTROLLED GENERATION EXCEPTION", file_prompt)
        self.assertIn("prepare_mrbayes_for_astral", file_prompt)

    def test_dynamic_planner_rejects_hallucinated_source_file(self):
        response = {
            "id": "invalid_plan",
            "display_name": "Invalid",
            "steps": [{
                "id": "step", "tool": "Unknown",
                "role": "analysis", "depends_on": [],
            }],
            "required_roles": ["scientific_apps"],
            "role_default_sources": {"scientific_apps": "missing.py"},
            "output_paths": ["missing.py"],
            "file_contracts": {},
            "workload_suffix": "UNKNOWN|NONE",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def available():\n    return 1\n", encoding="utf-8"
            )
            index = ProjectIndex.build(root)
            with self.assertRaisesRegex(ValueError, "absent from the project index"):
                DynamicCompositionPlanner(
                    lambda _prompt, _label: json.dumps(response)
                ).plan(
                    "Use Unknown",
                    index,
                    CompositionProfileRegistry().load(),
                )

    def test_generated_interface_requires_real_rewritten_data_flow(self):
        interface = {
            "function": "prepare_mrbayes_for_astral",
            "provider": "apps.py",
            "caller": "main.py",
            "module": "apps",
            "producer_function": "mrbayes",
            "consumer_function": "astral",
            "producer_tool": "MrBayes",
            "consumer_tool": "ASTRAL",
            "guidance": "Convert validated consensus trees.",
            "provenance": "user_guided_generation",
            "validation": "required_before_execution",
        }
        profile = CompositionProfile.from_dict({
            "id": "mrbayes_astral",
            "display_name": "MrBayes and ASTRAL",
            "steps": [
                {"id": "trees", "tool": "MrBayes", "role": "trees"},
                {
                    "id": "species", "tool": "ASTRAL", "role": "species",
                    "depends_on": ["trees"],
                },
            ],
            "required_roles": ["scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "main.py",
            },
            "output_paths": ["apps.py", "main.py"],
            "file_contracts": {},
            "project_contract": {
                "required_files": ["apps.py", "main.py"],
                "local_modules": {"apps": "apps.py"},
                "validate_imports_in": ["apps.py", "main.py"],
                "python_reference_interfaces": [{
                    "caller": "main.py", "provider": "apps.py",
                    "module": "apps",
                }],
                "generated_interfaces": [interface],
            },
            "workload_suffix": "MRBAYES|NONE",
        })
        apps = (
            "def mrbayes(inputs=[]): return 'samples'\n"
            "def prepare_mrbayes_for_astral(inputs=[]): return 'trees'\n"
            "def astral(inputs=[]): return 'species'\n"
        )
        connected = (
            "import apps\n"
            "def main():\n"
            "    samples = apps.mrbayes()\n"
            "    trees = apps.prepare_mrbayes_for_astral(inputs=[samples])\n"
            "    return apps.astral(inputs=[trees])\n"
        )
        disconnected = (
            "import apps\n"
            "def main():\n"
            "    apps.mrbayes()\n"
            "    apps.prepare_mrbayes_for_astral()\n"
            "    return apps.astral()\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(apps, encoding="utf-8")
            (root / "main.py").write_text(connected, encoding="utf-8")
            ExistingWorkflowRewriter._validate_project_interfaces(root, profile)
            (root / "main.py").write_text(disconnected, encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "not connected through the rewritten workflow"
            ):
                ExistingWorkflowRewriter._validate_project_interfaces(root, profile)

    def test_generated_interface_requires_producer_futures_and_output_artifact(self):
        interface = {
            "function": "prepare_mrbayes_for_astral",
            "caller": "workflow.py",
            "module": "apps",
            "producer_function": "mrbayes",
            "consumer_function": "astral",
            "artifact_transformations": [{
                "ports": {"outputs": [{
                    "name": "trees", "required": True,
                    "path_template": "{output_dir}/trees.newick",
                }]},
            }],
        }
        profile = CompositionProfile.from_dict({
            "id": "generated_artifact",
            "display_name": "Generated artifact",
            "steps": [],
            "required_roles": [],
            "output_paths": ["workflow.py"],
            "file_contracts": {"workflow.py": {}},
            "project_contract": {"generated_interfaces": [interface]},
        })
        missing_output = (
            "import apps\n"
            "def workflow(loci):\n"
            "    producers = []\n"
            "    for locus in loci:\n"
            "        produced = apps.mrbayes(locus)\n"
            "        producers.append(produced)\n"
            "    adapted = apps.prepare_mrbayes_for_astral(inputs=producers)\n"
            "    return apps.astral(inputs=[adapted])\n"
        )
        with self.assertRaisesRegex(ValueError, "nonempty outputs"):
            ExistingWorkflowRewriter._validate_content(
                "workflow.py", missing_output, profile
            )

        unrelated_input = missing_output.replace(
            "inputs=producers)", "inputs=[unrelated], outputs=[output])"
        )
        with self.assertRaisesRegex(ValueError, "producer future collection"):
            ExistingWorkflowRewriter._validate_content(
                "workflow.py", unrelated_input, profile
            )

        connected = missing_output.replace(
            "inputs=producers)", "inputs=producers, outputs=[output])"
        )
        ExistingWorkflowRewriter._validate_content(
            "workflow.py", connected, profile
        )

    def test_project_interface_accepts_imported_provider_class(self):
        profile = CompositionProfile.from_dict({
            "id": "class_interface",
            "display_name": "Class interface",
            "steps": [{"id": "tree", "tool": "IQ-TREE", "role": "tree"}],
            "required_roles": ["configuration_loader", "workflow_entrypoint"],
            "role_default_sources": {
                "configuration_loader": "bioconfig.py",
                "workflow_entrypoint": "parsl_workflow.py",
            },
            "output_paths": ["bioconfig.py", "parsl_workflow.py"],
            "file_contracts": {},
            "project_contract": {
                "required_files": ["bioconfig.py", "parsl_workflow.py"],
                "local_modules": {"bioconfig": "bioconfig.py"},
                "validate_imports_in": ["parsl_workflow.py"],
                "python_reference_interfaces": [{
                    "caller": "parsl_workflow.py",
                    "provider": "bioconfig.py",
                    "module": "bioconfig",
                }],
            },
            "workload_suffix": "IQTREE|NONE",
        })
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bioconfig.py").write_text(
                "class ConfigFactory:\n    pass\n", encoding="utf-8"
            )
            (root / "parsl_workflow.py").write_text(
                "import bioconfig\n"
                "def main():\n    return bioconfig.ConfigFactory()\n",
                encoding="utf-8",
            )

            ExistingWorkflowRewriter._validate_project_interfaces(root, profile)

    def test_generation_feedback_identifies_repeated_top_level_definitions(self):
        hint = ExistingWorkflowRewriter._repeated_definition_hint(
            "class ConfigFactory:\n    pass\n"
            "class ConfigFactory:\n    pass\n"
            "class ConfigFactory:\n    pass\n"
        )

        self.assertIn("ConfigFactory (3 copies)", hint)
        self.assertIn("exactly one complete copy", hint)

    def test_dynamic_planner_removes_unreachable_model_app(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def selected():\n    return 1\n\n"
                "def unreachable():\n    return 2\n",
                encoding="utf-8",
            )
            (root / "main.py").write_text(
                "import apps\n\n"
                "def workflow():\n    return apps.selected()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "file_contracts": {
                "apps.py": {
                    "required_functions": ["selected", "unreachable"],
                    "preserve": ["selected", "unreachable"],
                    "forbidden_functions": [],
                    "remove": [],
                },
                "main.py": {"preserve": ["workflow"]},
            },
            "project_contract": {
                "python_reference_interfaces": [{
                    "caller": "main.py", "provider": "apps.py",
                    "module": "apps",
                }],
            },
        }

        DynamicCompositionPlanner._add_interface_call_contracts(value, index)

        apps_contract = value["file_contracts"]["apps.py"]
        self.assertEqual(apps_contract["required_functions"], ["selected"])
        self.assertNotIn("unreachable", apps_contract["preserve"])
        self.assertIn("unreachable", apps_contract["forbidden_functions"])
        self.assertEqual(
            value["file_contracts"]["main.py"]["required_module_calls"],
            {"apps": ["selected"]},
        )

    def test_dynamic_planner_does_not_follow_legacy_main_dispatch_branches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def iqtree(): pass\n"
                "def astral(): pass\n"
                "def snaq(): pass\n"
                "def mbsum(): pass\n"
                "def root_tree(): pass\n"
                "def setup_phylip_data(): pass\n",
                encoding="utf-8",
            )
            (root / "workflow.py").write_text(
                "import apps\n"
                "def iqtree_snaq():\n"
                "    apps.iqtree(); apps.astral(); apps.snaq()\n"
                "def other_branch():\n"
                "    apps.mbsum(); apps.root_tree()\n"
                "def prepare_to_run():\n"
                "    apps.setup_phylip_data()\n"
                "def main():\n"
                "    bioconfig.ConfigFactory()\n"
                "    iqtree_snaq(); other_branch()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "file_contracts": {
                "apps.py": {},
                "bioconfig.py": {},
                "workflow.py": {
                    "preserve": ["iqtree_snaq", "prepare_to_run", "main"],
                },
            },
            "project_contract": {
                "python_reference_interfaces": [{
                    "caller": "workflow.py", "provider": "apps.py",
                    "module": "apps",
                }, {
                    "caller": "workflow.py", "provider": "bioconfig.py",
                    "module": "bioconfig",
                }],
            },
        }

        DynamicCompositionPlanner._add_interface_call_contracts(value, index)

        required = set(
            value["file_contracts"]["apps.py"]["required_functions"]
        )
        self.assertEqual(
            required, {"iqtree", "astral", "snaq", "setup_phylip_data"}
        )
        self.assertEqual(
            value["file_contracts"]["bioconfig.py"]["required_functions"],
            ["ConfigFactory"],
        )

    def test_reachable_scientific_apps_override_model_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def mrbayes(): pass\ndef bucky(): pass\n"
                "def quartet_maxcut(): pass\ndef snaq(): pass\n",
                encoding="utf-8",
            )
            (root / "workflow.py").write_text(
                "import apps\n"
                "def mrbayes_snaq():\n"
                "    apps.mrbayes(); apps.bucky()\n"
                "    apps.quartet_maxcut(); apps.snaq()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "excluded_tools": {
                "bucky": [], "quartet_maxcut": ["qmc"],
            },
            "file_contracts": {
                "apps.py": {},
                "workflow.py": {"preserve": ["mrbayes_snaq"]},
            },
            "project_contract": {
                "python_reference_interfaces": [{
                    "caller": "workflow.py", "provider": "apps.py",
                    "module": "apps",
                }],
            },
        }

        DynamicCompositionPlanner._add_interface_call_contracts(value, index)

        self.assertNotIn("bucky", value["excluded_tools"])
        self.assertNotIn("quartet_maxcut", value["excluded_tools"])
        self.assertEqual(
            set(value["file_contracts"]["apps.py"]["required_functions"]),
            {"mrbayes", "bucky", "quartet_maxcut", "snaq"},
        )

    def test_call_contract_selects_requested_legacy_orchestration_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def mrbayes(): pass\ndef mbsum(): pass\n"
                "def bucky(): pass\ndef quartet_maxcut(): pass\n"
                "def astral(): pass\ndef snaq(): pass\n"
                "def raxml(): pass\ndef iqtree(): pass\n"
                "def phylonet(): pass\ndef plot_networks(): pass\n"
                "def create_folders(): pass\n"
                "def setup_phylonet_data(): pass\n",
                encoding="utf-8",
            )
            (root / "workflow.py").write_text(
                "import apps\n"
                "def mrbayes_snaq():\n"
                "    apps.mrbayes(); apps.mbsum(); apps.bucky()\n"
                "    apps.quartet_maxcut(); apps.snaq()\n"
                "def raxml_snaq():\n"
                "    apps.raxml(); apps.astral(); apps.snaq()\n"
                "def iqtree_phylonet():\n"
                "    apps.iqtree(); apps.phylonet()\n"
                "def raxml_phylonet():\n"
                "    apps.raxml(); apps.phylonet()\n"
                "def iqtree_snaq():\n"
                "    apps.iqtree(); apps.astral(); apps.snaq()\n"
                "def prepare_to_run():\n"
                "    apps.create_folders()\n"
                "def main():\n"
                "    prepare_to_run()\n"
                "    mrbayes_snaq(); raxml_snaq(); iqtree_phylonet()\n"
                "    raxml_phylonet(); iqtree_snaq()\n"
                "    apps.plot_networks()\n",
                encoding="utf-8",
            )
            index = ProjectIndex.build(root)
        value = {
            "steps": [
                {"id": "trees", "tool": "MrBayes"},
                {"id": "species", "tool": "ASTRAL"},
                {"id": "network", "tool": "SNaQ"},
            ],
            "excluded_tools": {},
            "file_contracts": {
                "apps.py": {},
                "workflow.py": {},
            },
            "project_contract": {
                "python_reference_interfaces": [{
                    "caller": "workflow.py", "provider": "apps.py",
                    "module": "apps",
                }],
            },
        }

        DynamicCompositionPlanner._add_interface_call_contracts(value, index)

        self.assertIn(
            "mrbayes_snaq",
            value["file_contracts"]["workflow.py"]["required_functions"],
        )
        self.assertIn(
            "prepare_to_run",
            value["file_contracts"]["workflow.py"]["required_functions"],
        )
        self.assertEqual(
            set(value["file_contracts"]["apps.py"]["required_functions"]),
            {"mrbayes", "mbsum", "bucky", "quartet_maxcut", "snaq", "create_folders"},
        )
        self.assertNotIn(
            "plot_networks",
            value["file_contracts"]["apps.py"]["required_functions"],
        )
        cases = [
            ("RAxML", "SNaQ", {"raxml", "astral", "snaq"}, "raxml_snaq"),
            ("IQ-TREE", "SNaQ", {"iqtree", "astral", "snaq"}, "iqtree_snaq"),
            ("RAxML", "PhyloNet", {"raxml", "phylonet"}, "raxml_phylonet"),
            ("IQ-TREE", "PhyloNet", {"iqtree", "phylonet"}, "iqtree_phylonet"),
            ("MrBayes", "PhyloNet", {"mrbayes", "setup_phylonet_data", "phylonet"}, None),
        ]
        for tree_tool, network_tool, calls, native_root in cases:
            with self.subTest(tree=tree_tool, network=network_tool):
                steps = [{"tool": tree_tool}, {"tool": network_tool}]
                case = {
                    "steps": steps,
                    "file_contracts": {"workflow.py": {"preserve": ["main"]}},
                    "project_contract": {
                        "artifact_dag": ArtifactCompositionPlanner().plan(steps),
                        "python_reference_interfaces": value["project_contract"][
                            "python_reference_interfaces"
                        ],
                    },
                }
                DynamicCompositionPlanner._add_interface_call_contracts(case, index)
                contract = case["file_contracts"]["workflow.py"]
                self.assertEqual(
                    set(contract["required_module_calls"]["apps"]),
                    calls | {"create_folders"},
                )
                if native_root:
                    self.assertIn(native_root, contract["required_functions"])

    def test_selected_astral_prunes_qmc_but_keeps_bucky_support_path(self):
        value = {
            "steps": [
                {"id": "trees", "tool": "MrBayes", "depends_on": []},
                {"id": "species", "tool": "ASTRAL", "depends_on": ["trees"]},
                {"id": "network", "tool": "SNaQ", "depends_on": ["species"]},
            ],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "configuration_loader": "bioconfig.py",
            },
            "output_paths": [
                "apps.py", "workflow.py", "bioconfig.py",
                "config/default.ini",
            ],
            "excluded_tools": {},
            "file_contracts": {
                "bioconfig.py": {},
                "apps.py": {
                    "required_functions": [
                        "mrbayes", "mbsum", "setup_bucky_data", "bucky",
                        "setup_bucky_output", "setup_qmc_data",
                        "quartet_maxcut", "setup_qmc_output", "astral", "snaq",
                    ],
                    "preserve": [
                        "mrbayes", "mbsum", "setup_bucky_data", "bucky",
                        "setup_bucky_output", "setup_qmc_data",
                        "quartet_maxcut", "setup_qmc_output", "astral", "snaq",
                    ],
                    "required_interfaces": [
                        "Call bucky, setup_qmc_data, quartet_maxcut, "
                        "setup_qmc_output, astral and snaq."
                    ],
                    "generation_directive": (
                        "Keep bucky, setup_qmc_data, quartet_maxcut, "
                        "setup_qmc_output, astral and snaq."
                    ),
                },
                "workflow.py": {
                    "required_module_calls": {"apps": [
                        "mrbayes", "mbsum", "setup_bucky_data", "bucky",
                        "setup_bucky_output", "setup_qmc_data",
                        "quartet_maxcut", "setup_qmc_output", "astral", "snaq",
                    ]},
                    "allowed_module_calls": {"apps": [
                        "mrbayes", "mbsum", "setup_bucky_data", "bucky",
                        "setup_bucky_output", "setup_qmc_data",
                        "quartet_maxcut", "setup_qmc_output", "astral", "snaq",
                    ]},
                },
            },
            "project_contract": {},
        }

        DynamicCompositionPlanner._prune_competing_artifact_producers(
            value, ToolCatalog()
        )
        DynamicCompositionPlanner._apply_artifact_plan(value)
        DynamicCompositionPlanner._apply_reachable_tool_contracts(
            value, ToolCatalog()
        )

        quartet_step = next(
            step for step in value["project_contract"]["artifact_dag"]["steps"]
            if "quartet_concordance_factors" in step["produces"]
        )
        self.assertEqual(quartet_step["plugin_id"], "bucky")
        self.assertEqual(quartet_step["consumes"], ["posterior_tree_samples"])
        self.assertIn(["setup_bucky_output", "snaq"], quartet_step["parsl_edges"])
        required = set(value["file_contracts"]["apps.py"]["required_functions"])
        self.assertTrue({"mbsum", "bucky", "astral", "snaq"} <= required)
        self.assertFalse(
            {"setup_qmc_data", "quartet_maxcut", "setup_qmc_output"} & required
        )
        self.assertIn("quartet_maxcut", value["excluded_tools"])
        self.assertIn("bucky", value["catalog_auxiliary_tools"])
        self.assertIn("mbsum", value["catalog_auxiliary_tools"])
        self.assertNotIn("quartet_maxcut", value["catalog_auxiliary_tools"])
        self.assertIn("BUCKY", value["catalog_required_sections"])
        self.assertNotIn("QUARTETMAXCUT", value["catalog_required_sections"])
        required_config = set(
            value["file_contracts"]["bioconfig.py"][
                "required_config_attributes"
            ]
        )
        self.assertTrue(
            {"mrbayes", "mrbayes_dir", "mbsum", "mbsum_dir",
             "bucky", "bucky_dir", "astral", "snaq"} <= required_config
        )
        self.assertIn(
            "quartet_maxcut",
            value["file_contracts"]["apps.py"]["forbidden_functions"],
        )
        model_contract = json.dumps(value["file_contracts"], sort_keys=True)
        self.assertNotIn("setup_qmc_data, quartet_maxcut", model_contract)
        self.assertNotIn("apps.,", model_contract)
        self.assertIn("Keep bucky, astral and snaq", model_contract)

        # Once the adapter has been selected, all scientific ports can be bound.
        project = value["project_contract"]
        catalog = ToolCatalog()
        attach_execution_plan(value, catalog)
        self.assertNotIn("execution_plan", project)
        project["generated_interfaces"] = [{
            "function": "prepare_mrbayes_for_astral",
            "provider": "apps.py",
            "consumer_tool": "ASTRAL",
            "artifact_transformations": ArtifactCompositionPlanner().transformations_between(
                "MrBayes", "ASTRAL", project["artifact_dag"]
            ),
        }]
        attach_execution_plan(value, catalog)
        plan = project["execution_plan"]
        tasks = {task["id"]: task for task in plan["tasks"]}
        self.assertEqual(
            {port: binding["from"] for port, binding in tasks["snaq"]["inputs"].items()},
            {
                "starting_tree": {"task": "astral", "output": "species_tree"},
                "concordance": {"task": "setup_bucky_output", "output": "concordance"},
            },
        )
        self.assertEqual(
            tasks["prepare_mrbayes_for_astral"]["outputs"]["gene_tree_collection"]["path"],
            "{config.astral_dir}/consensus_gene_trees.newick",
        )
        self.assertIn(("mbsum", "bucky"), task_edges(plan))
        self.assertEqual(tasks["bucky"]["foreach"]["argument"], "prune_file")
        rendered = render_scientific_branch("planned_branch", plan)
        compile(rendered, "planned_branch.py", "exec")
        branch = ast.parse(rendered).body[0]
        observed = {
            (edge.producer, edge.consumer) for edge in
            ScientificInterfaceIndex._dependency_edges("planned_branch.py", branch, set(tasks))
            if edge.mechanism == "parsl_inputs"
        }
        self.assertEqual(observed, task_edges(plan))

    def test_parsl_renderer_links_declared_file_outputs_on_generic_task_names(self):
        tasks = [
            {
                "id": "extract", "implementation": {"file": "tasks.py", "symbol": "extract"},
                "inputs": {}, "outputs": {"csv": {
                    "artifact": "measurements", "path": "values.csv",
                    "kind": "file", "declaration": "task_output",
                }},
            },
            {
                "id": "summarize", "implementation": {"file": "tasks.py", "symbol": "summarize"},
                "inputs": {"measurements": {"artifact": "measurements", "delivery": "file_future"}},
                "outputs": {},
            },
        ]
        plan = build_execution_plan(tasks, {})
        rendered = render_scientific_branch("measurements", plan)
        self.assertIn("tasks.extract(", rendered)
        self.assertIn("outputs=[File(os.path.join(basedir['dir'], f'values.csv'))]", rendered)
        self.assertIn("tasks.summarize(basedir, bio_config, inputs=[task_0.outputs[0]])", rendered)
        compile(rendered, "measurements.py", "exec")

    def test_tool_catalog_separates_mrbayes_support_tools(self):
        catalog = ToolCatalog()

        mrbayes = catalog.resolve("MrBayes")
        bucky = catalog.resolve("BUCKy")
        qmc = catalog.resolve("Quartet MaxCut")

        self.assertEqual(mrbayes["config_sections"], ["MRBAYES"])
        self.assertEqual(bucky["produces"], ["quartet_concordance_factors"])
        self.assertEqual(qmc["produces"], ["initial_species_tree"])

    def test_bioconfig_validation_requires_declared_and_initialized_attributes(self):
        profile = CompositionProfile.from_dict({
            "id": "config_attributes",
            "display_name": "Config attributes",
            "steps": [],
            "required_roles": [],
            "output_paths": ["bioconfig.py"],
            "file_contracts": {"bioconfig.py": {
                "required_config_attributes": ["bucky", "bucky_dir"],
            }},
        })
        missing_declaration = (
            "from dataclasses import dataclass\n"
            "@dataclass\nclass BioConfig:\n    bucky: str\n"
            "class ConfigFactory:\n"
            "    def build_config(self):\n"
            "        return BioConfig(bucky='bucky')\n"
        )
        with self.assertRaisesRegex(ValueError, "bucky_dir"):
            ExistingWorkflowRewriter._validate_content(
                "bioconfig.py", missing_declaration, profile
            )

        missing_initializer = (
            "from dataclasses import dataclass\n"
            "@dataclass\nclass BioConfig:\n"
            "    bucky: str\n    bucky_dir: str\n"
            "class ConfigFactory:\n"
            "    def build_config(self):\n"
            "        return BioConfig(bucky='bucky')\n"
        )
        with self.assertRaisesRegex(ValueError, "does not initialize.*bucky_dir"):
            ExistingWorkflowRewriter._validate_content(
                "bioconfig.py", missing_initializer, profile
            )

    def test_unrequested_auxiliary_steps_are_demoted_and_dependencies_rejoined(self):
        value = {
            "steps": [
                {"id": "trees", "tool": "MrBayes", "role": "trees", "depends_on": []},
                {"id": "summary", "tool": "MBSUM", "role": "support", "depends_on": ["trees"]},
                {"id": "cf", "tool": "BUCKy", "role": "support", "depends_on": ["summary"]},
                {"id": "species", "tool": "ASTRAL", "role": "species", "depends_on": ["trees"]},
                {"id": "network", "tool": "SNaQ", "role": "network", "depends_on": ["cf", "species"]},
            ]
        }

        DynamicCompositionPlanner._demote_implicit_auxiliary_steps(
            value, "Create a workflow with MrBayes, ASTRAL and SNaQ", ToolCatalog()
        )

        self.assertEqual(
            [step["tool"] for step in value["steps"]],
            ["MrBayes", "ASTRAL", "SNaQ"],
        )
        network = value["steps"][-1]
        self.assertEqual(network["depends_on"], ["trees", "species"])

    def test_explicitly_requested_auxiliary_step_remains_public(self):
        value = {
            "steps": [
                {"id": "trees", "tool": "MrBayes", "role": "trees", "depends_on": []},
                {"id": "summary", "tool": "MBSUM", "role": "support", "depends_on": ["trees"]},
                {"id": "cf", "tool": "BUCKy", "role": "support", "depends_on": ["summary"]},
            ]
        }

        DynamicCompositionPlanner._demote_implicit_auxiliary_steps(
            value, "Create a workflow with MrBayes, MBSUM and BUCKy", ToolCatalog()
        )

        self.assertEqual(
            [step["tool"] for step in value["steps"]],
            ["MrBayes", "MBSUM", "BUCKy"],
        )

    def test_generation_keeps_retrying_tiny_filename_only_response(self):
        responses = iter(("apps.py", "apps.py", "def required_app():\n    return 1\n"))
        calls = []
        prompts = []

        def generate(prompt, label):
            calls.append(label)
            prompts.append(prompt)
            return next(responses)

        profile = CompositionProfile.from_dict({
            "id": "retry_tiny",
            "display_name": "Retry tiny",
            "steps": [{"id": "tree", "tool": "IQ-TREE", "role": "tree"}],
            "required_roles": ["scientific_apps"],
            "role_default_sources": {"scientific_apps": "apps.py"},
            "output_paths": ["apps.py"],
            "file_contracts": {
                "apps.py": {"required_functions": ["required_app"]},
            },
            "workload_suffix": "IQTREE|NONE",
        })
        with tempfile.TemporaryDirectory() as directory:
            internal = Path(directory)
            (internal / "prompts").mkdir()
            (internal / "responses").mkdir()
            rewriter = ExistingWorkflowRewriter(
                workspace=internal / "workspace", llm_generate=generate
            )
            content = rewriter._generate_valid_file(
                "apps.py", "apps.py", "Generate apps.py", internal,
                composition=profile,
            )

        self.assertEqual(len(calls), 3)
        self.assertNotEqual(prompts[1], prompts[2])
        self.assertIn("RECOVERY PASS 2 OF 5", prompts[1])
        self.assertIn("RECOVERY PASS 3 OF 5", prompts[2])
        self.assertNotIn("REJECTED RESPONSE (for correction):\napps.py", prompts[1])
        self.assertIn("def required_app", content)

    def test_generation_retries_repeated_wrong_generated_interface_order(self):
        padding = "# " + ("padding " * 40) + "\n"
        wrong = (
            "import apps\n" + padding
            + "def workflow():\n"
            "    produced = apps.mrbayes()\n"
            "    consumed = apps.astral(inputs=[produced])\n"
            "    return apps.prepare_mrbayes_for_astral(inputs=[consumed])\n"
        )
        correct = (
            "import apps\n"
            "def workflow():\n"
            "    produced = apps.mrbayes()\n"
            "    adapted = apps.prepare_mrbayes_for_astral(inputs=[produced])\n"
            "    return apps.astral(inputs=[adapted])\n"
        )
        responses = iter((wrong, wrong, correct))
        prompts = []
        profile = CompositionProfile.from_dict({
            "id": "generated_order",
            "display_name": "Generated order",
            "steps": [],
            "required_roles": [],
            "output_paths": ["workflow.py"],
            "file_contracts": {"workflow.py": {}},
            "project_contract": {"generated_interfaces": [{
                "function": "prepare_mrbayes_for_astral",
                "caller": "workflow.py",
                "module": "apps",
                "producer_function": "mrbayes",
                "consumer_function": "astral",
            }]},
        })
        with tempfile.TemporaryDirectory() as directory:
            internal = Path(directory)
            (internal / "prompts").mkdir()
            (internal / "responses").mkdir()

            def generate(prompt, _label):
                prompts.append(prompt)
                return next(responses)

            rewriter = ExistingWorkflowRewriter(
                workspace=internal / "workspace", llm_generate=generate
            )
            content = rewriter._generate_valid_file(
                "workflow.py", "workflow.py", "Generate workflow.py", internal,
                composition=profile,
            )

        self.assertEqual(len(prompts), 3)
        self.assertIn("GENERATED INTERFACE REPAIR PASS 2 OF 5", prompts[1])
        self.assertIn("GENERATED INTERFACE REPAIR PASS 3 OF 5", prompts[2])
        self.assertIn("adapted =", content)

    def test_rewrite_uses_dynamic_plan_for_non_baseline_request(self):
        plan = {
            "id": "iqtree_only",
            "display_name": "IQ-TREE only",
            "description": "Infer trees with IQ-TREE",
            "steps": [{
                "id": "gene_trees", "tool": "IQ-TREE",
                "role": "gene_tree_inference", "depends_on": [],
            }],
            "required_roles": ["scientific_apps", "workflow_entrypoint"],
            "role_default_sources": {
                "scientific_apps": "apps.py",
                "workflow_entrypoint": "main.py",
            },
            "output_paths": ["apps.py", "main.py"],
            "obsolete_output_paths": [],
            "excluded_tools": {"raxml": []},
            "file_contracts": {
                "apps.py": {"required_functions": ["iqtree"]},
                "main.py": {"required_functions": ["main"]},
            },
            "workload_suffix": "IQTREE|NONE",
        }
        mapping = {
            "workflow": "iqtree_only",
            "summary": "IQ-TREE path",
            "files": [
                {
                    "path": "apps.py", "role": "scientific_apps",
                    "source_files": ["apps.py"], "preserve": ["iqtree"],
                    "remove": [], "required_interfaces": [],
                },
                {
                    "path": "main.py", "role": "workflow_entrypoint",
                    "source_files": ["main.py"], "preserve": ["main"],
                    "remove": [], "required_interfaces": [],
                },
            ],
        }
        outputs = {
            "apps.py": "def iqtree():\n    return 'tree'\n",
            "main.py": "def main():\n    return 0\n",
        }

        def generate(_prompt, label):
            if label == "Workflow rewrite: composition planning":
                return json.dumps(plan)
            if label == "Workflow rewrite: mapping":
                return json.dumps(mapping)
            relative = label.removeprefix("Workflow rewrite: ").split(
                " (attempt", 1
            )[0]
            return outputs[relative]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            for relative, content in outputs.items():
                (source / relative).write_text(content, encoding="utf-8")
            result = ExistingWorkflowRewriter(
                workspace=root / "workspace", llm_generate=generate
            ).rewrite(source, prompt="Create a workflow with IQ-TREE")
            composition = json.loads(
                (result.internal_root / "composition.json").read_text(
                    encoding="utf-8"
                )
            )
            planning_audit_exists = (
                result.internal_root / "prompts" / "composition_planning.txt"
            ).is_file() and (
                result.internal_root / "responses" / "composition_planning.txt"
            ).is_file()
            generated_files = {
                path.name for path in result.project_root.iterdir() if path.is_file()
            }

        self.assertEqual(composition["id"], "iqtree_only")
        self.assertTrue(planning_audit_exists)
        self.assertEqual(generated_files, {"apps.py", "main.py"})

    def test_runtime_adapter_reports_container_specific_changes(self):
        adapter = runtime_adapter_for("phyloflow-runtime:1.0")
        result = adapter.normalize(
            "config/parsl.env", "export PATH=/legacy/bin\n"
        )

        self.assertEqual(adapter.adapter_id, "phyloflow-docker")
        self.assertIn("/opt/julia/bin", result.content)
        self.assertEqual(
            [item.rule for item in result.transformations],
            ["container_worker_environment"],
        )

    def test_runtime_adapter_configures_iqtree2_executable(self):
        result = runtime_adapter_for("phyloflow-runtime:1.1").normalize(
            "config/default.ini",
            "[IQTREE]\nIqTreeExecutable = /host/iqtree2\n",
        )

        self.assertIn("IqTreeExecutable = iqtree2", result.content)
        self.assertIn(
            "iqtree2_executable",
            {item.rule for item in result.transformations},
        )

    def test_runtime_adapter_normalizes_pythonpath_with_trailing_comment(self):
        content = (
            "def load(cf, workflow_path):\n"
            "    environ = \"\"  # initially empty\n"
            "    value = cf['GENERAL']['Environ']\n"
            "    return environ, value\n"
        )

        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "bioconfig.py", content
        )

        self.assertIn(
            "cf['GENERAL'].get('Environ', fallback='')", result.content
        )
        self.assertEqual(result.content.count("export PYTHONPATH"), 1)
        self.assertIn(
            "    environ += f'\\nexport PYTHONPATH=$PYTHONPATH:{workflow_path}'",
            result.content,
        )
        compile(result.content, "bioconfig.py", "exec")

    def test_runtime_adapter_removes_conditional_pythonpath_duplicates(self):
        content = (
            "def load(cf, workflow_path):\n"
            "    environ = '' # empty\n"
            "    if cf['GENERAL'].get('Environ', fallback=''):\n"
            "        environ += f'\\nexport PYTHONPATH=$PYTHONPATH:{workflow_path}'\n"
            "    else:\n"
            "        environ = f'export PYTHONPATH=$PYTHONPATH:{workflow_path}'\n"
            "    return environ\n"
        )

        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "bioconfig.py", content
        )

        self.assertEqual(result.content.count("export PYTHONPATH"), 1)
        export_line = next(
            line for line in result.content.splitlines()
            if "export PYTHONPATH" in line
        )
        self.assertEqual(len(export_line) - len(export_line.lstrip()), 4)
        compile(result.content, "bioconfig.py", "exec")

    def test_runtime_adapter_preserves_pythonpath_when_loading_parsl_env(self):
        content = (
            "def load(cf, workflow_path):\n"
            "    environ = ''\n"
            "    environ += f'\\nexport PYTHONPATH=$PYTHONPATH:{workflow_path}'\n"
            "    with open('parsl.env') as f:\n"
            "        environ = f.read()\n"
            "    return environ\n"
        )

        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "bioconfig.py", content
        )

        self.assertIn("environ += '\\n' + f.read()", result.content)
        self.assertEqual(result.content.count("export PYTHONPATH"), 1)
        compile(result.content, "bioconfig.py", "exec")

    def test_runtime_adapter_preserves_unconditional_export_after_environment_branches(self):
        content = (
            "def load(enabled, workflow_path):\n"
            "    if enabled:\n"
            "        environ = ''\n"
            "        with open('parsl.env') as f:\n"
            "            environ = f.read()\n"
            "    else:\n"
            "        environ = ''\n"
            "    environ += f'\\nexport PYTHONPATH=$PYTHONPATH:{workflow_path}'\n"
            "    return environ\n"
        )
        result = runtime_adapter_for("phyloflow-runtime:1.2").normalize(
            "bioconfig.py", content
        )
        self.assertEqual(result.content, content)
        namespace = {}
        exec(compile(result.content, "bioconfig.py", "exec"), namespace)
        self.assertIn("export PYTHONPATH", namespace["load"](False, "/workflow"))

    def test_runtime_failure_fingerprint_ignores_parsl_worker_metadata(self):
        first = (
            "2026-12-10 22:20:51.864 worker_log:640 48 MainThread [INFO] "
            "Caught an exception: No module named 'apps'\n"
            "task 3 block-0/beff64d0416a/worker_1.log"
        )
        second = (
            "2026-12-10 22:21:47.370 worker_log:640 99 MainThread [INFO] "
            "Caught an exception: No module named 'apps'\n"
            "task 6 block-0/028295a42032/worker_3.log"
        )

        self.assertEqual(
            ExistingWorkflowRewriter._runtime_failure_fingerprint(
                "rewritten local Python symbol import failure", first
            ),
            ExistingWorkflowRewriter._runtime_failure_fingerprint(
                "rewritten local Python symbol import failure", second
            ),
        )

    def test_runtime_diagnosis_repairs_bioconfig_for_missing_runtime_attribute(self):
        plan = SmokePlan(
            workload_suffix="MRBAYES|MPL",
            fallback_affected_files=("apps.py", "bioconfig.py", "parsl_workflow.py"),
        )
        stderr = (
            '  File "/workspace/parsl_workflow.py", line 91, in prepare_to_run\n'
            '    config.bucky_dir\n'
            "AttributeError: 'BioConfig' object has no attribute 'bucky_dir'\n"
        )

        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            for relative in ("apps.py", "bioconfig.py", "parsl_workflow.py"):
                (sandbox / relative).write_text("# generated\n", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox, plan
            )

        self.assertEqual(
            affected, ["bioconfig.py", "parsl_workflow.py"]
        )
        self.assertEqual(
            summary, "rewritten BioConfig runtime attribute failure"
        )

    def test_runtime_diagnosis_routes_empty_interface_outputs_to_orchestrator(self):
        plan = SmokePlan(
            workload_suffix="MRBAYES|MPL",
            fallback_affected_files=("apps.py", "parsl_workflow.py"),
        )
        stderr = (
            "ValueError: Outputs list is empty; gene_tree_collection output "
            "path is required.\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            for relative in ("apps.py", "parsl_workflow.py"):
                (sandbox / relative).write_text("# generated\n", encoding="utf-8")
            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox, plan
            )

        self.assertEqual(affected, ["parsl_workflow.py"])
        self.assertEqual(
            summary, "generated scientific interface orchestration failure"
        )

    def test_generic_runtime_adapter_does_not_modify_content(self):
        adapter = runtime_adapter_for("custom-cluster")
        result = adapter.normalize("config/parsl.env", "export PATH=/custom\n")

        self.assertEqual(adapter.adapter_id, "generic")
        self.assertEqual(result.content, "export PATH=/custom\n")
        self.assertEqual(result.transformations, ())

    def test_smoke_plan_is_derived_from_composition_workload(self):
        profile = CompositionProfileRegistry().load()

        plan = SmokePlan.from_composition(profile)

        self.assertEqual(plan.workload_suffix, "RAXML|MPL")
        self.assertEqual(plan.tree_method, "RAXML")
        self.assertEqual(plan.network_method, "MPL")
        self.assertIn("parsl_workflow.py", plan.entrypoint_candidates)
        self.assertIn("conda activate phyloflow-runtime", plan.shell_setup)
        self.assertEqual(plan.expected_runtime["julia"], "1.10.2")
        self.assertTrue(plan.config_overrides)

    def test_smoke_config_uses_methods_from_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "default.ini"
            path.write_text(
                "[GENERAL]\nExecutionProvider=SLURM\n"
                "TreeMethod=RAXML\nNetworkMethod=MPL\n",
                encoding="utf-8",
            )
            ExistingWorkflowSmokeRunner._adapt_config(
                path, SmokePlan("IQTREE|OTHER", "IQTREE", "OTHER")
            )
            parser = ConfigParser()
            parser.read(path, encoding="utf-8")

        self.assertEqual(parser["GENERAL"]["TreeMethod"], "IQTREE")
        self.assertEqual(parser["GENERAL"]["NetworkMethod"], "OTHER")

    def test_project_interface_validation_uses_profile_contract(self):
        value = CompositionProfileRegistry().load().to_dict()
        value.update({
            "id": "custom_contract",
            "output_paths": ["tasks.py", "main.py"],
            "file_contracts": {},
            "project_contract": {
                "required_files": ["tasks.py", "main.py"],
                "python_reference_interfaces": [{
                    "caller": "main.py",
                    "module": "tasks",
                    "provider": "tasks.py",
                }],
                "local_modules": {"tasks": "tasks.py"},
                "validate_imports_in": ["main.py"],
            },
        })
        profile = CompositionProfile.from_dict(value)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tasks.py").write_text(
                "def infer():\n    return 1\n", encoding="utf-8"
            )
            (root / "main.py").write_text(
                "import tasks\nresult = tasks.infer()\n", encoding="utf-8"
            )

            ExistingWorkflowRewriter._validate_project_interfaces(root, profile)

    def test_project_interface_validation_rejects_missing_local_symbol(self):
        value = CompositionProfileRegistry().load().to_dict()
        value.update({
            "id": "local_symbol_contract",
            "output_paths": ["errors.py", "loader.py"],
            "file_contracts": {},
            "project_contract": {
                "required_files": ["errors.py", "loader.py"],
                "local_modules": {"errors": "errors.py"},
                "validate_imports_in": ["loader.py"],
            },
        })
        profile = CompositionProfile.from_dict(value)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "errors.py").write_text(
                "class OtherError(Exception):\n    pass\n", encoding="utf-8"
            )
            (root / "loader.py").write_text(
                "from errors import RequiredError\n", encoding="utf-8"
            )

            with self.assertRaisesRegex(
                ValueError, "errors.RequiredError"
            ):
                ExistingWorkflowRewriter._validate_project_interfaces(root, profile)

    def test_mapping_preserves_symbols_imported_from_local_modules(self):
        value = CompositionProfileRegistry().load().to_dict()
        value.update({
            "id": "local_import_mapping",
            "required_roles": ["loader", "exceptions"],
            "output_paths": ["loader.py", "errors.py"],
            "file_contracts": {},
            "project_contract": {
                "local_modules": {"errors": "errors.py"},
            },
        })
        profile = CompositionProfile.from_dict(value)
        sources = {
            "loader.py": "from errors import RequiredError\n",
            "errors.py": "class RequiredError(Exception):\n    pass\n",
        }
        response = json.dumps({
            "workflow": "local_import_mapping",
            "files": [
                {
                    "path": "loader.py", "role": "loader",
                    "source_files": ["loader.py"], "preserve": [],
                    "remove": [], "required_interfaces": [],
                },
                {
                    "path": "errors.py", "role": "exceptions",
                    "source_files": ["errors.py"], "preserve": [],
                    "remove": ["RequiredError"], "required_interfaces": [],
                },
            ],
        })

        mapping = ExistingWorkflowRewriter._parse_mapping(
            response, sources, profile
        )
        errors = next(
            item for item in mapping["files"] if item["path"] == "errors.py"
        )
        self.assertIn("RequiredError", errors["preserve"])
        self.assertNotIn("RequiredError", errors["remove"])

    def test_default_input_resolution_uses_profile_candidates(self):
        value = CompositionProfileRegistry().load().to_dict()
        value["id"] = "custom_input"
        value["input_contract"] = {
            "default_candidates": ["fixtures/example"],
            "staged_directories": ["data"],
            "required_globs": ["*.fa"],
        }
        profile = CompositionProfile.from_dict(value)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            expected = source / "fixtures" / "example"
            expected.mkdir(parents=True)

            selected = ExistingWorkflowRewriter._resolve_test_input(
                source, None, profile
            )

        self.assertEqual(selected, expected.resolve())

    def test_runtime_diagnosis_uses_profile_rules(self):
        profile = CompositionProfileRegistry().load()
        plan = SmokePlan.from_composition(profile)
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            for relative in ("apps.py", "parsl_workflow.py", "bioconfig.py"):
                (sandbox / relative).write_text("# generated\n", encoding="utf-8")

            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", "RAxML alignment failed", sandbox, plan
            )

        self.assertEqual(summary, "rewritten RAxML stage failure")
        self.assertEqual(
            set(affected), {"apps.py", "parsl_workflow.py", "bioconfig.py"}
        )
        self.assertEqual(
            ExistingWorkflowSmokeRunner._failure_category(summary, False, plan),
            "raxml_stage",
        )

    def test_runtime_diagnoses_missing_local_import_as_code_failure(self):
        profile = CompositionProfileRegistry().load()
        plan = SmokePlan.from_composition(profile)
        stderr = (
            'Traceback (most recent call last):\n'
            '  File "/workspace/project/bioconfig.py", line 1, in <module>\n'
            '    from appsexception import JsonMissingData\n'
            "ImportError: cannot import name 'JsonMissingData' from "
            "'appsexception' (/workspace/project/appsexception.py)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "bioconfig.py").write_text("", encoding="utf-8")
            (sandbox / "appsexception.py").write_text("", encoding="utf-8")

            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox, plan
            )

        self.assertEqual(
            set(affected), {"bioconfig.py", "appsexception.py"}
        )
        self.assertEqual(
            summary, "rewritten local Python symbol import failure"
        )

    def test_runtime_diagnoses_keyerror_as_cross_file_config_contract(self):
        profile = CompositionProfileRegistry().load()
        plan = SmokePlan.from_composition(profile)
        stderr = (
            'Traceback (most recent call last):\n'
            '  File "/workspace/project/parsl_workflow.py", line 78, in prepare_to_run\n'
            "    method = basedir['network_method']\n"
            "KeyError: 'network_method'\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            (sandbox / "parsl_workflow.py").write_text("", encoding="utf-8")
            (sandbox / "bioconfig.py").write_text("", encoding="utf-8")

            affected, summary = ExistingWorkflowSmokeRunner.diagnose(
                "", stderr, sandbox, plan
            )

        self.assertEqual(
            set(affected), {"parsl_workflow.py", "bioconfig.py"}
        )
        self.assertEqual(summary, "rewritten workflow runtime failure")

    def test_content_validation_accepts_required_helper_class(self):
        value = CompositionProfileRegistry().load().to_dict()
        value["file_contracts"]["parsl_workflow.py"][
            "required_functions"
        ] = ["main", "CircularList"]
        profile = CompositionProfile.from_dict(value)

        ExistingWorkflowRewriter._validate_content(
            "parsl_workflow.py",
            "class CircularList:\n    pass\n\ndef main():\n    return None\n",
            profile,
        )

    def test_project_index_discovers_code_structure_and_skips_run_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "import pathlib\n"
                "from helper import helper\n"
                "@python_app\n"
                "def infer():\n"
                "    return pathlib.Path('tree')\n",
                encoding="utf-8",
            )
            (root / "config").mkdir()
            (root / "config" / "default.ini").write_text(
                "[GENERAL]\n", encoding="utf-8"
            )
            (root / "helper.py").write_text(
                "def helper(): return 1\n", encoding="utf-8"
            )
            (root / "unused.py").write_text(
                "def unused(): return 1\n", encoding="utf-8"
            )
            (root / "runs").mkdir()
            (root / "runs" / "generated.py").write_text(
                "def generated(): pass\n", encoding="utf-8"
            )

            index = ProjectIndex.build(root)

        by_path = {item.path: item for item in index.files}
        self.assertIn("apps.py", by_path)
        self.assertIn("config/default.ini", by_path)
        self.assertNotIn("runs/generated.py", by_path)
        self.assertIn("infer", by_path["apps.py"].definitions)
        self.assertIn("python_app", by_path["apps.py"].decorators)
        self.assertIn("pathlib.Path", by_path["apps.py"].calls)
        closure = set(index.dependency_closure({"apps.py"}))
        self.assertIn("helper.py", closure)
        self.assertNotIn("unused.py", closure)

    def test_default_profile_round_trip(self):
        profile = CompositionProfileRegistry().load()
        restored = CompositionProfile.from_dict(profile.to_dict())

        self.assertEqual(restored, profile)
        self.assertEqual(profile.profile_id, "raxml_astral_snaq")
        self.assertEqual(
            profile.workflow_description,
            "RAxML -> ASTRAL -> SNaQ",
        )

    def test_default_profile_accepts_matching_natural_language_request(self):
        profile = CompositionProfileRegistry().load()
        validate_prompt_for_profile(
            "Create a workflow with RAxML, ASTRAL and SNaQ.",
            profile,
        )

    def test_default_profile_rejects_an_excluded_tool(self):
        profile = CompositionProfileRegistry().load()
        with self.assertRaisesRegex(ValueError, "iqtree"):
            validate_prompt_for_profile(
                "Create a workflow with RAxML and IQ-TREE.",
                profile,
            )
        with self.assertRaisesRegex(ValueError, "iqtree"):
            validate_prompt_for_profile(
                "Create a workflow with RAxML, ASTRAL, SNaQ and iqtree2",
                profile,
            )

    def test_conflicting_workflow_request_fails_before_calling_the_model(self):
        def generate(_prompt, _label):
            self.fail("The model was called for a conflicting workflow request.")

        planner = DynamicCompositionPlanner(generate)
        for request in (
            "Create a workflow with RAxML, MrBayes and SNaQ",
            "Crie um workflow com MrBayes, raxmlHPC e SNaQ",
        ):
            with self.subTest(request=request):
                with self.assertRaisesRegex(
                    ValueError, "both infer gene trees from sequence alignments"
                ) as error:
                    planner.plan(request, None, None)
                self.assertIn("RAxML", str(error.exception))
                self.assertIn("MrBayes", str(error.exception))
                self.assertIn("separate workflows", str(error.exception))

    def test_plain_workflow_request_cannot_silently_omit_a_tool(self):
        profile = CompositionProfileRegistry().load()
        with self.assertRaisesRegex(ValueError, "omitted tools requested.*BUCKy"):
            DynamicCompositionPlanner._validate_request_alignment(
                "Create a workflow with RAxML, ASTRAL, BUCKy and SNaQ",
                profile.selected_tools,
            )

    def test_mbsum_without_posterior_samples_fails_before_calling_the_model(self):
        def generate(_prompt, _label):
            self.fail("The model was called for a missing inference prerequisite.")

        planner = DynamicCompositionPlanner(generate)
        for request, method in (
            ("Create a workflow with RAxML, MBSUM, BUCKy and SNaQ", "RAxML"),
            ("Create a workflow with IQ-TREE, BUCKy and SNaQ", "IQ-TREE"),
        ):
            with self.subTest(request=request):
                with self.assertRaisesRegex(
                    ValueError, "MBSUM,? (?:which )?requires posterior_tree_samples"
                ) as error:
                    planner.plan(request, None, None)
                self.assertIn(
                    f"{method} produces gene_tree_collection", str(error.exception)
                )
                self.assertIn("Choose MrBayes", str(error.exception))

    def test_artifact_plan_checks_inference_requirements_for_model_selected_tools(self):
        planner = ArtifactCompositionPlanner()
        with self.assertRaisesRegex(ValueError, "Posterior tree samples come from Bayesian"):
            planner.plan([{"tool": "RAxML"}, {"tool": "MBSUM"}])
        planner.validate_inference_inputs(
            planner.tools.plain_request_tools("MrBayes, MBSUM, BUCKy, Quartet MaxCut and SNaQ")
        )

    def test_ordered_bucky_to_astral_requests_fail_before_the_model(self):
        def generate(_prompt, _label):
            self.fail("The model was called for an incompatible explicit connection.")

        planner = DynamicCompositionPlanner(generate)
        for request in (
            "Create a workflow with MrBayes, BUCKy and ASTRAL",
            "Create a workflow with MrBayes -> BUCKy -> ASTRAL",
            "Create a workflow with MrBayes → BUCKy → ASTRAL",
        ):
            with self.subTest(request=request):
                with self.assertRaisesRegex(ValueError, "BUCKy -> ASTRAL") as error:
                    planner.plan(request, None, None)
                self.assertIn("BUCKy produces quartet concordance factors", str(error.exception))
                self.assertIn("ASTRAL requires gene tree collection", str(error.exception))

    def test_sequential_maxcut_to_astral_fails_before_the_model(self):
        def generate(_prompt, _label):
            self.fail("The model was called for a species-tree to gene-tree connection.")

        request = "Create a sequential workflow with IQ-TREE, Quartet MaxCut and ASTRAL"
        with self.assertRaisesRegex(ValueError, "Quartet MaxCut -> ASTRAL") as error:
            DynamicCompositionPlanner(generate).plan(request, None, None)
        self.assertIn("Quartet MaxCut produces species tree", str(error.exception))
        self.assertIn("ASTRAL requires gene tree collection", str(error.exception))

        steps = [
            {"id": "trees", "tool": "IQ-TREE"},
            {"id": "qmc", "tool": "Quartet MaxCut", "depends_on": ["trees"]},
            {"id": "astral", "tool": "ASTRAL", "depends_on": ["qmc"]},
        ]
        with self.assertRaisesRegex(ValueError, "Quartet MaxCut -> ASTRAL"):
            ArtifactCompositionPlanner().plan(steps)

    def test_planner_retries_incompatible_edge_and_accepts_separate_branches(self):
        steps = [
            {"id": "trees", "tool": "MrBayes", "role": "gene_trees"},
            {
                "id": "quartets", "tool": "BUCKy", "role": "quartets",
                "depends_on": ["trees"],
            },
            {
                "id": "species", "tool": "ASTRAL", "role": "species_tree",
                "depends_on": ["quartets"],
            },
        ]
        response = {
            "id": "bayesian_branches",
            "steps": steps,
            "required_roles": ["scientific_apps"],
            "role_default_sources": {"scientific_apps": "apps.py"},
            "output_paths": ["apps.py"],
            "workload_suffix": "MRBAYES|NONE",
        }
        rejected = json.dumps(response)
        steps[-1]["depends_on"] = ["trees"]
        corrected = json.dumps(response)
        responses = iter((rejected, corrected))
        prompts = []

        def generate(prompt, _label):
            prompts.append(prompt)
            return next(responses)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "apps.py").write_text(
                "def mrbayes(): pass\ndef bucky(): pass\ndef astral(): pass\n",
                encoding="utf-8",
            )
            planned = DynamicCompositionPlanner(generate).plan(
                "Use MrBayes as the common producer for separate BUCKy and ASTRAL branches",
                ProjectIndex.build(root),
                CompositionProfileRegistry().load(),
            )

        self.assertEqual(len(prompts), 2)
        self.assertIn("The connection BUCKy -> ASTRAL is incompatible", prompts[1])
        self.assertEqual(
            [step.depends_on for step in planned.profile.steps],
            [(), ("trees",), ("trees",)],
        )

    def test_plain_workflow_request_does_not_treat_negated_tool_as_selected(self):
        catalog = ToolCatalog()
        self.assertEqual(
            catalog.plain_request_tools(
                "Create a workflow with RAxML and SNaQ without MrBayes"
            ),
            [],
        )

    def test_default_profile_rejects_a_partial_composition(self):
        profile = CompositionProfileRegistry().load()
        with self.assertRaisesRegex(ValueError, "Missing profile tools"):
            validate_prompt_for_profile("Create a workflow with RAxML.", profile)

    def test_workload_file_must_use_composition_suffix(self):
        profile = CompositionProfileRegistry().load()
        with self.assertRaisesRegex(ValueError, "@RAXML\\|MPL"):
            ExistingWorkflowRewriter._validate_content(
                "config/work.config", "input@RAxML|SNaQ\n", profile
            )

        ExistingWorkflowRewriter._validate_content(
            "config/work.config", "input@RAXML|MPL\n", profile
        )

    def test_entrypoint_rejects_app_calls_outside_composition(self):
        profile = CompositionProfileRegistry().load()
        with self.assertRaisesRegex(ValueError, "plot_networks"):
            ExistingWorkflowRewriter._validate_content(
                "parsl_workflow.py",
                "import apps\ndef main():\n    return apps.plot_networks()\n",
                profile,
            )

    def test_mapping_validation_uses_profile_contract(self):
        value = {
            "id": "custom_tool",
            "display_name": "Custom tool",
            "description": "Test profile",
            "steps": [
                {
                    "id": "custom",
                    "tool": "CustomTool",
                    "role": "analysis",
                    "depends_on": [],
                }
            ],
            "required_roles": ["scientific_apps"],
            "role_default_sources": {"scientific_apps": "apps.py"},
            "output_paths": ["apps.py"],
            "obsolete_output_paths": [],
            "excluded_tools": {},
            "workload_suffix": "CUSTOM|NONE",
            "runtime_target": "test",
        }
        profile = CompositionProfile.from_dict(value)
        response = json.dumps({
            "workflow": "custom_tool",
            "summary": "custom",
            "files": [{
                "path": "apps.py",
                "role": "scientific_apps",
                "source_files": ["apps.py"],
                "preserve": [],
                "remove": [],
                "required_interfaces": [],
            }],
        })

        mapping = ExistingWorkflowRewriter._parse_mapping(
            response, {"apps.py": "def custom(): pass\n"}, profile
        )

        self.assertEqual(mapping["workflow"], "custom_tool")
        self.assertEqual([item["path"] for item in mapping["files"]], ["apps.py"])

    def test_registry_lists_profiles_without_loading_unrelated_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = CompositionProfileRegistry().load().to_dict()
            (root / "one.json").write_text(
                json.dumps({**source, "id": "one"}), encoding="utf-8"
            )
            (root / "notes.txt").write_text("ignored", encoding="utf-8")

            self.assertEqual(CompositionProfileRegistry(root).available(), ("one",))

    def test_rewrite_persists_request_and_composition_contract(self):
        mapping = {
            "workflow": "raxml_astral_snaq",
            "summary": "baseline",
            "files": [
                {"path": "config/default.ini", "role": "configuration", "source_files": ["config/default.ini"]},
                {"path": "config/work.config", "role": "workload", "source_files": ["config/work.config"]},
                {"path": "config/parsl.env", "role": "worker_environment", "source_files": ["config/parsl.env"]},
                {"path": "bioconfig.py", "role": "configuration_loader", "source_files": ["bioconfig.py"]},
                {"path": "infra_manager.py", "role": "infrastructure", "source_files": ["infra_manager.py"]},
                {"path": "apps.py", "role": "scientific_apps", "source_files": ["apps.py"]},
                {"path": "parsl_workflow.py", "role": "workflow_entrypoint", "source_files": ["parsl_workflow.py"]},
                {"path": "scripts/snaq.jl", "role": "snaq_script", "source_files": ["scripts/snaq.jl"]},
            ],
        }
        for item in mapping["files"]:
            item.update(preserve=[], remove=[], required_interfaces=[])
        outputs = {
            "config/default.ini": "[GENERAL]\nEnviron=parsl.env\nWorkload=work.config\n",
            "config/work.config": "input@RAXML|MPL\n",
            "config/parsl.env": "export PATH=/usr/bin\n",
            "bioconfig.py": (
                "def load(workflow_path):\n"
                "    environ = ''\n"
                "    return environ\n"
            ),
            "infra_manager.py": "def workflow_config(config):\n    return config\n",
            "apps.py": "\n".join(
                f"def {name}():\n    return 1\n"
                for name in (
                    "setup_phylip_data", "raxml", "setup_tree_output",
                    "astral", "snaq", "create_folders",
                )
            ),
            "parsl_workflow.py": "def raxml_snaq():\n    return None\n",
            "scripts/snaq.jl": "println(\"snaq\")\n",
        }
        def generate(_prompt, label):
            if label == "Workflow rewrite: mapping":
                return json.dumps(mapping)
            relative = label.removeprefix("Workflow rewrite: ").split(" (attempt", 1)[0]
            return outputs[relative]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            for relative, content in outputs.items():
                path = source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            result = ExistingWorkflowRewriter(
                workspace=root / "workspace",
                llm_generate=generate,
            ).rewrite(
                source,
                prompt="Create a workflow with RAxML, ASTRAL and SNaQ.",
            )
            request = json.loads(
                (result.internal_root / "request.json").read_text(encoding="utf-8")
            )
            composition = json.loads(
                (result.internal_root / "composition.json").read_text(encoding="utf-8")
            )
            result_metadata = json.loads(
                (result.internal_root / "result.json").read_text(encoding="utf-8")
            )
            project_index = json.loads(
                (result.internal_root / "project_index.json").read_text(encoding="utf-8")
            )
            scientific_index = json.loads(
                (result.internal_root / "scientific_interface_index.json").read_text(
                    encoding="utf-8"
                )
            )
            transformations = json.loads(
                (result.internal_root / "transformations.json").read_text(
                    encoding="utf-8"
                )
            )
            resumed = ExistingWorkflowRewriter(
                workspace=root / "workspace",
                llm_generate=lambda _prompt, _label: self.fail(
                    "resume must not regenerate validated files"
                ),
            ).rewrite(source, resume_id=result.rewrite_id)

        self.assertEqual(request["profile_id"], "raxml_astral_snaq")
        self.assertIn("RAxML", request["prompt"])
        self.assertEqual(composition["id"], "raxml_astral_snaq")
        self.assertEqual(result_metadata["workflow"], "raxml_astral_snaq")
        self.assertIn(
            "apps.py", {item["path"] for item in project_index["files"]}
        )
        self.assertEqual(scientific_index["schema_version"], 1)
        self.assertEqual(
            scientific_index["composition_observation"]["structural_status"],
            "unresolved",
        )
        self.assertEqual(
            scientific_index["composition_observation"]["execution_status"],
            "not_tested",
        )
        self.assertIn(
            "raxml", {
                tool_id
                for item in scientific_index["functions"]
                for tool_id in item["tool_ids"]
            },
        )
        self.assertEqual(
            transformations["runtime_adapter"], "phyloflow-docker"
        )
        self.assertIn(
            "container_worker_environment",
            {item["rule"] for item in transformations["transformations"]},
        )
        self.assertEqual(resumed.rewrite_id, result.rewrite_id)


if __name__ == "__main__":
    unittest.main()
