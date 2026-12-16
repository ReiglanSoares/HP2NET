"""Generate fresh HP2NET rewrites and check their Docker smoke-test results."""

import argparse
import ast
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "phyloflow" / "src"))

from phyloflow_ai.builder.workflow_rewriter import ExistingWorkflowRewriter, ToolCatalog
from phyloflow_ai.builder.workflow_rewriter.parsl_orchestration import render_workflow
from phyloflow_ai.config import LLM_PROVIDER, MODEL_NAME


ASTRAL = "astral/**/astral.tre"
BOOTSTRAP_MANIFEST = "astral/**/BSlistfiles"
BUCKY = "bucky/*.csv"
MAXCUT = "qmc/*.tre"
SNAQ = "snaq/*.out"
PHYLONET = "phylonet/.smoke_input*.nex"


@dataclass(frozen=True)
class Case:
    name: str
    tools: tuple[str, ...]
    outputs: tuple[str, ...] = ()
    rejection: str = ""
    prompt: str = ""
    require_execution_plan: bool = False
    profile_id: str | None = None
    planner_tools: tuple[str, ...] = ()
    forbidden_calls: tuple[str, ...] = ()

    @property
    def request(self):
        return self.prompt or "Create a workflow with " + ", ".join(
            self.tools[:-1]
        ) + " and " + self.tools[-1]


CASES = (
    Case(
        "raxml_astral_snaq", ("RAxML", "ASTRAL", "SNaQ"),
        (ASTRAL, BOOTSTRAP_MANIFEST, SNAQ), require_execution_plan=True,
    ),
    Case(
        "iqtree_astral_snaq", ("IQ-TREE", "ASTRAL", "SNaQ"),
        (ASTRAL, BOOTSTRAP_MANIFEST, SNAQ), require_execution_plan=True,
    ),
    Case("raxml_phylonet", ("RAxML", "PhyloNet"), (PHYLONET,), require_execution_plan=True),
    Case("iqtree_phylonet", ("IQ-TREE", "PhyloNet"), (PHYLONET,), require_execution_plan=True),
    Case(
        "mrbayes_mbsum_bucky_qmc_snaq",
        ("MrBayes", "MBSUM", "BUCKy", "Quartet MaxCut", "SNaQ"),
        (BUCKY, MAXCUT, SNAQ), require_execution_plan=True,
    ),
    Case(
        "mrbayes_astral_snaq", ("MrBayes", "ASTRAL", "SNaQ"),
        (ASTRAL, BUCKY, SNAQ), require_execution_plan=True,
        forbidden_calls=("setup_qmc_data", "quartet_maxcut", "setup_qmc_output"),
    ),
    Case("mrbayes_phylonet", ("MrBayes", "PhyloNet"), (PHYLONET,), require_execution_plan=True),
    Case("raxml_qmc_snaq", ("RAxML", "Quartet MaxCut", "SNaQ"), (MAXCUT, SNAQ)),
    Case("iqtree_qmc_snaq", ("IQ-TREE", "Quartet MaxCut", "SNaQ"), (MAXCUT, SNAQ)),
    Case(
        "reject_conflicting_tree_methods", ("RAxML", "MrBayes", "SNaQ"),
        rejection="Each workflow uses one gene-tree inference method.",
    ),
    Case(
        "reject_mbsum_without_posterior", ("RAxML", "MBSUM", "BUCKy", "SNaQ"),
        rejection="MBSUM requires posterior_tree_samples.",
    ),
    Case(
        "reject_bucky_to_astral", ("MrBayes", "BUCKy", "ASTRAL"),
        rejection="The connection BUCKy -> ASTRAL is incompatible.",
    ),
    Case(
        "reject_maxcut_to_astral", ("IQ-TREE", "Quartet MaxCut", "ASTRAL"),
        rejection="The connection Quartet MaxCut -> ASTRAL is incompatible.",
        prompt="Create a sequential workflow with IQ-TREE, Quartet MaxCut and ASTRAL",
    ),
    Case(
        "reject_partial_profile", ("raxmlHPC", "ASTRAL"),
        rejection="Missing profile tools: SNaQ.", profile_id="raxml_astral_snaq",
    ),
    Case(
        "reject_tool_omitted_by_planner", ("IQ-TREE", "ASTRAL", "SNaQ"),
        rejection="Dynamic composition omitted tools requested by the user: ASTRAL",
        planner_tools=("IQ-TREE", "SNaQ"),
    ),
)


