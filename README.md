# MLflow SharingHub

[![Language](https://img.shields.io/badge/language-python≥3.14-3776ab?style=flat-square)](https://www.python.org/)
![Build system](https://img.shields.io/badge/build--system-hatchling-orange?style=flat-square)
![Style](https://img.shields.io/badge/style-ruff-9a9a9a?style=flat-square)
![Lint](https://img.shields.io/badge/lint-ruff,%20mypy-brightgreen?style=flat-square)
![License](https://img.shields.io/badge/license-Apache--2.0-yellow?style=flat-square)

[Merge Request](https://github.com/csgroup-oss/mlflow-sharinghub/pulls) **·**
[Bug Report](https://github.com/csgroup-oss/mlflow-sharinghub/issues/new?type=Bug) **·**
[Feature Request](https://github.com/csgroup-oss/mlflow-sharinghub/issues/new?type=Feature)

MLflow is a platform to streamline machine learning development, including tracking experiments, packaging code into reproducible runs, and sharing and deploying models.

SharingHub is an AI-focused web portal designed to help you discover, navigate, and analyze your AI-related Git projects hosted on GitLab.

This repository hosts MLflow plugins that integrates it with SharingHub.

## Table of Contents

- [Getting started](#getting-started)
  - [Installation](#installation)
  - [Usage](#usage)
    - [Server configuration](#server-configuration)
    - [Authentication and workspaces](#authentication-and-workspaces)
    - [Migrating from 0.2.0](#migrating-from-020)
    - [Caching and supported features](#caching-and-supported-features)
    - [Container](#container)
- [Deployment](#deployment)
- [Contributing](#contributing)
- [License](#license)

## Getting started

### Installation

Install with pip from local repository:

```bash
pip install .
```

Install with pip from source repository:

```bash
pip install git+https://github.com/csgroup-oss/mlflow-sharinghub.git
# pip install git+https://github.com/csgroup-oss/mlflow-sharinghub.git@<tag>
```

### Usage

SharingHub runs as an **unmodified MLflow 3.18.0 application and workspace
provider plugin**, using the existing MLflow UI. This release implements one
GitLab instance; GitHub is reserved for a future provider.

#### Server configuration

```bash
cp env.template .env
mkdir -p data
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configure either GitLab OpenID Connect (`GITLAB_URL` and both OAuth client
credentials) or `SHARINGHUB_URL` for browser login. When `SHARINGHUB_URL` is
configured, SharingHub handles authentication and project membership, even if
`GITLAB_URL` is also configured for browser login. Otherwise GitLab handles
authentication and project membership, which requires the exact `GITLAB_TOPIC`.
Generate a random
`MLFLOW_FLASK_SERVER_SECRET_KEY` of at least 32 characters. Keep it identical
across workers and restarts. Protect `.env`, the SQL database, and the server-side
session directory; share that directory across workers (or use sticky sessions)
and do not commit it.
Plugin settings are loaded and validated from the environment using Pydantic
Settings; the server does not automatically read `.env`. Use `uv run --env-file`
as shown below or export the variables before starting MLflow.
Plugin-owned settings use the `MLFLOW_SHARINGHUB_` prefix, GitLab provider
settings use `GITLAB_`, and SharingHub provider settings use `SHARINGHUB_`.
`MLFLOW_WORKSPACE_STORE_URI` retains its native MLflow name.

Start the native server directly (no SharingHub launcher is required):

```bash
uv run --env-file .env mlflow server \
  --app-name sharinghub \
  --enable-workspaces \
  --backend-store-uri sqlite:///data/mlflow.db \
  --workspace-store-uri sharinghub:sqlite:///data/mlflow.db \
  --artifacts-destination ./data/mlartifacts
```

Alternatively, run `make run`. Keep the tracking and workspace SQL database URIs
identical. `sharinghub:` selects the combined workspace/policy provider, followed
by the normal SQL URI. Back up the SQL database, session directory, and artifact
destination. MLflow's native authentication extension is not enabled; all
identity and project authorization are handled by this plugin.

Use HTTPS in production for both MLflow and GitLab, and configure native MLflow
allowed hosts/CORS origins for your deployment. Plain HTTP GitLab URLs are
accepted only on loopback for local testing. Put request/rate limits at the
reverse proxy to protect the provider quota from abusive authentication attempts.
Do not expose a second, unprotected MLflow app against the same databases.

The following settings are required and checked at application startup:

```dotenv
MLFLOW_ENABLE_WORKSPACES=true
MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH=true
MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false
MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS=false
MLFLOW_SQL_TRACE_ROLLUPS_ENABLED=false
```

#### Authentication and workspaces

Browser users authenticate through GitLab OpenID Connect or the SharingHub login
flow. GitLab credentials are kept in a server-side session and the browser holds
only the session cookie. SharingHub's session cookie is also supported directly.
API clients can use `Authorization: Bearer <token>`; in GitLab mode the token
must have API-read access (`read_api` or `api`). When using the SharingHub
provider, the Bearer token and GitLab OAuth session token are sent upstream as
`X-Gitlab-Token`. The legacy `X-Gitlab-Token` header is accepted explicitly as
well. Deploy tokens and `CI_JOB_TOKEN` are not supported for GitLab membership.

If `SHARINGHUB_AUTH_DEFAULT_TOKEN=true`, unauthenticated requests are checked
against SharingHub's configured default identity; enable this only when that
behavior is intentional. Otherwise empty, expired, or invalid credentials are
rejected, including for public projects. Tokens are never placed in URLs or
tracked parameters. The plugin removes authentication credentials before
forwarding requests to MLflow handlers or model gateways.

```bash
export MLFLOW_TRACKING_URI=https://mlflow.example.com
# Set MLFLOW_TRACKING_TOKEN through your secret manager or shell environment.
```

```python
import mlflow

mlflow.set_workspace("project-113")
mlflow.set_experiment("training")
with mlflow.start_run():
    mlflow.log_metric("accuracy", 0.95)
```

Use canonical numeric project IDs, not project paths: `<prefix>-<project-id>`.
The prefix defaults to `project-` and is configurable with
`MLFLOW_SHARINGHUB_WORKSPACE_PREFIX`. Names with leading-zero IDs, other prefixes, and
the native default workspace are rejected. Select a workspace explicitly for
data APIs. `set_workspace()` itself is local: the **first subsequent server
request** provisions a missing workspace, and only for Developer+ members.
Explicit native workspace creation is also supported through the SDK/API.
New workspaces receive the description `<project-name> (<project-path>)` from
the current project metadata unless a description is provided during explicit
creation through the SDK/API or UI. Provided descriptions, including empty
strings, are preserved. Maintainers can change it afterward; existing workspace
descriptions are not refreshed.
Listing shows only already provisioned workspaces that the current token can
access; it does not enumerate GitLab projects or provision them.
Every eligible GitLab project must have the configured topic (exact,
case-sensitive match). Projects without it are treated as unavailable, including
previously provisioned workspaces. All workers must use the same topic.

| Effective GitLab project role | Read existing data | Create/update/delete resources | Provision workspace | Edit workspace settings / delete workspace |
| --- | --- | --- | --- | --- |
| No membership / below Guest | No | No | No | No |
| Guest through below Developer | Yes | No | No | No |
| Developer through below Maintainer | Yes | Yes | Yes | No |
| Maintainer / Owner | Yes | Yes | Yes | Yes |

Inherited group/project permissions count; public visibility alone does not.
Native UI actions remain subject to these server checks. Project-level workspace
management is available through the native SDK/API; native server-admin-only UI
controls are not elevated or replaced. Workspace deletion defaults to `RESTRICT`;
Maintainers can explicitly request `CASCADE`. `SET_DEFAULT` is forbidden.
Deleting a workspace never deletes the GitLab project and does not promise to
purge external artifact bytes. A later Developer request can recreate it.
Per-workspace artifact and trace archival storage roots are operator-managed;
project users cannot override them to point at another project's storage.

Maintainers and Owners can manage provisioned workspaces from the server-hosted
`/manage` page. On the Workspaces home page, a **Manage workspaces** button
appears, and redirect to a page that lists only the workspaces they can manage. Deletion uses
`RESTRICT` by default; `CASCADE` requires an additional confirmation. The
workspace API remains the authority for project-level permission checks.

#### Migrating from 0.2.0

The CLI migrates legacy experiment and registered-model `project` tags (GitLab
paths) to native `project-<numeric-id>` workspaces. Install the CLI extra:

```bash
pip install '.[cli]'
```

Stop **all** MLflow servers and other writers, and back up the database and
artifacts before upgrading. Keep them stopped throughout both steps:

```bash
mlflow db upgrade 'sqlite:///data/mlflow.db'

# GITLAB_TOKEN can be supplied through your secret manager/environment.
# If unset, the CLI prompts for it without echoing.
mlflow-sharinghub migrate \
  --database-uri 'sqlite:///data/mlflow.db' \
  --gitlab-url 'https://gitlab.example.com' \
  --legacy-artifacts-destination 's3://my-bucket'

# Review the preview, then repeat with --apply to commit.
mlflow-sharinghub migrate \
  --database-uri 'sqlite:///data/mlflow.db' \
  --gitlab-url 'https://gitlab.example.com' \
  --legacy-artifacts-destination 's3://my-bucket' \
  --apply
```

Use the same SQL database for tracking, registry, and workspaces. The command
requires an already upgraded schema and never performs the schema upgrade.
`GITLAB_URL` can replace `--gitlab-url`; `--access-token` is also accepted, but
the environment or hidden prompt avoids exposing tokens in shell history and
process arguments. The token needs `read_api` or `api` access to the projects
being migrated, including private projects.

Preview is the default and does not change database contents. Applying creates
missing workspaces, moves tagged experiments (including deleted experiments)
and registered models, and removes only their legacy project tag. Newly created
workspace descriptions use the current GitLab project name and full path;
existing workspace descriptions are preserved. Runs and experiment-linked data
follow their experiment; model versions, version tags,
other model tags, and aliases follow their registered model. Existing IDs,
timestamps are preserved. When moving a resource from the default workspace,
the migration strips an exact trailing ` (<project-id>)` matching its resolved
GitLab project ID (for example `Training (113)` becomes `Training`). Other names
and already-migrated resources are unchanged. Preview shows renames; empty names
or destination name collisions abort the transaction. Model versions, tags, and
aliases follow the renamed registered model.

##### Historical artifact compatibility

This is a **database-only migration**: it never reads, lists, copies, or deletes
artifact objects. `--legacy-artifacts-destination` is the **original** S3
destination used by the old server, including any bucket prefix. It is required
on apply when selected resources have legacy proxied (`mlflow-artifacts:`)
metadata; preview reports missing mappings without changing anything.

With workspaces enabled, MLflow resolves proxied artifacts under
`workspaces/<workspace>/`. To keep old files accessible without moving them, the
migration rewrites existing run URIs, logged-model artifact locations,
registered-model version source/storage locations, and known trace artifact URI
tags to direct S3 URIs. Experiment roots switch to native workspace-prefixed
proxy URIs so **future runs, models, and traces in those same experiments** use
the native layout. For example:

```text
Original destination: s3://my-bucket/old-prefix
Existing run:         s3://my-bucket/old-prefix/1/<old-run>/artifacts
Experiment root:      mlflow-artifacts:/workspaces/project-113/1
Future run:           mlflow-artifacts:/workspaces/project-113/1/<new-run>/artifacts
```

New experiments continue using MLflow's native workspace configuration. Existing
direct artifact locations and correctly workspace-prefixed resource URIs are
preserved. Supported `runs:/` and fixed-version/alias `models:/` references are
retained after validating their dependencies. Arbitrary URIs embedded in tags,
JSON, or artifact files are not rewritten. Unsupported/ambiguous mappings,
conflicting custom workspace roots, and URIs exceeding database column lengths
abort the transaction instead of guessing or truncating values.

For a database already migrated without artifact compatibility, opt in to repair:

```bash
mlflow-sharinghub migrate \
  --database-uri 'sqlite:///data/mlflow.db' \
  --gitlab-url 'https://gitlab.example.com' \
  --legacy-artifacts-destination 's3://my-bucket' \
  --repair-artifact-uris
# Review, then repeat with --apply.
```

Repair also considers untagged resources in canonical project workspaces and
revalidates GitLab access using their numeric project IDs. It leaves untagged
default-workspace resources alone. Repeating the conversion is idempotent.

**Storage assumption:** historical objects must still exist at their original
paths. SQL metadata alone cannot distinguish files left at the old location
from files already moved by another tool, or unscoped URIs written after an
earlier workspace-only migration. Review repair candidates carefully. Existing
copies are not cleaned up. Once new native-layout artifacts have been written,
rollback requires considering both layouts, not just restoring old URIs.

The server needs S3 credentials and the `s3` package extra to list/sign historical
artifacts (`pip install '.[cli,s3]'` for a combined installation). Browser
downloads/previews use native presigned URLs, including with
`--artifacts-presigned-only`; the S3 endpoint must be browser-reachable and allow
the necessary CORS requests. Python clients accessing historical direct S3
locations may need their own S3 credentials. Metadata conversion does not fix
endpoint, CORS, or missing-object problems; verify a historical preview/download
and a new run before completing the cutover.

Untagged resources are reported and left unchanged; resources still in the
native default workspace will not be accessible through the new provider.
Inaccessible or missing projects (GitLab HTTP 403/404) produce a warning and are
skipped; their resources and legacy tags remain unchanged for a later retry.
Moved projects (HTTP 301) are resolved through their new location within the
configured GitLab projects API. Redirect loops and redirects outside that API
are rejected.
Invalid credentials, rate limits, other GitLab failures, invalid tags, destination
name collisions, and resources already assigned to a different project workspace
abort the migration.
All migration writes commit in one transaction or roll back together. The
preceding `mlflow db upgrade` is separate and is not rolled back by this command.
Rerunning is safe: resources whose legacy tag has been removed are left alone.

For customized deployments, use `--project-tag` (or `PROJECT_TAG`) and
`--workspace-prefix` (or `MLFLOW_SHARINGHUB_WORKSPACE_PREFIX`); the prefix must
match the new server configuration. Configure the new server's required GitLab
topic on the projects before restarting: migration resolves identity but does not
change GitLab topics or project permissions.

#### Caching and supported features

`MLFLOW_SHARINGHUB_CACHE_TTL` defaults to 10 seconds, with a maximum of 30 seconds; set
it to `0` to disable successful-result caching. Revocation/demotion or removal
of a project topic can take up to that interval to affect **new** requests;
already running requests are not cancelled. Identity and membership caches are
credential-specific and distinguish SharingHub token and cookie authentication.
Provider requests do not reuse cookies from other requests. Raw GitLab
tokens are never persisted: only keyed digests, numeric IDs/access levels, and
expiry timestamps are cached in SQL. Different token scopes cannot borrow
another token's local permissions; demoted readers cannot retain creator grants.

SQL-backed refresh leases coordinate GitLab requests, and instance-wide
cooldowns coordinate GitLab and SharingHub requests across workers.
Provider quota exhaustion returns HTTP 429 with `Retry-After`, including across
workers; a concurrent GitLab refresh can also return a short retry response.
Expired grants are never reused after upstream failures. HTTP timeouts are
bounded by `MLFLOW_SHARINGHUB_HTTP_TIMEOUT` (default 10 seconds, maximum 60 per HTTP
operation). Provider credentials are never persisted: only keyed digests,
numeric identities/access levels, and expiry timestamps are cached in SQL.
Provider errors are explicit, not empty successful workspace lists.

Core tracking, registry, artifacts, traces, datasets/prompts, client-side
evaluation logging, historical result viewing, and direct user-authenticated
gateway requests retain native handlers and their deployment prerequisites.
**Assistant and native server-side jobs are deferred and rejected**. This includes
job APIs, server-triggered evaluation/scorer execution, online scoring,
server-side prompt optimization, automated/scheduled issue detection, and
job-backed SQL trace rollups. Their native UI controls may remain visible and
will return an explicit unsupported-feature error. Client-side training and
evaluation, including GitLab CI logging with a supported access token, still work.

#### Container

Release images are published as `ghcr.io/csgroup-oss/mlflow-sharinghub:<version>`.
GitHub package visibility controls whether the image can be pulled anonymously.

`make docker-build` builds the image; `make docker-run` reads `.env` and mounts
`./data` at `/data`. Ensure this directory is writable by container UID 1000.
The image includes no authentication configuration file. Supply provider
settings and the generated Flask secret at runtime, never during image build.
Persist `/data` and terminate TLS at a properly configured reverse proxy.

## Deployment

For Kubernetes deployments, Helm configuration, secrets, storage, and ingress or
Gateway API setup, see the [MLflow SharingHub Helm chart documentation](./deploy/helm/mlflow-sharinghub/README.md).

## Contributing

If you want to contribute to this project please check our [Contributing Guidelines](CONTRIBUTING.md).

Everyone contributing to this project is expected to treat other people with respect,
and more generally to follow the guidelines articulated by our [Code of Conduct](./CODE_OF_CONDUCT.md).

## License

Copyright &copy; 2026, CS GROUP

MLflow SharingHub is licensed under the license **Apache-2.0**. A copy of this license is provided in the [LICENSE](./LICENSE) file.
