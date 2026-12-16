from __future__ import annotations

import ast
import json
from pathlib import Path
import re


class TransformationSynthesizer:
    """Generate and validate only missing scientific interface functions."""

    def __init__(self, llm_generate):
        self.llm_generate = llm_generate

    def synthesize_all(self, composition, sources, internal_root, max_attempts=4):
        root = Path(internal_root)
        generated_root = root / "generated_interfaces"
        generated_root.mkdir(parents=True, exist_ok=True)
        results = {}
        for interface in composition.project_contract.get(
            "generated_interfaces", ()
        ):
            function = str(interface.get("function", "")).strip()
            if not re.fullmatch(r"[A-Za-z_]\w*", function):
                raise ValueError(
                    f"Invalid generated scientific interface name: {function!r}"
                )
            target = generated_root / f"{function}.py"
            cached_error = None
            cached_candidate = ""
            if target.is_file():
                cached_candidate = target.read_text(encoding="utf-8")
                try:
                    validated = self.validate(cached_candidate, interface)
                except (SyntaxError, ValueError) as error:
                    cached_error = error
                else:
                    if validated != cached_candidate:
                        target.write_text(validated, encoding="utf-8")
                    results[function] = target
                    continue
            else:
                # A resumed run can revisit responses rejected by an older contract.
                recovered = self._recover_generation(generated_root, interface)
                if recovered is not None:
                    target.write_text(recovered.rstrip() + "\n", encoding="utf-8")
                    results[function] = target
                    continue
            base_prompt = self._prompt(interface, sources)
            prompt = base_prompt
            if cached_error is not None:
                prompt += (
                    "\n\nTHE STORED CANDIDATE NO LONGER SATISFIES THE "
                    "SCIENTIFIC CONTRACT. Regenerate it rather than repeating "
                    "the invalid implementation.\n"
                    f"VALIDATION ERROR: {cached_error}\n"
                    "INVALID STORED CANDIDATE:\n"
                    + cached_candidate[-4000:]
                )
            last_error = None
            for attempt in range(1, max_attempts + 1):
                response = self.llm_generate(
                    prompt,
                    f"Scientific transformation: {function} (attempt {attempt})",
                )
                prompt_path = generated_root / f"{function}.prompt_{attempt}.txt"
                response_path = generated_root / f"{function}.response_{attempt}.txt"
                prompt_path.write_text(prompt, encoding="utf-8")
                response_path.write_text(response, encoding="utf-8")
                candidate = self._extract(response)
                try:
                    candidate = self.validate(candidate, interface)
                except (SyntaxError, ValueError) as error:
                    last_error = error
                    prompt = (
                        base_prompt
                        + "\n\nTHE PREVIOUS FUNCTION WAS REJECTED.\n"
                        + f"VALIDATION ERROR: {error}\n"
                        + "Return one corrected complete function only.\n"
                        + "REJECTED FUNCTION:\n"
                        + candidate[-4000:]
                    )
                    continue
                target.write_text(candidate.rstrip() + "\n", encoding="utf-8")
                results[function] = target
                break
            else:
                raise ValueError(
                    f"Scientific transformation {function} failed validation "
                    f"after {max_attempts} attempts. Last error: {last_error}"
                )
        return results

    @classmethod
    def _recover_generation(cls, root, interface):
        function = interface["function"]
        responses = (
            path for path in root.glob(f"{function}.response_*.txt")
            if path.stem.rsplit("_", 1)[-1].isdigit()
        )
        for path in sorted(
            responses,
            key=lambda item: int(item.stem.rsplit("_", 1)[-1]),
            reverse=True,
        ):
            candidate = cls._extract(path.read_text(encoding="utf-8"))
            try:
                return cls.validate(candidate, interface)
            except (SyntaxError, ValueError):
                continue
        return None

    def repair_runtime(
        self, composition, sources, internal_root, stderr, max_attempts=3
    ):
        """Repair synthesized interfaces from their concrete runtime traceback."""
        root = Path(internal_root) / "generated_interfaces"
        repaired = {}
        for interface in composition.project_contract.get(
            "generated_interfaces", ()
        ):
            function = interface.get("function", "")
            target = root / f"{function}.py"
            if function not in stderr or not target.is_file():
                continue
            current = target.read_text(encoding="utf-8")
            base_prompt = self._prompt(interface, sources)
            prompt = (
                base_prompt
                + "\n\nTHE PREVIOUS CANDIDATE FAILED DURING THE DOCKER TEST.\n"
                + "Repair the function using this concrete traceback. Do not "
                "repeat the failing API usage.\nRUNTIME STDERR:\n"
                + str(stderr)[-10000:]
                + "\n\nFAILING CANDIDATE:\n"
                + current
            )
            last_error = None
            for attempt in range(1, max_attempts + 1):
                response = self.llm_generate(
                    prompt,
                    f"Scientific transformation runtime repair: {function} "
                    f"(attempt {attempt})",
                )
                sequence = len(list(root.glob(f"{function}.runtime_prompt_*.txt"))) + 1
                (root / f"{function}.runtime_prompt_{sequence}.txt").write_text(
                    prompt, encoding="utf-8"
                )
                (root / f"{function}.runtime_response_{sequence}.txt").write_text(
                    response, encoding="utf-8"
                )
                candidate = self._extract(response)
                try:
                    candidate = self.validate(candidate, interface)
                except (SyntaxError, ValueError) as error:
                    last_error = error
                    prompt = (
                        base_prompt
                        + "\n\nRUNTIME REPAIR RESPONSE REJECTED.\n"
                        + f"VALIDATION ERROR: {error}\n"
                        + "RUNTIME STDERR:\n" + str(stderr)[-10000:]
                        + "\nREJECTED FUNCTION:\n" + candidate[-4000:]
                    )
                    continue
                if candidate.strip() == current.strip():
                    last_error = ValueError(
                        "Runtime repair repeated the unchanged failing candidate"
                    )
                    prompt += (
                        "\n\nThe answer was unchanged and cannot fix the runtime "
                        "failure. Replace the failing API call."
                    )
                    continue
                target.write_text(candidate.rstrip() + "\n", encoding="utf-8")
                repaired[function] = target
                break
            else:
                raise ValueError(
                    f"Runtime repair failed for scientific transformation "
                    f"{function}: {last_error}"
                )
        return repaired

    @staticmethod
    def _prompt(interface, sources):
        function = interface["function"]
        producer = interface.get("producer_function", "")
        consumer = interface.get("consumer_function", "")
        evidence = []
        for path, content in sources.items():
            snippets = TransformationSynthesizer._function_snippets(
                content, {producer, consumer}
            )
            if snippets:
                evidence.append(
                    f"SOURCE FILE: {path}\n" + "\n\n".join(snippets)
                )
        contract = {
            "function": function,
            "producer_function": producer,
            "consumer_function": consumer,
            "producer_tool": interface.get("producer_tool"),
            "consumer_tool": interface.get("consumer_tool"),
            "guidance": interface.get("guidance"),
            "source_contract": interface.get("source_contract", {}),
            "artifact_transformations": interface.get(
                "artifact_transformations", ()
            ),
        }
        return (
            "Generate exactly one complete Python function implementing the "
            "missing scientific transformation below. Do not generate an entire "
            "apps.py file. Do not return Markdown, a filename, explanations, "
            "imports outside the function, helper functions, classes or TODOs. "
            "The function must be named exactly as declared, decorated with "
            "@parsl.python_app(executors=['single_partition']), and use the "
            "existing apps.py calling convention: basedir, config, inputs=[], "
            "outputs=[], stderr=parsl.AUTO_LOGNAME, stdout=parsl.AUTO_LOGNAME. "
            "Place its imports inside the function. Treat inputs as dependency "
            "futures; use the declared producer artifacts on disk. Fail loudly "
            "for missing, empty, ambiguous or malformed artifacts. Preserve taxon "
            "identifiers. Follow every required and forbidden source pattern.\n\n"
            "SCIENTIFIC INTERFACE CONTRACT:\n"
            + json.dumps(contract, indent=2, ensure_ascii=False)
            + "\n\nRELEVANT EXISTING FUNCTIONS:\n"
            + ("\n\n".join(evidence) if evidence else "No source snippets found.")
        )

    @staticmethod
    def _function_snippets(content, names):
        try:
            tree = ast.parse(content)
        except (SyntaxError, TypeError):
            return []
        lines = str(content).splitlines()
        result = []
        for node in tree.body:
            if not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) or node.name not in names:
                continue
            starts = [node.lineno]
            starts.extend(item.lineno for item in node.decorator_list)
            result.append("\n".join(lines[min(starts) - 1:node.end_lineno]))
        return result

    @staticmethod
    def _extract(response):
        value = str(response or "").strip()
        fenced = re.findall(r"```(?:python)?\s*(.*?)```", value, re.DOTALL)
        if fenced:
            value = max(fenced, key=len).strip()
        return value

    @staticmethod
    def validate(candidate, interface):
        if not candidate.strip():
            raise ValueError("The transformation response is empty")
        tree = ast.parse(candidate, filename=f"{interface['function']}.py")
        normalized = TransformationSynthesizer._normalize_regex_flags(candidate, tree)
        if normalized != candidate:
            candidate = normalized
            tree = ast.parse(candidate, filename=f"{interface['function']}.py")
        definitions = [
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        other = [
            node for node in tree.body
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if len(definitions) != 1 or other:
            raise ValueError(
                "Return exactly one function and no top-level imports or helpers"
            )
        function = definitions[0]
        if function.name != interface["function"]:
            raise ValueError(
                f"Expected function {interface['function']}, got {function.name}"
            )
        decorators = {
            TransformationSynthesizer._ast_name(item)
            for item in function.decorator_list
        }
        if "parsl.python_app" not in decorators:
            raise ValueError("The function must use @parsl.python_app")
        arguments = {item.arg for item in function.args.args}
        missing_arguments = {"basedir", "config", "inputs", "outputs"} - arguments
        if missing_arguments:
            raise ValueError(
                "Missing interface arguments: "
                + ", ".join(sorted(missing_arguments))
            )
        contract = interface.get("source_contract", {})
        for pattern in contract.get("required_source_patterns", ()):
            if pattern not in candidate:
                raise ValueError(f"Missing required behavior: {pattern}")
        for pattern in contract.get("required_source_patterns_all", ()):
            if pattern not in candidate:
                raise ValueError(f"Missing required behavior: {pattern}")
        forbidden = [
            pattern for pattern in contract.get("forbidden_source_patterns", ())
            if pattern in candidate
        ]
        if forbidden:
            raise ValueError(
                "Uses forbidden scientific branch artifacts: "
                + ", ".join(forbidden)
            )
        calls = {
            TransformationSynthesizer._ast_name(node.func)
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
        }
        missing_calls = []
        for required in contract.get("required_calls", ()):
            if not any(
                call == required or call.endswith("." + required)
                or call.rpartition(".")[2] == required
                for call in calls
            ):
                missing_calls.append(required)
        if missing_calls:
            raise ValueError(
                "Missing required executable calls: "
                + ", ".join(sorted(missing_calls))
            )
        examples = contract.get("regex_examples", [])
        if examples and not TransformationSynthesizer._matches_regex_examples(
            function, examples
        ):
            raise ValueError(
                "No extraction pattern used by the adapter captures the expected "
                "tree in all regex_examples. Capture only the expression before "
                "the first semicolon, including the optional root annotation. "
                "In a raw Python regex string, use a single backslash for each "
                "regex escape rather than copying JSON-escaped backslashes."
            )
        return candidate

    @staticmethod
    def _normalize_regex_flags(candidate, tree):
        """Correct unambiguous regex flag casing and reject unknown re APIs."""
        lines = candidate.encode("utf-8").splitlines(keepends=True)
        edits = []
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == "re"
                and not hasattr(re, node.attr)
            ):
                continue
            canonical = node.attr.upper()
            if not isinstance(getattr(re, canonical, None), re.RegexFlag):
                raise ValueError(f"Python re has no attribute {node.attr!r}")
            end = node.end_col_offset
            edits.append((node.end_lineno - 1, end - len(node.attr.encode("utf-8")), end, canonical))
        for line, start, end, flag in sorted(edits, reverse=True):
            lines[line] = lines[line][:start] + flag.encode("ascii") + lines[line][end:]
        return b"".join(lines).decode("utf-8") if edits else candidate

    @classmethod
    def _matches_regex_examples(cls, function, examples):
        nodes = list(ast.walk(function))
        constants = {
            target.id: node.value
            for node in nodes if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)
            and isinstance(node.value, ast.Constant)
        }
        for call in nodes:
            if not isinstance(call, ast.Call) or not call.args:
                continue
            name = cls._ast_name(call.func)
            if name not in {"re.findall", "re.compile"}:
                continue
            pattern = call.args[0]
            if isinstance(pattern, ast.Name):
                pattern = constants.get(pattern.id)
            if not isinstance(pattern, ast.Constant) or not isinstance(pattern.value, str):
                continue
            flag_position = 1 if name == "re.compile" else 2
            flag_node = next(
                (item.value for item in call.keywords if item.arg == "flags"),
                call.args[flag_position] if len(call.args) > flag_position else None,
            )
            flags = 0
            if flag_node is not None:
                for node in ast.walk(flag_node):
                    label = cls._ast_name(node)
                    if label.startswith("re."):
                        value = getattr(re, label.split(".")[-1], None)
                        if isinstance(value, re.RegexFlag):
                            flags |= value
            try:
                compiled = re.compile(pattern.value, flags)
                if all(
                    [match.strip() for match in compiled.findall(example["text"])
                     if isinstance(match, str)] == example["matches"]
                    for example in examples
                ):
                    return True
            except (re.error, ValueError, OverflowError):
                continue
        return False

    @staticmethod
    def _ast_name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            prefix = TransformationSynthesizer._ast_name(node.value)
            return f"{prefix}.{node.attr}" if prefix else node.attr
        if isinstance(node, ast.Call):
            return TransformationSynthesizer._ast_name(node.func)
        return ""
