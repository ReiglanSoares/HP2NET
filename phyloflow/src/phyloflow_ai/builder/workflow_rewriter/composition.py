from __future__ import annotations

from dataclasses import asdict, dataclass
from copy import deepcopy
import json
from pathlib import Path
import re

from .tool_catalog import ToolCatalog


DEFAULT_COMPOSITION_ID = "raxml_astral_snaq"


@dataclass(frozen=True)
class CompositionStep:
    step_id: str
    tool: str
    role: str
    depends_on: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value):
        return cls(
            step_id=str(value["id"]),
            tool=str(value["tool"]),
            role=str(value["role"]),
            depends_on=tuple(str(item) for item in value.get("depends_on", [])),
        )


@dataclass(frozen=True)
class CompositionProfile:
    profile_id: str
    display_name: str
    description: str
    steps: tuple[CompositionStep, ...]
    required_roles: frozenset[str]
    role_default_sources: dict[str, str]
    output_paths: frozenset[str]
    obsolete_output_paths: frozenset[str]
    excluded_tools: dict[str, tuple[str, ...]]
    file_contracts: dict[str, dict]
    project_contract: dict
    input_contract: dict
    runtime_contract: dict
    workload_suffix: str
    runtime_target: str

    @property
    def selected_tools(self):
        return tuple(dict.fromkeys(step.tool for step in self.steps))

    @property
    def workflow_description(self):
        return " -> ".join(step.tool for step in self.steps)

    def to_dict(self):
        return {
            "id": self.profile_id,
            "display_name": self.display_name,
            "description": self.description,
            "steps": [
                {
                    "id": step.step_id,
                    "tool": step.tool,
                    "role": step.role,
                    "depends_on": list(step.depends_on),
                }
                for step in self.steps
            ],
            "required_roles": sorted(self.required_roles),
            "role_default_sources": dict(self.role_default_sources),
            "output_paths": sorted(self.output_paths),
            "obsolete_output_paths": sorted(self.obsolete_output_paths),
            "excluded_tools": {
                key: list(aliases) for key, aliases in self.excluded_tools.items()
            },
            "file_contracts": deepcopy(self.file_contracts),
            "project_contract": deepcopy(self.project_contract),
            "input_contract": deepcopy(self.input_contract),
            "runtime_contract": deepcopy(self.runtime_contract),
            "workload_suffix": self.workload_suffix,
            "runtime_target": self.runtime_target,
        }

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict):
            raise ValueError("Composition profile must be a JSON object.")
        required = ("id", "display_name", "steps", "required_roles", "output_paths")
        missing_fields = [name for name in required if name not in value]
        if missing_fields:
            raise ValueError(
                "Composition profile is missing required fields: "
                + ", ".join(missing_fields)
            )
        if not isinstance(value["steps"], list):
            raise ValueError("Composition profile steps must be a list.")
        try:
            steps = tuple(CompositionStep.from_dict(item) for item in value["steps"])
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"Invalid composition step: {error}") from error
        known_ids = {step.step_id for step in steps}
        seen_ids = set()
        for step in steps:
            unknown = sorted(set(step.depends_on) - known_ids)
            if unknown:
                raise ValueError(
                    f"Composition step {step.step_id} has unknown dependencies: "
                    + ", ".join(unknown)
                )
            forward = sorted(set(step.depends_on) - seen_ids)
            if forward:
                raise ValueError(
                    f"Composition step {step.step_id} depends on steps that are "
                    "not declared earlier: " + ", ".join(forward)
                )
            if step.step_id in seen_ids:
                raise ValueError(
                    f"Composition contains duplicate step ID: {step.step_id}"
                )
            seen_ids.add(step.step_id)
        return cls(
            profile_id=str(value["id"]),
            display_name=str(value["display_name"]),
            description=str(value.get("description", "")),
            steps=steps,
            required_roles=frozenset(str(item) for item in value["required_roles"]),
            role_default_sources={
                str(key): str(path)
                for key, path in value.get("role_default_sources", {}).items()
            },
            output_paths=frozenset(str(item) for item in value["output_paths"]),
            obsolete_output_paths=frozenset(
                str(item) for item in value.get("obsolete_output_paths", [])
            ),
            excluded_tools={
                str(key): tuple(str(alias) for alias in aliases)
                for key, aliases in value.get("excluded_tools", {}).items()
            },
            file_contracts={
                str(path): deepcopy(contract)
                for path, contract in value.get("file_contracts", {}).items()
            },
            project_contract=deepcopy(value.get("project_contract", {})),
            input_contract=deepcopy(value.get("input_contract", {})),
            runtime_contract=deepcopy(value.get("runtime_contract", {})),
            workload_suffix=str(value.get("workload_suffix", "")),
            runtime_target=str(value.get("runtime_target", "")),
        )


@dataclass(frozen=True)
class RewriteRequest:
    prompt: str
    instruction: str
    profile_id: str
    runtime_target: str

    def to_dict(self):
        return asdict(self)


class CompositionProfileRegistry:
    def __init__(self, root=None):
        self.root = Path(root or Path(__file__).with_name("profiles"))

    def load(self, profile_id=DEFAULT_COMPOSITION_ID):
        normalized = str(profile_id or DEFAULT_COMPOSITION_ID).strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", normalized):
            raise ValueError(f"Invalid composition profile ID: {normalized!r}")
        path = self.root / f"{normalized}.json"
        if not path.is_file():
            available = ", ".join(self.available()) or "none"
            raise ValueError(
                f"Unknown composition profile {normalized!r}. Available: {available}"
            )
        value = json.loads(path.read_text(encoding="utf-8"))
        profile = CompositionProfile.from_dict(value)
        if profile.profile_id != normalized:
            raise ValueError(
                f"Composition profile ID mismatch in {path}: {profile.profile_id!r}"
            )
        return profile

    def available(self):
        return tuple(sorted(path.stem for path in self.root.glob("*.json")))


def validate_prompt_for_profile(prompt, profile):
    """Reject a request that clearly names tools outside the selected profile."""
    if not str(prompt or "").strip():
        return
    catalog = ToolCatalog()
    selected = set(profile.selected_tools)
    selected_ids = {
        item["id"] for item in catalog.selected([{"tool": tool} for tool in selected])
    }
    conflicts = {
        tool for tool, aliases in profile.excluded_tools.items()
        if catalog.request_names(tool, prompt, aliases)
    }
    conflicts.update(
        tool["id"] for tool in catalog.plain_request_tools(prompt)
        if tool["id"] not in selected_ids
    )
    if conflicts:
        raise ValueError(
            "The request names tools that are not supported by composition profile "
            f"{profile.profile_id!r}: {', '.join(sorted(conflicts))}. "
            "Add a verified composition profile before generating this workflow."
        )
    mentioned = {tool for tool in selected if catalog.request_names(tool, prompt)}
    if mentioned and mentioned != selected:
        missing = ", ".join(sorted(selected - mentioned))
        raise ValueError(
            f"The request names only part of composition profile "
            f"{profile.profile_id!r}. Missing profile tools: {missing}. "
            "Select or add a profile that matches the requested composition."
        )
