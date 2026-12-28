#!/usr/bin/env python3
"""Bake all network-fetched ML/runtime assets into the image at build time.

Runtime must not need network access to HF for:
  - local embeddings (sentence-transformers)
  - CrossEncoder reranking (app setting + LanceDB default)
  - unstructured hi_res PDF layout + table structure models
  - LightRAG token counting (all tiktoken encoding vocabularies)

docker/models.json fixes each model's version and names the files to fetch. A
second process without network then loads every model, so a file that is missing
from that list stops the build.

Run BEFORE HF_HUB_OFFLINE / TRANSFORMERS_OFFLINE are forced on for production
images. On success writes /app/.pdf_models_ready (name kept for entrypoint).

Corporate MITM:
  certs/Trusted_Root_CAs.pem       — preferred; verification remains enabled
  SAURON_PREFETCH_INSECURE_SSL=1  — emergency diagnostic override only
  HF_HUB_DISABLE_XET=1 (default)  — avoid xet-bridge CDN
  SAURON_PREFETCH_ALLOW_FAIL=0    — default: fail the build if bake fails
  SKIP_PDF_MODEL_PREFETCH=1       — skip entirely (NOT recommended)
"""
from __future__ import annotations

import os
import ssl
import subprocess
import sys
import time
import traceback
from pathlib import Path

# Run as a file during the image build, so the project folder isn't on the path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.model_list import read_models  # noqa: E402

# Markers consumed by scripts/entrypoint.sh
_READY_MARKER = Path("/app/.pdf_models_ready")
_FAILED_MARKER = Path("/app/.pdf_models_prefetch_failed")
_TIKTOKEN_CACHE_DEFAULT = "/app/.cache/tiktoken"

_MODEL_LIST = Path(__file__).resolve().parents[1] / "docker" / "models.json"


def _loaded_models() -> list[str]:
    """The models that sentence-transformers loads. Two can be chosen for the build."""
    chosen = (os.environ.get("EMBEDDING_MODEL_NAME") or "nomic-ai/nomic-embed-text-v1",
              os.environ.get("RERANK_MODEL") or "cross-encoder/ms-marco-MiniLM-L-6-v2",
              "cross-encoder/ms-marco-TinyBERT-L-6")  # LanceDB's own default
    return list(dict.fromkeys(name.strip() for name in chosen))


def _truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def _mark_ready() -> None:
    _FAILED_MARKER.unlink(missing_ok=True)
    _READY_MARKER.parent.mkdir(parents=True, exist_ok=True)
    _READY_MARKER.write_text("ok\n", encoding="utf-8")
    print(f"prefetch_hf_models: wrote {_READY_MARKER}", flush=True)


def _mark_failed(reason: str) -> None:
    _READY_MARKER.unlink(missing_ok=True)
    _FAILED_MARKER.parent.mkdir(parents=True, exist_ok=True)
    _FAILED_MARKER.write_text(reason.rstrip() + "\n", encoding="utf-8")
    print(f"prefetch_hf_models: wrote {_FAILED_MARKER}", flush=True)


def _force_disable_xet() -> None:
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
    print("prefetch_hf_models: HF_HUB_DISABLE_XET=1", flush=True)


