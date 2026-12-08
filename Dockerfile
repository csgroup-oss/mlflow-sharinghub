FROM python:3.14-slim-trixie AS base

# Because even most recent images may contain recent vulnerabilities
# we update and upgrade the system packages to the latest versions.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

FROM base AS installer

# Generate python dependencies wheels
COPY pyproject.toml README.md LICENSE NOTICE /app/
COPY src /app/src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .[all]

FROM base AS runtime

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

ENV MLFLOW_ENABLE_WORKSPACES=true
ENV MLFLOW_ENABLE_AI_GATEWAY=false
ENV MLFLOW_ENABLE_REMOTE_ASSISTANT=false
ENV MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH=true
ENV MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false
ENV MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS=false
ENV MLFLOW_SQL_TRACE_ROLLUPS_ENABLED=false

COPY --from=installer /wheels /wheels

RUN pip install --no-cache-dir --no-deps /wheels/* && rm -rf /wheels && \
    mkdir -p /data && chmod 700 /data && \
    chown -R 1000:1000 /data

USER 1000:1000

# Set the HOME environment variable to /tmp to avoid permission issues
# with libs that try to write to the home directory, like caching purposes.
ENV HOME=/tmp

WORKDIR /

EXPOSE 5000

CMD ["mlflow", "server", "--host", "0.0.0.0", "--port", "5000", "--backend-store-uri", "sqlite:////data/mlflow.db", "--workspace-store-uri", "sharinghub:sqlite:////data/mlflow.db", "--artifacts-destination", "/data/mlartifacts", "--app-name", "sharinghub"]
