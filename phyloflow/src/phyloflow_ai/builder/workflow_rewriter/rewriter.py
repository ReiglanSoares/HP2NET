from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import uuid

from ...config import LLM_CONTEXT_SIZE, LLM_MAX_OUTPUT_TOKENS
from ...llm import generate_text
from .composition import (
    DEFAULT_COMPOSITION_ID,
    CompositionProfile,
    CompositionProfileRegistry,
    RewriteRequest,
    validate_prompt_for_profile,
)
from .project_index import ProjectIndex
from .content_validator import ContentValidator
from .scientific_interface import ScientificInterfaceIndex
from .planner import DynamicCompositionPlanner
from .local_decorators import restore_local_decorators
from .parsl_orchestration import render_scientific_branch, render_workflow
from . import quartet_binding
from .runtime import ExistingWorkflowSmokeRunner, RewriteSmokeResult, SmokePlan
from .runtime_adapter import AppliedTransformation, runtime_adapter_for
from .source_header import compact_source_header
from .tool_catalog import ToolCatalog
from .transformation_synthesizer import TransformationSynthesizer

ROLE_ALIASES = {
    "config": "configuration",
    "default_config": "configuration",
    "default_configuration": "configuration",
    "config_loader": "configuration_loader",
    "configuration_parser": "configuration_loader",
    "bioconfig": "configuration_loader",
    "infra": "infrastructure",
    "parsl_infrastructure": "infrastructure",
    "apps": "scientific_apps",
    "scientific_applications": "scientific_apps",
    "tasks": "scientific_apps",
    "workflow": "workflow_entrypoint",
    "entrypoint": "workflow_entrypoint",
    "main": "workflow_entrypoint",
    "snaq": "snaq_script",
    "julia_script": "snaq_script",
    "work_config": "workload",
    "workload_config": "workload",
    "workload_specification": "workload",
}

REWRITE_LAYOUT_VERSION = 4


@dataclass(frozen=True)
class RewriteResult:
    rewrite_id: str
    project_root: Path
    internal_root: Path
    files: tuple[str, ...]
    smoke_result: RewriteSmokeResult | None = None


