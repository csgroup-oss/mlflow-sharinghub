FROM python:3.12-slim-trixie AS base

# Because even most recent images may contain recent vulnerabilities
# we update and upgrade the system packages to the latest versions.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

FROM base AS installer

# Install build requirements
# RUN apt-get update && \
#     apt-get install -y --no-install-recommends gcc python3-dev libpq-dev && \
#     rm -rf /var/lib/apt/lists/*

# Generate python dependencies wheels
COPY pyproject.toml README.md LICENSE NOTICE /app/
COPY src /app/src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .[all]

FROM base AS runtime

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

ENV MLFLOW_BACKEND_STORE_URI=sqlite:////data/mlflow.db
ENV MLFLOW_ARTIFACTS_DESTINATION=/data/mlartifacts

# Install runtime requirements
# RUN apt-get update && \
#     apt-get install -y --no-install-recommends libpq5 && \
#     pip install --no-cache-dir --upgrade pip setuptools && \
#     rm -rf /var/lib/apt/lists/*

COPY --from=installer /wheels /wheels

RUN pip install --no-cache-dir --no-deps /wheels/* && \
    rm -rf /wheels

USER 1000:1000

# Set the HOME environment variable to /tmp to avoid permission issues
# with libs that try to write to the home directory, like caching purposes.
ENV HOME=/tmp

WORKDIR /app

EXPOSE 5000

CMD [ "mlflow", "server", "--host", "0.0.0.0", "--port", "5000", "--app-name", "sharinghub"]
