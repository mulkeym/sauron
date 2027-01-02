# Install Sauron on a Rancher cluster

These are step-by-step instructions for an engineer who knows `kubectl` a little and has never installed Sauron. Plan about an hour, plus the time your cluster needs to download the image (2.3 GB).

They were tried on RKE2 1.36 with Traefik, managed by Rancher 2.16, with Helm 4.3, a folder on the node as storage, and the strictest Pod Security level (`restricted`). The parts about Longhorn, NGINX and K3s follow the makers' documentation and weren't tried.

In all examples, replace `sauron.example.org` with your own host name.

## What you need

| | |
|---|---|
| **A cluster** managed by Rancher, RKE2 or K3s | One node with an Intel or AMD processor (x86-64), and there 4 CPU cores, 8 GB of memory and 15 GB of disk space for the image. No graphics card |
| **A volume** of 50 GB | It holds the documents and the search index. Only one copy of Sauron runs at a time, so `ReadWriteOnce` is enough |
| **A model server** | It must speak the OpenAI API (vLLM, for example) and be reachable from the cluster. Sauron doesn't bring a language model. You need its address, the model's name, and a key if it asks for one |
| **A host name** | In DNS, pointing to the cluster's entry point, with a TLS certificate and its private key |
| **Access** | The right to create a namespace in the cluster, and `kubectl`, `helm` and `git` |

You can get a command line with `kubectl` and `helm` from Rancher itself: open the cluster and select **Kubectl Shell** at the top. To work on your own computer, select **Download KubeConfig** there.

## 1. Look at the cluster

```bash
kubectl get nodes -o wide
kubectl get storageclass
kubectl get ingressclass
kubectl get nodes -o jsonpath='{.items[*].spec.podCIDR}{"\n"}'
```

Write down:

- **The storage class.** K3s has `local-path`. RKE2 has none of its own: if the list is empty, do step 2.
- **The ingress class**, usually `traefik`. Older RKE2 clusters have `nginx`.
- **The pods' network.** If a node shows `10.42.0.0/24`, the network of the whole cluster is usually `10.42.0.0/16`.

Then check on one of the nodes that it reaches your model server. It should answer with a list that has the name of your model:

```bash
curl -sS -m 10 https://models.example.org/v1/models
```

If the server asks for a key, an answer such as `401` is fine here. Only "could not resolve", "timed out" or "refused" mean that the way is blocked.

## 2. Storage, if the cluster has none

**The usual way is Longhorn.** In Rancher, open the cluster, then **Cluster Tools**, and install **Longhorn**. Afterwards `kubectl get storageclass` shows `longhorn`.

**For a test on a single node**, a folder on that node will do. The documents then live on this node only. On the node, as root:

```bash
mkdir -p /srv/sauron-data
```

Save this as `storage.yaml`, with the node's name from `kubectl get nodes`, and apply it with `kubectl apply -f storage.yaml`:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: sauron-local
provisioner: kubernetes.io/no-provisioner
reclaimPolicy: Retain
volumeBindingMode: WaitForFirstConsumer
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: sauron-data
spec:
  capacity:
    storage: 50Gi
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: sauron-local
  local:
    path: /srv/sauron-data
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions:
            - key: kubernetes.io/hostname
              operator: In
              values: [my-node]   # <-- the node's name
```

Your storage class is then `sauron-local`.

## 3. Namespace, secrets and certificate

```bash
kubectl create namespace sauron
kubectl label namespace sauron pod-security.kubernetes.io/enforce=restricted

kubectl -n sauron create secret generic sauron-secrets \
  --from-literal=JWT_SECRET_KEY="$(openssl rand -hex 32)"

kubectl -n sauron create secret tls sauron-tls --cert=tls.crt --key=tls.key
```

- `JWT_SECRET_KEY` signs the tokens of programs. Don't leave it out.
- There is no password in this Secret on purpose: Sauron makes one at its first start (step 6).
- `tls.crt` holds the certificate of your host name, followed by those of the authorities in between.

**If the model server's certificate comes from your own authority**, give Sauron that authority's certificate too:

```bash
kubectl -n sauron create configmap company-ca --from-file=ca.crt=company-ca.pem
```

It replaces the public authorities. If Sauron also has to reach public servers, add their certificates to the same file.

## 4. Your values

```bash
git clone https://github.com/mulkeym/sauron.git
cp sauron/charts/sauron/values-rancher.yaml my-values.yaml
```

Change every line in `my-values.yaml` that is marked with `<--`:

| Value | What to enter |
|---|---|
| `image.tag` | A fixed version, such as `sha-1a2b3c4`, from the [list of versions](https://github.com/mulkeym/sauron/pkgs/container/sauron). Not `latest`: nobody can tell later which version that was |
| `persistence.storageClass` | From step 1 or 2 |
| `config.vllmBaseUrl`, `config.vllmModelName` | The model server's address, ending in `/v1`, and the model's name exactly as the server lists it |
| `config.proxyNetwork` | The pods' network from step 1. Sauron needs it to tell visitors apart, for example to slow down only the one who enters wrong passwords |
| `CONTROL_PANEL_ADDRESS`, `ingress` | Your host name, in all three places |
| `LLM_REASONING_ADAPTER` | Keep `vllm_template` if your model thinks before it answers and runs on vLLM or a server that works the same way. Otherwise delete the line. Without it, such a model thinks about every small step: reading takes many times longer, and parts of the knowledge graph can be missing |
| `trustedCertificates.configMap` | Only if you made `company-ca` in step 3 |

Don't write passwords or keys into this file.

**These are starting values.** Whatever somebody saves in Sauron's control panel later counts instead, also after an update.

### With NGINX instead of Traefik

NGINX refuses uploads over 1 MB and ends slow answers, unless you tell it otherwise. Replace `className` and `annotations` under `ingress`:

```yaml
  className: nginx
  annotations:
    nginx.ingress.kubernetes.io/proxy-body-size: "110m"
    nginx.ingress.kubernetes.io/proxy-read-timeout: "1800"
    nginx.ingress.kubernetes.io/proxy-send-timeout: "1800"
    nginx.ingress.kubernetes.io/proxy-buffering: "off"