class ExistingWorkflowRewriter:
    """Rewrite a focused workflow from existing source without plugin synthesis.

    The model is allowed to organize and remove unrelated branches, but every
    generated file is grounded in explicitly mapped original files.  Prompts and
    responses are retained outside the visible project for auditability.
    """

    def __init__(self, workspace="phyloflow_workspace", llm_generate=None):
        self.workspace = Path(workspace).resolve()
        self.llm_generate = llm_generate or self._generate

    @staticmethod
    def _write_scientific_interface_index(
        internal_root, index, composition, *, execution_verified=False
    ):
        target = internal_root / "scientific_interface_index.json"
        if target.is_file() and not execution_verified:
            try:
                previous = json.loads(target.read_text(encoding="utf-8"))
                execution_verified = (
                    previous.get("composition_observation", {}).get(
                        "execution_status"
                    ) == "verified"
                )
            except (OSError, ValueError, TypeError):
                pass
        result_path = internal_root / "result.json"
        if result_path.is_file() and not execution_verified:
            try:
                previous_result = json.loads(
                    result_path.read_text(encoding="utf-8")
                )
                execution_verified = (
                    previous_result.get("workflow") == composition.profile_id
                    and previous_result.get("smoke_test", {}).get("passed") is True
                )
            except (OSError, ValueError, TypeError):
                pass
        value = index.to_dict()
        value["composition_observation"] = index.observe_composition(
            composition, execution_verified=execution_verified
        )
        target.write_text(
            json.dumps(value, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def rewrite(self, source_root, instruction="", output_root=None, *,
                prompt="", profile_id=None,
                execute=False, input_path=None, image="phyloflow-runtime:1.2",
                repair_attempts=6, timeout=1200, resume_id=None,
                planning_guidance=""):
        source_root = Path(source_root).resolve()
        if not source_root.is_dir():
            raise ValueError(f"Existing workflow directory not found: {source_root}")
        registry = CompositionProfileRegistry()
        baseline = registry.load(DEFAULT_COMPOSITION_ID)
        planned_composition = None
        project_index = None
        scientific_interface_index = None
        if resume_id:
            resume_name = str(resume_id).strip()
            resume_composition = (
                self.workspace / ".internal" / "workflow_rewrites"
                / resume_name / "composition.json"
            )
            if resume_composition.is_file():
                requested_composition = CompositionProfile.from_dict(
                    json.loads(resume_composition.read_text(encoding="utf-8"))
                )
            else:
                requested_composition = registry.load(
                    profile_id or DEFAULT_COMPOSITION_ID
                )
        elif profile_id:
            requested_composition = registry.load(profile_id)
        elif str(prompt or "").strip():
            if self._is_exact_profile_request(prompt, baseline):
                requested_composition = baseline
            else:
                project_index = ProjectIndex.build(
                    source_root,
                    priority_paths=(
                        set(baseline.role_default_sources.values())
                        | set(baseline.output_paths)
                    ),
                )
                scientific_interface_index = ScientificInterfaceIndex.build(
                    project_index
                )
                planned_composition = DynamicCompositionPlanner(
                    self.llm_generate
                ).plan(
                    prompt,
                    project_index,
                    baseline,
                    scientific_interface_index=scientific_interface_index,
                    planning_guidance=planning_guidance,
                )
                requested_composition = planned_composition.profile
        else:
            requested_composition = baseline
        priority_paths = (
            set(requested_composition.role_default_sources.values())
            | set(requested_composition.output_paths)
        )
        if project_index is None:
            project_index = ProjectIndex.build(
                source_root, priority_paths=priority_paths
            )
        if scientific_interface_index is None:
            scientific_interface_index = ScientificInterfaceIndex.build(
                project_index
            )
        sources = self._load_sources(
            source_root, requested_composition, project_index
        )
        if resume_id:
            rewrite_id = str(resume_id).strip()
            if not re.fullmatch(r"rewrite_[A-Za-z0-9_]+", rewrite_id):
                raise ValueError(f"Invalid rewrite ID: {rewrite_id!r}")
            if output_root:
                raise ValueError("--output cannot be combined with --resume.")
            project_root = self.workspace / "projects" / rewrite_id / "project"
            internal_root = self.workspace / ".internal" / "workflow_rewrites" / rewrite_id
            mapping_path = internal_root / "mapping.json"
            if not project_root.is_dir() or not mapping_path.is_file():
                raise ValueError(f"Rewrite checkpoint not found: {rewrite_id}")
            (internal_root / "project_index.json").write_text(
                json.dumps(project_index.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            composition_path = internal_root / "composition.json"
            if composition_path.is_file():
                composition = CompositionProfile.from_dict(
                    json.loads(composition_path.read_text(encoding="utf-8"))
                )
                if profile_id and profile_id != composition.profile_id:
                    raise ValueError(
                        f"Rewrite {rewrite_id} uses composition profile "
                        f"{composition.profile_id!r}, not {profile_id!r}."
                    )
                if composition.profile_id != DEFAULT_COMPOSITION_ID:
                    composition = DynamicCompositionPlanner.refresh(
                        composition, project_index, baseline
                    )
                    composition_path.write_text(
                        json.dumps(
                            composition.to_dict(), indent=2, ensure_ascii=False
                        ),
                        encoding="utf-8",
                    )
            else:
                composition = requested_composition
            self._validate_source_contract(sources, composition)
            validate_prompt_for_profile(prompt, composition)
            request_path = internal_root / "request.json"
            if request_path.is_file():
                stored_request = json.loads(request_path.read_text(encoding="utf-8"))
                stored_prompt = str(stored_request.get("prompt", "")).strip()
                if prompt and prompt.strip() != stored_prompt:
                    raise ValueError(
                        "--prompt cannot change the composition request of a resumed rewrite."
                    )
                if not prompt:
                    prompt = stored_prompt
            else:
                request = RewriteRequest(
                    prompt=str(prompt or "").strip(),
                    instruction=str(instruction or "").strip(),
                    profile_id=composition.profile_id,
                    runtime_target=image,
                )
                request_path.write_text(
                    json.dumps(request.to_dict(), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            if not composition_path.is_file():
                composition_path.write_text(
                    json.dumps(composition.to_dict(), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
            # Upgrade mappings saved by earlier versions of the rewriter.
            self._complete_required_roles(
                mapping.get("files", []), sources, composition
            )
            mapping = self._parse_mapping(
                json.dumps(mapping), sources, composition
            )
            mapping_path.write_text(
                json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        else:
            composition = requested_composition
            validate_prompt_for_profile(prompt, composition)
            if planned_composition is None:
                composition = DynamicCompositionPlanner.bind_profile_execution(composition)
            self._validate_generated_interface_runtimes(composition)
            rewrite_id = (
                "rewrite_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_"
                + uuid.uuid4().hex[:6]
            )
            project_root = (
                Path(output_root).resolve() if output_root
                else self.workspace / "projects" / rewrite_id / "project"
            )
            internal_root = self.workspace / ".internal" / "workflow_rewrites" / rewrite_id
            project_root.mkdir(parents=True, exist_ok=False)
            (internal_root / "prompts").mkdir(parents=True)
            (internal_root / "responses").mkdir()
            (internal_root / "project_index.json").write_text(
                json.dumps(project_index.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            request = RewriteRequest(
                prompt=str(prompt or "").strip(),
                instruction=str(instruction or "").strip(),
                profile_id=composition.profile_id,
                runtime_target=image,
            )
            (internal_root / "request.json").write_text(
                json.dumps(request.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            (internal_root / "composition.json").write_text(
                json.dumps(composition.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            if planned_composition is not None:
                (internal_root / "prompts" / "composition_planning.txt").write_text(
                    planned_composition.prompt, encoding="utf-8"
                )
                (
                    internal_root / "responses" / "composition_planning.txt"
                ).write_text(planned_composition.response, encoding="utf-8")
            mapping_prompt = self._mapping_prompt(
                sources, instruction, composition, prompt, project_index
            )
            mapping_response = self.llm_generate(mapping_prompt, "Workflow rewrite: mapping")
            (internal_root / "prompts" / "mapping.txt").write_text(
                mapping_prompt, encoding="utf-8"
            )
            (internal_root / "responses" / "mapping.txt").write_text(
                mapping_response, encoding="utf-8"
            )
            mapping = self._parse_mapping(mapping_response, sources, composition)
            (internal_root / "mapping.json").write_text(
                json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8"
            )

        self._validate_generated_interface_runtimes(composition)
        self._write_scientific_interface_index(
            internal_root, scientific_interface_index, composition
        )
        TransformationSynthesizer(self.llm_generate).synthesize_all(
            composition, sources, internal_root
        )

        self._prune_obsolete_outputs(project_root, composition)
        local_import_requirements = self._local_import_requirements(
            mapping, sources, composition
        )
        orchestration = {}
        written = []
        for item in mapping["files"]:
            relative = item["path"]
            target = self._safe_target(project_root, relative)
            binding = composition.project_contract.get("quartet_binding")
            if binding and relative in {binding["caller"], quartet_binding.SCRIPT}:
                content = (
                    self._select_source_orchestration(
                        relative, sources, composition, provenance=orchestration
                    )
                    if relative == binding["caller"] else quartet_binding.TEMPLATE.read_text(encoding="utf-8")
                )
                self._validate_content(relative, content, composition)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                written.append(relative)
                continue
            if item.get("role") == "scientific_apps":
                deterministic = self._compose_scientific_apps(
                    relative, item, sources, composition, internal_root
                )
                if deterministic is not None:
                    self._validate_content(
                        relative, deterministic, composition
                    )
                    self._validate_required_local_symbols(
                        relative,
                        deterministic,
                        local_import_requirements.get(relative, set()),
                    )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(
                        deterministic.rstrip() + "\n", encoding="utf-8"
                    )
                    written.append(relative)
                    continue
            if resume_id and target.is_file():
                existing = target.read_text(encoding="utf-8")
                normalized = self._normalize_for_composition(
                    relative, existing, composition, internal_root, sources=sources
                )
                if normalized != existing:
                    target.write_text(
                        normalized.rstrip() + "\n", encoding="utf-8"
                    )
                try:
                    self._validate_content(
                        relative, normalized, composition
                    )
                    self._validate_required_local_symbols(
                        relative,
                        normalized,
                        local_import_requirements.get(relative, set()),
                    )
                except (SyntaxError, ValueError):
                    # A previous model response may be syntactically parseable but
                    # unusable (for example, just ``apps.py``).  Resume must repair
                    # that checkpoint instead of treating its mere existence as
                    # completion.
                    recovered = self._recover_valid_generation_attempt(
                        internal_root, relative, composition, sources=sources
                    )
                    if recovered is not None:
                        try:
                            self._validate_required_local_symbols(
                                relative,
                                recovered,
                                local_import_requirements.get(relative, set()),
                            )
                        except (SyntaxError, ValueError):
                            recovered = None
                    if recovered is not None:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(
                            recovered.rstrip() + "\n", encoding="utf-8"
                        )
                        written.append(relative)
                        continue
                else:
                    written.append(relative)
                    continue
            deterministic = self._select_source_orchestration(
                relative, sources, composition, provenance=orchestration
            )
            if deterministic is not None:
                self._validate_content(relative, deterministic, composition)
                self._validate_required_local_symbols(
                    relative, deterministic,
                    local_import_requirements.get(relative, set()),
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(deterministic, encoding="utf-8")
                written.append(relative)
                continue
            if resume_id and not target.is_file():
                recovered = self._recover_valid_generation_attempt(
                    internal_root, relative, composition, sources=sources
                )
                if recovered is not None:
                    try:
                        self._validate_required_local_symbols(
                            relative, recovered,
                            local_import_requirements.get(relative, set()),
                        )
                    except (SyntaxError, ValueError):
                        pass
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(recovered.rstrip() + "\n", encoding="utf-8")
                        written.append(relative)
                        continue
            safe = relative.replace("/", "__")
            base_prompt = self._file_prompt(
                relative, item, mapping, sources, instruction,
                composition, prompt,
            )
            content = self._generate_valid_file(
                relative, safe, base_prompt, internal_root,
                composition=composition, sources=sources,
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content.rstrip() + "\n", encoding="utf-8")
            written.append(relative)
            if relative == composition.role_default_sources.get(
                "workflow_entrypoint", "parsl_workflow.py"
            ):
                orchestration.update(entrypoint=relative, renderer="llm")

        self._validate_project_interfaces(project_root, composition)
        self._record_generated_interface_validation(
            internal_root, project_root, composition
        )

        selected_input = None
        if input_path or execute:
            selected_input = self._resolve_test_input(
                source_root, input_path, composition
            )
            self._publish_data_layout(
                project_root, selected_input, composition
            )

        metadata = {
            "rewrite_id": rewrite_id,
            "source_root": str(source_root),
            "project_root": str(project_root),
            "workflow": composition.profile_id,
            "composition": composition.to_dict(),
            "policy": "AI rewrite grounded exclusively in mapped existing workflow sources",
            "files": written,
        }
        entrypoint = composition.role_default_sources.get("workflow_entrypoint", "parsl_workflow.py")
        original_entrypoint = None
        if entrypoint in written:
            entrypoint_path = self._safe_target(project_root, entrypoint)
            original_entrypoint = entrypoint_path.read_bytes()
            orchestration.setdefault("entrypoint", entrypoint)
            orchestration.setdefault("renderer", "resume_or_recovery" if resume_id else "unknown")
            metadata["orchestration"] = orchestration
        (internal_root / "result.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        smoke_result = None
        if execute:
            runner = ExistingWorkflowSmokeRunner(
                self.workspace.parent, image=image, timeout=timeout
            )
            first_attempt = self._next_execution_attempt(internal_root)
            repeated_failures = {}
            for offset in range(repair_attempts):
                attempt = first_attempt + offset
                smoke_result = runner.run(
                    project_root, internal_root, selected_input, attempt,
                    SmokePlan.from_composition(composition),
                )
                if smoke_result.passed:
                    break
                if smoke_result.summary.startswith("Docker engine is unavailable"):
                    raise ValueError(
                        f"{smoke_result.summary}. No generated project files were "
                        f"repaired. See {smoke_result.stderr_path}"
                    )
                if smoke_result.summary.startswith("Smoke-test dataset"):
                    raise ValueError(
                        f"{smoke_result.summary}. No generated project files were "
                        f"repaired. See {smoke_result.stderr_path}"
                    )
                stderr_tail = smoke_result.stderr_path.read_text(
                    encoding="utf-8", errors="replace"
                )[-4000:]
                fingerprint = self._runtime_failure_fingerprint(
                    smoke_result.summary, stderr_tail
                )
                repeated_failures[fingerprint] = (
                    repeated_failures.get(fingerprint, 0) + 1
                )
                if repeated_failures[fingerprint] >= 3:
                    raise ValueError(
                        "Rewritten workflow repeated the same Docker failure 3 "
                        f"times; stopping ineffective repairs. Last diagnosis: "
                        f"{smoke_result.summary}. See {smoke_result.stderr_path}"
                    )
                if offset == repair_attempts - 1:
                    raise ValueError(
                        f"Rewritten workflow did not pass Docker after "
                        f"{repair_attempts} repair attempts in this run: "
                        f"{smoke_result.summary}. See {smoke_result.stderr_path}"
                    )
                self._repair_runtime_failure(
                    project_root, internal_root, mapping, sources, instruction,
                    smoke_result, composition, prompt,
                )
            metadata["smoke_test"] = {
                "passed": smoke_result.passed,
                "attempt": smoke_result.attempt,
                "execution_root": str(smoke_result.execution_root),
            }
            if original_entrypoint is not None:
                orchestration["modified_during_repair"] = (
                    entrypoint_path.read_bytes() != original_entrypoint
                )
            (internal_root / "result.json").write_text(
                json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            if smoke_result.passed:
                self._write_scientific_interface_index(
                    internal_root,
                    scientific_interface_index,
                    composition,
                    execution_verified=True,
                )
                self._record_generated_interface_validation(
                    internal_root,
                    project_root,
                    composition,
                    execution_verified=True,
                )
        return RewriteResult(
            rewrite_id, project_root, internal_root, tuple(written), smoke_result
        )

    _composition_or_default = staticmethod(ContentValidator._composition_or_default)
    _validate_project_interfaces = staticmethod(ContentValidator._validate_project_interfaces)
    _ast_name = staticmethod(ContentValidator._ast_name)
    _reads_first_input = staticmethod(ContentValidator._reads_first_input)
    _validate_required_local_symbols = staticmethod(ContentValidator._validate_required_local_symbols)
    _validate_content = staticmethod(ContentValidator._validate_content)
    _validate_source_parsl_edges = staticmethod(ContentValidator._validate_source_parsl_edges)
    _validate_generated_interface_order = staticmethod(ContentValidator._validate_generated_interface_order)
    _validate_generated_adapter_sources = staticmethod(ContentValidator._validate_generated_adapter_sources)

    @staticmethod
    def _is_exact_profile_request(prompt, profile):
        """Recognize only a plain request for exactly the profile tools."""
        catalog = ToolCatalog()
        profile_tools = [catalog.resolve(tool) for tool in profile.selected_tools]
        if not profile_tools or any(tool is None for tool in profile_tools):
            return False
        expected = [tool["id"] for tool in profile_tools]
        chain = catalog.explicit_tool_chain(prompt)
        if chain:
            return [tool["id"] for tool in chain] == expected
        return {tool["id"] for tool in catalog.plain_request_tools(prompt)} == set(expected)

    def _publish_data_layout(self, project_root, input_path, composition=None):
        """Publish raw and working input copies beside the generated project.

        The workflow's legacy contract is intentionally preserved: work.config
        names the run root and bioconfig.py reads its input/ child.  inputs/ is
        an untouched reference copy; outputs/<run>/input/ is the working copy.
        Existing files are never overwritten, which keeps resume operations and
        completed run results safe.
        """
        project_root = Path(project_root).resolve()
        rewrite_root = project_root.parent
        input_path = Path(input_path).resolve()
        source_data = next(
            (
                candidate for candidate in (
                    input_path / "input", input_path / "Input"
                )
                if candidate.is_dir()
            ),
            input_path,
        )
        dataset_name = re.sub(
            r"(?i)(?:_with)?_outgroup$", "", input_path.name
        ).strip("_- ") or "dataset"
        run_name = f"{dataset_name}_run1"
        master_input = rewrite_root / "inputs" / dataset_name
        working_input = rewrite_root / "outputs" / run_name / "input"
        master_input.mkdir(parents=True, exist_ok=True)
        working_input.mkdir(parents=True, exist_ok=True)

        for source in source_data.iterdir():
            if source.name == ".phyloflow_extracted":
                continue
            for destination_root in (master_input, working_input):
                destination = destination_root / source.name
                if destination.exists():
                    continue
                if source.is_dir():
                    shutil.copytree(source, destination)
                elif source.is_file():
                    shutil.copy2(source, destination)

        workload_path = project_root / "config" / "work.config"
        composition = self._composition_or_default(composition)
        methods = composition.workload_suffix
        try:
            relative_run = (rewrite_root / "outputs" / run_name).relative_to(
                self.workspace.parent
            )
        except ValueError:
            # Custom output roots may not be mounted below /workspace.  In that
            # case retain the generated workload rather than inventing an
            # unusable container path.
            pass
        else:
            container_run = PurePosixPath("/workspace") / PurePosixPath(
                relative_run.as_posix()
            )
            workload_path.write_text(
                f"{container_run}@{methods}\n", encoding="utf-8"
            )

        layout_doc = rewrite_root / "DATA_LAYOUT.md"
        if not layout_doc.exists():
            layout_doc.write_text(
                "# Data layout\n\n"
                f"- `inputs/{dataset_name}/`: preserved copy of the original input.\n"
                f"- `outputs/{run_name}/input/`: working input used by the workflow.\n"
                f"- `outputs/{run_name}/`: generated RAxML, ASTRAL and SNaQ results.\n\n"
                "The workflow contract is unchanged: `work.config` points to the "
                "run root and the workflow reads its `input/` subdirectory.\n",
                encoding="utf-8",
            )

    @staticmethod
    def _next_execution_attempt(internal_root):
        executions = Path(internal_root) / "executions"
        highest = 0
        if executions.is_dir():
            for path in executions.iterdir():
                match = re.fullmatch(r"attempt_(\d+)", path.name)
                if path.is_dir() and match:
                    highest = max(highest, int(match.group(1)))
        return highest + 1

    @staticmethod
    def _runtime_failure_fingerprint(summary, stderr_tail):
        """Identify the failure while ignoring volatile Parsl log metadata."""
        signals = []
        patterns = (
            r"Caught an exception:\s*([^\r\n]+)",
            r"(?m)^((?:ModuleNotFoundError|ImportError|NameError|TypeError|"
            r"ValueError|FileNotFoundError|RuntimeError|KeyError|AttributeError)"
            r":\s*[^\r\n]+)$",
            r"(?m)^(\[ERROR\]\s*[^\r\n]+)$",
        )
        for pattern in patterns:
            signals.extend(re.findall(pattern, stderr_tail))
        normalized_signals = sorted({
            re.sub(r"attempt_\d+", "attempt_N", item).strip()
            for item in signals if item.strip()
        })
        if normalized_signals:
            return str(summary).strip() + "\n" + "\n".join(normalized_signals)

        value = re.sub(r"attempt_\d+", "attempt_N", stderr_tail)
        value = re.sub(
            r"(?m)^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+",
            "",
            value,
        )
        value = re.sub(r"block-\d+/[0-9a-f]+/worker_\d+", "block-N/worker-N", value)
        value = re.sub(r"\btask\s+\d+\b", "task N", value, flags=re.IGNORECASE)
        return str(summary).strip() + "\n" + value.strip()


    @staticmethod
    def _record_generated_interface_validation(
        internal_root, project_root, composition, *, execution_verified=False
    ):
        interfaces = composition.project_contract.get(
            "generated_interfaces", []
        )
        if not interfaces:
            return
        target = Path(internal_root) / "scientific_interface_index.json"
        if not target.is_file():
            return
        project_index = ProjectIndex.build(
            project_root, priority_paths=composition.output_paths
        )
        generated_index = ScientificInterfaceIndex.build(project_index)
        value = json.loads(target.read_text(encoding="utf-8"))
        value["generated_project_observation"] = {
            "status": (
                "execution_verified" if execution_verified
                else "structurally_validated"
            ),
            "interfaces": [
                {
                    **dict(interface),
                    "producer_path": generated_index.function_path(
                        interface["producer_function"], interface["function"]
                    ),
                    "consumer_path": generated_index.function_path(
                        interface["function"], interface["consumer_function"]
                    ),
                }
                for interface in interfaces
            ],
            "composition": generated_index.observe_composition(composition),
        }
        target.write_text(
            json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _generate_valid_file(self, relative, safe, base_prompt, internal_root,
                             max_attempts=5, composition=None, sources=None):
        composition = self._composition_or_default(composition)
        attempts_root = internal_root / "generation_attempts"
        attempts_root.mkdir(parents=True, exist_ok=True)
        prompt = base_prompt
        last_error = None
        repeated = {}
        for attempt in range(1, max_attempts + 1):
            response = self.llm_generate(
                prompt, f"Workflow rewrite: {relative} (attempt {attempt})"
            )
            (attempts_root / f"{safe}.prompt_{attempt}.txt").write_text(
                prompt, encoding="utf-8"
            )
            (attempts_root / f"{safe}.response_{attempt}.txt").write_text(
                response, encoding="utf-8"
            )
            # Keep the latest exchange at the stable audit paths as well.
            (internal_root / "prompts" / f"{safe}.txt").write_text(
                prompt, encoding="utf-8"
            )
            (internal_root / "responses" / f"{safe}.txt").write_text(
                response, encoding="utf-8"
            )
            content = self._normalize_for_composition(
                relative,
                self._extract_content(response, relative),
                composition,
                internal_root,
                sources=sources,
            )
            try:
                self._validate_content(relative, content, composition)
                return content
            except (SyntaxError, ValueError) as error:
                last_error = error
                signature = response.strip()
                repeated[signature] = repeated.get(signature, 0) + 1
                interface_order_error = (
                    "must orchestrate generated interface" in str(error)
                )
                call_contract_error = (
                    "outside the composition contract" in str(error)
                    or "is missing required" in str(error)
                    and " calls:" in str(error)
                )
                if (
                    repeated[signature] >= 2
                    and len(signature) > 200
                    and not (interface_order_error or call_contract_error)
                ):
                    break
                repetition_hint = self._repeated_definition_hint(response)
                minimal_response = self._is_minimal_file_response(
                    response, relative
                )
                if minimal_response:
                    # A deterministic model can otherwise receive the exact same
                    # repair prompt and collapse to the filename on every retry.
                    # Vary the recovery instruction and do not present the
                    # filename as if it were useful code to continue.
                    recovery = (
                        f"RECOVERY PASS {attempt + 1} OF {max_attempts}: the "
                        "previous answer contained zero source code. Re-read "
                        "the authoritative originals and construct the file "
                        "from them now. Do not copy or discuss the rejected "
                        "answer. "
                    )
                    if PurePosixPath(relative).suffix == ".py":
                        recovery += (
                            "The first non-blank line of your answer must be a "
                            "Python source line such as an import, a module "
                            "docstring, an encoding declaration, a decorator, "
                            "a class, or a function definition. "
                        )
                    rejected = ""
                else:
                    recovery = ""
                    rejected = (
                        "REJECTED RESPONSE (for correction):\n"
                        + response[-4000:]
                    )
                if interface_order_error:
                    recovery += (
                        f"GENERATED INTERFACE REPAIR PASS {attempt + 1} OF "
                        f"{max_attempts}: do not preserve the rejected call "
                        "order. Collect every producer future in a list while "
                        "iterating over loci. After that producer loop, call the "
                        "generated adapter with inputs=producer_futures. Follow "
                        "the declared file handoff and downstream calls in the "
                        "CALL CONTRACT above.\n"
                    )
                prompt = (
                    base_prompt
                    + "\n\nYOUR PREVIOUS RESPONSE WAS REJECTED.\n"
                    + f"VALIDATION ERROR: {error}\n"
                    + repetition_hint
                    + recovery
                    + "Return the actual complete file contents. Never answer with "
                    "the filename, a path, an explanation, a summary or a patch. "
                    "Your response must begin with valid file content and contain "
                    "all required implementation.\n"
                    + rejected
                )
        raise ValueError(
            f"Validation failed after {attempt} generation attempt(s) for "
            f"{relative}. Last error: {last_error}. The model did not return "
            "complete usable file content; inspect "
            f"{attempts_root / (safe + '.response_' + str(attempt) + '.txt')}"
        )

    @staticmethod
    def _is_minimal_file_response(response, relative):
        """Return whether a model response is only a file/path label."""
        value = str(response or "").strip().strip("`\"'")
        if not value or "\n" in value or "\r" in value:
            return False
        normalized = value.replace("\\", "/").rstrip("/")
        expected = str(PurePosixPath(relative)).replace("\\", "/")
        return (
            normalized == expected
            or PurePosixPath(normalized).name == PurePosixPath(expected).name
        )

    @staticmethod
    def _repeated_definition_hint(response):
        counts = {}
        for match in re.finditer(
            r"(?m)^(?:async\s+def|def|class)\s+([A-Za-z_]\w*)\b",
            str(response),
        ):
            name = match.group(1)
            counts[name] = counts.get(name, 0) + 1
        repeated = sorted(
            (name, count) for name, count in counts.items() if count > 1
        )
        if not repeated:
            return ""
        detail = ", ".join(
            f"{name} ({count} copies)" for name, count in repeated
        )
        return (
            "STRUCTURAL REPETITION DETECTED: " + detail + ".\n"
            "Start again from the authoritative source and emit exactly one "
            "complete copy of each top-level definition. Do not continue or "
            "restart a partially generated class or function.\n"
        )

    def _recover_valid_generation_attempt(self, internal_root, relative,
                                          composition=None, sources=None):
        composition = self._composition_or_default(composition)
        safe = relative.replace("/", "__")
        attempts_root = Path(internal_root) / "generation_attempts"
        candidates = sorted(
            attempts_root.glob(f"{safe}.response_*.txt"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        ) if attempts_root.is_dir() else []
        for path in candidates:
            response = path.read_text(encoding="utf-8", errors="replace")
            content = self._normalize_for_composition(
                relative,
                self._extract_content(response, relative),
                composition,
                internal_root,
                sources=sources,
            )
            try:
                self._validate_content(relative, content, composition)
            except (SyntaxError, ValueError):
                continue
            return content
        return None


    @staticmethod
    def _normalize_generated_content(relative, content):
        return runtime_adapter_for("phyloflow-docker").normalize(
            relative, content
        ).content

    @staticmethod
    def _compose_source_orchestration(relative, sources, composition, *, use_execution_plan=False):
        """Adapt the recognized HP2NET source branch while retaining BUCKy."""
        steps = composition.project_contract.get("artifact_dag", {}).get("steps", [])
        if not any(step.get("kind") == "source_workflow" for step in steps):
            return None
        interface = next((
            item for item in composition.project_contract.get("generated_interfaces", [])
            if item.get("caller") == relative and item.get("module") == "apps"
            and item.get("producer_function") == "mrbayes"
            and item.get("consumer_function") == "astral"
        ), None)
        if interface is None or relative not in sources or "utils.py" not in sources:
            return None
        port = next((
            port for transformation in interface.get("artifact_transformations", [])
            for port in transformation.get("ports", {}).get("outputs", [])
            if port.get("data_type") == "gene_tree_collection"
        ), {})
        if port.get("path_template") != "{output_dir}/consensus_gene_trees.newick":
            return None
        tree = ast.parse(sources[relative])
        definitions = {
            node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        if not {"main", "prepare_to_run", "mrbayes_snaq"} <= definitions.keys():
            return None

        branch = definitions["mrbayes_snaq"]
        if use_execution_plan:
            plan = composition.project_contract.get("execution_plan")
            if plan is None:
                return None
            source = render_scientific_branch(branch.name, plan)
        else:
            original = sources[relative].splitlines(keepends=True)
            source = "".join(original[branch.lineno - 1:branch.end_lineno])
            edits = [
                ("    ret_tree = list()", "    producer_futures = []\n"
                 "    wait_for_all(prepare_to_run)"),
                ("        ret_mbsum.append(apps.mbsum", "        producer_futures.append(ret_mb)\n"
                 "        ret_mbsum.append(apps.mbsum"),
                ('os.path.join(basedir[\'dir\'], "bucky")',
                 "os.path.join(basedir['dir'], bio_config.bucky_dir)"),
                ("inputs=ret_tree, next_pipe=", "inputs=[ret_ast, ret_post_bucky], next_pipe="),
            ]
            for old, new in edits:
                if source.count(old) != 1:
                    return None
                source = source.replace(old, new, 1)
            start = source.find("    ret_pre_qmc = apps.setup_qmc_data(")
            end = source.find('    logging.info("Using the Maximum Pseudo Likelihood Method")')
            if not 0 <= start < end:
                return None
            name = interface["function"]
            source = source[:start] + (
                "    collection = File(os.path.join(basedir['dir'], bio_config.astral_dir, "
                "'consensus_gene_trees.newick'))\n"
                f"    adapted = apps.{name}(basedir, bio_config, inputs=producer_futures, "
                "outputs=[collection])\n"
                "    ret_ast = apps.astral(basedir, bio_config, inputs=[adapted])\n"
            ) + source[end:]

        main = definitions["main"]
        workload_loop = next((node for node in main.body if isinstance(node, ast.For)), None)
        plot = next((
            node for node in main.body if isinstance(node, ast.If)
            and any(isinstance(child, ast.Call) and
                    ExistingWorkflowRewriter._ast_name(child.func) == "apps.plot_networks"
                    for child in ast.walk(node))
        ), None)
        preparation_loop = next((
            node for node in definitions["prepare_to_run"].body if isinstance(node, ast.For)
        ), None)
        if workload_loop is None or plot is None or preparation_loop is None:
            return None
        dispatch = next((node for node in workload_loop.body if isinstance(node, ast.If)), None)
        prepare_dispatch = next((
            node for node in preparation_loop.body if isinstance(node, ast.If)
            and "quartet_maxcut_dir" in ast.unparse(node)
        ), None)
        if dispatch is None or prepare_dispatch is None:
            return None
        slot = workload_loop.body.index(dispatch)
        workload_loop.body[slot:slot + 1] = ast.parse(
            "if (tree_method, network_method) != ('MRBAYES', 'MPL'):\n"
            "    raise ValueError('This composition requires MRBAYES|MPL')\n"
            "r = mrbayes_snaq(bio_config, basedir, prep)"
        ).body
        main.body[main.body.index(plot):main.body.index(plot) + 1] = plot.orelse
        slot = preparation_loop.body.index(prepare_dispatch)
        preparation_loop.body[slot:slot + 1] = ast.parse(
            "folder_list = [config.mrbayes_dir, config.mbsum_dir, config.bucky_dir, "
            "config.astral_dir, config.snaq_dir]"
        ).body
        circular_list = next((
            node for node in ast.parse(sources["utils.py"]).body
            if isinstance(node, ast.ClassDef) and node.name == "CircularList"
        ), None)
        if circular_list is None:
            return None
        tree.body = [
            node for node in tree.body
            if not (isinstance(node, ast.ImportFrom) and node.module == "utils")
            and (not isinstance(node, ast.FunctionDef)
                 or node.name in {"main", "prepare_to_run"})
        ]
        tree.body[:0] = ast.parse(
            "from typing import Any\nfrom parsl.data_provider.files import File"
        ).body
        first_function = tree.body.index(definitions["prepare_to_run"])
        tree.body[first_function:first_function] = [circular_list, *ast.parse(source).body]
        return ast.unparse(tree) + "\n"

    @classmethod
    def _select_source_orchestration(cls, relative, sources, composition, *, provenance=None):
        provenance = {} if provenance is None else provenance
        plan = composition.project_contract.get("execution_plan")
        if plan:
            try:
                entrypoint = plan.get("entrypoint")
                full_entrypoint = entrypoint and entrypoint["file"] == relative
                planned = (
                    render_workflow(plan, sources.get("utils.py", ""))
                    if full_entrypoint
                    else cls._compose_source_orchestration(
                        relative, sources, composition, use_execution_plan=True
                    )
                )
                if planned is not None:
                    cls._validate_content(relative, planned, composition)
                    compile(planned, relative, "exec")
                    provenance.update(
                        entrypoint=relative,
                        renderer="execution_plan" if full_entrypoint else "execution_plan_with_source_dispatch",
                    )
                    return planned
            except (SyntaxError, ValueError):
                # The template remains a compatibility path for plans that
                # use features the Parsl renderer does not yet support.
                pass
        binding = composition.project_contract.get("quartet_binding")
        if binding and binding["caller"] == relative:
            provenance.update(entrypoint=relative, renderer="quartet_binding")
            return quartet_binding.render_workflow(sources[relative], sources["utils.py"], binding)
        legacy = cls._compose_source_orchestration(relative, sources, composition)
        if legacy is not None:
            provenance.update(entrypoint=relative, renderer="mrbayes_source_orchestration")
        return legacy

    def _compose_scientific_apps(
        self, relative, item, sources, composition, internal_root
    ):
        """Assemble retained source definitions before asking an LLM to copy them."""
        source_paths = [
            path for path in item.get("source_files", ()) if path in sources
        ]
        if not source_paths:
            return None
        primary = source_paths[0]
        content = sources[primary]
        try:
            primary_tree = ast.parse(content, filename=primary)
        except SyntaxError:
            return None
        contract = composition.file_contracts.get(relative, {})
        retained = set(contract.get("required_functions", ()))
        retained.update(contract.get("preserve", ()))
        existing = {
            node.name for node in primary_tree.body
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
        }
        additions = []
        for source_path in source_paths[1:]:
            source = sources[source_path]
            try:
                tree = ast.parse(source, filename=source_path)
            except SyntaxError:
                return None
            lines = source.splitlines(keepends=True)
            for node in tree.body:
                if not isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ) or node.name not in retained or node.name in existing:
                    continue
                if (
                    source_path == "utils.py"
                    and source_path in composition.obsolete_output_paths
                    and node.name in {"Cache", "app_reuse", "tuplify"}
                    and self._app_cache_import(primary_tree) is not None
                ):
                    continue  # The shared normalizer inserts these before decorators.
                starts = [node.lineno]
                starts.extend(
                    decorator.lineno for decorator in getattr(
                        node, "decorator_list", ()
                    )
                )
                additions.append("".join(
                    lines[min(starts) - 1:node.end_lineno]
                ).rstrip())
                existing.add(node.name)
        if additions:
            content = content.rstrip() + "\n\n" + "\n\n".join(additions) + "\n"
        mapped_removals = {
            name for name in item.get("remove", ())
            if re.fullmatch(r"[A-Za-z_]\w*", str(name))
        } - set(contract.get("required_functions", ()))
        content = self._remove_top_level_definitions(
            content, mapped_removals
        )
        binding = composition.project_contract.get("quartet_binding")
        if binding and relative == binding["provider"]:
            content = quartet_binding.render_apps(content)
        content = self._normalize_for_composition(
            relative, content, composition, internal_root, sources=sources
        )
        content = self._remove_forbidden_imports(
            content, set(contract.get("forbidden_imports", ()))
        )
        try:
            self._validate_content(relative, content, composition)
        except (SyntaxError, ValueError):
            return None
        return content

    @staticmethod
    def _app_cache_import(tree):
        return next((
            node for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "utils"
            and {(alias.name, alias.asname) for alias in node.names}
            == {("Cache", None), ("app_reuse", None)}
        ), None)

    @classmethod
    def _inline_app_cache(cls, content, helpers):
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        cache_import = cls._app_cache_import(tree)
        if cache_import is None:
            return content
        referenced = {
            node.id for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
        replacement = ""
        if {"Cache", "app_reuse"} & referenced:
            names = {"Cache", "app_reuse", "tuplify"}
            helper_tree = ast.parse(helpers)
            definitions = [
                node for node in helper_tree.body
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names
            ]
            if {node.name for node in definitions} != names:
                return content
            replacement = "import functools\nimport logging\nlogger = logging.getLogger(__name__)\n\n"
            replacement += "\n\n".join(
                ast.get_source_segment(helpers, node) for node in definitions
            ) + "\n"
        lines = content.splitlines(keepends=True)
        lines[cache_import.lineno - 1:cache_import.end_lineno] = [replacement]
        return "".join(lines)

    @staticmethod
    def _remove_forbidden_imports(content, forbidden):
        if not forbidden:
            return content
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        lines = content.splitlines(keepends=True)
        ranges = []
        for node in tree.body:
            imported = set()
            if isinstance(node, ast.Import):
                imported = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = {node.module.split(".")[0]}
            if imported & forbidden:
                ranges.append((node.lineno - 1, node.end_lineno))
        for start, end in sorted(ranges, reverse=True):
            del lines[start:end]
        return "".join(lines)

    def _normalize_for_composition(self, relative, content, composition,
                                   internal_root, sources=None):
        composition = self._composition_or_default(composition)
        contract = composition.file_contracts.get(relative, {})
        inactive = set(contract.get("inactive_config_attributes", ()))
        if inactive:
            content = self._prune_unused_config_attributes(content, inactive)
        if (
            relative == composition.role_default_sources.get("scientific_apps", "apps.py")
            and "utils.py" in composition.obsolete_output_paths
            and sources and "utils.py" in sources
        ):
            content = self._inline_app_cache(content, sources["utils.py"])
        sliced = self._apply_contract_slice(relative, content, composition)
        if sliced != content:
            self._record_transformations(
                internal_root,
                "composition-contract",
                (AppliedTransformation(
                    file=relative,
                    rule="remove_forbidden_top_level_definitions",
                    before_sha256=hashlib.sha256(
                        content.encode("utf-8")
                    ).hexdigest(),
                    after_sha256=hashlib.sha256(
                        sliced.encode("utf-8")
                    ).hexdigest(),
                ),),
            )
        content = sliced
        dependencies = contract.get("local_decorator_dependencies")
        if dependencies and sources and relative in sources:
            content = restore_local_decorators(content, sources[relative], dependencies)
        content = self._normalize_artifact_handoffs(relative, content, composition)
        content = self._bind_source_artifact_reader(relative, content, composition)
        materialized = self._materialize_plugin_interfaces(
            relative, content, composition, internal_root
        )
        if materialized != content:
            self._record_transformations(
                internal_root,
                "composition-contract",
                (AppliedTransformation(
                    file=relative,
                    rule="materialize_plugin_scientific_interface",
                    before_sha256=hashlib.sha256(
                        content.encode("utf-8")
                    ).hexdigest(),
                    after_sha256=hashlib.sha256(
                        materialized.encode("utf-8")
                    ).hexdigest(),
                ),),
            )
        content = materialized
        adapter = runtime_adapter_for(composition.runtime_target)
        result = adapter.normalize(
            relative, content, composition.runtime_contract
        )
        if result.transformations:
            self._record_transformations(
                internal_root, adapter.adapter_id, result.transformations
            )
        return compact_source_header(result.content) if relative.endswith(".py") else result.content

    @staticmethod
    def _prune_unused_config_attributes(content, inactive):
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        before = ast.dump(tree)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            if node.name == "BioConfig":
                node.body = [
                    item for item in node.body
                    if not (isinstance(item, ast.AnnAssign)
                            and isinstance(item.target, ast.Name) and item.target.id in inactive)
                ]
                for method in node.body:
                    if isinstance(method, ast.FunctionDef) and method.name == "__hash__":
                        for item in ast.walk(method):
                            if isinstance(item, ast.Tuple):
                                item.elts = [
                                    field for field in item.elts
                                    if not (isinstance(field, ast.Attribute)
                                            and isinstance(field.value, ast.Name)
                                            and field.value.id == "self" and field.attr in inactive)
                                ]
            elif node.name == "ConfigFactory":
                for method in node.body:
                    if not isinstance(method, ast.FunctionDef) or method.name != "build_config":
                        continue
                    method.body = [
                        item for item in method.body
                        if not (isinstance(item, ast.Assign) and len(item.targets) == 1
                                and isinstance(item.targets[0], ast.Name)
                                and item.targets[0].id in inactive)
                    ]
                    for item in ast.walk(method):
                        if isinstance(item, ast.Call) and ExistingWorkflowRewriter._ast_name(item.func) == "BioConfig":
                            item.keywords = [keyword for keyword in item.keywords if keyword.arg not in inactive]
        if any(
            isinstance(node.ctx, ast.Load)
            and (node.id if isinstance(node, ast.Name) else node.attr) in inactive
            for node in ast.walk(tree) if isinstance(node, (ast.Name, ast.Attribute))
        ):
            return content
        if ast.dump(tree) == before:
            return content
        candidate = ast.unparse(tree) + "\n"
        try:
            compile(candidate, "bioconfig.py", "exec")
        except SyntaxError:
            return content
        return candidate

    @classmethod
    def _bind_source_artifact_reader(cls, relative, content, composition):
        bindings = {
            item["artifact_input_app"]: item["artifact_input_path_variable"]
            for item in composition.project_contract.get("generated_interfaces", [])
            if item.get("provider") == relative and item.get("artifact_input_app")
            and item.get("artifact_input_path_variable") and item.get("artifact_transformations")
        }
        if not bindings:
            return content
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        edits = []
        for function in tree.body:
            if not isinstance(function, ast.FunctionDef) or function.name not in bindings:
                continue
            if cls._reads_first_input(function):
                continue
            variable = bindings[function.name]
            if not variable.isidentifier():
                continue
            for statement in function.body:
                if any(
                    isinstance(node, ast.Call) and cls._ast_name(node.func) == "open"
                    and node.args and cls._ast_name(node.args[0]) == variable
                    for node in ast.walk(statement)
                ):
                    indent = " " * statement.col_offset
                    edits.append((statement.lineno - 1, (
                        f"{indent}if inputs:\n"
                        f"{indent}    {variable} = getattr(inputs[0], 'filepath', inputs[0])\n"
                    )))
                    break
        lines = content.splitlines(keepends=True)
        for line, binding in sorted(edits, reverse=True):
            lines.insert(line, binding)
        return "".join(lines)


    @classmethod
    def _normalize_artifact_handoffs(cls, relative, content, composition):
        interfaces = [
            item for item in composition.project_contract.get("generated_interfaces", [])
            if item.get("caller") == relative and item.get("artifact_input_app")
            and item.get("artifact_transformations")
        ]
        if not interfaces:
            return content
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        changed = False
        for interface in interfaces:
            adapter = f"{interface['module']}.{interface['function']}"
            receiver = f"{interface['module']}.{interface['artifact_input_app']}"
            for function in tree.body:
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                futures = {
                    target.id for node in ast.walk(function)
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and cls._ast_name(node.value.func) == adapter
                    for target in node.targets if isinstance(target, ast.Name)
                }
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call) or cls._ast_name(node.func) != receiver:
                        continue
                    for keyword in node.keywords:
                        if keyword.arg != "inputs" or not isinstance(keyword.value, (ast.List, ast.Tuple)):
                            continue
                        for index, value in enumerate(keyword.value.elts):
                            if isinstance(value, ast.Name) and value.id in futures:
                                keyword.value.elts[index] = ast.parse(
                                    f"{value.id}.outputs[0]", mode="eval"
                                ).body
                                changed = True
        return ast.unparse(tree) + "\n" if changed else content

    @staticmethod
    def _materialize_plugin_interfaces(
        relative, content, composition, internal_root=None
    ):
        interfaces = composition.project_contract.get(
            "generated_interfaces", ()
        )
        plugins_root = Path(__file__).resolve().parents[2] / "plugins"
        for interface in interfaces:
            if interface.get("provider") != relative:
                continue
            function = str(interface.get("function", "")).strip()
            if not re.fullmatch(r"[A-Za-z_]\w*", function):
                raise ValueError(
                    f"Invalid generated interface function: {function!r}"
                )
            synthesized = (
                Path(internal_root) / "generated_interfaces" / f"{function}.py"
                if internal_root is not None else None
            )
            templates = {
                item.get("source_template")
                for item in interface.get("artifact_transformations", ())
                if item.get("source_template")
            }
            if synthesized is not None and synthesized.is_file():
                rendered = synthesized.read_text(encoding="utf-8").strip()
                rendered = TransformationSynthesizer.validate(rendered, interface)
            elif not templates:
                continue
            elif len(templates) != 1:
                raise ValueError(
                    f"Generated interface {interface.get('function')} has "
                    "multiple plugin source templates"
                )
            else:
                template_relative = Path(next(iter(templates)))
                template_path = (plugins_root / template_relative).resolve()
                if (
                    template_relative.is_absolute()
                    or ".." in template_relative.parts
                    or plugins_root.resolve() not in template_path.parents
                    or not template_path.is_file()
                ):
                    raise ValueError(
                        f"Unsafe or missing plugin source template: "
                        f"{template_relative}"
                    )
                rendered = template_path.read_text(encoding="utf-8").replace(
                    "__INTERFACE_FUNCTION__", function
                ).strip()
            compile(rendered, f"{function}.py", "exec")
            content = ExistingWorkflowRewriter._remove_top_level_definitions(
                content, {function}
            ).rstrip() + "\n\n" + rendered + "\n"
            if (
                str(interface.get("producer_tool", "")).casefold()
                == "mrbayes"
                and str(interface.get("consumer_tool", "")).casefold()
                == "astral"
            ):
                content = ExistingWorkflowRewriter._normalize_mrbayes_astral_consumers(
                    content
                )
        return content

    @staticmethod
    def _normalize_mrbayes_astral_consumers(content):
        """Connect the verified consensus collection to ASTRAL and SNaQ."""
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        lines = content.splitlines(keepends=True)
        functions = {
            node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        astral = functions.get("astral")
        if astral is not None:
            start, end = astral.lineno - 1, astral.end_lineno
            segment = "".join(lines[start:end])
            if not re.search(
                r"tree_method\s*==\s*['\"]MRBAYES['\"]", segment
            ):
                marker = re.search(
                    r"(?m)^(?P<indent>\s*)params\s*=.*$", segment
                )
                if marker:
                    indent = marker.group("indent")
                    branch = (
                        f"{indent}elif tree_method == \"MRBAYES\":\n"
                        f"{indent}    tree_output = os.path.join(astral_dir, "
                        "'consensus_gene_trees.newick')\n"
                        f"{indent}    astral_output = os.path.join("
                        "astral_dir, config.astral_output)\n"
                        f"{indent}    if len(mapping) > 0:\n"
                        f"{indent}        map_filename = os.path.join("
                        "astral_dir, 'mapping.dat')\n"
                        f"{indent}        with open(map_filename, 'w') as map_:\n"
                        f"{indent}            for specie in mapping.split(';'):\n"
                        f"{indent}                map_.write(specie.strip() + '\\n')\n"
                        f"{indent}        return f'{{exec_astral}} -i "
                        "{tree_output} -a {map_filename} -o {astral_output}'\n"
                        f"{indent}    return f'{{exec_astral}} -i "
                        "{tree_output} -o {astral_output}'\n"
                    )
                    segment = (
                        segment[:marker.start()] + branch
                        + segment[marker.start():]
                    )
                    lines[start:end] = [segment]

        # Reparse after changing ASTRAL so SNaQ line numbers remain correct.
        updated = "".join(lines)
        try:
            tree = ast.parse(updated)
        except SyntaxError:
            return updated
        lines = updated.splitlines(keepends=True)
        snaq = next((
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "snaq"
        ), None)
        if snaq is not None:
            start, end = snaq.lineno - 1, snaq.end_lineno
            segment = "".join(lines[start:end])
            if (
                re.search(
                    r"tree_method\s*==\s*['\"]MRBAYES['\"]", segment
                )
                and "qmc_output" in segment
            ):
                segment = re.sub(
                    r"(?m)^(?P<indent>\s*)qmc_output\s*=.*$",
                    r"\g<indent>astral_tree = os.path.join("
                    r"work_dir, config.astral_dir, config.astral_output)",
                    segment,
                    count=1,
                ).replace("{qmc_output}", "{astral_tree}")
                lines[start:end] = [segment]
        return "".join(lines)

    @staticmethod
    def _apply_contract_slice(relative, content, composition):
        """Remove excluded top-level definitions without asking the LLM.

        The composition planner already made this deterministic decision. The
        language model remains responsible for rewriting retained scientific
        functions and generated interfaces, not for copying a large file while
        manually omitting dozens of unrelated definitions.
        """
        if not str(relative).endswith(".py"):
            return content
        contract = composition.file_contracts.get(relative, {})
        forbidden = set(contract.get("forbidden_functions", ()))
        if not forbidden:
            return content
        return ExistingWorkflowRewriter._remove_top_level_definitions(
            content, forbidden
        )

    @staticmethod
    def _remove_top_level_definitions(content, names):
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        lines = content.splitlines(keepends=True)
        ranges = []
        for node in tree.body:
            if not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ) or node.name not in names:
                continue
            starts = [node.lineno]
            starts.extend(
                decorator.lineno for decorator in getattr(
                    node, "decorator_list", ()
                )
            )
            ranges.append((min(starts) - 1, node.end_lineno))
        for start, end in sorted(ranges, reverse=True):
            del lines[start:end]
        return "".join(lines)

    @staticmethod
    def _record_transformations(internal_root, adapter_id, transformations):
        audit_path = Path(internal_root) / "transformations.json"
        audit = {
            "schema_version": 1,
            "runtime_adapter": adapter_id,
            "transformations": [],
        }
        if audit_path.is_file():
            try:
                stored = json.loads(audit_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                stored = None
            if isinstance(stored, dict):
                audit["transformations"] = list(
                    stored.get("transformations", [])
                )
        known = {
            (
                item.get("file"), item.get("rule"),
                item.get("before_sha256"), item.get("after_sha256"),
            )
            for item in audit["transformations"]
            if isinstance(item, dict)
        }
        for transformation in transformations:
            item = transformation.to_dict()
            identity = (
                item["file"], item["rule"],
                item["before_sha256"], item["after_sha256"],
            )
            if identity not in known:
                audit["transformations"].append(item)
                known.add(identity)
        audit_path.write_text(
            json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    @staticmethod
    def _validate_generated_interface_runtimes(composition):
        for interface in composition.project_contract.get("generated_interfaces", []):
            for step in interface.get("artifact_transformations", []):
                template = step.get("source_template")
                runtime = step.get("runtime")
                if not template or (runtime == "python" and template.endswith(".py")):
                    continue
                outputs = ", ".join(step.get("produces", []))
                raise ValueError(
                    "The selected runtime does not support this route. "
                    f"Rewrite interface {interface['function']} has no executable "
                    f"binding for artifact step {step['plugin_id']} ({runtime}; "
                    f"template {template}; produces {outputs}). "
                    "This step needs its own executable task and file handoff "
                    "before file generation can continue."
                )

    @staticmethod
    def _resolve_test_input(source_root, input_path, composition=None):
        composition = ExistingWorkflowRewriter._composition_or_default(composition)
        if input_path:
            candidate = Path(input_path).resolve()
            if candidate.is_dir():
                return candidate
            raise ValueError(f"Rewrite smoke-test input not found: {candidate}")
        candidates = tuple(
            source_root / relative
            for relative in composition.input_contract.get(
                "default_candidates", []
            )
        )
        for candidate in candidates:
            if candidate.is_dir():
                return candidate.resolve()
        raise ValueError(
            f"No default dataset for composition {composition.profile_id!r} "
            "was found. Supply --input for the rewrite smoke test."
        )

    def _repair_runtime_failure(self, project_root, internal_root, mapping, sources,
                                instruction, result, composition=None, prompt=""):
        composition = self._composition_or_default(composition)
        by_path = {item["path"]: item for item in mapping["files"]}
        repair_root = internal_root / "repairs" / f"attempt_{result.attempt:03d}"
        (repair_root / "prompts").mkdir(parents=True)
        (repair_root / "responses").mkdir()
        stderr = result.stderr_path.read_text(encoding="utf-8", errors="replace")
        stdout = result.stdout_path.read_text(encoding="utf-8", errors="replace")
        if result.summary == "generated scientific interface runtime failure":
            repaired_interfaces = TransformationSynthesizer(
                self.llm_generate
            ).repair_runtime(
                composition, sources, internal_root, stderr
            )
            if repaired_interfaces:
                providers = {
                    interface.get("provider", "apps.py")
                    for interface in composition.project_contract.get(
                        "generated_interfaces", ()
                    )
                    if interface.get("function") in repaired_interfaces
                }
                for relative in providers:
                    target = self._safe_target(project_root, relative)
                    current = target.read_text(encoding="utf-8")
                    rematerialized = self._normalize_for_composition(
                        relative, current, composition, internal_root, sources=sources
                    )
                    self._validate_content(
                        relative, rematerialized, composition
                    )
                    target.write_text(
                        rematerialized.rstrip() + "\n", encoding="utf-8"
                    )
                return
        selected = [path for path in result.affected_files if path in by_path]
        if not selected:
            selected = [
                path for path, item in by_path.items()
                if item.get("role") in {
                    "configuration_loader", "scientific_apps", "workflow_entrypoint"
                }
            ]
        binding = composition.project_contract.get("quartet_binding")
        if binding:
            bound_paths = {binding["caller"], binding["provider"], quartet_binding.SCRIPT}
            selected = [path for path in selected if path not in bound_paths]
            if not selected:
                raise ValueError(
                    "The deterministic quartet route failed during Docker execution. "
                    f"Inspect {result.stderr_path} for the failing task; the bound "
                    "workflow files were preserved."
                )
        user_prompt = prompt
        interface_context = "\n\n".join(
            f"===== CURRENT {path} =====\n"
            f"{self._safe_target(project_root, path).read_text(encoding='utf-8').rstrip()}"
            for path in selected
            if self._safe_target(project_root, path).is_file()
        )
        pending_writes = []
        for relative in selected:
            item = by_path[relative]
            target = self._safe_target(project_root, relative)
            current = target.read_text(encoding="utf-8")
            originals = "\n\n".join(
                f"===== ORIGINAL {path} =====\n{sources[path].rstrip()}"
                for path in item["source_files"]
            )
            repair_prompt = (
                f"Repair exactly one file in the rewritten "
                f"{composition.workflow_description} "
                f"workflow: {relative}. The Docker execution failed. Preserve the original "
                "workflow architecture and scientific commands. Correct the concrete runtime "
                "cause using the authoritative originals and complete workflow map. "
                f"Do not restore tools excluded by the composition profile: "
                f"{', '.join(sorted(composition.excluded_tools))}. "
                "Do not add mocks, bypasses, TODOs or new plugin architecture. Return only the "
                "complete repaired raw file.\n\n"
                + ("USER WORKFLOW REQUEST:\n" + user_prompt.strip() + "\n\n" if user_prompt else "")
                + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
                + "DETERMINISTIC DIAGNOSIS:\n" + result.summary
                + "\n\nSTDERR:\n" + stderr[-10000:]
                + "\n\nSTDOUT TAIL:\n" + stdout[-5000:]
                + "\n\nFILE MAP:\n"
                + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                + "\n\nWORKFLOW MAP:\n"
                + json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
                + self._orchestration_prompt(relative, composition)
                + "\n\nCURRENT REWRITTEN FILE:\n" + current
                + "\n\nCURRENT RELATED INTERFACES:\n" + interface_context
                + "\n\nAUTHORITATIVE ORIGINAL SOURCES:\n" + originals
            )
            safe = relative.replace("/", "__")
            base_prompt = repair_prompt
            last_error = None
            content = None
            for repair_try in range(1, 4):
                response = self.llm_generate(
                    repair_prompt,
                    f"Workflow rewrite repair {result.attempt}: {relative} "
                    f"(try {repair_try})",
                )
                (repair_root / "prompts" / f"{safe}.try_{repair_try}.txt").write_text(
                    repair_prompt, encoding="utf-8"
                )
                (repair_root / "responses" / f"{safe}.try_{repair_try}.txt").write_text(
                    response, encoding="utf-8"
                )
                (repair_root / "prompts" / f"{safe}.txt").write_text(
                    repair_prompt, encoding="utf-8"
                )
                (repair_root / "responses" / f"{safe}.txt").write_text(
                    response, encoding="utf-8"
                )
                candidate = self._normalize_for_composition(
                    relative,
                    self._extract_content(response, relative),
                    composition,
                    internal_root,
                    sources=sources,
                )
                try:
                    self._validate_content(relative, candidate, composition)
                except (SyntaxError, ValueError) as error:
                    last_error = error
                    repair_prompt = (
                        base_prompt
                        + "\n\nTHE PREVIOUS REPAIR RESPONSE WAS REJECTED.\n"
                        + f"VALIDATION ERROR: {error}\n"
                        + "Return only one complete raw file. Do not add a filename, "
                        "introductory comment, explanation, patch markers or Markdown."
                    )
                    continue
                content = candidate
                break
            if content is None:
                raise ValueError(
                    f"Runtime repair validation failed after 3 tries for "
                    f"{relative}. Last error: {last_error}. Existing project file "
                    "was preserved."
                )
            pending_writes.append((target, content))


        for target, content in pending_writes:
            target.write_text(content.rstrip() + "\n", encoding="utf-8")

    @classmethod
    def _load_sources(cls, root, composition=None, project_index=None):
        composition = cls._composition_or_default(composition)
        index = project_index or ProjectIndex.build(
            root,
            priority_paths=(
                set(composition.role_default_sources.values())
                | set(composition.output_paths)
            ),
        )
        seeds = (
            set(composition.role_default_sources.values())
            | set(composition.output_paths)
        )
        sources = index.read_sources(index.dependency_closure(seeds))
        cls._validate_source_contract(sources, composition)
        return sources

    @staticmethod
    def _validate_source_contract(sources, composition):
        required = set(composition.role_default_sources.values())
        missing = sorted(required - set(sources))
        if missing:
            raise ValueError(
                f"Source workflow does not satisfy composition profile "
                f"{composition.profile_id!r}; missing files: {', '.join(missing)}"
            )

    @classmethod
    def _mapping_prompt(cls, sources, instruction, composition=None, prompt="",
                        project_index=None):
        composition = cls._composition_or_default(composition)
        blocks = []
        for path, content in sources.items():
            blocks.append(
                f"===== BEGIN ORIGINAL FILE: {path} =====\n{content.rstrip()}\n"
                f"===== END ORIGINAL FILE: {path} ====="
            )
        schema = {
            "workflow": composition.profile_id,
            "summary": "how the original connection works",
            "files": [{
                "path": "relative output path",
                "role": "one semantic role",
                "source_files": ["original relative path"],
                "preserve": ["functions, classes, sections or behavior to retain"],
                "remove": ["unrelated workflow branches to remove"],
                "required_interfaces": ["cross-file calls that must remain compatible"],
            }],
        }
        return (
            "Map an existing working Parsl phylogenetic workflow into a clean standalone "
            f"{composition.workflow_description} workflow. This phase maps only; "
            "do not output source "
            "code. The later rewrite must preserve the original implementation, commands, "
            "configuration semantics, Parsl dependencies, output layout and tool behavior "
            "wherever they apply. Remove tools excluded by the selected composition: "
            f"{', '.join(sorted(composition.excluded_tools))}. "
            "Include every necessary configuration, loader, infrastructure, scientific app, "
            "entrypoint, workload and supporting script file. Each output must cite its original "
            "source_files. Return one JSON object only.\n\n"
            + ("USER WORKFLOW REQUEST:\n" + prompt.strip() + "\n\n" if prompt else "")
            + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
            + "RESOLVED COMPOSITION:\n"
            + json.dumps(composition.to_dict(), ensure_ascii=False, separators=(",", ":"))
            + "\n\n"
            + (
                "PROJECT INDEX:\n"
                + json.dumps(
                    project_index.to_dict(), ensure_ascii=False, separators=(",", ":")
                )
                + "\n\n"
                if project_index else ""
            )
            + "REQUIRED RESPONSE SHAPE:\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            + "\n\nORIGINAL WORKFLOW SOURCES:\n" + "\n\n".join(blocks)
        )

    @classmethod
    def _parse_mapping(cls, response, sources, composition=None):
        composition = cls._composition_or_default(composition)
        text = cls._strip_fence(response, "json")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(f"Workflow mapping is not valid JSON: {error}") from error
        if not isinstance(value, dict) or value.get("workflow") != composition.profile_id:
            raise ValueError(
                "Workflow mapping must identify " + composition.profile_id + "."
            )
        files = value.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("Workflow mapping must declare output files.")
        cls._complete_required_roles(files, sources, composition)
        cls._apply_minimal_layout(files, sources, composition)
        roles = set()
        seen = set()
        for item in files:
            if not isinstance(item, dict):
                raise ValueError("Every mapped file must be an object.")
            path = str(item.get("path", "")).replace("\\", "/")
            cls._validate_relative(path)
            if path in seen:
                raise ValueError(f"Duplicate mapped output: {path}")
            seen.add(path)
            role = str(item.get("role", "")).strip().lower()
            role = ROLE_ALIASES.get(role, role)
            item["role"] = role
            roles.add(role)
            source_files = item.get("source_files")
            if not isinstance(source_files, list) or not source_files:
                raise ValueError(f"Mapped file {path} has no original source_files.")
            unknown = sorted(set(source_files) - set(sources))
            if unknown:
                raise ValueError(
                    f"Mapped file {path} references unknown sources: {', '.join(unknown)}"
                )
            item["path"] = path
        missing = sorted(composition.required_roles - roles)
        if missing:
            raise ValueError("Workflow mapping is missing roles: " + ", ".join(missing))
        cls._synchronize_local_import_contracts(value, sources, composition)
        value["layout_version"] = REWRITE_LAYOUT_VERSION
        return value

    @classmethod
    def _local_import_requirements(cls, mapping, sources, composition):
        """Return symbols that mapped local modules must continue exporting."""
        local_modules = dict(composition.project_contract.get("local_modules", {}))
        requirements = {provider: set() for provider in local_modules.values()}
        for item in mapping.get("files", []):
            for source_name in item.get("source_files", []):
                content = sources.get(source_name)
                if not content or not source_name.endswith(".py"):
                    continue
                try:
                    tree = ast.parse(content, filename=source_name)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ImportFrom) or not node.module:
                        continue
                    provider = local_modules.get(node.module.split(".")[0])
                    if provider:
                        requirements.setdefault(provider, set()).update(
                            alias.name for alias in node.names if alias.name != "*"
                        )
        return requirements

    @classmethod
    def _synchronize_local_import_contracts(cls, mapping, sources, composition):
        requirements = cls._local_import_requirements(mapping, sources, composition)
        by_path = {item.get("path"): item for item in mapping.get("files", [])}
        for provider, names in requirements.items():
            item = by_path.get(provider)
            if not item or not names:
                continue
            preserve = item.setdefault("preserve", [])
            remove = item.setdefault("remove", [])
            for name in sorted(names):
                if name not in preserve:
                    preserve.append(name)
            item["remove"] = [name for name in remove if name not in names]


    @staticmethod
    def _apply_minimal_layout(files, sources, composition=None):
        """Keep the visible project small while retaining utility source context."""
        composition = ExistingWorkflowRewriter._composition_or_default(composition)
        for item in files:
            if not isinstance(item, dict):
                continue
            for key in (
                "source_files", "preserve", "remove", "required_interfaces"
            ):
                value = item.get(key, [])
                if value is None:
                    item[key] = []
                elif isinstance(value, str):
                    item[key] = [value] if value.strip() else []
                elif isinstance(value, (tuple, set)):
                    item[key] = list(value)
                elif not isinstance(value, list):
                    item[key] = [str(value)]
        files[:] = [
            item for item in files
            if isinstance(item, dict)
            and str(item.get("path", "")).replace("\\", "/")
            in composition.output_paths
        ]
        by_path = {
            str(item.get("path", "")).replace("\\", "/"): item
            for item in files
        }
        mapping_fields = ("preserve", "remove", "required_interfaces")
        for path, contract in composition.file_contracts.items():
            item = by_path.get(path)
            declared_sources = [
                source for source in contract.get("source_files", [path])
                if source in sources
            ]
            if item is None and path in composition.output_paths and declared_sources:
                item = {
                    "path": path,
                    "role": contract.get("role", "supporting_file"),
                    "source_files": declared_sources,
                    "preserve": [],
                    "remove": [],
                    "required_interfaces": [],
                }
                files.append(item)
                by_path[path] = item
            if item is None:
                continue
            for source in contract.get("include_sources", []):
                if source in sources and source not in item["source_files"]:
                    item["source_files"].append(source)
            replace = bool(contract.get("replace_mapping_fields"))
            for field in mapping_fields:
                declared = list(contract.get(field, []))
                if replace:
                    item[field] = declared
                else:
                    current = item.setdefault(field, [])
                    current.extend(value for value in declared if value not in current)

    @classmethod
    def _prune_obsolete_outputs(cls, project_root, composition=None):
        composition = cls._composition_or_default(composition)
        for relative in composition.obsolete_output_paths:
            target = cls._safe_target(project_root, relative)
            if target.is_file():
                target.unlink()

    @staticmethod
    def _complete_required_roles(files, sources, composition=None):
        """Normalize obvious model vocabulary and restore canonical source roles."""
        composition = ExistingWorkflowRewriter._composition_or_default(composition)
        by_path = {}
        for item in files:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path", "")).replace("\\", "/")
            by_path[path] = item
            role = str(item.get("role", "")).strip().lower()
            role = ROLE_ALIASES.get(role, role)
            item["role"] = role
        for role, source_path in composition.role_default_sources.items():
            if source_path not in sources:
                continue
            existing = by_path.get(source_path)
            if existing is None:
                existing = next(
                    (
                        item for item in files if isinstance(item, dict)
                        and source_path in item.get("source_files", [])
                    ),
                    None,
                )
            if existing is not None:

                existing["role"] = role
            else:
                files.append({
                    "path": source_path,
                    "role": role,
                    "source_files": [source_path],
                    "preserve": ["original behavior required by the focused workflow"],
                    "remove": [
                        "branches unrelated to composition profile "
                        + composition.profile_id
                    ],
                    "required_interfaces": [],
                })

    @classmethod
    def _file_prompt(cls, relative, item, mapping, sources, instruction,
                     composition=None, prompt=""):
        composition = cls._composition_or_default(composition)
        source_blocks = []
        for path in item["source_files"]:
            source_blocks.append(
                f"===== BEGIN AUTHORITATIVE ORIGINAL: {path} =====\n"
                f"{sources[path].rstrip()}\n===== END AUTHORITATIVE ORIGINAL: {path} ====="
            )
        directive = composition.file_contracts.get(relative, {}).get(
            "generation_directive", ""
        ).strip()
        focused_directive = "\n\n" + directive if directive else ""
        generated_interfaces = [
            item for item in composition.project_contract.get(
                "generated_interfaces", []
            )
            if relative in {item.get("provider"), item.get("caller")}
        ]
        generated_permission = ""
        if generated_interfaces:
            generated_permission = (
                "\n\nCONTROLLED GENERATION EXCEPTION:\n"
                "The following interfaces are explicitly authorized for this "
                "rewrite because the original source has a declared scientific "
                "gap. Generate only these new functions/calls; do not synthesize "
                "other tools or transformations. User guidance is a specification, "
                "not proof, so implement validation and fail closed:\n"
                + json.dumps(
                    generated_interfaces,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        artifact_dag = composition.project_contract.get("artifact_dag", {})
        artifact_contract = ""
        if (
            artifact_dag.get("status") == "complete"
            and item.get("role") in {
                "scientific_apps", "workflow_entrypoint", "snaq_script",
            }
        ):
            artifact_contract = (
                "\n\nSCIENTIFIC ARTIFACT DAG CONTRACT:\n"
                "This deterministic contract describes scientific data roles, "
                "cardinality and implicit transformations. Preserve its complete "
                "dependency DAG, including multiple inputs to a downstream tool. "
                "Plugin IDs describe capabilities, not a replacement source-code "
                "architecture. Connect the existing Parsl applications through "
                "real file artifacts/futures that implement this contract:\n"
                + json.dumps(
                    artifact_dag, ensure_ascii=False, separators=(",", ":")
                )
            )
        return (
            f"Rewrite exactly one file for the clean "
            f"{composition.workflow_description} project: "
            f"{relative}. Use only the authoritative original sources below. Preserve original "
            "code, names, command construction, configuration semantics and scientific behavior "
            "where they apply. Remove unrelated workflow branches and dead imports. Make only "
            "the minimal consistency changes required after that removal. Do not replace the "
            "original architecture with a new plugin-based architecture. Do not add placeholders, "
            "TODOs, mocks or invented APIs. Keep cross-file interfaces consistent with the map. "
            "Emit every top-level definition exactly once. Never restart or repeat "
            "the file, and do not expand the output beyond the authoritative source "
            "unless an explicit generated-interface contract requires it. "
            "Return only the complete raw file, without Markdown.\n\n"
            + ("USER WORKFLOW REQUEST:\n" + prompt.strip() + "\n\n" if prompt else "")
            + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
            + "THIS FILE MAP:\n"
            + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            + "\n\nCOMPLETE WORKFLOW MAP:\n"
            + json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
            + cls._orchestration_prompt(relative, composition)
            + focused_directive
            + generated_permission
            + artifact_contract
            + "\n\n" + "\n\n".join(source_blocks)
        )

    @staticmethod
    def _orchestration_prompt(relative, composition):
        contract = composition.file_contracts.get(relative, {})
        allowed = contract.get("allowed_module_calls", {})
        required = contract.get("required_module_calls", {})
        interfaces = [
            item for item in composition.project_contract.get("generated_interfaces", [])
            if item.get("caller") == relative
        ]
        if not (allowed or required or interfaces):
            excluded = contract.get("excluded_config_sections", ())
            attributes = contract.get("required_config_attributes", ())
            lines = []
            if excluded:
                lines.append(
                    "Remove loader code for unused tool sections: " + ", ".join(excluded)
                    + ". Remove their unused fields, local assignments, constructor keywords and hash entries."
                )
            if attributes:
                lines.append(
                    "Initialize and pass these BioConfig attributes: " + ", ".join(attributes) + "."
                )
            return "\n\nCONFIGURATION CONTRACT:\n" + "\n".join(lines) if lines else ""
        lines = [
            "CALL CONTRACT (takes precedence over the map and original branches):",
            "Keep shared preparation and all required calls, including auxiliary steps.",
            "Remove branches calling unlisted functions, including optional plotting "
            "when excluded. Preserve waiting for results and cleanup.",
            "Allowed module calls: " + json.dumps(allowed, sort_keys=True),
            "Required module calls: " + json.dumps(required, sort_keys=True),
        ]
        for interface in interfaces:
            input_app = interface.get("artifact_input_app")
            consumer = interface["consumer_function"]
            destination = f"{input_app} -> {consumer}" if input_app else consumer
            lines.append(
                f"Connect {interface['producer_function']} -> {interface['function']} "
                f"-> {destination} through inputs=. "
                "Collect producer futures across all loci if the producer runs in a loop."
            )
            if input_app and interface.get("artifact_transformations"):
                lines.append(
                    f"Pass inputs=[adapter_future.outputs[0]] to {input_app}; "
                    f"pass the preparation future to {consumer}. The first edge carries "
                    "the declared Parsl file; a task result can be None."
                )
            for transformation in interface.get("artifact_transformations", ()):
                for port in transformation.get("ports", {}).get("outputs", ()):
                    if port.get("required", True):
                        lines.append(
                            f"Declare {port['name']} with outputs=[File(...)] on the "
                            f"adapter call. Use the consumer's input location and the "
                            f"declared path template {port.get('path_template', '')}."
                        )
        return "\n\n" + "\n".join(lines)

    @staticmethod
    def _extract_content(response, relative):
        suffix = PurePosixPath(relative).suffix.lstrip(".")
        return ExistingWorkflowRewriter._strip_fence(response, suffix).strip()

    @staticmethod
    def _strip_fence(text, language=""):
        value = str(text).strip()
        match = re.fullmatch(r"```(?:[\w.+-]+)?\s*\n?(.*?)\n?```", value, re.DOTALL)
        if match:
            return match.group(1).strip()

        embedded = re.search(
            r"```(?:[\w.+-]+)?\s*\n(.*?)\n```", value, re.DOTALL
        )
        return embedded.group(1).strip() if embedded else value


    @staticmethod
    def _validate_relative(relative):
        path = PurePosixPath(relative)
        if not relative or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"Unsafe mapped path: {relative!r}")

    @classmethod
    def _safe_target(cls, root, relative):
        cls._validate_relative(relative)
        root = Path(root).resolve()
        target = (root / Path(*PurePosixPath(relative).parts)).resolve()
        if root != target and root not in target.parents:
            raise ValueError(f"Mapped output escapes project root: {relative}")
        return target

    @staticmethod
    def _generate(prompt, label):
        return generate_text(
            prompt,
            label=label,
            context_size=LLM_CONTEXT_SIZE,
            max_output_tokens=LLM_MAX_OUTPUT_TOKENS,
        )
