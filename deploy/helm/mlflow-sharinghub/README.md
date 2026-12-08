# MLflow SharingHub Helm chart

This chart deploys the MLflow SharingHub server to Kubernetes. It includes
optional PostgreSQL support and can expose the service through Kubernetes
Ingress or Gateway API.

## Prerequisites

- Kubernetes and Helm 3.
- A Kubernetes namespace for the release.
- A Kubernetes Secret containing the application `secret-key` before deploying.
- For Gateway API, the Gateway API CRDs and a compatible Gateway implementation.
  The ListenerSet option additionally requires the ListenerSet CRD.

## Install or upgrade

Create the required secrets and a values file, then install from the repository
root:

```bash
helm upgrade --install mlflow-sharinghub deploy/helm/mlflow-sharinghub \
  --namespace sharinghub \
  --create-namespace \
  --values deploy/helm/values.<platform>.yaml
```

Set `image.repository`, `image.tag`, and `imagePullSecrets` in your values file
when using a private registry. The image must contain the MLflow SharingHub
workspace provider; by default the chart uses its `appVersion` as the image
tag. Do not commit credentials or secret values to that file.

## Application and integration settings

The chart requires a stable Flask secret key of at least 32 characters. By
default, it reads key `secret-key`
from a Secret named after the Helm release's full name (for the release above,
`mlflow-sharinghub`). Create it before installing:

```bash
kubectl create secret generic mlflow-sharinghub \
  --namespace sharinghub \
  --from-literal=secret-key='<random-secret-key>'
```

Generate a random key with `python -c "import secrets; print(secrets.token_urlsafe(48))"`
and keep it private and unchanged across workers and restarts.
To use a different Secret for the application key, set
`mlflowSharinghub.existingSecret`. It can also contain `backend-store-uri` if
you configure `mlflowSharinghub.backendStoreUriSecret: true`.

Configure one provider for project permissions:

### GitLab

Create an OpenID Connect application in GitLab. Add the deployed MLflow URL's
`/auth/authorize` endpoint as a callback URL. The chart reads `client-id` and
`client-secret` from a Secret named `<release-fullname>-gitlab` by default:

```bash
kubectl create secret generic mlflow-sharinghub-gitlab \
  --namespace sharinghub \
  --from-literal=client-id='<gitlab-app-client-id>' \
  --from-literal=client-secret='<gitlab-app-client-secret>'
```

Configure the provider and the required project topic:

```yaml
mlflowSharinghub:
  gitlabUrl: https://gitlab.example.com
  gitlabMandatoryTopics: sharinghub:aimodel
```

If the GitLab application secret is managed under a different name, set
`mlflowSharinghub.gitlabOauthExistingSecret` for both `client-id` and
`client-secret`. If GitLab is used for project membership but SharingHub
provides browser login, set `mlflowSharinghub.gitlabOauthEnabled: false` to
omit GitLab OAuth credentials.

### SharingHub

Configure the SharingHub URL and STAC collection:

```yaml
mlflowSharinghub:
  sharinghubUrl: https://sharinghub.example.com
  sharinghubStacCollection: ai-model
  sharinghubAuthDefaultToken: false
```

When using SharingHub browser authentication, configure SharingHub to set its
session cookie for the parent domain shared with this MLflow deployment.
Enable `sharinghubAuthDefaultToken` only when the configured default identity
is intentionally allowed for unauthenticated requests.

### Workspace and session configuration

The chart enables MLflow workspaces and configures the `sharinghub:` workspace
provider against the same SQL database as the tracking backend. The following
values control application settings:

| Value | Default | Description |
| --- | --- | --- |
| `mlflowSharinghub.loginAutoRedirect` | `false` | Redirect after login. |
| `mlflowSharinghub.sessionDir` | `<persistence.mountPath>/sessions` | Private server-side session directory. |
| `mlflowSharinghub.sessionCookieSecure` | `true` | Require HTTPS for the session cookie. |
| `mlflowSharinghub.workspacePrefix` | `project-` | Workspace name prefix. |
| `mlflowSharinghub.cacheTtl` | `10` | Successful authorization cache TTL in seconds, from 0 to 30. |
| `mlflowSharinghub.httpTimeout` | `10` | Provider HTTP timeout in seconds, greater than 0 and at most 60. |
| `mlflowSharinghub.sharinghubSessionCookie` | `sharinghub-session` | SharingHub session cookie name. |

The session directory must be writable by the application user and accessible
only to its owner. By default it is on the persistent volume; if persistence is
disabled, it is ephemeral. For multiple replicas, use a shared session directory
or sticky sessions, and a suitable shared SQL backend and artifact store.
Additional Kubernetes environment variable entries can be supplied as a list in
`extraEnv`; avoid duplicating chart-managed variables.

## Backend and artifact storage

The chart enables persistent storage by default, mounted at `/data`. Configure
the PVC size or storage class with `persistence.size` and
`persistence.storageClassName`. The default SQLite backend, local artifacts,
and sessions are stored on this volume. The default pod `fsGroup` is `1000`
to allow the image's UID 1000 to write to the volume.