def _disable_ssl_verify_everywhere() -> None:
    print(
        "prefetch_hf_models: SAURON_PREFETCH_INSECURE_SSL ON — TLS verify disabled (build only)",
        flush=True,
    )
    for key in (
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PIP_CERT",
        "AWS_CA_BUNDLE",
    ):
        os.environ.pop(key, None)

    ssl._create_default_https_context = ssl._create_unverified_context  # noqa: SLF001
    try:
        ssl.create_default_context = lambda *a, **k: ssl._create_unverified_context()  # type: ignore[assignment,misc]
    except Exception:
        pass

    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

    try:
        import requests

        _orig = requests.Session.request

        def _patched(self, method, url, **kwargs):  # type: ignore[no-untyped-def]
            kwargs["verify"] = False
            return _orig(self, method, url, **kwargs)

        requests.Session.request = _patched  # type: ignore[method-assign]
    except Exception:
        pass

    try:
        import httpx

        _ci, _ai = httpx.Client.__init__, httpx.AsyncClient.__init__

        def _cinit(self, *a, **kw):  # type: ignore[no-untyped-def]
            kw["verify"] = False
            return _ci(self, *a, **kw)

        def _ainit(self, *a, **kw):  # type: ignore[no-untyped-def]
            kw["verify"] = False
            return _ai(self, *a, **kw)

        httpx.Client.__init__ = _cinit  # type: ignore[method-assign]
        httpx.AsyncClient.__init__ = _ainit  # type: ignore[method-assign]
        print("prefetch_hf_models: httpx verify=False", flush=True)
    except Exception as e:
        print(f"prefetch_hf_models: httpx patch skipped: {e}", flush=True)

    try:
        try:
            from scripts.configure_hf_tls import configure_huggingface_tls
        except ModuleNotFoundError:
            from configure_hf_tls import configure_huggingface_tls
        backend = configure_huggingface_tls(insecure=True)
        print(f"prefetch_hf_models: {backend} verify=False", flush=True)
    except Exception as e:
        raise RuntimeError(f"could not configure insecure Hugging Face client: {e}") from e


def _configure_verified_huggingface(ca_bundle: str) -> None:
    """Force Hugging Face Hub clients to use the merged enterprise CA bundle."""
    try:
        from scripts.configure_hf_tls import configure_huggingface_tls
    except ModuleNotFoundError:
        from configure_hf_tls import configure_huggingface_tls
    backend = configure_huggingface_tls(ca_bundle, insecure=False)
    print(
        f"prefetch_hf_models: {backend} verify={ca_bundle}",
        flush=True,
    )


def _retry(label: str, fn, attempts: int = 8, base_delay: float = 2.0):
    last: BaseException | None = None
    for i in range(1, attempts + 1):
        try:
            print(f"prefetch_hf_models: {label} (attempt {i}/{attempts})", flush=True)
            return fn()
        except BaseException as e:  # noqa: BLE001
            last = e
            print(f"prefetch_hf_models: {label} failed: {e}", flush=True)
            if i >= attempts:
                break
            delay = min(base_delay * (2 ** (i - 1)), 90.0)
            print(f"prefetch_hf_models: retrying in {delay:.0f}s...", flush=True)
            time.sleep(delay)
    assert last is not None
    raise last


def wanted_models() -> list[dict]:
    """The listed models, and any other that was chosen for the build."""
    models = read_models(_MODEL_LIST)
    listed = {model["repo"] for model in models}
    return models + [{"repo": name, "revision": None, "files": None} for name in _loaded_models()
                     if name not in listed and not Path(name).exists()]


def download_model(repo: str, revision: str | None, files: list[str] | None) -> Path:
    from huggingface_hub import snapshot_download

    if revision is None:
        print(f"prefetch_hf_models: WARNING: {repo} has no fixed version, taking the newest with all its files. "
              "Add it to docker/models.json.", flush=True)
        return Path(snapshot_download(repo_id=repo))
    try:
        path = Path(snapshot_download(repo_id=repo, revision=revision, allow_patterns=files))
    except Exception as error:
        raise RuntimeError(f"could not get {repo} at revision {revision}: {error}") from error
    # Without network, the libraries look for the version that is called "main".
    main_version = path.parents[1] / "refs" / "main"
    main_version.parent.mkdir(exist_ok=True)
    main_version.write_text(revision, encoding="utf-8")
    return path


def _download_models(attempts: int) -> None:
    for model in wanted_models():
        path = _retry(f"download {model['repo']}",
                      lambda m=model: download_model(m["repo"], m["revision"], m["files"]), attempts=attempts)
        if model["revision"] is None:
            # Its program code can be in another repository. Loading the model fetches that too.
            _retry(f"load {model['repo']}", lambda m=model: _load_model(m["repo"]), attempts=attempts)
        print(f"prefetch_hf_models: downloaded {model['repo']} -> {path}", flush=True)


def _load_model(name: str, **options) -> None:
    from sentence_transformers import CrossEncoder

    from src.ingestion.embedding_model import load_embedding_model

    if "cross-encoder" in name.lower():
        CrossEncoder(name, **options).predict([("query", "document")])
    else:
        load_embedding_model(name, **options).encode(["warmup"], show_progress_bar=False)
    print(f"prefetch_hf_models: loaded {name}", flush=True)


