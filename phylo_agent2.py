"""Backward-compatible HP2NET entry point for PhyloFlowAI."""

from pathlib import Path
import sys


TOOL_SOURCE = Path(__file__).resolve().parent / "phyloflow" / "src"
if str(TOOL_SOURCE) not in sys.path:
    sys.path.insert(0, str(TOOL_SOURCE))

from phyloflow_ai.cli import run


if __name__ == "__main__":
    raise SystemExit(run())
