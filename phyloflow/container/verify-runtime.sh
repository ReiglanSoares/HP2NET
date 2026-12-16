#!/usr/bin/env bash
set -euo pipefail

echo "PhyloFlow runtime"
python --version
python -c "import parsl; print('Parsl', parsl.__version__)"
python -c "import pandas; print('pandas', pandas.__version__)"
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

if ! command -v iqtree2 >/dev/null 2>&1; then
    echo "ERROR: IQ-TREE 2 executable (iqtree2) was not found." >&2
    exit 1
fi

echo "IQ-TREE executable: $(command -v iqtree2)"
iqtree2 --version 2>&1 | head -n 3

if [[ ! -f "${ASTRAL_JAR:-/opt/astral/astral.jar}" ]]; then
    echo "ERROR: ASTRAL jar was not found." >&2
    exit 1
fi

echo "ASTRAL jar: ${ASTRAL_JAR:-/opt/astral/astral.jar}"

if ! command -v mb >/dev/null 2>&1; then
    echo "ERROR: MrBayes executable (mb) was not found." >&2
    exit 1
fi
echo "MrBayes executable: $(command -v mb)"
mb -v 2>&1 | head -n 4 || true

for executable in bucky mbsum; do
    if ! command -v "${executable}" >/dev/null 2>&1; then
        echo "ERROR: ${executable} was not found." >&2
        exit 1
    fi
    echo "${executable} executable: $(command -v "${executable}")"
done

QMC_EXECUTABLE="${QUARTET_MAXCUT_EXECUTABLE:-/usr/local/bin/find-cut-Linux-64}"
if [[ ! -x "${QMC_EXECUTABLE}" ]]; then
    echo "ERROR: Quartet MaxCut executable was not found: ${QMC_EXECUTABLE}" >&2
    exit 1
fi
echo "Quartet MaxCut executable: ${QMC_EXECUTABLE}"

if [[ ! -f "${PHYLONET_JAR:-/opt/phylonet/PhyloNet.jar}" ]]; then
    echo "ERROR: PhyloNet jar was not found." >&2
    exit 1
fi
echo "PhyloNet jar: ${PHYLONET_JAR:-/opt/phylonet/PhyloNet.jar}"
timeout 20s java -jar "${PHYLONET_JAR:-/opt/phylonet/PhyloNet.jar}" 2>&1 | head -n 4 || true

echo "Runtime validation: PASSED"
