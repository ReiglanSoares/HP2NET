from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re


def normalize_tool_name(value):
    return re.sub(r"[^a-z0-9]+", "", str(value).casefold())


class ToolCatalog:
    """Small runtime contracts for tools; compositions remain dynamic."""

    def __init__(self, path=None):
        source = Path(path or Path(__file__).with_name("tool_catalog.json"))
        value = json.loads(source.read_text(encoding="utf-8"))
        self._tools = dict(value.get("tools", {}))
        self._aliases = {}
        for tool_id, contract in self._tools.items():
            for label in (tool_id, contract.get("name", ""), *contract.get("aliases", [])):
                normalized = normalize_tool_name(label)
                if normalized:
                    self._aliases[normalized] = tool_id

    def resolve(self, value):
        tool_id = self._aliases.get(normalize_tool_name(value))
        if not tool_id:
            return None
        contract = deepcopy(self._tools[tool_id])
        contract["id"] = tool_id
        return contract

    def selected(self, steps):
        selected = []
        seen = set()
        for step in steps:
            contract = self.resolve(step.get("tool", ""))
            if contract and contract["id"] not in seen:
                selected.append(contract)
                seen.add(contract["id"])
        return selected

    def owners_for_function(self, function_name):
        """Return catalog tools that explicitly own a source function."""
        return [
            {**deepcopy(contract), "id": tool_id}
            for tool_id, contract in self._tools.items()
            if function_name in contract.get("functions", [])
        ]

    def producers_for(self, artifact):
        """Return catalog tools capable of producing an artifact role."""
        return [
            {**deepcopy(contract), "id": tool_id}
            for tool_id, contract in self._tools.items()
            if artifact in contract.get("produces", [])
        ]

    def request_names(self, tool, request, aliases=()):
        """Return whether the user explicitly named a catalog tool."""
        tool_id = self._aliases.get(normalize_tool_name(tool), tool)
        pattern = self._tool_pattern(tool_id, (*aliases, tool))
        return bool(re.search(pattern, str(request or "").casefold()))

    def plain_request_tools(self, request):
        """Read a simple list of requested tools without interpreting qualifiers."""
        text = str(request or "").casefold()
        remaining = text
        matched = []
        for tool_id in self._tools:
            pattern = self._tool_pattern(tool_id)
            match = re.search(pattern, text)
            if match:
                matched.append((match.start(), tool_id))
                remaining = re.sub(pattern, " ", remaining)
        request_words = {
            "a", "an", "and", "build", "compose", "create", "for", "generate",
            "phylogenetic", "pipeline", "please", "the", "using", "with", "workflow",
            "sequential", "sequencial",
            "com", "cria", "criar", "crie", "de", "e", "faça", "filogenético",
            "gere", "gerar", "o", "por", "favor", "quero", "um", "uma", "usando",
        }
        if set(re.findall(r"[^\W_]+", remaining)) - request_words:
            return []
        return [self.resolve(tool_id) for _, tool_id in sorted(matched)]

    def explicit_tool_chain(self, request):
        """Return an arrow-delimited chain, leaving plain lists unordered."""
        links = re.split(r"(?:->|=>|→|⇒)", request)
        if len(links) == 1:
            return []
        chain = []
        for link in links:
            tools = self.plain_request_tools(link)
            if len(tools) != 1:
                return []
            chain.append(tools[0])
        return chain

    def _tool_pattern(self, tool_id, aliases=()):
        contract = self._tools.get(tool_id, {})
        labels = (tool_id, contract.get("name", ""), *contract.get("aliases", []), *aliases)
        patterns = []
        for label in labels:
            words = re.findall(r"[a-z0-9]+", str(label).casefold())
            if words:
                patterns.append(r"[\s_-]*".join(re.escape(word) for word in words))
        if not patterns:
            return r"(?!)"
        return r"(?<![a-z0-9])(?:" + "|".join(patterns) + r")(?![a-z0-9])"

    def interface_contract(self, producer, consumer):
        """Return an audited producer-to-consumer conversion contract."""
        producer_contract = self.resolve(producer)
        consumer_contract = self.resolve(consumer)
        if not producer_contract or not consumer_contract:
            return {}
        return deepcopy(
            producer_contract.get("interfaces", {}).get(
                consumer_contract["id"], {}
            )
        )

    def to_prompt_dict(self):
        return deepcopy({"tools": self._tools})
