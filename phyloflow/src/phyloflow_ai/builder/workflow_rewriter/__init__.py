"""AI-assisted reduction of an existing, working workflow."""

from .composition import (
    CompositionProfile, CompositionProfileRegistry, CompositionStep,
    RewriteRequest,
)
from .rewriter import ExistingWorkflowRewriter, RewriteResult
from .project_index import IndexedSource, ProjectIndex
from .scientific_interface import (
    InterfaceEdge, ScientificFunction, ScientificInterfaceGapError,
    ScientificInterfaceIndex,
)
from .planner import DynamicCompositionPlanner, PlannedComposition
from .runtime import ExistingWorkflowSmokeRunner, RewriteSmokeResult, SmokePlan
from .runtime_adapter import (
    AppliedTransformation, NormalizationResult, PhyloflowDockerAdapter,
    RuntimeAdapter, runtime_adapter_for,
)
from .tool_catalog import ToolCatalog
from .artifact_planner import ArtifactCompositionPlanner
from .transformation_synthesizer import TransformationSynthesizer

__all__ = [
    "CompositionProfile", "CompositionProfileRegistry", "CompositionStep",
    "RewriteRequest",
    "IndexedSource", "ProjectIndex",
    "InterfaceEdge", "ScientificFunction", "ScientificInterfaceGapError",
    "ScientificInterfaceIndex",
    "DynamicCompositionPlanner", "PlannedComposition",
    "ExistingWorkflowRewriter", "RewriteResult",
    "ExistingWorkflowSmokeRunner", "RewriteSmokeResult", "SmokePlan",
    "AppliedTransformation", "NormalizationResult",
    "PhyloflowDockerAdapter", "RuntimeAdapter", "runtime_adapter_for",
    "ToolCatalog", "ArtifactCompositionPlanner", "TransformationSynthesizer",
]
