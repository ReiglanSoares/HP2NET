#!/usr/bin/env bash
set -e

export PATH="/opt/conda/envs/phyloflow-runtime/bin:/opt/julia/bin:${PATH}"
export JULIA_DEPOT_PATH="${JULIA_DEPOT_PATH:-/opt/julia-depot}"
export ASTRAL_JAR="${ASTRAL_JAR:-/opt/astral/astral.jar}"
export PHYLONET_JAR="${PHYLONET_JAR:-/opt/phylonet/PhyloNet.jar}"
export QUARTET_MAXCUT_EXECUTABLE="${QUARTET_MAXCUT_EXECUTABLE:-/usr/local/bin/find-cut-Linux-64}"

if [[ -f /opt/conda/etc/profile.d/conda.sh ]]; then
    source /opt/conda/etc/profile.d/conda.sh
    conda activate phyloflow-runtime
fi

if [[ "${1:-}" == "--verify" ]]; then
    exec verify-phyloflow-runtime
fi

exec "$@"
