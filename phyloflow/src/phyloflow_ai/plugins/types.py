import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PortCompatibility:
    compatible: bool
    reason: str
    shared_formats: tuple[str, ...] = ()


class DataTypeRegistry:
    """Canonical phylogenetic data types and format compatibility."""

    def __init__(self, path=None):
        self.path = Path(path or Path(__file__).with_name("data_types.json"))
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if raw.get("schema_version") != 1 or not isinstance(raw.get("types"), dict):
            raise ValueError(f"Unsupported data type registry: {self.path}")
        self.types = raw["types"]
        self.aliases = raw.get("format_aliases", {})

    def normalize_format(self, value):
        normalized = str(value).strip().lower()
        return self.aliases.get(normalized, normalized)

    def require(self, data_type):
        if data_type not in self.types:
            raise ValueError(f"Unknown phylogenetic data type: {data_type}")
        return self.types[data_type]

    def validate_format(self, data_type, file_format):
        descriptor = self.require(data_type)
        return self.normalize_format(file_format) in {
            self.normalize_format(item) for item in descriptor["formats"]
        }

    def compatible(self, output_port, input_port):
        if output_port["data_type"] != input_port["data_type"]:
            return PortCompatibility(
                False,
                f"data type mismatch: {output_port['data_type']} -> {input_port['data_type']}",
            )
        produced = {self.normalize_format(item) for item in output_port["formats"]}
        accepted = {self.normalize_format(item) for item in input_port["formats"]}
        shared = tuple(sorted(produced & accepted))
        if not shared:
            return PortCompatibility(False, "no shared serialization format")
        if output_port["cardinality"] == "many" and input_port["cardinality"] == "one":
            return PortCompatibility(False, "cardinality mismatch: many -> one")
        return PortCompatibility(True, "compatible", shared)
