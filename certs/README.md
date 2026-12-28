# Custom root CAs (optional)

Place a PEM bundle at:

```text
certs/Trusted_Root_CAs.pem
```

If that file is present at **Docker build** time, the image installs it into the
system trust store and points Python / requests / curl / pip at that store. If
the file is absent, the build uses the default public CA set only.

The PEM may contain one or more certificates (concatenated).

## Corporate MITM / TLS inspection (most common)

If outbound HTTPS is intercepted (Zscaler, Palo Alto, Netskope, Blue Coat,
etc.), every site cert is **re-signed by the proxy**. Clients that only trust
public CAs then fail with `CERTIFICATE_VERIFY_FAILED` — including `pip` during
`docker build` — even when you are **not** air-gapped.

**Fix:** put the **TLS inspection / SSL decrypt root (or issuing) CA** in
`certs/Trusted_Root_CAs.pem`, then build normally:

```bash
# Export the inspection CA from your security team / browser trust store
cp /path/to/corp-inspection-ca.pem certs/Trusted_Root_CAs.pem
docker build -t sauron .
```

You do **not** need a private PyPI mirror for this case. Default PyPI and
`download.pytorch.org` work once the proxy CA is trusted.

Confirm in the build log:

```text
certs/ contents:
... Trusted_Root_CAs.pem ...
install_trusted_root_cas: found N certificate(s) ...
install_trusted_root_cas: installed custom roots from ...
```

If you see `no file at .../Trusted_Root_CAs.pem`, the CA never entered the
build context.

### Explicit proxy (non-transparent)

If clients must set proxy env vars (not pure transparent intercept):

```bash
docker build -t sauron \
  --build-arg HTTP_PROXY=http://proxy.example:8080 \
  --build-arg HTTPS_PROXY=http://proxy.example:8080 \
  --build-arg NO_PROXY=localhost,127.0.0.1 \
  .
```

Still include the inspection CA in `Trusted_Root_CAs.pem`.

## Air-gapped / private package indexes

If you **also** host an internal PyPI (no internet):

```bash
docker build -t sauron \
  --build-arg PIP_INDEX_URL=https://pypi.internal.example/simple \
  --build-arg TORCH_CPU_INDEX=https://pypi.internal.example/simple \
  .
```

The index has to serve the same files as PyPI and the PyTorch CPU index. The
build compares each file with its checksum in `requirements.lock.txt`.

### pip `--trusted-host` (MITM escape hatch)

The Dockerfile **defaults** `PIP_TRUSTED_HOST` to the public indexes used at
build time (`pypi.org`, `files.pythonhosted.org`, `pypi.python.org`,
`download.pytorch.org`) and passes `--trusted-host` on every builder `pip`
call. That skips TLS verification for those hosts when inspection still
breaks verification even with the CA PEM installed.

Extend or replace the list if you use other hosts:

```bash
docker build -t sauron \
  --build-arg PIP_TRUSTED_HOST="pypi.org files.pythonhosted.org pypi.python.org download.pytorch.org pypi.internal.example" \
  .
```

To disable trusted-host entirely (strict TLS only):

```bash
docker build -t sauron --build-arg PIP_TRUSTED_HOST="" .
```

## Runtime + Hugging Face model prefetch

The same PEM is installed in the **runtime** image stage so LLM / embedding
HTTPS through the MITM proxy trusts the inspection CA. Prefer this over
**Admin → Models → Ignore SSL certificate errors**.

During build, `scripts/prefetch_hf_models.py` downloads embeddings, rerankers,
and unstructured layout/table models. Hugging Face Hub 2.x uses **httpx2** and
does not use the older requests backend configuration. Sauron installs an
explicit Hub 2.x client factory whose verified `SSLContext` is built from
`/etc/ssl/certs/ca-certificates.crt`. It also refreshes certifi from that bundle
for older libraries. Look for this build message:

```text
prefetch_hf_models: huggingface_hub 2.x httpx2 client factory verify=/etc/ssl/certs/ca-certificates.crt
```

If prefetch still fails with `SSL: CERTIFICATE_VERIFY_FAILED` against
`huggingface.co`, rebuild with:

```bash
docker build -t sauron --build-arg SAURON_PREFETCH_INSECURE_SSL=1 .
```

That disables TLS verify **only** for the prefetch step. Treat it as a
diagnostic: if it succeeds, the supplied PEM is missing the inspection root or
an issuing intermediate. Restore verified builds after correcting the bundle.

If you see errors mentioning **`xet-read-token`**, **`cas-bridge`**,
**`xet-bridge-us`**, **`us.aws.cdn.hf.co`**, or **`hf-xet`**, that is Hugging
Face’s XET/CDN storage path (often broken or 503 behind MITM). The image:

- sets `HF_HUB_DISABLE_XET=1`
- uninstalls the `hf-xet` package
- retries downloads on 503

If Hugging Face is still unreachable from the build network (persistent **503**
on `us.aws.cdn.hf.co` / `xet-bridge`):

**Default behavior:** prefetch is strict (`SAURON_PREFETCH_ALLOW_FAIL=0`) so a
nominally offline image cannot publish without its required assets. You can
temporarily allow a partial image for diagnosis, but runtime may then require
network access.

```bash
# Skip HF retries entirely (faster build when you know CDN is blocked):
docker build -t sauron --build-arg SKIP_PDF_MODEL_PREFETCH=1 .

# Diagnostic partial build (not recommended for production):
docker build -t sauron --build-arg SAURON_PREFETCH_ALLOW_FAIL=1 .
```

`Trusted_Root_CAs.pem` is gitignored so environment-specific CAs are not
committed by accident. Force-add it if you intentionally want it in the repo.
