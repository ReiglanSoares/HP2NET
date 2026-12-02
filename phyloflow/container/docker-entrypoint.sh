#!/usr/bin/env bash
set -e

export PATH="/opt/conda/envs/phyloflow-runtime/bin:/opt/julia/bin:${PATH}"
export JULIA_DEPOT_PATH="${JULIA_DEPOT_PATH:-/opt/julia-depot}"
export ASTRAL_JAR="${ASTRAL_JAR:-/opt/astral/astral.jar}"

if [[ -f /opt/conda/etc/profile.d/conda.sh ]]; then
    source /opt/conda/etc/profile.d/conda.sh
    conda activate phyloflow-runtime
fi

if [[ "${1:-}" == "--verify" ]]; then
    exec verify-phyloflow-runtime
fi

exec "$@"