```

## 5. Install

### On the command line

```bash
helm upgrade --install sauron sauron/charts/sauron -n sauron -f my-values.yaml
kubectl -n sauron rollout status deploy/sauron --timeout=30m
```

The second command waits until Sauron runs. The first time, most of it is the download of the image. The start itself takes about half a minute.

### Or in Rancher

Do steps 1 to 4 first. Rancher needs the namespace, the Secret and the certificate too.

1. Open the cluster, then **Apps → Repositories**, and select **Create**.
2. Enter a name such as `sauron`. As target, choose **Git Repository**. **Git Repo URL** is `https://github.com/mulkeym/sauron.git`, **Git Branch** is `master`. Select **Create** and wait until the repository is active.
3. Open **Apps → Charts**, choose **sauron** and select **Install this version**.
4. Choose the namespace `sauron` and the name `sauron`.
5. Under **Edit YAML**, replace everything with your `my-values.yaml`, and install.

## 6. Check it and sign in

```bash
kubectl -n sauron get pod,pvc,ingress
curl -s -o /dev/null -w '%{http_code}\n' https://sauron.example.org/admin/login
```

The pod should be `1/1 Running`, the volume `Bound`, and the answer `200`.

Sauron wrote the password of the emergency account `admin` to its log, once:

```bash
kubectl -n sauron logs deploy/sauron | grep "new installation"
```

Then, in the browser:

1. Open `https://sauron.example.org/admin/` and sign in as `admin`.
2. Change the password under **Settings → Single sign-on**. The log isn't a safe place for it.
3. Open **Settings → Models**. Enter the model server's key if it has one, and under **Calls at the same time** how many your server handles at once. Select **Test the model**, then save.
4. Create a dataset under **Datasets**, choose the groups that may read it, and upload a small document there. Under **Reading queue** it should be **Finished** after a minute or two, large files later.
5. Ask something about that document in the **Playground**. The answer should name the document as its source.

If all five work, Sauron is installed.

## 7. Let uploads take longer than a minute

Traefik ends every upload after 60 seconds. Over a slow connection, people see "Bad Gateway" with large files. On **RKE2**, somebody who manages the whole cluster can raise the limit. Save this as `traefik-uploads.yaml` and apply it with `kubectl apply -f traefik-uploads.yaml`:

```yaml
apiVersion: helm.cattle.io/v1
kind: HelmChartConfig
metadata:
  name: rke2-traefik      # on K3s: traefik
  namespace: kube-system
spec:
  valuesContent: |-
    ports:
      websecure:
        transport:
          respondingTimeouts:
            readTimeout: 1800
```

This restarts Traefik for a moment and counts for all websites of the cluster. If there already is a `HelmChartConfig` with this name (`kubectl -n kube-system get helmchartconfig`), add the lines to it instead of replacing it.

## 8. Connect people

- [Ask from Open WebUI](openwebui-model.md). If Open WebUI runs in the same cluster, use `http://sauron-api.sauron.svc:8080/v1` as the address.
- [Sign in with the company account](single-sign-on.md)
- [Let people manage documents themselves](my-documents.md)
- [Put a chat on another website](chat-widgets.md)

## Keep it running

**Update.** Wait until the **Reading queue** is empty: files that still wait are lost at a restart and have to be uploaded again. Make a copy of the volume (below). Then:

```bash
git -C sauron pull
# change image.tag in my-values.yaml
helm upgrade sauron sauron/charts/sauron -n sauron -f my-values.yaml
kubectl -n sauron rollout status deploy/sauron --timeout=30m
```

