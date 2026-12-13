FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
# Follow Debian security updates within the pinned base release, as in the messaging enricher.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg procps libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/* && pip install --no-cache-dir uv==0.13.7
WORKDIR /opt/inference
COPY pyproject.toml .
COPY cpu/pyproject.toml cpu/uv.lock cpu/
RUN uv sync --project cpu --locked --no-install-local --no-dev --no-cache
COPY src src
RUN chmod -R a+rX src && uv sync --project cpu --locked --no-dev --no-cache
ENV PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
ENTRYPOINT ["/opt/inference/cpu/.venv/bin/deedkit-inference"]
CMD ["serve", "--config", "/config/service.json"]
