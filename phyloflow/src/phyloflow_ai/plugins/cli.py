import json
from pathlib import Path

from .backend_manifest import load_backend_manifest
from .manifest import load_plugin_manifest


def _load_manifests(directory, loader, identity_key):
    manifests = {}
    for path in sorted(Path(directory).glob("*.json")):
        manifest = loader(path)
        manifest_id = manifest[identity_key]["id"]
        if manifest_id in manifests:
            raise ValueError(f"Duplicate manifest: {manifest_id}")
        manifests[manifest_id] = (manifest, path)
    if not manifests:
        raise ValueError(f"No manifests found: {directory}")
    return manifests


def run_plugin_command(arguments):
    root = Path(__file__).resolve().parent
    plugins = _load_manifests(
        root / "manifests", load_plugin_manifest, "plugin"
    )
    backends = _load_manifests(
        root / "backends", load_backend_manifest, "backend"
    )
    if arguments.plugin_action == "list":
        rows = [
            {
                "id": manifest["plugin"]["id"],
                "name": manifest["plugin"]["name"],
                "version": manifest["plugin"]["version"],
                "kind": manifest["plugin"]["kind"],
                "runtime": manifest["runtime"]["kind"],
                "review_status": manifest["provenance"].get("review_status"),
            }
            for manifest, _ in plugins.values()
        ]
        rows.extend({
            "id": manifest["backend"]["id"],
            "name": manifest["backend"]["name"],
            "version": manifest["backend"]["version"],
            "kind": "execution_backend",
            "runtime": manifest["runtime"].get("language", "python"),
            "review_status": manifest["provenance"].get("review_status"),
        } for manifest, _ in backends.values())
        if arguments.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(
                    f"{row['id']}: {row['name']} {row['version']} "
                    f"[{row['kind']}/{row['runtime']}] - {row['review_status']}"
                )
        return True
    if arguments.plugin_id in backends:
        manifest, path = backends[arguments.plugin_id]
        print(f"PASSED: {manifest['backend']['id']} ({path})")
        print("Validated backend manifests: 1")
        return True
    if arguments.plugin_id:
        if arguments.plugin_id not in plugins:
            raise KeyError(f"Unknown workflow plugin: {arguments.plugin_id}")
        selected = [plugins[arguments.plugin_id]]
    else:
        selected = list(plugins.values())
    for manifest, path in selected:
        print(f"PASSED: {manifest['plugin']['id']} ({path})")
    print(f"Validated plugin manifests: {len(selected)}")
    if not arguments.plugin_id:
        for manifest, path in backends.values():
            print(f"PASSED: {manifest['backend']['id']} ({path})")
        print(f"Validated backend manifests: {len(backends)}")
    return True
