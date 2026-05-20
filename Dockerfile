# Multi-stage build. Final image runs as non-root on port 8080 to satisfy
# OCP's default 'restricted-v2' SCC.

FROM registry.access.redhat.com/ubi9/python-311:latest AS builder

USER 0
WORKDIR /build

COPY pyproject.toml ./
COPY src ./src

# Build a wheel and install it into a virtualenv we'll copy into the final stage.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --upgrade pip wheel \
 && /opt/venv/bin/pip install --no-cache-dir .

# ---- Final image ----------------------------------------------------------
FROM registry.access.redhat.com/ubi9/python-311:latest

# UBI Python images already create a non-root user (uid 1001). OCP will
# usually assign an arbitrary high uid anyway; the important property is that
# we don't run as root and we don't bind to a privileged port.
USER 1001

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    HOST=0.0.0.0

EXPOSE 8080

# No HEALTHCHECK here — OCP uses readiness/liveness probes from the Deployment.

ENTRYPOINT ["github-mcp"]
