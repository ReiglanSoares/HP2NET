from __future__ import annotations

from configparser import ConfigParser
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import shutil
import subprocess


@dataclass(frozen=True)
class SmokePlan:
    workload_suffix: str
    tree_method: str = ""
    network_method: str = ""
    input_directories: tuple[str, ...] = ("input", "Input")
    required_input_globs: tuple[str, ...] = ("*.json", "*.tar.gz")
    diagnostic_rules: tuple[dict, ...] = ()
    fallback_affected_files: tuple[str, ...] = ()
    entrypoint_candidates: tuple[str, ...] = ("parsl_workflow.py", "main.py")
    shell_setup: tuple[str, ...] = ()
    command_arguments: tuple[str, ...] = (
        "-s", "default.ini", "-w", "work.config", "-r", "runinfo", "-m", "4"
    )
    expected_runtime: dict | None = None
    config_overrides: tuple[dict, ...] = ()

    @classmethod
    def from_composition(cls, composition):
        suffix = str(composition.workload_suffix or "").strip()
        tree_method, separator, network_method = suffix.partition("|")
        runtime = composition.runtime_contract
        return cls(
            workload_suffix=suffix,
            tree_method=tree_method if separator else "",
            network_method=network_method if separator else "",
            input_directories=tuple(
                composition.input_contract.get(
                    "staged_directories", ["input", "Input"]
                )
            ),
            required_input_globs=tuple(
                composition.input_contract.get(
                    "required_globs", ["*.json", "*.tar.gz"]
                )
            ),
            diagnostic_rules=tuple(
                dict(rule)
                for rule in composition.project_contract.get(
                    "diagnostic_rules", []
                )
            ),
            fallback_affected_files=tuple(
                composition.project_contract.get(
                    "fallback_affected_files", []
                )
            ),
            entrypoint_candidates=tuple(
                runtime.get("entrypoint_candidates", [
                    "parsl_workflow.py", "main.py"
                ])
            ),
            shell_setup=tuple(runtime.get("shell_setup", [])),
            command_arguments=tuple(runtime.get("command_arguments", [
                "-s", "default.ini", "-w", "work.config",
                "-r", "runinfo", "-m", "4",
            ])),
            expected_runtime=dict(runtime.get("expected_runtime", {})),
            config_overrides=tuple(
                dict(item) for item in runtime.get("config_overrides", [])
            ),
        )


def _default_smoke_plan():
    from .composition import CompositionProfileRegistry, DEFAULT_COMPOSITION_ID

    return SmokePlan.from_composition(
        CompositionProfileRegistry().load(DEFAULT_COMPOSITION_ID)
    )


@dataclass(frozen=True)
class RewriteSmokeResult:
    attempt: int
    returncode: int
    timed_out: bool
    execution_root: Path
    stdout_path: Path
    stderr_path: Path
    affected_files: tuple[str, ...]
    summary: str

    @property
    def passed(self):
        return self.returncode == 0 and not self.timed_out