def forbid_generation(_prompt, label):
    raise AssertionError(f"An invalid request reached generation ({label}).")


def check_rejection(case, source, workspace):
    def generate(prompt, label):
        if case.planner_tools and label.startswith("Workflow rewrite: composition planning"):
            return json.dumps({
                "id": "regression_candidate",
                "steps": [
                    {"id": f"step_{i}", "tool": tool}
                    for i, tool in enumerate(case.planner_tools)
                ],
            })
        return forbid_generation(prompt, label)

    rewriter = ExistingWorkflowRewriter(workspace=workspace, llm_generate=generate)
    try:
        rewriter.rewrite(source, prompt=case.request, profile_id=case.profile_id, execute=True)
    except ValueError as error:
        if case.rejection not in str(error):
            raise AssertionError(f"Expected {case.rejection!r}, got {error}") from error
        if workspace.exists():
            raise AssertionError("The invalid request already created a rewrite workspace.")
        return {"diagnosis": str(error)}
    raise AssertionError("The invalid request was accepted.")


def smoke_artifacts(case, dataset):
    artifacts = {}
    for pattern in case.outputs:
        matches = sorted(
            path.relative_to(dataset).as_posix()
            for path in dataset.glob(pattern) if path.is_file() and path.stat().st_size
        )
        if not matches:
            raise AssertionError(f"No nonempty smoke-test artifact matched {pattern!r}.")
        artifacts[pattern] = matches
    return artifacts


def check_orchestration(composition, project, source):
    plan = composition["project_contract"].get("execution_plan", {})
    entrypoint = plan.get("entrypoint")
    if not entrypoint:
        return "no_execution_plan_entrypoint"
    actual = (project / entrypoint["file"]).read_text(encoding="utf-8")
    helpers_path = source / "utils.py"
    helpers = helpers_path.read_text(encoding="utf-8") if helpers_path.is_file() else ""
    try:
        expected = render_workflow(plan, helpers)
    except (SyntaxError, ValueError):
        return "other"
    if ast.dump(ast.parse(actual)) == ast.dump(ast.parse(expected)):
        return "execution_plan"
    return "other"


