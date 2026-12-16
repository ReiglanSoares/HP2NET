FROM continuumio/miniconda3:24.3.0-0

ARG JULIA_VERSION=1.10.2
ARG PHYLONET_VERSION=3.8.5
ARG TARGETARCH

ENV PATH=/opt/conda/envs/phyloflow-runtime/bin:/opt/julia/bin:${PATH} \
    JULIA_DEPOT_PATH=/opt/julia-depot \
    ASTRAL_JAR=/opt/astral/astral.jar \
    PHYLONET_JAR=/opt/phylonet/PhyloNet.jar \
    QUARTET_MAXCUT_EXECUTABLE=/usr/local/bin/find-cut-Linux-64 \
    PYTHONUNBUFFERED=1

COPY phyloflow/container/environment.yml /tmp/environment.yml
COPY tools/bucky /tmp/phyloflow-tools/bucky
COPY tools/mbsum /tmp/phyloflow-tools/mbsum
COPY tools/find-cut-Linux-64 /tmp/phyloflow-tools/find-cut-Linux-64

# environment.yml installs the scientific CLI tools, including
# RAxML 8.2.12, IQ-TREE 2.2.0, ASTRAL 5.7.8, and MrBayes 3.2.8.
RUN conda config --system --set channel_priority strict \
    && conda env create --file /tmp/environment.yml

RUN conda config --system --set auto_activate_base false \
    && conda clean --all --yes \
    && rm /tmp/environment.yml

# BUCKy/MBSUM 1.4.4 and Quartet MaxCut 2.10 are retained as the verified
# upstream Linux binaries distributed with HP2NET. Check their digests before
# installing them so accidental replacement cannot silently change the image.
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in amd64) ;; *) echo "BUCKy/Quartet MaxCut artifacts require linux/amd64" >&2; exit 1 ;; esac; \
    echo "84ca1b24841531b218f1da4b763316c2e83873de8cde64615928bc4a0ee9d4b1  /tmp/phyloflow-tools/bucky" | sha256sum -c -; \
    echo "e1c133d83749191aa55efa783968df35dbe52444192c0d4e36d6ff9c4b6c5f8b  /tmp/phyloflow-tools/mbsum" | sha256sum -c -; \
    echo "54d691c1d73c865c06f02b3930f42ce24e5e17ac88ce01ac02605146873af3ae  /tmp/phyloflow-tools/find-cut-Linux-64" | sha256sum -c -; \
    install -m 0755 /tmp/phyloflow-tools/bucky /usr/local/bin/bucky; \
    install -m 0755 /tmp/phyloflow-tools/mbsum /usr/local/bin/mbsum; \
    install -m 0755 /tmp/phyloflow-tools/find-cut-Linux-64 /usr/local/bin/find-cut-Linux-64; \
    rm -rf /tmp/phyloflow-tools

RUN set -eux; \
    mkdir -p "/opt/phylonet/${PHYLONET_VERSION}"; \
    PHYLONET_URL="https://github.com/NakhlehLab/PhyloNet/releases/download/${PHYLONET_VERSION}/PhyloNet.jar"; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "${PHYLONET_URL}" "/opt/phylonet/${PHYLONET_VERSION}/PhyloNet.jar"; \
    ln -s "/opt/phylonet/${PHYLONET_VERSION}/PhyloNet.jar" /opt/phylonet/PhyloNet.jar; \
    if [ "${PHYLONET_VERSION}" != "3.8.2" ]; then ln -s "/opt/phylonet/${PHYLONET_VERSION}" /opt/phylonet/3.8.2; fi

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

COPY phyloflow/container/docker-entrypoint.sh /usr/local/bin/phyloflow-entrypoint
COPY phyloflow/container/verify-runtime.sh /usr/local/bin/verify-phyloflow-runtime

RUN chmod +x /usr/local/bin/phyloflow-entrypoint /usr/local/bin/verify-phyloflow-runtime \
    && mkdir -p /workspace /opt/astral \
    && ASTRAL_SOURCE="$(find /opt/conda/envs/phyloflow-runtime -type f \( -iname 'astral*.jar' -o -iname 'astral.*.jar' \) -print -quit)" \
    && test -n "${ASTRAL_SOURCE}" \
    && ln -s "${ASTRAL_SOURCE}" /opt/astral/astral.jar \
    && verify-phyloflow-runtime

WORKDIR /workspace

ENTRYPOINT ["/usr/local/bin/phyloflow-entrypoint"]
CMD ["bash"]