class ExistingWorkflowSmokeRunner:
    """Execute a rewritten legacy-style workflow in an isolated Docker copy."""

    def __init__(self, repository_root, image="phyloflow-runtime:1.2", timeout=1200):
        self.repository_root = Path(repository_root).resolve()
        self.image = image
        self.timeout = timeout

    def run(self, project_root, internal_root, input_path, attempt, plan=None):
        plan = plan or _default_smoke_plan()
        project_root = Path(project_root).resolve()
        input_path = Path(input_path).resolve()
        if not input_path.is_dir():
            raise ValueError(f"Smoke-test input directory not found: {input_path}")
        execution_root = Path(internal_root) / "executions" / f"attempt_{attempt:03d}"
        sandbox = execution_root / "project"
        execution_root.mkdir(parents=True, exist_ok=False)
        shutil.copytree(project_root, sandbox)
        smoke_input = sandbox / ".smoke_input"
        self._stage_input(input_path, smoke_input, plan)
        self._validate_staged_input(smoke_input, plan)
        self._adapt_config(sandbox / "config" / "default.ini", plan)
        workload = sandbox / "config" / "work.config"
        workload.parent.mkdir(parents=True, exist_ok=True)

        relative_sandbox = sandbox.relative_to(self.repository_root).as_posix()
        container_input = f"/workspace/{relative_sandbox}/.smoke_input"
        staged_input_name = (
            plan.input_directories[0] if plan.input_directories else "input"
        )
        workload.write_text(
            f"{container_input}@{plan.workload_suffix}\n", encoding="utf-8"
        )
        entrypoint = self._entrypoint(sandbox, plan)
        shell_parts = [*plan.shell_setup]
        shell_parts.append(
            "python " + entrypoint + " " + " ".join(plan.command_arguments)
        )
        command = [
            "docker", "run", "--rm", "--network", "none",
            "-v", f"{self.repository_root}:/workspace",
            "-w", f"/workspace/{relative_sandbox}",
            self.image, "bash", "-lc",
            " && ".join(shell_parts),
        ]
        preflight = {
            "image": self.image,
            "network": "none",
            "host_repository": str(self.repository_root),
            "host_source_project": str(project_root),
            "host_source_input": str(input_path),
            "host_execution_project": str(sandbox),
            "container_mount": "/workspace",
            "container_workdir": f"/workspace/{relative_sandbox}",
            "container_dataset": container_input,
            "container_dataset_input": f"{container_input}/{staged_input_name}",
            "entrypoint": entrypoint,
            "settings_argument": "default.ini",
            "workload_argument": "work.config",
            "smoke_plan": asdict(plan),
            "expected_runtime": plan.expected_runtime or {},
            "docker_command": command,
        }
        (execution_root / "preflight.json").write_text(
            json.dumps(preflight, indent=2), encoding="utf-8"
        )
        timed_out = False
        try:
            completed = subprocess.run(
                command, cwd=self.repository_root, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout, check=False,
            )
            returncode, stdout, stderr = (
                completed.returncode, completed.stdout, completed.stderr
            )
        except subprocess.TimeoutExpired as error:
            timed_out = True
            returncode = 124
            stdout = self._text(error.stdout)
            stderr = self._text(error.stderr) + f"\nTimed out after {self.timeout}s.\n"
        details = self._runtime_details(sandbox)
        if returncode and details:
            stderr += "\n\nInternal task diagnostics:\n" + details
        stdout_path = execution_root / "stdout.log"
        stderr_path = execution_root / "stderr.log"
        stdout_path.write_text(stdout, encoding="utf-8")
        stderr_path.write_text(stderr, encoding="utf-8")
        affected, summary = self.diagnose(stdout, stderr, sandbox, plan)
        if returncode == 0 and not timed_out:
            affected = []
            summary = "rewritten workflow Docker smoke test passed"
        result = RewriteSmokeResult(
            attempt, returncode, timed_out, execution_root, stdout_path,
            stderr_path, tuple(affected), summary,
        )
        payload = asdict(result)
        for key in ("execution_root", "stdout_path", "stderr_path"):
            payload[key] = str(payload[key])
        payload["affected_files"] = list(result.affected_files)
        payload["passed"] = result.passed
        payload["failure_category"] = self._failure_category(
            result.summary, result.passed, plan
        )
        (execution_root / "diagnosis.json").write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
        return result

    @staticmethod
    def _stage_input(input_path, smoke_input, plan=None):
        """Stage either a legacy dataset root or a flat fixture layout."""
        plan = plan or _default_smoke_plan()
        input_path = Path(input_path)
        legacy_input = next(
            (
                candidate for candidate in (
                    input_path / name for name in plan.input_directories
                )
                if candidate.is_dir()
            ),
            None,
        )
        if legacy_input is not None:
            shutil.copytree(input_path, smoke_input)
            return
        staged_name = plan.input_directories[0] if plan.input_directories else "input"
        staged_input = smoke_input / staged_name
        staged_input.mkdir(parents=True)
        for source in input_path.iterdir():
            # Extraction caches are builder internals, not workflow inputs.
            if source.name == ".phyloflow_extracted":
                continue
            target = staged_input / source.name
            if source.is_dir():
                shutil.copytree(source, target)
            elif source.is_file():
                shutil.copy2(source, target)

    @staticmethod
    def _validate_staged_input(smoke_input, plan=None):
        plan = plan or _default_smoke_plan()
        data_dir = next(
            (
                candidate for candidate in (
                    Path(smoke_input) / name for name in plan.input_directories
                )
                if candidate.is_dir()
            ),
            None,
        )
        if data_dir is None:
            raise ValueError(
                "Smoke-test staging did not create an input/ directory"
            )
        for pattern in plan.required_input_globs:
            if not list(data_dir.glob(pattern)):
                raise ValueError(
                    f"Smoke-test staging has no file matching {pattern!r} "
                    f"in {data_dir}"
                )

    @staticmethod
    def _failure_category(summary, passed=False, plan=None):
        if passed:
            return "passed"
        if summary.startswith("Docker engine"):
            return "docker_infrastructure"
        if summary.startswith("Smoke-test dataset"):
            return "dataset_staging"
        if plan:
            for rule in plan.diagnostic_rules:
                if summary == rule.get("summary"):
                    return str(rule.get("category", "scientific_stage"))
        if "Python" in summary or "runtime failure" in summary:
            return "generated_project_runtime"
        return "unclassified"

    @staticmethod
    def _entrypoint(project, plan=None):
        plan = plan or _default_smoke_plan()
        for candidate in plan.entrypoint_candidates:
            if (project / candidate).is_file():
                return candidate
        raise ValueError(
            "Rewritten project has no configured entrypoint: "
            + ", ".join(plan.entrypoint_candidates)
        )

    @staticmethod
    def _adapt_config(path, plan=None):
        plan = plan or _default_smoke_plan()
        if not path.is_file():
            return
        parser = ConfigParser()
        parser.optionxform = str
        parser.read(path, encoding="utf-8")
        if parser.has_section("GENERAL"):
            parser.set("GENERAL", "ExecutionProvider", "LocalProvider")
            if plan.tree_method:
                parser.set("GENERAL", "TreeMethod", plan.tree_method)
            if plan.network_method:
                parser.set("GENERAL", "NetworkMethod", plan.network_method)
        for override in plan.config_overrides:
            section = str(override["section"])
            option = str(override["option"])
            if parser.has_section(section) and parser.has_option(section, option):
                parser.set(section, option, str(override["value"]))
        with path.open("w", encoding="utf-8") as handle:
            parser.write(handle)

    @staticmethod
    def diagnose(stdout, stderr, sandbox, plan=None):
        import re

        plan = plan or _default_smoke_plan()
        text = (stderr + "\n" + stdout[-8000:]).lower()
        available = {
            path.relative_to(sandbox).as_posix()
            for path in sandbox.rglob("*") if path.is_file()
        }
        affected = set()
        docker_engine_markers = (
            "docker_engine/_ping", "dockerdesktoplinuxengine/_ping",
            "error during connect", "cannot connect to the docker daemon",
            "is the docker daemon running", "open //./pipe/docker_engine",
            "request returned internal server error for api route",
        )
        if any(marker in text for marker in docker_engine_markers):
            return [], "Docker engine is unavailable; generated files were not executed"
        if re.search(
            r"modulenotfounderror:\s*no module named ['\"]pandas['\"]",
            stderr,
            re.I,
        ):
            return [], (
                "Docker runtime is missing required Python dependency: pandas"
            )
        if (
            "assert fut.done()" in text
            and "dependency_resolvers.py" in text
        ):
            affected.update(
                path for path in available
                if path.endswith("parsl_workflow.py")
            )
            return sorted(affected), (
                "rewritten workflow nested Parsl dependency failure"
            )
        missing_import = re.search(
            r"cannot import name ['\"]([^'\"]+)['\"] from "
            r"['\"]([^'\"]+)['\"]",
            stderr,
            re.I,
        )
        if missing_import:
            frames_before_error = list(re.finditer(
                r'^\s*File "[^"]+", line \d+, in ([\w.<>]+)',
                stderr[:missing_import.start()],
                re.M,
            ))
            if frames_before_error:
                function = frames_before_error[-1].group(1)
                for rule in plan.diagnostic_rules:
                    if (
                        rule.get("category") == "generated_scientific_interface"
                        and function in rule.get("markers", [])
                    ):
                        return sorted(set(rule.get("affected_files", [])) & available), (
                            "generated scientific interface runtime failure"
                        )
            module = missing_import.group(2).split(".")[-1]
            affected.update(
                path for path in available if path.endswith(f"{module}.py")
            )
            frames = list(
                re.finditer(r'file "[^"]*/([^/"]+\.py)"', stderr, re.I)
            )
            if frames:
                importer = frames[-1].group(1)
                affected.update(
                    path for path in available if path.endswith(importer)
                )
            return sorted(affected), "rewritten local Python symbol import failure"
        if "expected a str for bash_app commandline, got" in text:
            affected.update(
                path for path in available if path.endswith("apps.py")
            )
            return sorted(affected), (
                "rewritten Parsl app decorator/return contract failure"
            )
        if (
            "filenotfounderror" in text
            and re.search(
                r"no such file or directory:.*[/\\]mrbayes[/\\]",
                stderr,
                re.I | re.S,
            )
        ):
            affected.update(
                path for path in available
                if path.endswith("parsl_workflow.py")
            )
            return sorted(affected), "rewritten workflow folder setup failure"
        if (
            "filenotfounderror" in text
            and re.search(r"\bin\s+mrbayes\b", stderr, re.I)
        ):
            affected.update(
                path for path in available
                if path.endswith(("apps.py", "parsl_workflow.py"))
            )
            return sorted(affected), "rewritten MrBayes input path failure"
        if (
            "maximum allowed length of file name is 99 characters" in text
            or re.search(r"bash_app\s+mrbayes\s+failed", text, re.I)
        ):
            affected.update(
                path for path in available if path.endswith("apps.py")
            )
            return sorted(affected), "rewritten MrBayes stage failure"
        if (
            "cannot import name" not in text
            and ("jsonmissingdata" in text or "tarmissingdata" in text)
        ):
            return [], "Smoke-test dataset layout or required metadata is invalid"
        if "outputs list is empty;" in text:
            affected.update(
                path for path in available
                if path.endswith(("parsl_workflow.py", "main.py"))
            )
            return sorted(affected), (
                "generated scientific interface orchestration failure"
            )
        if re.search(
            r"attributeerror:\s*['\"]bioconfig['\"] object has no attribute",
            stderr,
            re.I,
        ):
            affected.update(
                path for path in available
                if path.endswith(("bioconfig.py", "parsl_workflow.py"))
            )
            return sorted(affected), (
                "rewritten BioConfig runtime attribute failure"
            )
        for rule in plan.diagnostic_rules:
            if rule.get("category") != "generated_scientific_interface":
                continue
            markers = tuple(
                str(marker).casefold()
                for marker in rule.get("markers", []) if marker
            )
            if markers and any(marker in text for marker in markers):
                affected.update(
                    set(rule.get("affected_files", [])) & available
                )
                return sorted(affected), str(rule.get(
                    "summary", "generated scientific interface runtime failure"
                ))
        traceback_files = list(
            re.finditer(r'file "[^"]*/([^/"]+\.py)"', stderr, re.I)
        )
        # For Python exceptions the last traceback frame is the code that
        # actually failed. Repairing every caller causes unrelated files to be
        # rewritten and creates oscillating regressions.
        if traceback_files:
            name = traceback_files[-1].group(1)
            affected.update(path for path in available if path.endswith(name))
        # A missing dictionary key in the workflow entrypoint commonly means
        # that the configuration loader stopped publishing a value consumed by
        # the entrypoint. Repair both sides of that generated-file contract.
        if re.search(r"\bkeyerror\s*:", stderr, re.I):
            affected.update(
                path for path in available
                if path.endswith("bioconfig.py")
            )
        if not affected:
            for rule in plan.diagnostic_rules:
                markers = tuple(
                    str(marker).casefold()
                    for marker in rule.get("markers", [])
                )
                if markers and any(marker in text for marker in markers):
                    affected.update(
                        set(rule.get("affected_files", [])) & available
                    )
                    return sorted(affected), str(
                        rule.get("summary", "rewritten workflow runtime failure")
                    )
        if not affected:
            affected.update(
                path for path in plan.fallback_affected_files
                if path in available
            )
        summary = "rewritten workflow runtime failure"
        if "syntaxerror" in text or "importerror" in text:
            summary = "rewritten Python interface/import failure"
        return sorted(affected), summary

    @staticmethod
    def _runtime_details(sandbox, limit=12000):
        excerpts = []
        for root_name in ("runinfo", "logs"):
            root = sandbox / root_name
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if not path.is_file() or path.stat().st_size > 5_000_000:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                is_task_stderr = (
                    path.suffix == ".stderr" and "task_logs" in path.parts
                )
                if text.strip() and (
                    is_task_stderr
                    or any(
                        item in text.lower()
                        for item in ("traceback", "exception", "error")
                    )
                ):
                    excerpts.append(
                        f"--- {path.relative_to(sandbox).as_posix()} ---\n{text[-4000:]}"
                    )
        return "\n".join(excerpts)[-limit:]

    @staticmethod
    def _text(value):
        if value is None:
            return ""
        return value.decode(errors="replace") if isinstance(value, bytes) else str(value)
