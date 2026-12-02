from __future__ import annotations

import ast
from configparser import ConfigParser
from dataclasses import dataclass
from datetime import datetime
import json
import io
from pathlib import Path, PurePosixPath
import re
import shutil
import tokenize
import uuid

from ...config import LLM_CONTEXT_SIZE, LLM_MAX_OUTPUT_TOKENS
from ...llm import generate_text
from .runtime import ExistingWorkflowSmokeRunner, RewriteSmokeResult


SOURCE_CANDIDATES = (
    "apps.py", "appsexception.py", "bioconfig.py", "infra_manager.py", "parsl_workflow.py",
    "utils.py", "scripts/snaq.jl", "config/default.ini", "config/slurm.ini",
    "config/work.config", "config/parsl.env", "config/parsl_slurm.env",
    "submit.sh", "submit_on_ssd.sh",
)

REQUIRED_OUTPUT_ROLES = {
    "configuration", "configuration_loader", "infrastructure", "scientific_apps",
    "workflow_entrypoint", "snaq_script", "workload",
}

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

ROLE_DEFAULT_SOURCES = {
    "configuration": "config/default.ini",
    "configuration_loader": "bioconfig.py",
    "infrastructure": "infra_manager.py",
    "scientific_apps": "apps.py",
    "workflow_entrypoint": "parsl_workflow.py",
    "snaq_script": "scripts/snaq.jl",
    "workload": "config/work.config",
}

MINIMAL_OUTPUT_PATHS = {
    "apps.py", "appsexception.py", "bioconfig.py", "infra_manager.py", "parsl_workflow.py",
    "scripts/snaq.jl", "config/default.ini", "config/work.config", "config/parsl.env",
}