### PostgreSQL backend

The optional embedded database is a single PostgreSQL instance using the
official PostgreSQL image. To enable it, first
create a Secret containing a URL-safe password:

```bash
kubectl create secret generic mlflow-sharinghub-database \
  --namespace sharinghub \
  --from-literal=password='<url-safe-password>'
```

```yaml
database:
  enabled: true
  auth:
    existingSecret: mlflow-sharinghub-database
```

Alternatively set `database.auth.password` explicitly; the chart creates a
Secret. Do not set both password and existingSecret or commit passwords to a
values file. `database.auth.passwordKey` selects the Secret key (default
`password`). `database.auth.username` and `database.auth.database` default to
`mlflow`; the official image creates the configured user as a PostgreSQL
superuser. Both must use URL-safe letters, digits, underscores, dots or
hyphens, beginning with a letter, digit or underscore.

The embedded database defaults to an 8Gi persistent volume, retained on Helm
uninstall. Configure `database.persistence.size`, `storageClass`, `accessModes`,
and `annotations`, or use `database.persistence.existingClaim`. Set
`database.persistence.enabled: false` only for disposable databases: data is
lost when the pod is removed. The image defaults to `postgres:17.9-bookworm`;
the pod runs as UID/GID 999, so replacement images and volumes must be
compatible. Do not change PostgreSQL major versions on an existing data
directory without a PostgreSQL upgrade or dump/restore.

Both the PostgreSQL container and application read the same Secret. The
password must consist only of URL-unreserved ASCII characters (letters,
digits, `.`, `_`, `~`, `-`); Kubernetes cannot URL-encode an existing Secret
when constructing the URI. Changing the Secret alone does not change the
password in an initialized PostgreSQL database: change the PostgreSQL role
password and coordinate Secret updates and pod restarts.

For an existing database, put the connection URI in the application Secret
under `backend-store-uri`, keep `database.enabled: false`, and set:

```yaml
mlflowSharinghub:
  backendStoreUriSecret: true
```

The URI Secret is selected by `mlflowSharinghub.existingSecret`; if unset, the
chart uses the release's full name. A non-secret URI may instead be set with
`mlflowSharinghub.backendStoreUri`. Both tracking and workspace providers use
the selected URI. Use a percent-encoded URI in a Secret for credentials
containing URL-special characters.

#### Migrating from the Bitnami dependency

Chart 2.x removes the Bitnami dependency and its `postgresql.*` settings.
Enabled legacy values are rejected, including values inherited by
`helm upgrade --reuse-values`. Replace them with `database.*` values and use
a fresh values file (or `--reset-values` for subsequent upgrades). Do not
upgrade the old release in place before migrating its data. For example, migrate
`postgresql.auth.username`, `database`, `existingSecret`, and
`secretKeys.userPasswordKey` to `database.auth.username`, `database`,
`existingSecret`, and `passwordKey`, respectively. Configure storage under
`database.persistence.*`; Bitnami `primary.*`, replication, admin-password,
and other dependency-specific settings have no direct equivalent. The new
Secret needs only the configured user password.

**Do not attach the Bitnami data PVC to the new StatefulSet.** PostgreSQL
versions, data layouts, permissions, and resource names can differ. The
following side-by-side procedure requires downtime and fresh storage:

1. Back up the existing database and identify the current PostgreSQL major
   version, database name, user, credentials, PVCs, and chart values. Ensure
   the new PostgreSQL version supports restoring a dump from the source
   version; use an appropriately new `pg_dump` client. Preserve the old PVC
   and release for rollback and verify your backups.
2. Stop all writers, including the old MLflow Deployment and other clients.
   Produce a custom-format dump using a client that can reach the old service,
   for example `pg_dump -Fc --no-owner --no-acl -h <old-host> -U <old-user>
   -d <old-database> -f mlflow.dump`. Supply credentials securely. Preserve
   any additional roles, databases, extensions, or grants separately if
   needed; a database dump does not include global roles.
3. Install the new chart under a different release name with `replicaCount: 0`,
   `autoscaling.enabled: false`, `ingress.enabled: false`,
   `httproute.enabled: false`, `listenerset.enabled: false`,
   `database.enabled: true`, new database credentials, and a new database PVC.
   Remove any name overrides that would collide with the old release. Preserve
   the application settings and explicitly select the existing application,
   GitLab, and S3 Secrets where applicable: their default names depend on the
   release name. Wait for the new database pod to become ready.
   This keeps the old database available without colliding with its resources
   or routing.
