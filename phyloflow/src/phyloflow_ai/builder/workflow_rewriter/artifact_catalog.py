from dataclasses import dataclass, field
from pathlib import Path

from ...plugins import DataTypeRegistry, load_plugin_manifest


@dataclass(frozen=True)
class ArtifactCapability:
    plugin_id: str
    kind: str
    consumes: tuple[str, ...]
    produces: tuple[str, ...]
    entrypoint: str
    runtime: str
    source_template: str | None = None
    description: str = ""
    ports: dict = field(default_factory=dict)
    validation: dict = field(default_factory=dict)
    known_issues: list = field(default_factory=list)
    rewrite_contract: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)

    @classmethod
    def from_manifest(cls, manifest):
        identity = manifest["plugin"]
        runtime = manifest["runtime"]
        ports = manifest["ports"]
        return cls(
            plugin_id=identity["id"],
            kind=identity["kind"],
            consumes=tuple(port["name"] for port in ports["inputs"] if port.get("required", True)),
            produces=tuple(port["name"] for port in ports["outputs"] if port.get("required", True)),
            entrypoint=runtime["entrypoint"],
            runtime=runtime["kind"],
            source_template=runtime.get("source_template"),
            description=identity["description"],
            ports=ports,
            validation=manifest["validation"],
            known_issues=manifest.get("known_issues", []),
            rewrite_contract=manifest.get("rewrite_contract", {}),
            provenance=manifest["provenance"],
        )


class ArtifactCatalog:
    """Read the manifest capabilities used to plan and explain a rewrite."""

    def __init__(self, data_types=None):
        self._plugins = {}
        self.data_types = data_types or DataTypeRegistry()

    def register(self, plugin):
        if plugin.plugin_id in self._plugins:
            raise ValueError(f"Plugin already registered: {plugin.plugin_id}")
        self._plugins[plugin.plugin_id] = plugin

    def get(self, plugin_id):
        try:
            return self._plugins[plugin_id]
        except KeyError as error:
            raise KeyError(f"Unknown workflow plugin: {plugin_id}") from error

    def all(self):
        return dict(self._plugins)

    @classmethod
    def from_manifests(cls):
        root = Path(__file__).resolve().parents[2] / "plugins" / "manifests"
        paths = sorted(root.glob("*.json"))
        if not paths:
            raise ValueError(f"No plugin manifests found: {root}")
        catalog = cls()
        for path in paths:
            manifest = load_plugin_manifest(path, data_types=catalog.data_types)
            catalog.register(ArtifactCapability.from_manifest(manifest))
        return catalog
