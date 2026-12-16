from dataclasses import dataclass


class CapabilityResolutionError(ValueError):
    pass


@dataclass(frozen=True)
class CapabilityStep:
    plugin_id: str
    consumes: tuple[str, ...]
    produces: tuple[str, ...]


class CapabilityGraph:
    """Resolve plugin prerequisites as a deterministic artifact hypergraph."""

    def __init__(self, plugins):
        self.plugins = plugins
        self._producers = {}
        for plugin_id, plugin in plugins.all().items():
            for artifact in plugin.produces:
                self._producers.setdefault(artifact, []).append(plugin_id)
        for values in self._producers.values():
            values.sort()

    def resolve(self, initial_artifacts, requested_plugins, preferred_plugins=None):
        available = set(initial_artifacts)
        requested = list(dict.fromkeys(requested_plugins))
        preferred = set(preferred_plugins or requested)
        ordered = []
        visiting = set()
        added = set()

        def ensure_artifact(artifact):
            if artifact in available:
                return
            candidates = self._producers.get(artifact, [])
            if not candidates:
                raise CapabilityResolutionError(
                    f"No registered plugin produces required artifact '{artifact}'."
                )
            preferred_candidates = [item for item in candidates if item in preferred]
            selection = preferred_candidates or candidates
            ready = [
                item for item in selection
                if set(self.plugins.get(item).consumes).issubset(available)
            ]
            if len(ready) == 1:
                selection = ready
            if len(selection) > 1:
                raise CapabilityResolutionError(
                    f"Artifact '{artifact}' has ambiguous producers: {', '.join(selection)}."
                )
            ensure_plugin(selection[0])

        def ensure_plugin(plugin_id):
            if plugin_id in added:
                return
            if plugin_id in visiting:
                raise CapabilityResolutionError(f"Capability cycle detected at '{plugin_id}'.")
            visiting.add(plugin_id)
            plugin = self.plugins.get(plugin_id)
            for artifact in plugin.consumes:
                ensure_artifact(artifact)
            visiting.remove(plugin_id)
            ordered.append(CapabilityStep(
                plugin_id,
                tuple(plugin.consumes),
                tuple(plugin.produces),
            ))
            available.update(plugin.produces)
            added.add(plugin_id)

        for plugin_id in requested:
            ensure_plugin(plugin_id)
        return ordered
