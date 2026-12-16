from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
import hashlib
import re


@dataclass(frozen=True)
class AppliedTransformation:
    file: str
    rule: str
    before_sha256: str
    after_sha256: str

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class NormalizationResult:
    content: str
    transformations: tuple[AppliedTransformation, ...] = ()


class RuntimeAdapter:
    adapter_id = "generic"

    def normalize(self, relative, content, runtime_contract=None):
        return NormalizationResult(content=content)


class PhyloflowDockerAdapter(RuntimeAdapter):
    adapter_id = "phyloflow-docker"

    def normalize(self, relative, content, runtime_contract=None):
        transformations = []

        def apply(rule, transform):
            nonlocal content
            before = content
            content = transform(content)
            if content != before:
                transformations.append(AppliedTransformation(
                    file=relative,
                    rule=rule,
                    before_sha256=self._hash(before),
                    after_sha256=self._hash(content),
                ))

        if relative == "config/default.ini":
            if runtime_contract:
                apply("composition_config_overrides", lambda value: self._normalize_config(
                    value, [
                        item for item in runtime_contract.get("config_overrides", [])
                        if item.get("scope") == "environment"
                    ]
                ))
            apply("worker_environment_file", lambda value: re.sub(
                r"(?mi)^(\s*Environ\s*=)[^\r\n]*$", r"\1 parsl.env", value
            ))
            apply("raxml_avx2_executable", lambda value: re.sub(
                r"(?mi)^(\s*RaxmlExecutable\s*=)[^\r\n]*$",
                r"\1 raxmlHPC-PTHREADS-AVX2", value,
            ))
            apply("iqtree2_executable", lambda value: re.sub(
                r"(?mi)^(\s*IqTreeExecutable\s*=)[^\r\n]*$",
                r"\1 iqtree2", value,
            ))
            apply("astral_install_directory", lambda value: re.sub(
                r"(?mi)^(\s*AstralExecDir\s*=)[^\r\n]*$",
                r"\1 /opt/astral", value,
            ))
            apply("astral_jar_name", lambda value: re.sub(
                r"(?mi)^(\s*AstralJar\s*=)[^\r\n]*$",
                r"\1 astral.jar", value,
            ))
        elif relative == "config/parsl.env":
            expected = (
                "export PATH=/opt/conda/envs/phyloflow-runtime/bin:"
                "/opt/julia/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:"
                "/usr/bin:/sbin:/bin:$PATH\n"
                "export JULIA_DEPOT_PATH=/opt/julia-depot\n"
                "export ASTRAL_JAR=/opt/astral/astral.jar\n"
                "export PHYLONET_JAR=/opt/phylonet/PhyloNet.jar\n"
                "export QUARTET_MAXCUT_EXECUTABLE=/usr/local/bin/find-cut-Linux-64"
            )
            apply("container_worker_environment", lambda _value: expected)
        elif relative == "scripts/snaq.jl":
            apply("snaq_package_api", self._normalize_snaq)
        elif relative == "parsl_workflow.py":
            apply("wait_for_input_conversion", self._normalize_workflow_wait)
            apply("mrbayes_absolute_input_paths", self._normalize_mrbayes_paths)
            apply("create_runtime_folders", self._normalize_create_folders_call)
        elif relative == "apps.py":
            apply("parsl_file_module", lambda value: re.sub(
                r"(?m)^([ \t]*from[ \t]+parsl\.data_provider\.file)(?=[ \t]+import\b)",
                r"\1s",
                value,
            ))
            apply("astral_bash_app", lambda value: re.sub(
                r"@parsl\.python_app(?P<args>\([^\n]*\))\s*\n(?P<def>def\s+astral\s*\()",
                r"@parsl.bash_app\g<args>\n\g<def>",
                value,
                count=1,
            ))
            apply("mrbayes_short_command_path", self._normalize_mrbayes_command)
        elif relative == "bioconfig.py":
            apply("unconditional_worker_pythonpath", self._normalize_pythonpath)
            apply("forward_type_references", self._quote_forward_return_annotations)
        return NormalizationResult(content, tuple(transformations))

    @staticmethod
    def _quote_forward_return_annotations(content):
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        if any(
            isinstance(node, ast.ImportFrom) and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        ):
            return content
        classes = {node.name: node.lineno for node in tree.body if isinstance(node, ast.ClassDef)}
        lines = content.splitlines(keepends=True)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            annotation = node.returns
            if isinstance(annotation, ast.Name) and classes.get(annotation.id, 0) > annotation.lineno:
                index = annotation.lineno - 1
                encoded = lines[index].encode("utf-8")
                lines[index] = (
                    encoded[:annotation.col_offset] + repr(annotation.id).encode("utf-8")
                    + encoded[annotation.end_col_offset:]
                ).decode("utf-8")
        return "".join(lines)

    @staticmethod
    def _normalize_config(content, overrides):
        replacements = {
            (
                str(item.get("section", "")).strip().casefold(),
                str(item.get("option", "")).strip().casefold(),
            ): str(item.get("value", ""))
            for item in overrides
            if str(item.get("section", "")).strip()
            and str(item.get("option", "")).strip()
        }
        display_names = {
            (
                str(item.get("section", "")).strip().casefold(),
                str(item.get("option", "")).strip().casefold(),
            ): (
                str(item.get("section", "")).strip(),
                str(item.get("option", "")).strip(),
            )
            for item in overrides
            if str(item.get("section", "")).strip()
            and str(item.get("option", "")).strip()
        }
        lines = content.splitlines(keepends=True)
        section = ""
        seen_options = set()
        section_pattern = re.compile(r"^\s*\[([^]]+)]\s*(?:[#;].*)?$")
        option_pattern = re.compile(r"^(?P<prefix>\s*([^=:#\s]+)\s*=)[^\r\n]*(?P<ending>\r?\n)?$")
        for index, line in enumerate(lines):
            section_match = section_pattern.match(line.rstrip("\r\n"))
            if section_match:
                section = section_match.group(1).strip().casefold()
                continue
            option_match = option_pattern.match(line)
            if not option_match:
                continue
            option = option_match.group(2).casefold()
            seen_options.add((section, option))
            replacement = replacements.get((section, option))
            if replacement is not None:
                ending = option_match.group("ending") or ""
                lines[index] = (
                    f"{option_match.group('prefix')} {replacement}{ending}"
                )
        missing = [
            (section_name, option, value)
            for (section_name, option), value in replacements.items()
            if (section_name, option) not in seen_options
        ]
        if missing:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += "\n"
            for section_name in dict.fromkeys(item[0] for item in missing):
                display_section = display_names[(section_name, next(
                    option for current, option, _value in missing
                    if current == section_name
                ))][0]
                lines.append(f"\n[{display_section}]\n")
                for current_section, option, value in missing:
                    if current_section == section_name:
                        display_option = display_names[(section_name, option)][1]
                        lines.append(f"{display_option} = {value}\n")
        return "".join(lines)

    @staticmethod
    def _normalize_snaq(content):
        if not re.search(r"(?m)^\s*import\s+SNaQ\s*$", content):
            content = re.sub(
                r"(?m)^(\s*using\s+PhyloNetworks\s*)$",
                r"\1\nimport SNaQ", content, count=1,
            )
        if not re.search(r"(?m)^\s*@everywhere\s+import\s+SNaQ\s*$", content):
            content = re.sub(
                r"(?m)^(\s*@everywhere\s+using\s+PhyloNetworks\s*)$",
                r"\1\n@everywhere import SNaQ", content, count=1,
            )
        content = re.sub(r"(?<![.\w])readTrees2CF\s*\(", "SNaQ.readtrees2CF(", content)
        content = re.sub(r"(?<![.\w])readTableCF\s*\(", "SNaQ.readtableCF(", content)
        content = re.sub(r"(?<![.\w])snaq!\s*\(", "SNaQ.snaq!(", content)
        return re.sub(r"(?<![.\w])writeTableCF\s*\(", "tablequartetCF(", content)

    @staticmethod
    def _normalize_workflow_wait(content):
        if "wait_for_all(prep)" in content:
            return content
        return re.sub(
            r"(?m)^(?P<indent>\s*)prep\s*=\s*prepare_to_run\(bio_config\)\s*$",
            r"\g<0>\n\g<indent>wait_for_all(prep)", content, count=1,
        )

    @staticmethod
    def _normalize_create_folders_call(content):
        """Restore the source setup call when a rewrite drops it."""
        import ast

        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        prepare = next(
            (
                node for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "prepare_to_run"
            ),
            None,
        )
        if prepare is None:
            return content
        has_call = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "create_folders"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "apps"
            for node in ast.walk(prepare)
        )
        if has_call:
            return content
        loop = next(
            (
                node for node in prepare.body
                if isinstance(node, ast.For)
                and isinstance(node.target, ast.Name)
                and node.target.id == "basedir"
            ),
            None,
        )
        if loop is None or not loop.body or loop.end_lineno is None:
            return content
        names = {node.id for node in ast.walk(prepare) if isinstance(node, ast.Name)}
        if not {"r", "folder_list", "config"}.issubset(names):
            return content
        lines = content.splitlines(keepends=True)
        first_line = lines[loop.body[0].lineno - 1]
        indent = first_line[:len(first_line) - len(first_line.lstrip())]
        ending = "\r\n" if "\r\n" in content else "\n"
        lines.insert(
            loop.end_lineno,
            f"{indent}r.append(apps.create_folders("
            f"basedir, config, folders=folder_list)){ending}",
        )
        return "".join(lines)

    @staticmethod
    def _normalize_mrbayes_paths(content):
        """Keep glob-resolved Nexus paths when submitting remote Parsl apps."""
        return re.sub(
            r"(?P<prefix>input_file\s*=\s*)basename\b",
            r"\g<prefix>input_file",
            content,
        )

    @staticmethod
    def _normalize_mrbayes_command(content):
        """Run MrBayes from its work directory to avoid its 99-char limit."""
        return re.sub(
            r"return\s+f(?P<quote>['\"])"
            r"\{config\.mrbayes\}\s+"
            r"\{os\.path\.join\(mb_folder,\s*gene_name\)\}"
            r"(?P=quote)",
            r'return f"cd {mb_folder} && {config.mrbayes} {gene_name}"',
            content,
            count=1,
        )

    @staticmethod
    def _normalize_pythonpath(content):
        pythonpath = "export PYTHONPATH=$PYTHONPATH:{workflow_path}"
        content = re.sub(
            r"cf\s*\[\s*(['\"])GENERAL\1\s*\]\s*"
            r"\[\s*(['\"])Environ\2\s*\]",
            r"cf['GENERAL'].get('Environ', fallback='')",
            content,
        )
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return content
        if content.count("export PYTHONPATH") == 1:
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                resets = [
                    node.lineno for node in ast.walk(function)
                    if isinstance(node, ast.Assign) and any(
                        isinstance(target, ast.Name) and target.id == "environ"
                        for target in node.targets
                    )
                ]
                if any(
                    isinstance(node, ast.AugAssign)
                    and isinstance(node.target, ast.Name) and node.target.id == "environ"
                    and node.lineno > max(resets, default=0)
                    and pythonpath in (ast.get_source_segment(content, node) or "")
                    for node in function.body
                ):
                    return content
        # Preserve the mandatory worker PYTHONPATH when an optional parsl.env
        # file is loaded. Generated variants frequently assigned f.read() to
        # ``environ`` and silently discarded the export inserted above.
        content = re.sub(
            r"(?m)^(?P<indent>\s*)environ\s*=\s*f\.read\(\)\s*$",
            lambda match: (
                match.group("indent") + "environ += '\\n' + f.read()"
            ),
            content,
        )
        lines = content.splitlines()
        export_index = next(
            (index for index, line in enumerate(lines) if "export PYTHONPATH" in line),
            None,
        )
        empty_environment = re.compile(
            r"^(?P<indent>\s*)environ\s*=\s*['\"]['\"]"
            r"(?:\s*#.*)?\s*$"
        )
        environment_index = next(
            (index for index, line in enumerate(lines) if empty_environment.match(line)),
            None,
        )
        if environment_index is None:
            return content
        match = empty_environment.match(lines[environment_index])
        base_indent = match.group("indent")
        export_line = f"{base_indent}environ += f'\\n{pythonpath}'"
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
        canonical_seen = False
        for index, line in enumerate(lines):
            if "export PYTHONPATH" not in line:
                continue
            indent = line[:len(line) - len(line.lstrip())]
            if line.strip() == export_line.strip() and indent == base_indent:
                if not canonical_seen:
                    canonical_seen = True
                    continue
            # Retain a syntactically valid body for an if/else/with block
            # whose only generated statement was a duplicate export.
            lines[index] = f"{indent}pass"
        return "\n".join(lines)

    @staticmethod
    def _hash(content):
        return hashlib.sha256(content.encode("utf-8")).hexdigest()


def runtime_adapter_for(target):
    normalized = str(target or "").strip().lower()
    if normalized.startswith("phyloflow-runtime") or normalized == "phyloflow-docker":
        return PhyloflowDockerAdapter()
    return RuntimeAdapter()
