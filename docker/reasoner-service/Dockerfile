# Reasoner service — hosts a capability-aware registry of OWL reasoners
# behind one HTTP contract. Reasoner is selected per request (default DEFAULT_REASONER):
#   - "rustdl"   (DL SROIQ): PyO3 binding, installed from the PyPI manylinux wheel
#                (see the pinned version below). Default. Classify + native sound
#                justify + render_manchester; also covers the EL role in
#                saturation_only mode. Every justification runs through it,
#                whichever reasoner classified the version.
#   - "konclude" (OWL 2, all profiles): prebuilt binary from konclude/konclude:latest,
#                invoked as a subprocess. Classify + consistency (no justify).
#   - "km"       (SROIQ / OWL 2 DL): kobayashi-marust, a sound consequence-based
#                reasoner compiled from source (see km-build stage). Subprocess
#                (`km classify`). Classify + consistency (no justify). Experimental.
# whelk and the legacy rdflib classifier were removed and are no longer
# registered — see the notes in registry.py for why. registry.py is the source
# of truth for what is actually selectable.
# Image is pinned to linux/amd64 (via compose) so the x86_64 Konclude binary runs
# natively (emulated on Apple Silicon).

# --- km-build: compile kobayashi-marust's `km` binary (Rust) ---
FROM rust:1-slim-bookworm AS km-build
ARG KM_REV=v2.1.5
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/bio-ontology-research-group/kobayashi-marust.git /src \
 && cd /src && git checkout "${KM_REV}"
WORKDIR /src/engine
RUN cargo build --release --bin km && cp target/release/km /km

# Pinned to -bookworm (not bare python:3.12-slim, which now tracks Debian trixie):
# trixie dropped openjdk-17-jre-headless (only openjdk-21), and bookworm is the
# release this image historically built on and that the prebuilt Konclude binary
# runs against. Keeps the JRE for the ROBOT backend (below) at 17 on both arches.
FROM python:3.12-slim-bookworm

WORKDIR /app

# whelk removed: py-whelk's reasoner.inferred_axioms() SIGSEGVs on this amd64 build
# (both vendored 0.1.0 and PyPI 0.4.0 — it never produced a classification here).
# py-horned-owl is kept: the km and konclude backends use open_ontology_from_string.
# 2.0+ is required: 1.4's RDF reader turned an unqualified owl:min/maxCardinality
# on a data property into ObjectMin/MaxCardinality, so km saw the property as
# both kinds and rejected the ontology (IAO's has_measurement_value).
RUN pip install --no-cache-dir \
    "fastapi==0.111.*" \
    "uvicorn[standard]" \
    "rdflib" \
    "redis>=5.0" \
    "requests>=2.31" \
    "py-horned-owl==2.0.*" \
    "pyoxigraph>=0.4" \
    "rustdl==0.8.3"

# Konclude: bundle the prebuilt binary from the official image (linux/amd64).
# It links only libstdc++.so.6 at runtime (TBB is statically linked).
# Pinned by digest: this copies a reasoner binary straight into the released
# image from a third-party Docker Hub tag that can move under us.
COPY --from=konclude/konclude:latest@sha256:45a9b4583865d1f4209280209ec46de6444366ba47da1a50a0c795247126120c /root/Konclude /usr/local/bin/Konclude
RUN chmod +x /usr/local/bin/Konclude \
 && apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
 && rm -rf /var/lib/apt/lists/*

# km (native binary; links only libc/libgcc, already present).
COPY --from=km-build /km /usr/local/bin/km
RUN chmod +x /usr/local/bin/km
# km has no runtime --version, so bake the build rev in for the /reasoners version
# field (km_backend reads $KM_VERSION). Redeclared here so the runtime stage sees it.
ARG KM_REV=v2.1.5
ENV KM_VERSION=${KM_REV}
# km keeps its working files in /dev/shm for inputs up to 4 MB. A container has
# only 64 MB there by default; when it fills up, km declines the ontology with a
# misleading "unsupported: DL-safe rules" message. Keep the files in /tmp.
ENV KM_NO_MEMORY_RUN_DIR=1
# km 2.1.5 can restart a large ontology with a second method that peaked at 52 GB
# in its own release notes, above the 48 GB limit of our reasoner pod. Keep it off.
ENV KM_HORN_CONTEXTS=0 KM_LARGE=0

# ROBOT (OWL API) lenient-parse fallback: a JRE + the pinned robot.jar. ROBOT is
# invoked ONLY when the native Rust readers (rustdl/km via horned-owl) reject an
# ontology on parse/validity grounds — it loads leniently (dropping unparseable
# triples) and hands clean OWL back to rustdl/km. Pulls a reasoner artifact from
# a GitHub release, pinned by version AND sha256 (cf. the Konclude digest pin).
ARG ROBOT_VERSION=1.9.11
ARG ROBOT_JAR_SHA256=53cd275c8e4c0dad1fc2c1c34174876795cd7d6b6926e1444adcbb0cb3c7ab26
RUN apt-get update && apt-get install -y --no-install-recommends \
      openjdk-17-jre-headless curl ca-certificates \
 && curl -fsSL --create-dirs -o /opt/robot/robot.jar \
      "https://github.com/ontodev/robot/releases/download/v${ROBOT_VERSION}/robot.jar" \
 && echo "${ROBOT_JAR_SHA256}  /opt/robot/robot.jar" | sha256sum -c - \
 && apt-get purge -y curl && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*
ENV ROBOT_JAR=/opt/robot/robot.jar \
    ROBOT_VERSION=${ROBOT_VERSION} \
    ROBOT_XMX=4g

COPY main.py classify_worker.py consistency_worker.py justify_worker.py classifier.py cache.py \
     registry.py disjoint_fix.py ontology_type_fix.py equiv_class_fix.py property_pun_fix.py \
     reserved_predicate_fix.py restriction_property_fix.py km_owx_fix.py imports_fix.py \
     input_repairs.py km_input_fix.py \
     rustdl_backend.py konclude_backend.py km_backend.py robot_backend.py incremental_km.py ./

EXPOSE 8001

HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/health')"

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