def _check_offline() -> None:
    """Load every model in a new process without network.

    The libraries read these settings when they are imported. In the process that
    downloads, they could still fetch a newer version than the listed one.
    """
    env = {**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1"}
    subprocess.run([sys.executable, __file__, "--check-offline"], env=env, check=True)


def _load_all_models() -> None:
    _load_table_transformers()
    for name in _loaded_models():
        _load_model(name, local_files_only=True)
    _warmup_lancedb_reranker()
    _warmup_partition_pdf()
    print("prefetch_hf_models: every model loads without network", flush=True)


def _warmup_tiktoken(attempts: int) -> list[str]:
    """Cache every encoding vocabulary shipped by the installed tiktoken.

    tiktoken's Python package contains constructors, not the vocabulary data.
    The first ``get_encoding`` call otherwise downloads from OpenAI blob
    storage at runtime, which breaks LightRAG initialization in an air gap.
    """
    cache_dir = (os.environ.get("TIKTOKEN_CACHE_DIR") or _TIKTOKEN_CACHE_DEFAULT).strip()
    os.environ["TIKTOKEN_CACHE_DIR"] = cache_dir
    Path(cache_dir).mkdir(parents=True, exist_ok=True)

    import tiktoken

    names = sorted(tiktoken.list_encoding_names())
    if not names:
        raise RuntimeError("tiktoken reported no available encodings")

    for name in names:
        _retry(
            f"tiktoken encoding {name}",
            lambda encoding_name=name: tiktoken.get_encoding(encoding_name),
            attempts=attempts,
        )
    print(
        f"prefetch_hf_models: tiktoken cached {len(names)} encoding(s): "
        f"{', '.join(names)}",
        flush=True,
    )
    return names


def _verify_tiktoken_offline() -> None:
    """Reload every tiktoken encoding in a fresh process with HTTP blocked."""
    cache_dir = (
        os.environ.get("TIKTOKEN_CACHE_DIR") or _TIKTOKEN_CACHE_DEFAULT
    ).strip()
    verify_code = r'''
import requests

def blocked(*args, **kwargs):
    raise RuntimeError("network access attempted during tiktoken offline verification")

requests.get = blocked

import tiktoken

names = sorted(tiktoken.list_encoding_names())
for name in names:
    tiktoken.get_encoding(name)
print(f"tiktoken offline reload OK: {', '.join(names)}")
'''
    env = os.environ.copy()
    env["TIKTOKEN_CACHE_DIR"] = cache_dir
    subprocess.run([sys.executable, "-c", verify_code], env=env, check=True)


def _load_table_transformers() -> None:
    """The weights that unstructured uses to read the structure of tables."""
    from transformers import DetrImageProcessor, TableTransformerForObjectDetection

    repo = "microsoft/table-transformer-structure-recognition"
    DetrImageProcessor.from_pretrained(repo)
    TableTransformerForObjectDetection.from_pretrained(repo)
    print(f"prefetch_hf_models: loaded {repo}", flush=True)


def _warmup_partition_pdf() -> None:
    smoke = "tests/fixtures/pdf/tiny_smoke.pdf"
    if not os.path.isfile(smoke):
        raise FileNotFoundError(f"missing smoke PDF {smoke}")

    from unstructured.partition.pdf import partition_pdf

    partition_pdf(filename=smoke, strategy="hi_res", infer_table_structure=True)
    print("prefetch_hf_models: partition_pdf hi_res OK", flush=True)


def _warmup_lancedb_reranker() -> None:
    """LanceDB CrossEncoderReranker default model (TinyBERT)."""
    from lancedb.rerankers import CrossEncoderReranker

    # Instantiate so weights load; do not need a table.
    reranker = CrossEncoderReranker(column="text")
    print(f"prefetch_hf_models: CrossEncoderReranker model={reranker.model_name}", flush=True)


def main() -> int:
    # Default: hard-fail so images are offline-ready. Opt out only when debugging.
    allow_fail = _truthy(os.environ.get("SAURON_PREFETCH_ALLOW_FAIL", "0"))

    if _truthy(os.environ.get("SKIP_PDF_MODEL_PREFETCH")) or _truthy(
        os.environ.get("SKIP_HF_MODEL_PREFETCH")
    ):
        print(
            "prefetch_hf_models: SKIP_* set — NOT baking HF models "
            "(runtime will need network for embeddings/rerank/OCR)",
            flush=True,
        )
        _mark_failed("skipped by SKIP_HF_MODEL_PREFETCH / SKIP_PDF_MODEL_PREFETCH")
        return 0 if allow_fail else 1

    _force_disable_xet()

    # Corporate Artifactory / HF mirror — huggingface_hub reads HF_ENDPOINT + HF_TOKEN
    # (or HUGGING_FACE_HUB_TOKEN). Example:
    #   HF_ENDPOINT=https://artifactory.example/artifactory/api/huggingfaceml/huggingface-remote
    # IMPORTANT: an empty HF_ENDPOINT= (from Docker ARG default) breaks httpx with
    # "Request URL is missing an 'http://' or 'https://' protocol" — must unset.
    hf_endpoint = (os.environ.get("HF_ENDPOINT") or "").strip().rstrip("/")
    if hf_endpoint:
        os.environ["HF_ENDPOINT"] = hf_endpoint
    else:
        os.environ.pop("HF_ENDPOINT", None)
    # Normalize token env names (hub accepts either)
    token = (
        (os.environ.get("HF_TOKEN") or "").strip()
        or (os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
    )
    if token:
        os.environ["HF_TOKEN"] = token
        os.environ["HUGGING_FACE_HUB_TOKEN"] = token
    else:
        os.environ.pop("HF_TOKEN", None)
        os.environ.pop("HUGGING_FACE_HUB_TOKEN", None)

    insecure = _truthy(os.environ.get("SAURON_PREFETCH_INSECURE_SSL"))
    print(
        f"prefetch_hf_models: insecure_ssl={insecure} allow_fail={allow_fail} "
        f"HF_ENDPOINT={hf_endpoint or 'https://huggingface.co (default)'} "
        f"HF_TOKEN={'set' if token else 'unset'}",
        flush=True,
    )
    if insecure:
        _disable_ssl_verify_everywhere()
    else:
        ca = "/etc/ssl/certs/ca-certificates.crt"
        _configure_verified_huggingface(ca)

    # Prefer a stable cache location inside the image
    os.environ.setdefault("HF_HOME", "/opt/models/huggingface")
    os.environ.setdefault("TRANSFORMERS_CACHE", "/opt/models/huggingface/hub")
    os.environ.setdefault("HUGGINGFACE_HUB_CACHE", "/opt/models/huggingface/hub")
    os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", "/opt/models/huggingface/hub")
    os.environ["TIKTOKEN_CACHE_DIR"] = (
        os.environ.get("TIKTOKEN_CACHE_DIR") or _TIKTOKEN_CACHE_DEFAULT
    ).strip()

    attempts = 3 if allow_fail else 8

    try:
        _download_models(attempts=attempts)
        _warmup_tiktoken(attempts=attempts)
        _check_offline()
        # Must pass with requests.get blocked — ensures LightRAG cannot lazily
        # fetch an OpenAI tokenizer vocabulary after deployment.
        _verify_tiktoken_offline()
    except Exception as e:
        print(f"prefetch_hf_models FAILED: {e}", file=sys.stderr)
        traceback.print_exc()
        _mark_failed(str(e))
        if allow_fail:
            print(
                "prefetch_hf_models: SAURON_PREFETCH_ALLOW_FAIL=1 — continuing without models",
                flush=True,
            )
            return 0
        print(
            "hint: ensure network can reach huggingface.co (not just pypi). "
            "MITM: install the inspection root in certs/Trusted_Root_CAs.pem. "
            "Use SAURON_PREFETCH_INSECURE_SSL=1 only to diagnose CA-chain problems. "
            "Or pre-seed hf-cache/ and COPY into the image.",
            file=sys.stderr,
        )
        return 1

    _mark_ready()
    print("prefetch_hf_models: ALL models baked successfully", flush=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-offline"]:
        _load_all_models()
    else:
        raise SystemExit(main())
