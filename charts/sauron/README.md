# SAURON Helm Chart

Deploy [SAURON](https://github.com/mulkeym/sauron) (API + Admin UI + native MCP) to Kubernetes / Run:ai.

This chart is designed for **self-hosted, air-gapped** clusters that pull images from **on-prem Harbor**.

**On a Rancher cluster (RKE2 or K3s), follow [the step-by-step guide](../../docs/rancher.md)** with [`values-rancher.yaml`](values-rancher.yaml).

## Chart location (for “Helm repo URL”)

If your platform asks for a **Helm / help repo URL**, point it at this GitHub repository and chart path:

| Field | Value |
|-------|--------|
| Repo URL | `https://github.com/mulkeym/sauron.git` |
| Chart path | `charts/sauron` |
| Branch | `master` (or your release branch) |

CLI install from Git (once the chart is on the remote):

```bash
helm upgrade --install sauron oci://...   # if you also publish OCI charts to Harbor
# or clone and install locally:
git clone https://github.com/mulkeym/sauron.git
helm upgrade --install sauron ./sauron/charts/sauron \
  -n sauron --create-namespace \
  -f ./sauron/charts/sauron/values-airgapped.yaml
```

## What gets deployed

| Component | Port | Description |
|-----------|------|-------------|
| **api** | 8080 | FastAPI REST API, Admin UI (`/admin`), and native MCP (`/mcp`) |

One container serves all interfaces and mounts one PVC at `/app/data`. This keeps SQLite / LanceDB / DuckDB consistent without requiring ReadWriteMany storage.

Deployment strategy is `Recreate` so the RWO volume is never attached to two pods.

## Container image (GitHub builds this for you)

On every push to `master`/`main` and every `v*` tag, GitHub Actions builds the
Dockerfile and publishes to **GitHub Container Registry**:

| Tag | When |
|-----|------|
| `ghcr.io/mulkeym/sauron:latest` | Default branch |
| `ghcr.io/mulkeym/sauron:sha-<short>` | Every published build |
| `ghcr.io/mulkeym/sauron:1.2.3` | Git tag `v1.2.3` |

```bash
docker pull ghcr.io/mulkeym/sauron:latest
```

If the package is private, log in with a PAT that has `read:packages`:

```bash
echo $GITHUB_TOKEN | docker login ghcr.io -u YOUR_GITHUB_USER --password-stdin
```

Chart defaults already point at GHCR (`image.registry=ghcr.io`, `image.repository=mulkeym/sauron`).

## Air-gapped prerequisites

1. **Get the image into Harbor** (pull from GHCR on a connected host, then push):

   ```bash
   docker pull ghcr.io/mulkeym/sauron:latest
   docker tag ghcr.io/mulkeym/sauron:latest harbor.example.local/library/sauron:1.0.0
   docker push harbor.example.local/library/sauron:1.0.0
   ```

   Or build from source if GHCR is unreachable:

   ```bash
   docker build -t harbor.example.local/library/sauron:1.0.0 .
   docker push harbor.example.local/library/sauron:1.0.0
   ```

   The Dockerfile already prefetches PDF/OCR models and all `tiktoken`
   vocabularies, verifies that they reload with network access blocked, and
   sets `HF_HUB_OFFLINE=1` for offline runtime.
   It also installs **CPU-only** PyTorch (no `nvidia-*` CUDA wheels). If the build host
   cannot reach `download.pytorch.org`, mirror the CPU wheel index and pass
   `--build-arg TORCH_CPU_INDEX=https://your-mirror/.../whl/cpu`.

   **MITM / private root CAs:** drop the TLS-inspection CA PEM at
   `certs/Trusted_Root_CAs.pem` before `docker build` (optional). The image merges
   it into the system trust store and points Python/requests/curl/pip at that
   store — required when outbound HTTPS is re-signed by a corporate proxy.
   See `certs/README.md`.

2. **Mirror base layers** into Harbor if builders cannot reach Docker Hub (`cgr.dev/chainguard/wolfi-base`; override with the `WOLFI_IMAGE` build arg).

3. **LLM endpoint** reachable from the cluster (vLLM or any OpenAI-compatible API). SAURON does not ship the LLM.

4. **StorageClass** available for the PVC (default `ReadWriteOnce`, 50–100Gi recommended).

## Install

### Minimal (dev)

```bash
helm upgrade --install sauron ./charts/sauron \
  -n sauron --create-namespace \
  --set image.registry=harbor.example.local \
  --set image.repository=library/sauron \
  --set image.tag=1.0.0 \
  --set config.vllmBaseUrl=http://vllm:8000/v1 \
  --set secrets.adminPassword='<a strong password for the emergency account>'
```

### Air-gapped production-style

1. Copy `values-airgapped.yaml` and fill Harbor host, image tag, vLLM URL, storage class.
2. Prefer an externally managed Secret:

   ```bash
   SAURON_MCP_SHARED_SECRET="$(openssl rand -hex 32)"
   kubectl create namespace sauron
   kubectl -n sauron create secret generic sauron-app-secrets \
     --from-literal=JWT_SECRET_KEY="$(openssl rand -hex 32)" \
     --from-literal=API_KEYS="$(openssl rand -hex 32)" \
     --from-literal=ADMIN_USERNAME=admin \
     --from-literal=ADMIN_PASSWORD='strong-password' \
     --from-literal=MCP_OPENWEBUI_JWT_SECRET="$SAURON_MCP_SHARED_SECRET" \
     --from-literal=VLLM_API_KEY=''

   kubectl -n sauron create secret docker-registry harbor-pull-secret \
     --docker-server=harbor.example.local \
     --docker-username='robot$sauron-pull' \
     --docker-password='...'
   ```

3. Install:

   ```bash
   helm upgrade --install sauron ./charts/sauron \
     -n sauron \
     -f charts/sauron/values-airgapped.yaml \
     --set secrets.existingSecret=sauron-app-secrets \
     --set imagePullSecrets[0].name=harbor-pull-secret \
     --set imagePullSecretsCreate.enabled=false \
     --set image.registry=harbor.example.local \
     --set image.repository=library/sauron \
     --set image.tag=1.0.0
   ```

## Key values

| Path | Purpose |
|------|---------|
| `image.registry` / `repository` / `tag` / `digest` | Harbor image reference |
| `imagePullSecrets` / `imagePullSecretsCreate` | Harbor auth |
| `config.vllmBaseUrl` | OpenAI-compatible LLM base URL |
| `config.embeddingMode` | `local` (default, offline) or `api` |
| `config.mcpEnabled` / `mcpPath` / `mcpStatelessHttp` | Native MCP mount configuration |
| `config.proxyNetwork` | Network from which the cluster's entry point connects, such as `10.42.0.0/16`. Needed to tell visitors apart |
| `trustedCertificates.configMap` | ConfigMap with the certificates of your own authority (`ca.crt`) |
| `persistence.*` | PVC for LanceDB + SQLite + DuckDB. `persistence.keep` (on) leaves it when the chart is uninstalled |
| `secrets.*` / `secrets.existingSecret` | JWT, API keys, password of the emergency account, OpenWebUI identity secret |
| `api.enabled` / `config.mcpEnabled` | Toggle the API container or its mounted MCP endpoint |
| `ingress.*` | Optional external access |

See `values.yaml` for the full schema and `values-airgapped.yaml` for a Harbor-oriented example.

## Access

```bash
# Admin UI
kubectl port-forward -n sauron svc/sauron-api 8080:8080
# open http://localhost:8080/admin

# HTTP readiness (same public sign-in page as the chart's default probes)
kubectl exec -n sauron deploy/sauron -c api -- python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/admin/login')"
```

`/api/health` also remains available with an `X-API-Key` header. Update custom
HTTP probes that still call it anonymously. API keys are empty by default;
configure a unique bootstrap key or create application keys after admin login.

## Signing in

Without `secrets.adminPassword`, a new installation makes a password for the emergency account `admin` and writes it to its log once:

```bash
kubectl logs -n sauron deploy/sauron -c api | grep "new installation"
```

To have people sign in with their company account, set it up in the control panel, or with variables: `SSO_CLIENT_SECRET` in `secrets.extra` or your own Secret, the others in `config.extraEnv`. See [single sign-on](../../docs/single-sign-on.md#set-it-up-with-variables).

```yaml
config:
  extraEnv:
    SSO_ON: "true"
    SSO_ADDRESS: https://login.example.org/realms/company
    SSO_CLIENT_ID: sauron
    SSO_NAME: Keycloak
    SSO_GROUPS: '{"/network": ["network"]}'
    SSO_PANEL_GROUPS: '["/sauron-admins"]'
    CONTROL_PANEL_ADDRESS: https://sauron.example.org
```

## Run:ai notes

- SAURON itself does **not** require GPUs when `embeddingMode=local` (CPU embeddings). GPU nodes are for your **vLLM / inference** workloads, which you point at via `config.vllmBaseUrl`.
- Give the API container enough memory (2–16Gi) if using local embeddings.
- Use your platform’s project/namespace isolation as usual; this chart only needs a namespace, a PVC, and pull access to Harbor.
- Route `/mcp` through the same service/port as `/api`; no second container or path backend is required.

## OpenWebUI native MCP

Use OpenWebUI 0.9.6 or newer. Configure the OpenWebUI deployment with:

```bash
kubectl -n <openwebui-namespace> create secret generic openwebui-mcp-identity \
  --from-literal=shared-secret="$SAURON_MCP_SHARED_SECRET"
```

In production, source the same value from your enterprise secret manager rather
than carrying it between namespaces manually.

```yaml
env:
  - name: ENABLE_FORWARD_USER_INFO_HEADERS
    value: "true"
  - name: FORWARD_USER_INFO_HEADER_JWT_SECRET
    valueFrom:
      secretKeyRef:
        name: openwebui-mcp-identity
        key: shared-secret
  - name: WEBUI_SECRET_KEY
    valueFrom:
      secretKeyRef:
        name: openwebui-secrets
        key: webui-secret-key
```

`FORWARD_USER_INFO_HEADER_JWT_SECRET` must contain exactly the same value as
Sauron's `MCP_OPENWEBUI_JWT_SECRET`. If Sauron uses
`secrets.existingSecret`, that Secret must include the latter key.

In OpenWebUI, create an External Tool with type **MCP (Streamable HTTP)** and
URL `https://<sauron-host>/mcp`. Set Authentication to **None**. Required
custom headers: `X-API-Key`, `X-Sauron-Username` (`{{USER_EMAIL}}`),
`X-Sauron-User-Groups` (`{{USER_GROUPS}}`).

```json
{
  "X-API-Key": "<dedicated-sauron-application-key>",
  "X-Sauron-Username": "{{USER_EMAIL}}",
  "X-Sauron-User-Groups": "{{USER_GROUPS}}"
}
```

OpenWebUI identity is the templated username and groups headers after the
application key validates. Keep the application key exclusive to OpenWebUI
and ensure group names match Sauron document ACLs exactly. See
[`../../docs/MCP_OPENAPI_SETUP.md`](../../docs/MCP_OPENAPI_SETUP.md) for the
complete trust model and verification procedure.

## Packaging (optional Harbor OCI chart)

If your platform prefers an OCI Helm chart in Harbor rather than a Git URL:

```bash
helm package ./charts/sauron
helm push sauron-0.3.0.tgz oci://harbor.example.local/helm-charts
# Install:
helm upgrade --install sauron oci://harbor.example.local/helm-charts/sauron --version 0.3.0
```

## Uninstall

```bash
helm uninstall sauron -n sauron
# The volume with all documents stays, unless you set persistence.keep to false.
# Installing again with the same name uses it again. To delete the documents for good:
# kubectl -n sauron delete pvc -l app.kubernetes.io/instance=sauron
```
