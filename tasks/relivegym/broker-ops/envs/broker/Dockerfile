# rgym-env-relivegym.broker-ops-broker:dev — the `broker` environment's image: the core image plus Jinja2, pinned to the version
# the paper's code ran with (its lock file: jinja2 3.1.6), for the portal's and inbox's templates.
# Built by `rgym build --task relivegym/broker-ops` from this directory; the candles are mounted, not baked.
# The core image: rgym-core:dev as `rgym build` tags it, or a published core image of the same version.
ARG RGYM_CORE_IMAGE=rgym-core:dev
FROM ${RGYM_CORE_IMAGE}
ARG RGYM_CORE_IMAGE
# The core image's own label would otherwise name the core image's base.
LABEL org.opencontainers.image.base.name="${RGYM_CORE_IMAGE}"

RUN pip install --no-cache-dir jinja2==3.1.6
