# rgym-world-relivegym-newswire:dev — the `newswire` world's image: the harness image plus tantivy,
# pinned to the version that reads the index (format v7).
# Built once for every task that references this world (`rgym build --task <task>/world.yaml`)
# from this directory; the index is not in the image, it is mounted at /data/index (a data artifact).
# The core image: rgym-core:dev as `rgym build` tags it, or a published core image of the same version.
ARG RGYM_CORE_IMAGE=rgym-core:dev
FROM ${RGYM_CORE_IMAGE}
ARG RGYM_CORE_IMAGE
# The core image's own label would otherwise name the core image's base.
LABEL org.opencontainers.image.base.name="${RGYM_CORE_IMAGE}"

RUN pip install tantivy==0.26.0
