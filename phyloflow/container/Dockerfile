FROM continuumio/miniconda3:24.3.0-0

ARG JULIA_VERSION=1.10.2
ARG TARGETARCH

ENV PATH=/opt/conda/envs/phyloflow-runtime/bin:/opt/julia/bin:${PATH} \
    JULIA_DEPOT_PATH=/opt/julia-depot \
    ASTRAL_JAR=/opt/astral/astral.jar \
    PYTHONUNBUFFERED=1

COPY environment.yml /tmp/environment.yml

RUN conda env create --file /tmp/environment.yml

RUN conda config --system --set auto_activate_base false \
    && conda clean --all --yes \
    && rm /tmp/environment.yml

RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) JULIA_ARCHIVE="julia-${JULIA_VERSION}-linux-x86_64.tar.gz"; JULIA_URL_ARCH="x64" ;; \
      arm64) JULIA_ARCHIVE="julia-${JULIA_VERSION}-linux-aarch64.tar.gz"; JULIA_URL_ARCH="aarch64" ;; \
      *) echo "Unsupported Docker architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    JULIA_URL="https://julialang-s3.julialang.org/bin/linux/${JULIA_URL_ARCH}/1.10/${JULIA_ARCHIVE}"; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "${JULIA_URL}" /tmp/julia.tar.gz; \
    mkdir -p /opt/julia; \
    tar -xzf /tmp/julia.tar.gz --strip-components=1 -C /opt/julia; \
    rm /tmp/julia.tar.gz

RUN mkdir -p "${JULIA_DEPOT_PATH}" \
    && julia --startup-file=no -e 'using Pkg; Pkg.add([Pkg.PackageSpec(name="PhyloNetworks", version="1.5.0"), Pkg.PackageSpec(name="SNaQ", version="1.2.1"), Pkg.PackageSpec(name="CSV"), Pkg.PackageSpec(name="DataFrames")]); Pkg.precompile()'

COPY docker-entrypoint.sh /usr/local/bin/phyloflow-entrypoint
COPY verify-runtime.sh /usr/local/bin/verify-phyloflow-runtime

RUN chmod +x /usr/local/bin/phyloflow-entrypoint /usr/local/bin/verify-phyloflow-runtime \
    && mkdir -p /workspace /opt/astral \
    && ASTRAL_SOURCE="$(find /opt/conda/envs/phyloflow-runtime -type f \( -iname 'astral*.jar' -o -iname 'astral.*.jar' \) -print -quit)" \
    && test -n "${ASTRAL_SOURCE}" \
    && ln -s "${ASTRAL_SOURCE}" /opt/astral/astral.jar \
    && verify-phyloflow-runtime

WORKDIR /workspace

ENTRYPOINT ["/usr/local/bin/phyloflow-entrypoint"]
CMD ["bash"]