Sauron is away for about half a minute, longer if the node has to download the image first. For a few seconds more, the page can still answer with an error. In Rancher: refresh the repository under **Apps → Repositories**, then change **sauron** under **Apps → Installed Apps** (the pencil in its menu).

**Go back.** `helm -n sauron history sauron` lists the versions, and `helm -n sauron rollback sauron <number>` goes back to one. This doesn't change the documents. If a newer version has already changed the data, put back the copy of the volume too.

**Copy the data.** Everything is on the one volume. Pause Sauron, so that nothing changes meanwhile, then make the copy (a snapshot or backup in Longhorn, or a copy of the folder), and start it again:

```bash
kubectl -n sauron scale deploy/sauron --replicas=0
kubectl -n sauron wait --for=delete pod -l app.kubernetes.io/instance=sauron --timeout=2m
# make the copy now
kubectl -n sauron scale deploy/sauron --replicas=1
```

The copy holds the documents, the keys saved in the control panel and the passwords' checksums. Keep it as safe as the documents.

**Change a Secret.** Sauron reads `sauron-secrets` only when it starts: `kubectl -n sauron rollout restart deploy/sauron`.

**Remove it.** `helm uninstall sauron -n sauron` removes Sauron and leaves the volume. Installed again with the same name in the same namespace, it has everything back. To delete all documents for good: `kubectl -n sauron delete pvc sauron-data`.

## Without internet

The image needs nothing from the internet while it runs: the models for finding passages are inside. To install it:

1. On a computer with internet, get the image, and copy it to your own registry (Harbor, for example):

   ```bash
   docker pull --platform linux/amd64 ghcr.io/mulkeym/sauron:sha-1a2b3c4
   docker tag ghcr.io/mulkeym/sauron:sha-1a2b3c4 registry.example.org/library/sauron:sha-1a2b3c4
   docker push registry.example.org/library/sauron:sha-1a2b3c4
   ```

2. If the registry asks for a login, create it in the namespace. This keeps it out of your values:

   ```bash
   kubectl -n sauron create secret docker-registry registry-login \
     --docker-server=registry.example.org --docker-username=<name> --docker-password=<password>
   ```

3. In `my-values.yaml`, set `image.registry` and `image.repository`, and take the `#` away from `imagePullSecrets`.
4. Copy the folder `charts/sauron` to where you run `helm`.

Without any registry, `docker save` the image to a file and put it on the node into `/var/lib/rancher/rke2/agent/images/` (K3s: `/var/lib/rancher/k3s/agent/images/`). It is loaded when the service starts.

## If something is wrong

Start with these two:

```bash
kubectl -n sauron describe pod -l app.kubernetes.io/instance=sauron | tail -20
kubectl -n sauron logs deploy/sauron --tail=50
```

| What you see | Why, and what to do |
|---|---|
| The pod stays `Pending`: "unbound immediate PersistentVolumeClaims" | The storage class is missing or has the wrong name. Helm says `deployed` all the same. Correct it, `helm uninstall`, delete the claim `sauron-data`, which is still empty, and install again: the class of a claim can't be changed |
| `Pending`: "Insufficient cpu" or "memory" | No node has enough left. Free some, or lower `api.resources.requests` |
| `ImagePullBackOff` | The tag doesn't exist, the node can't reach the registry, or the login is missing |
| `exec format error` | The node has an ARM processor. The image is for x86-64 only |
| `CrashLoopBackOff` with "Permission denied" under `/app/data` | The storage ignores `fsGroup`, as some NFS servers do. Give the folder to user and group 65532 |
| `OOMKilled` | Raise `api.resources.limits.memory`. Large documents need the most |
| "404 page not found" | The host name in `ingress` isn't the one in the browser, or it is `http://` instead of `https://` |
| The browser warns about the certificate | `sauron-tls` doesn't fit the host name. Without a fitting one, Traefik shows its own |
| "Bad Gateway" after a minute of uploading | [Step 7](#7-let-uploads-take-longer-than-a-minute) |
| "413" when uploading | NGINX's limit: [With NGINX](#with-nginx-instead-of-traefik) |
| "Too Many Requests" when signing in, though you entered no wrong password | `config.proxyNetwork` is missing or wrong, so Sauron takes everybody for the same visitor. The start of each line in the log shows whom it sees |
| The model doesn't answer | Repeat the check from [step 1](#1-look-at-the-cluster). "certificate verify failed" means that `company-ca` is missing |
| Reading a small file takes many minutes, or "Knowledge graph incomplete" names `reasoning_tokens` | The model thinks about every step: set `LLM_REASONING_ADAPTER`, or **Settings → Models → How thinking is switched**. Then complete the documents under **Knowledge graph** |
| A change in `my-values.yaml` has no effect | Somebody saved that setting in the control panel, and that counts. Change it there |
| The password isn't in the log | It is written only at the very first start with an empty volume. To set a new one, run `kubectl -n sauron exec -it deploy/sauron -- python -m src.auth.emergency password`, then `kubectl -n sauron rollout restart deploy/sauron` |
