from __future__ import annotations

from configparser import ConfigParser
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import shutil
import subprocess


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

    def __init__(self, repository_root, image="phyloflow-runtime:1.0", timeout=1200):
        self.repository_root = Path(repository_root).resolve()
        self.image = image
        self.timeout = timeout

    def run(self, project_root, internal_root, input_path, attempt):
        project_root = Path(project_root).resolve()
        input_path = Path(input_path).resolve()
        if not input_path.is_dir():
            raise ValueError(f"Smoke-test input directory not found: {input_path}")
        execution_root = Path(internal_root) / "executions" / f"attempt_{attempt:03d}"
        sandbox = execution_root / "project"
        execution_root.mkdir(parents=True, exist_ok=False)
        shutil.copytree(project_root, sandbox)
        smoke_input = sandbox / ".smoke_input"
        self._stage_input(input_path, smoke_input)
        self._validate_staged_input(smoke_input)
        self._adapt_config(sandbox / "config" / "default.ini")
        workload = sandbox / "config" / "work.config"
        workload.parent.mkdir(parents=True, exist_ok=True)

        relative_sandbox = sandbox.relative_to(self.repository_root).as_posix()
        container_input = f"/workspace/{relative_sandbox}/.smoke_input"
        workload.write_text(f"{container_input}@RAXML|MPL\n", encoding="utf-8")
        entrypoint = self._entrypoint(sandbox)
        command = [
            "docker", "run", "--rm", "--network", "none",
            "-v", f"{self.repository_root}:/workspace",
            "-w", f"/workspace/{relative_sandbox}",
            self.image, "bash", "-lc",
            (
                "source /opt/conda/etc/profile.d/conda.sh && "
                "conda activate phyloflow-runtime && "
                "export PATH=/opt/julia/bin:$PATH && "
                "export JULIA_DEPOT_PATH=/opt/julia-depot && "
                "export ASTRAL_JAR=/opt/astral/astral.jar && "
                # ConfigFactory resolves both names relative to project/config.
                # Passing config/default.ini would become config/config/default.ini.
                f"python {entrypoint} -s default.ini -w work.config "
                "-r runinfo -m 4"
            ),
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
            "container_dataset_input": f"{container_input}/input",
            "entrypoint": entrypoint,
            "settings_argument": "default.ini",
            "workload_argument": "work.config",
            "expected_runtime": {
                "conda_environment": "phyloflow-runtime",
                "python": "3.10.8",
                "parsl": "2025.6.9",
                "raxml": "8.2.12 multithreaded executable",
                "astral_jar": "/opt/astral/astral.jar",
                "julia": "1.10.2",
                "julia_depot": "/opt/julia-depot",
                "julia_packages": ["PhyloNetworks", "SNaQ"],
            },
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
        affected, summary = self.diagnose(stdout, stderr, sandbox)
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
            result.summary, result.passed
        )
        (execution_root / "diagnosis.json").write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
        return result

    @staticmethod
    def _stage_input(input_path, smoke_input):
        """Stage either a legacy dataset root or a flat fixture layout."""
        input_path = Path(input_path)
        legacy_input = next(
            (
                candidate for candidate in (
                    input_path / "input", input_path / "Input"
                )
                if candidate.is_dir()
            ),
            None,
        )
        if legacy_input is not None:
            shutil.copytree(input_path, smoke_input)
            return
        staged_input = smoke_input / "input"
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
    def _validate_staged_input(smoke_input):
        data_dir = next(
            (
                candidate for candidate in (
                    Path(smoke_input) / "input", Path(smoke_input) / "Input"
                )
                if candidate.is_dir()
            ),
            None,
        )
        if data_dir is None:
            raise ValueError(
                "Smoke-test staging did not create an input/ directory"
            )
        if not list(data_dir.glob("*.json")):
            raise ValueError(
                f"Smoke-test staging has no metadata JSON in {data_dir}"
            )
        if not list(data_dir.glob("*.tar.gz")):
            raise ValueError(
                f"Smoke-test staging has no sequence archive in {data_dir}"
            )

    @staticmethod
    def _failure_category(summary, passed=False):
        if passed:
            return "passed"
        if summary.startswith("Docker engine"):
            return "docker_infrastructure"
        if summary.startswith("Smoke-test dataset"):
            return "dataset_staging"
        if "Python" in summary or "runtime failure" in summary:
            return "generated_project_runtime"
        if "RAxML" in summary:
            return "raxml_stage"
        if "ASTRAL" in summary:
            return "astral_stage"
        if "SNaQ" in summary or "Julia" in summary:
            return "snaq_stage"
        return "unclassified"

    @staticmethod
    def _entrypoint(project):
        for candidate in ("parsl_workflow.py", "main.py"):
            if (project / candidate).is_file():
                return candidate
        raise ValueError("Rewritten project has no parsl_workflow.py or main.py entrypoint.")

    @staticmethod
    def _adapt_config(path):
        if not path.is_file():
            return
        parser = ConfigParser()
        parser.optionxform = str
        parser.read(path, encoding="utf-8")
        if parser.has_section("GENERAL"):
            parser.set("GENERAL", "ExecutionProvider", "LocalProvider")
            parser.set("GENERAL", "TreeMethod", "RAXML")
            parser.set("GENERAL", "NetworkMethod", "MPL")
            if parser.has_option("GENERAL", "BootStrap"):
                parser.set("GENERAL", "BootStrap", "2")
        if parser.has_section("WORKFLOW"):
            if parser.has_option("WORKFLOW", "MaxCore"):
                parser.set("WORKFLOW", "MaxCore", "4")
        if parser.has_section("RAXML"):
            for key in ("RaxmlExecutable", "Executable"):
                if parser.has_option("RAXML", key):
                    parser.set("RAXML", key, "raxmlHPC-PTHREADS-AVX2")
            for key in ("RaxmlThreads", "Threads"):
                if parser.has_option("RAXML", key):
                    parser.set("RAXML", key, "2")
        if parser.has_section("ASTRAL"):
            if parser.has_option("ASTRAL", "AstralExecDir"):
                parser.set("ASTRAL", "AstralExecDir", "/opt/astral")
            if parser.has_option("ASTRAL", "AstralJar"):
                parser.set("ASTRAL", "AstralJar", "astral.jar")
            if parser.has_option("ASTRAL", "JarPath"):
                parser.set("ASTRAL", "JarPath", "/opt/astral/astral.jar")
        if parser.has_section("SNAQ"):
            for key in ("SnaqThreads", "Threads"):
                if parser.has_option("SNAQ", key):
                    parser.set("SNAQ", key, "2")
            for key in ("SnaqHMax", "HMax"):
                if parser.has_option("SNAQ", key):
                    parser.set("SNAQ", key, "0")
            for key in ("SnaqRuns", "Runs"):
                if parser.has_option("SNAQ", key):
                    parser.set("SNAQ", key, "1")
        with path.open("w", encoding="utf-8") as handle:
            parser.write(handle)

    @staticmethod
    def diagnose(stdout, stderr, sandbox):
        import re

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
        if "jsonmissingdata" in text or "tarmissingdata" in text:
            return [], "Smoke-test dataset layout or required metadata is invalid"
        if (
            "modulenotfounderror: no module named 'apps'" in text
            or 'modulenotfounderror: no module named "apps"' in text
        ):
            affected = [
                path for path in ("bioconfig.py", "infra_manager.py")
                if path in available
            ]
            return affected, "Parsl worker import path failure"
        traceback_files = list(
            re.finditer(r'file "[^"]*/([^/"]+\.py)"', stderr, re.I)
        )
        # For Python exceptions the last traceback frame is the code that
        # actually failed. Repairing every caller causes unrelated files to be
        # rewritten and creates oscillating regressions.
        if traceback_files:
            name = traceback_files[-1].group(1)
            affected.update(path for path in available if path.endswith(name))
        rules = (
            (("config", "keyerror", "no section"), {"bioconfig.py", "config/default.ini"}),
            (("provider", "executor", "parsl"), {"infra_manager.py", "parsl_workflow.py"}),
            (("raxml", "alignment", "phylip"), {"apps.py", "parsl_workflow.py", "bioconfig.py"}),
            (("astral", "jarfile", "species tree"), {"apps.py", "parsl_workflow.py", "bioconfig.py"}),
            (("snaq", "julia", "phylonetworks", "quartet"), {"apps.py", "parsl_workflow.py", "scripts/snaq.jl"}),
        )
        if not affected:
            for markers, files in rules:
                if any(marker in text for marker in markers):
                    affected.update(files & available)
        if not affected:
            affected.update(
                path for path in ("apps.py", "parsl_workflow.py", "bioconfig.py")
                if path in available
            )
        summary = "rewritten workflow runtime failure"
        if "syntaxerror" in text or "importerror" in text:
            summary = "rewritten Python interface/import failure"
        elif "snaq" in text or "julia" in text or "phylonetworks" in text:
            summary = "rewritten SNaQ/Julia stage failure"
        elif "astral" in text:
            summary = "rewritten ASTRAL stage failure"
        elif "raxml" in text:
            summary = "rewritten RAxML stage failure"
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
                if any(item in text.lower() for item in ("traceback", "exception", "error")):
                    excerpts.append(
                        f"--- {path.relative_to(sandbox).as_posix()} ---\n{text[-4000:]}"
                    )
        return "\n".join(excerpts)[-limit:]

    @staticmethod
    def _text(value):
        if value is None:
            return ""
        return value.decode(errors="replace") if isinstance(value, bytes) else str(value)