4. Restore the dump into the new, initially empty database using
   `pg_restore --exit-on-error --no-owner --no-acl` as the configured new
   database user. For example, stream `mlflow.dump` to the new pod:

   ```bash
   kubectl exec -i -n sharinghub <new-database-pod> -- sh -c \
     'export PGPASSWORD="$POSTGRES_PASSWORD"; pg_restore --exit-on-error --no-owner --no-acl -h localhost -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
     < mlflow.dump
   ```

   Install required extensions and recreate any separately preserved roles or
   grants as needed. Verify restored data and ownership before enabling the
   new application and switching routing. If artifacts or other required
   files are on the old application's PVC, copy them to the new application's
   storage while writers are stopped, preserving paths and permissions, or
   explicitly arrange safe reuse of that PVC. This database restore does not
   move artifact files. Keep all other writers stopped until cutover.
5. Enable the new application and routing, then validate tracking and
   workspaces. Retain the old release and PVC until the migration is verified.
   For rollback, stop new writers, restore old routing and restart the old
   application; any writes made after cutover must be reconciled separately.
   Do not delete the old PVC until it is no longer needed.

The new chart's managed PVC has a keep policy by default; changing that
annotation or deleting the claim manually can remove data. Existing claims
follow their own retention policies.

### S3 artifact storage

Create an S3 bucket and a Secret containing `access-key-id` and
`secret-access-key`. By default, the chart expects the Secret to be named
`<release-fullname>-s3`:

```bash
kubectl create secret generic mlflow-sharinghub-s3 \
  --namespace sharinghub \
  --from-literal=access-key-id='<access-key>' \
  --from-literal=secret-access-key='<secret-key>'
```

Set `mlflowSharinghub.artifactsPresignedOnly: true` to pass
`--artifacts-presigned-only` to MLflow. It defaults to `false`. Enable it only
with storage that supports presigned transfers; browsers must be able to reach
the storage endpoint with the necessary CORS permissions.

Configure the artifact destination, endpoint, and credentials:

```yaml
mlflowSharinghub:
  artifactsDestination: s3://<bucket>

s3:
  enabled: true
  endpointUrl: https://<s3-endpoint>
```

Set `s3.existingSecret` to use a Secret with a different name.

## Exposing the service

Choose either Ingress or HTTPRoute; the chart rejects configurations that
enable both. The service listens on port `5000`. MLflow's security middleware
restricts Host headers by default; configure the external hostname and any
required browser origins explicitly:

```yaml
mlflowSharinghub:
  allowedHosts: mlflow.example.com
  corsAllowedOrigins: https://mlflow.example.com
```

Both settings accept comma-separated lists. Add other trusted hostnames or
origins if needed, and avoid using `*`. If the service is accessed using a
non-default port, include the port in the relevant Host header and origin.

### Kubernetes Ingress

Ingress is enabled by default. Configure the hostname, ingress class, TLS
Secret, and any controller-specific annotations:

```yaml
ingress:
  enabled: true
  className: nginx
  hosts:
    - host: mlflow.example.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: mlflow-tls
      hosts:
        - mlflow.example.com
```

### Gateway API HTTPRoute

To attach to an existing Gateway, disable Ingress and provide an HTTPRoute
parent reference:

```yaml
ingress:
  enabled: false

httproute:
  enabled: true
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: envoy
      namespace: envoy-gateway-system
      sectionName: https
  hostnames:
    - mlflow.example.com
```

The default rule matches all paths under `/`. To serve MLflow beneath
`/mlflow`, use a prefix match and rewrite the backend path while setting the
script name:

```yaml
ingress:
  enabled: false

httproute:
  enabled: true
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: envoy
      namespace: envoy-gateway-system
      sectionName: https
  hostnames:
    - mlflow.example.com
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /mlflow
      filters:
        - type: URLRewrite
          urlRewrite:
            path:
              type: ReplacePrefixMatch
              replacePrefixMatch: /
        - type: RequestHeaderModifier
          requestHeaderModifier:
            set:
              - name: X-Script-Name
                value: /mlflow
```

To create a ListenerSet with this chart, enable `listenerset` and configure its
parent Gateway, hostname, and TLS Secret. The chart attaches the HTTPRoute to
the ListenerSet's HTTPS listener automatically. Gateway API v1.5 or later and
a controller that supports ListenerSets are required. The parent Gateway must
allow ListenerSets from this release's namespace via `spec.allowedListeners`;
the default is to deny them. For the cross-namespace example below, configure
the Gateway with `namespaces.from: All` or a suitable namespace `Selector`.
See the [Gateway API ListenerSet documentation](https://gateway-api.sigs.k8s.io/reference/api-types/listenerset/)
for details.

```yaml
ingress:
  enabled: false

httproute:
  enabled: true
  hostnames:
    - mlflow.example.com

listenerset:
  enabled: true
  parentRef:
    name: envoy
    namespace: envoy-gateway-system
  hostname: mlflow.example.com
  tls:
    secretName: mlflow-tls
  httpRedirect:
    enabled: true
```

`listenerset.httpRedirect.enabled` adds an HTTP listener and an HTTPRoute that
redirects to HTTPS. For an existing ListenerSet, set `httproute.parentRefs` to
that ListenerSet instead of enabling a second one.