def check_rewrite(case, args, workspace, record):
    result = ExistingWorkflowRewriter(workspace=workspace).rewrite(
        args.source, prompt=case.request, input_path=args.input,
        image=args.container, execute=True, timeout=args.timeout,
        repair_attempts=args.repair_attempts,
    )
    record.update(rewrite_id=result.rewrite_id, internal_root=str(result.internal_root))
    smoke = result.smoke_result
    if not smoke or not smoke.passed:
        raise AssertionError("Docker smoke test did not pass.")
    project = smoke.execution_root / "project"
    record.update(docker_attempt=smoke.attempt, docker_stderr=str(smoke.stderr_path))
    composition = json.loads((result.internal_root / "composition.json").read_text(encoding="utf-8"))
    metadata = json.loads((result.internal_root / "result.json").read_text(encoding="utf-8"))
    if metadata.get("orchestration"):
        record["orchestration_origin"] = metadata["orchestration"]
    catalog = ToolCatalog()
    expected = {catalog.resolve(tool)["id"] for tool in case.tools}
    actual = {tool["id"] for tool in catalog.selected(composition["steps"])}
    recorded_steps = [step["tool"] for step in composition["steps"]]
    if actual != expected or any(not catalog.resolve(tool) for tool in recorded_steps):
        raise AssertionError(f"Expected {case.tools!r}, got {recorded_steps!r}.")
    record["artifacts"] = smoke_artifacts(case, project / ".smoke_input")
    record["orchestration"] = check_orchestration(composition, project, args.source)
    if case.require_execution_plan and record["orchestration"] != "execution_plan":
        raise AssertionError("The executed entrypoint differs from the execution plan renderer.")
    if case.forbidden_calls:
        entrypoint = composition["role_default_sources"].get("workflow_entrypoint", "parsl_workflow.py")
        workflow = ast.parse((project / entrypoint).read_text(encoding="utf-8"))
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            for node in ast.walk(workflow)
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
        }
        competing = calls.intersection(case.forbidden_calls)
        if competing:
            raise AssertionError("Unexpected competing calls: " + ", ".join(sorted(competing)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List cases without executing any.")
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES])
    parser.add_argument("--negative-only", action="store_true", help="Run only the rejection cases.")
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--input", type=Path, default=ROOT / "phyloflow/example_data/Denv_3_outgroup")
    parser.add_argument("--container", default="phyloflow-runtime:1.2")
    parser.add_argument("--timeout", type=int, default=1200, help="Docker timeout per attempt in seconds.")
    parser.add_argument("--repair-attempts", type=int, default=6, help="Maximum Docker attempts per rewrite.")
    args = parser.parse_args()
    cases = [
        case for case in CASES if (not args.case or case.name in args.case)
        and (not args.negative_only or case.rejection)
    ]
    if not cases:
        parser.error("No cases match the requested selection.")
    if args.list:
        for case in cases:
            kind = "reject" if case.rejection else "rewrite"
            print(f"{case.name:<36} {kind:<7} {case.request}")
        return 0

    args.source = args.source.resolve()
    args.input = args.input.resolve()
    if not args.source.is_dir():
        parser.error(f"Source directory does not exist: {args.source}")
    if args.timeout < 1 or args.repair_attempts < 1:
        parser.error("--timeout and --repair-attempts must be positive.")
    if any(not case.rejection for case in cases):
        if not args.input.is_dir():
            parser.error(f"Input directory does not exist: {args.input}")
        try:
            docker = subprocess.run(
                ["docker", "image", "inspect", args.container],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            parser.error(f"Docker image check failed: {error}")
        if docker.returncode:
            parser.error(f"Docker image check failed: {docker.stderr.strip()}")

    reports_root = ROOT / "phyloflow_workspace/.internal/rewrite_regressions"
    reports_root.mkdir(parents=True, exist_ok=True)
    run_root = Path(mkdtemp(prefix="run_", dir=reports_root))
    report = run_root / "report.json"
    print(f"Report: {report}", flush=True)
    records = []
    for index, case in enumerate(cases, 1):
        workspace = run_root / case.name / "workspace"
        record = {
            "name": case.name, "prompt": case.request, "workspace": str(workspace),
            "kind": "reject" if case.rejection else "rewrite",
        }
        if case.rejection:
            record["planning"] = "fixture" if case.planner_tools else "deterministic"
        else:
            record["llm"] = {"provider": LLM_PROVIDER, "model": MODEL_NAME}
        print(f"[{index}/{len(cases)}] {case.name}", flush=True)
        try:
            if case.rejection:
                record.update(check_rejection(case, args.source, workspace))
            else:
                check_rewrite(case, args, workspace, record)
            record["status"] = "passed"
            print("  PASS", flush=True)
        except Exception as error:
            record.update(status="failed", error=str(error))
            print(f"  FAIL: {error}", flush=True)
        records.append(record)
        report.write_text(json.dumps({
            "source": str(args.source), "input": str(args.input), "container": args.container,
            "selected_cases": [case.name for case in cases], "results": records,
        }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    failures = sum(record["status"] == "failed" for record in records)
    print(f"{len(records) - failures}/{len(records)} cases passed. Report: {report}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
