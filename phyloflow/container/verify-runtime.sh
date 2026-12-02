#!/usr/bin/env bash
set -euo pipefail

echo "PhyloFlow runtime"
python --version
python -c "import parsl; print('Parsl', parsl.__version__)"
java -version 2>&1 | head -n 1
julia --version
julia --startup-file=no -e 'using PhyloNetworks, SNaQ; @assert pkgversion(PhyloNetworks) == v"1.5.0"; @assert pkgversion(SNaQ) == v"1.2.1"; @assert isdefined(SNaQ, :readtrees2CF); @assert isdefined(SNaQ, :readtableCF); println("PhyloNetworks 1.5.0 and SNaQ 1.2.1: available")'

RAXML_EXECUTABLE=""
for candidate in \
    raxmlHPC-PTHREADS-AVX2 \
    raxmlHPC-PTHREADS-AVX \
    raxmlHPC-PTHREADS-SSE3 \
    raxmlHPC-PTHREADS; do
    if command -v "${candidate}" >/dev/null 2>&1; then
        RAXML_EXECUTABLE="${candidate}"
        break
    fi
done

if [[ -z "${RAXML_EXECUTABLE}" ]]; then
    echo "ERROR: no multithreaded RAxML executable was found." >&2
    exit 1
fi

echo "RAxML executable: ${RAXML_EXECUTABLE}"
"${RAXML_EXECUTABLE}" -v 2>&1 | head -n 3 || true

if [[ ! -f "${ASTRAL_JAR:-/opt/astral/astral.jar}" ]]; then
    echo "ERROR: ASTRAL jar was not found." >&2
    exit 1
fi

echo "ASTRAL jar: ${ASTRAL_JAR:-/opt/astral/astral.jar}"
echo "Runtime validation: PASSED"