OBSOLETE_PUBLISHED_PATHS = {
    "utils.py", "config/slurm.ini", "config/parsl_slurm.env",
    "submit.sh", "submit_on_ssd.sh",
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

    def rewrite(self, source_root, instruction="", output_root=None, *,
                execute=False, input_path=None, image="phyloflow-runtime:1.0",
                repair_attempts=6, timeout=1200, resume_id=None):
        source_root = Path(source_root).resolve()
        if not source_root.is_dir():
            raise ValueError(f"Existing workflow directory not found: {source_root}")
        sources = self._load_sources(source_root)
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
            mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
            # Upgrade mappings saved by earlier versions of the rewriter.
            self._complete_required_roles(mapping.get("files", []), sources)
            mapping = self._parse_mapping(json.dumps(mapping), sources)
            mapping_path.write_text(
                json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        else:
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
            mapping_prompt = self._mapping_prompt(sources, instruction)
            mapping_response = self.llm_generate(mapping_prompt, "Workflow rewrite: mapping")
            (internal_root / "prompts" / "mapping.txt").write_text(
                mapping_prompt, encoding="utf-8"
            )
            (internal_root / "responses" / "mapping.txt").write_text(
                mapping_response, encoding="utf-8"
            )
            mapping = self._parse_mapping(mapping_response, sources)
            (internal_root / "mapping.json").write_text(
                json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8"
            )

        self._prune_obsolete_outputs(project_root)
        written = []
        for item in mapping["files"]:
            relative = item["path"]
            target = self._safe_target(project_root, relative)
            if resume_id and target.is_file():
                try:
                    self._validate_content(
                        relative, target.read_text(encoding="utf-8")
                    )
                except (SyntaxError, ValueError):
                    # A previous model response may be syntactically parseable but
                    # unusable (for example, just ``apps.py``).  Resume must repair
                    # that checkpoint instead of treating its mere existence as
                    # completion.
                    recovered = self._recover_valid_generation_attempt(
                        internal_root, relative
                    )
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
            safe = relative.replace("/", "__")
            base_prompt = self._file_prompt(
                relative, item, mapping, sources, instruction
            )
            content = self._generate_valid_file(
                relative, safe, base_prompt, internal_root
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content.rstrip() + "\n", encoding="utf-8")
            written.append(relative)

        self._validate_project_interfaces(project_root)

        selected_input = None
        if input_path or execute:
            selected_input = self._resolve_test_input(source_root, input_path)
            self._publish_data_layout(
                project_root, selected_input
            )

        metadata = {
            "rewrite_id": rewrite_id,
            "source_root": str(source_root),
            "project_root": str(project_root),
            "workflow": "raxml_astral_snaq",
            "policy": "AI rewrite grounded exclusively in mapped existing workflow sources",
            "files": written,
        }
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
                    project_root, internal_root, selected_input, attempt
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
                fingerprint = re.sub(
                    r"attempt_\d+", "attempt_N", stderr_tail
                ).strip()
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
                    smoke_result,
                )
            metadata["smoke_test"] = {
                "passed": smoke_result.passed,
                "attempt": smoke_result.attempt,
                "execution_root": str(smoke_result.execution_root),
            }
            (internal_root / "result.json").write_text(
                json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        return RewriteResult(
            rewrite_id, project_root, internal_root, tuple(written), smoke_result
        )

    def _publish_data_layout(self, project_root, input_path):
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
        workload = workload_path.read_text(encoding="utf-8").strip()
        methods = workload.partition("@")[2] or "RAXML|MPL"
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
    def _validate_project_interfaces(project_root):
        project_root = Path(project_root)
        apps_path = project_root / "apps.py"
        workflow_path = project_root / "parsl_workflow.py"
        if not apps_path.is_file() or not workflow_path.is_file():
            raise ValueError(
                "Rewritten project must contain apps.py and parsl_workflow.py"
            )
        apps_tree = ast.parse(
            apps_path.read_text(encoding="utf-8"), filename="apps.py"
        )
        workflow_tree = ast.parse(
            workflow_path.read_text(encoding="utf-8"),
            filename="parsl_workflow.py",
        )
        app_definitions = {
            node.name for node in apps_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        referenced_apps = {
            node.attr for node in ast.walk(workflow_tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "apps"
        }
        missing = sorted(referenced_apps - app_definitions)
        if missing:
            raise ValueError(
                "parsl_workflow.py references missing apps.py functions: "
                + ", ".join(missing)
            )
        local_modules = {
            "apps": "apps.py",
            "appsexception": "appsexception.py",
            "bioconfig": "bioconfig.py",
            "infra_manager": "infra_manager.py",
        }
        for relative in ("apps.py", "bioconfig.py", "infra_manager.py", "parsl_workflow.py"):
            path = project_root / relative
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            absent = sorted(
                module for module in imported
                if module in local_modules
                and not (project_root / local_modules[module]).is_file()
            )
            if absent:
                raise ValueError(
                    f"{relative} imports missing local modules: "
                    + ", ".join(absent)
                )
        default_path = project_root / "config" / "default.ini"
        parser = ConfigParser()
        parser.read(default_path, encoding="utf-8")
        environment_name = parser.get(
            "GENERAL", "Environ", fallback=""
        ).strip()
        if not environment_name:
            raise ValueError(
                "config/default.ini must configure GENERAL.Environ for Parsl workers"
            )
        environment_path = project_root / "config" / environment_name
        if not environment_path.is_file():
            raise ValueError(
                f"Configured Parsl worker environment is missing: {environment_path}"
            )

    def _generate_valid_file(self, relative, safe, base_prompt, internal_root,
                             max_attempts=5):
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
            content = self._normalize_generated_content(
                relative, self._extract_content(response, relative)
            )
            try:
                self._validate_content(relative, content)
                return content
            except (SyntaxError, ValueError) as error:
                last_error = error
                signature = response.strip()
                repeated[signature] = repeated.get(signature, 0) + 1
                if repeated[signature] >= 3:
                    break
                prompt = (
                    base_prompt
                    + "\n\nYOUR PREVIOUS RESPONSE WAS REJECTED.\n"
                    + f"VALIDATION ERROR: {error}\n"
                    + "Return the actual complete file contents. Never answer with "
                    "the filename, a path, an explanation, a summary or a patch. "
                    "Your response must begin with valid file content and contain "
                    "all required implementation.\n"
                    + "REJECTED RESPONSE (for correction):\n"
                    + response[-4000:]
                )
        raise ValueError(
            f"Validation failed after {attempt} generation attempt(s) for "
            f"{relative}. Last error: {last_error}. The model did not return "
            "complete usable file content; inspect "
            f"{attempts_root / (safe + '.response_' + str(attempt) + '.txt')}"
        )

    def _recover_valid_generation_attempt(self, internal_root, relative):
        safe = relative.replace("/", "__")
        attempts_root = Path(internal_root) / "generation_attempts"
        candidates = sorted(
            attempts_root.glob(f"{safe}.response_*.txt"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        ) if attempts_root.is_dir() else []
        for path in candidates:
            response = path.read_text(encoding="utf-8", errors="replace")
            content = self._normalize_generated_content(
                relative, self._extract_content(response, relative)
            )
            try:
                self._validate_content(relative, content)
            except (SyntaxError, ValueError):
                continue
            return content
        return None

    @staticmethod
    def _normalize_generated_content(relative, content):
        if relative == "config/default.ini":
            content = re.sub(
                r"(?mi)^(\s*Environ\s*=)[^\r\n]*$", r"\1 parsl.env", content
            )
            content = re.sub(
                r"(?mi)^(\s*RaxmlExecutable\s*=)[^\r\n]*$",
                r"\1 raxmlHPC-PTHREADS-AVX2",
                content,
            )
            content = re.sub(
                r"(?mi)^(\s*AstralExecDir\s*=)[^\r\n]*$",
                r"\1 /opt/astral",
                content,
            )
            content = re.sub(
                r"(?mi)^(\s*AstralJar\s*=)[^\r\n]*$",
                r"\1 astral.jar",
                content,
            )
        elif relative == "config/parsl.env":
            content = (
                "export PATH=/opt/conda/envs/phyloflow-runtime/bin:"
                "/opt/julia/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:"
                "/usr/bin:/sbin:/bin:$PATH\n"
                "export JULIA_DEPOT_PATH=/opt/julia-depot\n"
                "export ASTRAL_JAR=/opt/astral/astral.jar"
            )
        elif relative == "scripts/snaq.jl":

            if not re.search(r"(?m)^\s*import\s+SNaQ\s*$", content):
                content = re.sub(
                    r"(?m)^(\s*using\s+PhyloNetworks\s*)$",
                    r"\1\nimport SNaQ",
                    content,
                    count=1,
                )
            if not re.search(r"(?m)^\s*@everywhere\s+import\s+SNaQ\s*$", content):
                content = re.sub(
                    r"(?m)^(\s*@everywhere\s+using\s+PhyloNetworks\s*)$",
                    r"\1\n@everywhere import SNaQ",
                    content,
                    count=1,
                )
            content = re.sub(r"(?<![.\w])readTrees2CF\s*\(", "SNaQ.readtrees2CF(", content)
            content = re.sub(r"(?<![.\w])readTableCF\s*\(", "SNaQ.readtableCF(", content)
            content = re.sub(r"(?<![.\w])snaq!\s*\(", "SNaQ.snaq!(", content)
            content = re.sub(r"(?<![.\w])writeTableCF\s*\(", "tablequartetCF(", content)
        elif relative == "parsl_workflow.py" and "wait_for_all(prep)" not in content:

            content = re.sub(
                r"(?m)^(?P<indent>\s*)prep\s*=\s*prepare_to_run\(bio_config\)\s*$",
                r"\g<0>\n\g<indent>wait_for_all(prep)",
                content,
                count=1,
            )
        elif relative == "apps.py":

            content = re.sub(
                r"@parsl\.python_app(?P<args>\([^\n]*\))\s*\n(?P<def>def\s+astral\s*\()",
                r"@parsl.bash_app\g<args>\n\g<def>",
                content,
                count=1,
            )
        elif relative == "bioconfig.py":

            pythonpath = "export PYTHONPATH=$PYTHONPATH:{workflow_path}"
            lines = content.splitlines()
            export_index = next(
                (index for index, line in enumerate(lines)
                 if "export PYTHONPATH" in line),
                None,
            )
            empty_environment = re.compile(
                r"^(?P<indent>\s*)environ\s*=\s*['\"]['\"]\s*$"
            )
            environment_index = next(
                (index for index, line in enumerate(lines)
                 if empty_environment.match(line)),
                None,
            )
            if environment_index is not None:
                match = empty_environment.match(lines[environment_index])
                base_indent = match.group("indent")
                export_line = (
                    f"{base_indent}environ += "
                    f"f'\\n{pythonpath}'"
                )
                if export_index is None:
                    lines.insert(environment_index + 1, export_line)
                else:
                    current_indent = lines[export_index][
                        :len(lines[export_index]) - len(lines[export_index].lstrip())
                    ]
                    if len(current_indent) > len(base_indent):

                        previous = export_index - 1
                        while previous >= 0 and not lines[previous].strip():
                            previous -= 1
                        if (
                            previous >= 0
                            and lines[previous].rstrip().endswith(":")
                            and len(lines[previous]) - len(lines[previous].lstrip())
                            == len(base_indent)
                        ):
                            lines[export_index] = f"{current_indent}pass"
                        else:
                            lines.pop(export_index)
                        lines.insert(environment_index + 1, export_line)
                content = "\n".join(lines)
        return content

    @staticmethod
    def _resolve_test_input(source_root, input_path):
        if input_path:
            candidate = Path(input_path).resolve()
            if candidate.is_dir():
                return candidate
            raise ValueError(f"Rewrite smoke-test input not found: {candidate}")
        candidates = (
            source_root / "phyloflow" / "example_data" / "Denv_3_outgroup",
            source_root / "example_data" / "Denv_3_outgroup",
        )
        for candidate in candidates:
            if candidate.is_dir():
                return candidate.resolve()
        raise ValueError(
            "No default Denv_3_outgroup dataset was found. Supply --input for the "
            "rewrite smoke test."
        )

    def _repair_runtime_failure(self, project_root, internal_root, mapping, sources,
                                instruction, result):
        by_path = {item["path"]: item for item in mapping["files"]}
        repair_root = internal_root / "repairs" / f"attempt_{result.attempt:03d}"
        (repair_root / "prompts").mkdir(parents=True)
        (repair_root / "responses").mkdir()
        stderr = result.stderr_path.read_text(encoding="utf-8", errors="replace")
        stdout = result.stdout_path.read_text(encoding="utf-8", errors="replace")
        selected = [path for path in result.affected_files if path in by_path]
        if not selected:
            selected = [
                path for path, item in by_path.items()
                if item.get("role") in {
                    "configuration_loader", "scientific_apps", "workflow_entrypoint"
                }
            ]
        pending_writes = []
        for relative in selected:
            item = by_path[relative]
            target = self._safe_target(project_root, relative)
            current = target.read_text(encoding="utf-8")
            originals = "\n\n".join(
                f"===== ORIGINAL {path} =====\n{sources[path].rstrip()}"
                for path in item["source_files"]
            )
            prompt = (
                f"Repair exactly one file in the rewritten RAxML -> ASTRAL -> SNaQ "
                f"workflow: {relative}. The Docker execution failed. Preserve the original "
                "workflow architecture and scientific commands. Correct the concrete runtime "
                "cause using the authoritative originals and complete workflow map. Do not "
                "restore unrelated IQ-TREE, MrBayes, BUCKy, QuartetMaxCut or PhyloNet paths. "
                "Do not add mocks, bypasses, TODOs or new plugin architecture. Return only the "
                "complete repaired raw file.\n\n"
                + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
                + "DETERMINISTIC DIAGNOSIS:\n" + result.summary
                + "\n\nSTDERR:\n" + stderr[-10000:]
                + "\n\nSTDOUT TAIL:\n" + stdout[-5000:]
                + "\n\nFILE MAP:\n"
                + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                + "\n\nWORKFLOW MAP:\n"
                + json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
                + "\n\nCURRENT REWRITTEN FILE:\n" + current
                + "\n\nAUTHORITATIVE ORIGINAL SOURCES:\n" + originals
            )
            safe = relative.replace("/", "__")
            base_prompt = prompt
            last_error = None
            content = None
            for repair_try in range(1, 4):
                response = self.llm_generate(
                    prompt,
                    f"Workflow rewrite repair {result.attempt}: {relative} "
                    f"(try {repair_try})",
                )
                (repair_root / "prompts" / f"{safe}.try_{repair_try}.txt").write_text(
                    prompt, encoding="utf-8"
                )
                (repair_root / "responses" / f"{safe}.try_{repair_try}.txt").write_text(
                    response, encoding="utf-8"
                )
                (repair_root / "prompts" / f"{safe}.txt").write_text(
                    prompt, encoding="utf-8"
                )
                (repair_root / "responses" / f"{safe}.txt").write_text(
                    response, encoding="utf-8"
                )
                candidate = self._normalize_generated_content(
                    relative, self._extract_content(response, relative)
                )
                try:
                    self._validate_content(relative, candidate)
                except (SyntaxError, ValueError) as error:
                    last_error = error
                    prompt = (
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

    @staticmethod
    def _load_sources(root):
        sources = {}
        for relative in SOURCE_CANDIDATES:
            path = root / Path(*relative.split("/"))
            if path.is_file():
                sources[relative] = path.read_text(encoding="utf-8", errors="replace")
        if not {"apps.py", "bioconfig.py", "infra_manager.py", "parsl_workflow.py"} \
                <= set(sources):
            raise ValueError(
                "The source workflow must contain apps.py, bioconfig.py, "
                "infra_manager.py and parsl_workflow.py."
            )
        return sources

    @classmethod
    def _mapping_prompt(cls, sources, instruction):
        blocks = []
        for path, content in sources.items():
            blocks.append(
                f"===== BEGIN ORIGINAL FILE: {path} =====\n{content.rstrip()}\n"
                f"===== END ORIGINAL FILE: {path} ====="
            )
        schema = {
            "workflow": "raxml_astral_snaq",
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
            "RAxML -> ASTRAL -> SNaQ workflow. This phase maps only; do not output source "
            "code. The later rewrite must preserve the original implementation, commands, "
            "configuration semantics, Parsl dependencies, output layout and SNaQ behavior "
            "wherever they apply. Remove IQ-TREE, MrBayes, BUCKy, QuartetMaxCut and PhyloNet. "
            "Include every necessary configuration, loader, infrastructure, scientific app, "
            "entrypoint, workload and SNaQ script file. Each output must cite its original "
            "source_files. Return one JSON object only.\n\n"
            + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
            + "REQUIRED RESPONSE SHAPE:\n"
            + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            + "\n\nORIGINAL WORKFLOW SOURCES:\n" + "\n\n".join(blocks)
        )

    @classmethod
    def _parse_mapping(cls, response, sources):
        text = cls._strip_fence(response, "json")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(f"Workflow mapping is not valid JSON: {error}") from error
        if not isinstance(value, dict) or value.get("workflow") != "raxml_astral_snaq":
            raise ValueError("Workflow mapping must identify raxml_astral_snaq.")
        files = value.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("Workflow mapping must declare output files.")
        cls._complete_required_roles(files, sources)
        cls._apply_minimal_layout(files, sources)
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
        missing = sorted(REQUIRED_OUTPUT_ROLES - roles)
        if missing:
            raise ValueError("Workflow mapping is missing roles: " + ", ".join(missing))
        value["layout_version"] = REWRITE_LAYOUT_VERSION
        return value

    @staticmethod
    def _apply_minimal_layout(files, sources):
        """Keep the visible project small while retaining utility source context."""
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
            in MINIMAL_OUTPUT_PATHS
        ]
        by_path = {
            str(item.get("path", "")).replace("\\", "/"): item
            for item in files
        }
        if "appsexception.py" in sources and "appsexception.py" not in by_path:
            exception_item = {
                "path": "appsexception.py",
                "role": "workflow_exceptions",
                "source_files": ["appsexception.py"],
                "preserve": [
                    "Only exception classes referenced by apps.py, bioconfig.py, "
                    "infra_manager.py and parsl_workflow.py"
                ],
                "remove": [
                    "Exceptions used exclusively by removed IQ-TREE, MrBayes, "
                    "BUCKy, QuartetMaxCut and PhyloNet branches"
                ],
                "required_interfaces": [
                    "Preserve constructor signatures of every retained exception"
                ],
            }
            files.append(exception_item)
            by_path["appsexception.py"] = exception_item
        if "config/parsl.env" in sources and "config/parsl.env" not in by_path:
            environment_item = {
                "path": "config/parsl.env",
                "role": "worker_environment",
                "source_files": ["config/parsl.env"],
                "preserve": ["Worker runtime environment initialization"],
                "remove": ["Host-specific module load commands"],
                "required_interfaces": [
                    "Configure the container Conda, Julia, ASTRAL and PATH values"
                ],
            }
            files.append(environment_item)
            by_path["config/parsl.env"] = environment_item
        if "utils.py" in sources:
            for path in ("apps.py", "parsl_workflow.py"):
                item = by_path.get(path)
                if item is None:
                    continue
                source_files = item.setdefault("source_files", [])
                if "utils.py" not in source_files:
                    source_files.append("utils.py")
                interfaces = item.setdefault("required_interfaces", [])
                interfaces.append(
                    "Inline only the required helpers from utils.py; the generated "
                    "project must not import or require a separate utils.py file."
                )
        apps_item = by_path.get("apps.py")
        if apps_item is not None:
            apps_item["preserve"] = [
                "setup_phylip_data", "raxml", "setup_tree_output", "astral",
                "snaq", "create_folders", "Cache", "tuplify", "app_reuse",
            ]
            apps_item["remove"] = [
                "root_tree", "iqtree", "prepare_prunetrees", "mrbayes",
                "mbsum", "setup_bucky_data", "bucky", "setup_bucky_output",
                "setup_qmc_data", "quartet_maxcut", "setup_qmc_output",
                "setup_phylonet_data", "phylonet", "plot_networks",
            ]
            apps_item["required_interfaces"] = [
                "Preserve the original signatures and Parsl decorators of "
                "setup_phylip_data, raxml, setup_tree_output, astral, snaq and "
                "create_folders.",
                "Inline Cache, tuplify and app_reuse from utils.py; do not import "
                "a separate utils module.",
                "Import focused exception classes from appsexception.py.",
            ]
        workflow_item = by_path.get("parsl_workflow.py")
        if workflow_item is not None:
            workflow_item["preserve"] = [
                "raxml_snaq", "prepare_to_run", "main", "CircularList",
                "argument parsing and Parsl load/cleanup",
            ]
            workflow_item["remove"] = [
                "raxml_phylonet", "iqtree_snaq", "iqtree_phylonet",
                "mrbayes_snaq", "plot_networks and all MP branches",
            ]
            workflow_item["required_interfaces"] = [
                "Call only apps.setup_phylip_data, apps.create_folders, "
                "apps.raxml, apps.setup_tree_output, apps.astral and apps.snaq.",
                "Inline CircularList from utils.py; do not import utils.py.",
            ]
        default = by_path.get("config/default.ini")
        if default is not None:
            default.setdefault("required_interfaces", []).append(
                "GENERAL.Environ must reference the generated config/parsl.env."
            )
        loader = by_path.get("bioconfig.py")
        if loader is not None:
            loader.setdefault("required_interfaces", []).append(
                "Read GENERAL.Environ with an optional fallback. When it is absent "
                "or blank, do not open an environment file."
            )
            loader.setdefault("required_interfaces", []).append(
                "Always export the generated project directory on PYTHONPATH for "
                "Parsl HighThroughputExecutor workers."
            )

    @classmethod
    def _prune_obsolete_outputs(cls, project_root):
        for relative in OBSOLETE_PUBLISHED_PATHS:
            target = cls._safe_target(project_root, relative)
            if target.is_file():
                target.unlink()

    @staticmethod
    def _complete_required_roles(files, sources):
        """Normalize obvious model vocabulary and restore canonical source roles."""
        by_path = {}
        for item in files:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path", "")).replace("\\", "/")
            by_path[path] = item
            role = str(item.get("role", "")).strip().lower()
            role = ROLE_ALIASES.get(role, role)
            item["role"] = role
        for role, source_path in ROLE_DEFAULT_SOURCES.items():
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
                    "remove": ["branches unrelated to RAxML, ASTRAL and SNaQ"],
                    "required_interfaces": [],
                })

    @classmethod
    def _file_prompt(cls, relative, item, mapping, sources, instruction):
        source_blocks = []
        for path in item["source_files"]:
            source_blocks.append(
                f"===== BEGIN AUTHORITATIVE ORIGINAL: {path} =====\n"
                f"{sources[path].rstrip()}\n===== END AUTHORITATIVE ORIGINAL: {path} ====="
            )
        focused_directive = ""
        if relative == "apps.py":
            focused_directive = (
                "\n\nSTRICT APPS.PY SCOPE:\n"
                "The output may contain only the imports and helper definitions "
                "required by these six original applications: setup_phylip_data, "
                "raxml, setup_tree_output, astral, snaq and create_folders. Inline only Cache, "
                "tuplify and app_reuse from utils.py when actually referenced. "
                "Do not copy root_tree, IQ-TREE, MrBayes, BUCKy, QuartetMaxCut, "
                "PhyloNet or plotting functions. Do not copy "
                "unrelated code merely to preserve line order. The file must end "
                "after the focused implementation and must be syntactically complete."
            )
        elif relative == "parsl_workflow.py":
            focused_directive = (
                "\n\nSTRICT ENTRYPOINT SCOPE:\nInline CircularList from utils.py "
                "and retain only the RAxML -> ASTRAL -> SNaQ orchestration."
            )
        elif relative == "config/default.ini":
            focused_directive = (
                "\n\nSTRICT LOCAL CONFIGURATION:\nSet "
                "`Environ = parsl.env`. Do not reference parsl_slurm.env or slurm.ini."
            )
        elif relative == "bioconfig.py":
            focused_directive = (
                "\n\nSTRICT OPTIONAL ENVIRONMENT HANDLING:\nRead Environ with "
                "ConfigParser.get(..., fallback=''). If its stripped value is "
                "empty, do not attempt to open any environment file."
                " Always initialize the environment string with `export "
                "PYTHONPATH=$PYTHONPATH:{workflow_path}` so Parsl workers can "
                "deserialize functions from apps.py."
            )
        elif relative == "appsexception.py":
            focused_directive = (
                "\n\nSTRICT EXCEPTION SCOPE:\nKeep only exception classes "
                "actually imported or raised by the focused generated Python "
                "files. Preserve their original constructor signatures and messages. "
                "This module must not import scientific workflow applications."
            )
        return (
            f"Rewrite exactly one file for the clean RAxML -> ASTRAL -> SNaQ project: "
            f"{relative}. Use only the authoritative original sources below. Preserve original "
            "code, names, command construction, configuration semantics and scientific behavior "
            "where they apply. Remove unrelated workflow branches and dead imports. Make only "
            "the minimal consistency changes required after that removal. Do not replace the "
            "original architecture with a new plugin-based architecture. Do not add placeholders, "
            "TODOs, mocks or invented APIs. Keep cross-file interfaces consistent with the map. "
            "Return only the complete raw file, without Markdown.\n\n"
            + ("USER INSTRUCTION:\n" + instruction.strip() + "\n\n" if instruction else "")
            + "THIS FILE MAP:\n"
            + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            + "\n\nCOMPLETE WORKFLOW MAP:\n"
            + json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
            + focused_directive
            + "\n\n" + "\n\n".join(source_blocks)
        )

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
    def _validate_content(relative, content):
        if not content.strip():
            raise ValueError(f"Rewritten file is empty: {relative}")
        normalized = content.strip().replace("\\", "/")
        expected_names = {
            relative.replace("\\", "/"),
            PurePosixPath(relative).name,
        }
        if normalized in expected_names:
            raise ValueError(
                f"Rewritten file contains only its filename, not code: {relative}"
            )
        suffix = PurePosixPath(relative).suffix.lower()
        if suffix == ".py":
            tree = ast.parse(content, filename=relative)
            for token in tokenize.generate_tokens(io.StringIO(content).readline):
                if token.type == tokenize.COMMENT and re.fullmatch(
                    r"#\s*(?:TODO|PLACEHOLDER)\s*:?[ \t]*",
                    token.string,
                    re.I,
                ):
                    raise ValueError(
                        f"Rewritten file contains an unresolved marker: {relative}"
                    )
            if any(
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and node.value.value is Ellipsis
                for node in ast.walk(tree)
            ):
                raise ValueError(
                    f"Rewritten file contains an unresolved ellipsis: {relative}"
                )
            structural_nodes = (
                ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign,
                ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
            )
            if not any(isinstance(node, structural_nodes) for node in tree.body):
                raise ValueError(
                    f"Rewritten Python file has no imports, definitions or "
                    f"assignments: {relative}"
                )
            if relative == "apps.py":
                functions = {
                    node.name for node in tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
                required = {
                    "setup_phylip_data", "raxml", "setup_tree_output",
                    "astral", "snaq", "create_folders",
                }
                missing = sorted(required - functions)
                if missing:
                    raise ValueError(
                        "apps.py is missing focused workflow functions: "
                        + ", ".join(missing)
                    )
                forbidden = {
                    "iqtree", "root_tree", "mrbayes", "mbsum", "bucky",
                    "setup_bucky_data", "setup_bucky_output", "setup_qmc_data",
                    "quartet_maxcut", "setup_qmc_output", "setup_phylonet_data",
                    "phylonet", "plot_networks",
                }
                retained = sorted(functions & forbidden)
                if retained:
                    raise ValueError(
                        "apps.py retained unrelated workflow functions: "
                        + ", ".join(retained)
                    )
            if relative in {"apps.py", "parsl_workflow.py"}:
                imports_utils = any(
                    isinstance(node, ast.ImportFrom) and node.module == "utils"
                    or isinstance(node, ast.Import)
                    and any(alias.name == "utils" for alias in node.names)
                    for node in ast.walk(tree)
                )
                if imports_utils:
                    raise ValueError(
                        f"{relative} must inline its required utility helpers; "
                        "the minimal project does not publish utils.py"
                    )
            if relative == "bioconfig.py" and "Environ" in content:
                if not re.search(
                    r"\.get\s*\(\s*['\"]Environ['\"]", content
                ):
                    raise ValueError(
                        "bioconfig.py must read GENERAL.Environ as an optional "
                        "value so the minimal project works without parsl.env"
                    )
                pythonpath_nodes = [
                    node for node in ast.walk(tree)
                    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                    and "export PYTHONPATH" in ast.get_source_segment(content, node)
                ]
                if not pythonpath_nodes:
                    raise ValueError(
                        "bioconfig.py must always initialize worker PYTHONPATH "
                        "so Parsl can import apps.py"
                    )
                parents = {
                    child: parent
                    for parent in ast.walk(tree)
                    for child in ast.iter_child_nodes(parent)
                }
                def is_conditional(node):
                    parent = parents.get(node)
                    while parent is not None:
                        if isinstance(parent, ast.If):
                            return True
                        parent = parents.get(parent)
                    return False
                if any(
                    is_conditional(node) for node in pythonpath_nodes
                ):
                    raise ValueError(
                        "bioconfig.py must initialize worker PYTHONPATH outside "
                        "optional environment conditionals"
                    )
        elif suffix == ".ini":
            unresolved = re.search(
                r"(?mi)^\s*(?:#\s*)?(?:TODO|PLACEHOLDER)\s*:?[ \t]*$",
                content,
            )
            if unresolved or re.search(r"(?m)^\s*\.\.\.\s*$", content):
                raise ValueError(
                    f"Rewritten file contains an unresolved marker: {relative}"
                )
            parser = ConfigParser()
            parser.read_string(content)
        elif re.search(
            r"(?mi)^\s*(?:#\s*)?(?:TODO|PLACEHOLDER)\s*:?[ \t]*$", content
        ) or re.search(r"(?m)^\s*\.\.\.\s*$", content):
            raise ValueError(
                f"Rewritten file contains an unresolved marker: {relative}"
            )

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
