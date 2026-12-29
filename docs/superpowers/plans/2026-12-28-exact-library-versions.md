# Exact Library Versions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the image from a checked-in list of exact library and model versions, publish an inventory of what is in it, and get library updates as a weekly pull request, or the next day when the published image has a known vulnerability with a fix.

**Architecture:** `requirements.txt` stays the list of what Sauron wants. `requirements.lock.txt` becomes the only list the image is built from, with a checksum for every file. `docker/models.json` does the same for the AI models. CI compares the finished image with both lists and adds the parts that scanners miss to the inventory.

**Tech Stack:** uv 0.14.0 (writes the lock), pip with `--require-hashes`, Trivy CycloneDX, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-28-modular-sauron-design.md`, step 1

## Global Constraints

- Linux amd64, Python 3.13, CPU-only PyTorch from `TORCH_CPU_INDEX`. The build arguments `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `PIP_TRUSTED_HOST`, `TORCH_CPU_INDEX` and `HF_ENDPOINT` keep working.
- `pikepdf` and `opencv-python-headless` stay built from source. `opencv-python`, `opencv-contrib-python` and `hf-xet` are never installed.
- Models stay at the revisions in use today, so nobody has to process documents again.
- Wolfi system packages are not fixed: Wolfi removes old versions, and they carry the security fixes. The inventory lists the exact ones in each image.
- Nothing is merged or published without the owner. Test builds use `publish=false`.

## Review Focus

- A library added to `requirements.txt` without renewing the lock: a test fails and names it (Task 1).
- A build with another model in `EMBEDDING_MODEL_NAME` or `RERANK_MODEL`: it still works, and the log says that this model has no fixed version (Task 3).
- A pre-filled `hf-cache/` with another revision and no network: the build stops and names the model and the revision it needs (Task 3).
- A model file missing from the list: the build stops, because every model is loaded without network before the image is finished (Task 3).
- A week without updates: no pull request (Task 5).
- A new vulnerability in a system package, with no library to update: the daily check says that a new build fixes it (Task 5).
- A library that `requirements.txt` holds back: the weekly pull request names it with its newest version (Task 5).

---

### Task 1: Install only from the lock

**Files:**
- Create: `scripts/library_lists.py`, `scripts/lock_libraries.sh`, `docker/pip.txt`, `tests/test_scripts/test_library_lists.py`
- Modify: `requirements.lock.txt`, `Dockerfile` (the `pip install` steps after `COPY requirements.txt`), `.github/workflows/docker-publish.yml`

**Interfaces:**
- Produces: `read_list(path) -> dict[str, str]`, normalized library name to exact version; raises `ValueError` naming the line if a version is not exact or a checksum is missing.
- Produces: `lock_libraries.sh [--upgrade]`, rewrites the lock files.
- Produces: workflow input `publish` (boolean, default `true`) for manual runs.

- [ ] **Step 1: Write the failing tests**

```python
REPLACED = {"opencv-python", "opencv-contrib-python", "pikepdf", "hf-xet"}

def test_a_line_without_an_exact_version_or_checksum_is_refused(tmp_path):
    for line in ("lxml>=6.0", "lxml==6.1.3"):
        (tmp_path / "list.txt").write_text(line + "\n")
        with pytest.raises(ValueError, match="lxml"):
            read_list(tmp_path / "list.txt")

def test_every_wanted_library_is_locked_within_its_limits():
    locked = read_list("requirements.lock.txt")
    wanted = wanted_libraries("requirements.txt")          # packaging.requirements.Requirement
    assert [r.name for r in wanted if canonicalize_name(r.name) not in locked] == []
    limits = wanted + wanted_libraries("constraints-security.txt")
    assert [f"{r} but {locked[n]}" for r in limits
            if (n := canonicalize_name(r.name)) in locked and locked[n] not in r.specifier] == []

def test_only_the_cpu_build_of_pytorch_is_locked():
    locked = read_list("requirements.lock.txt")
    assert locked["torch"].endswith("+cpu") and locked["torchvision"].endswith("+cpu")
    assert not [n for n in locked if n.startswith(("nvidia", "cuda"))]
    assert not REPLACED & set(locked)
```

- [ ] **Step 2: Run them.** `python -m pytest tests/test_scripts/test_library_lists.py -q`. Expected: FAIL, no module `scripts.library_lists`.

- [ ] **Step 3: Implement `read_list` and `wanted_libraries(path) -> list[Requirement]`** in `scripts/library_lists.py`, with `packaging` only.

- [ ] **Step 4: Write `scripts/lock_libraries.sh`.** It installs `uv==0.14.0` into a temporary folder and runs:

```bash
uv pip compile requirements.txt -c constraints-security.txt -c docker/source-built-wheels.txt \
  --python-version 3.13 --python-platform x86_64-manylinux_2_28 --torch-backend cpu --generate-hashes \
  --no-emit-package opencv-python --no-emit-package opencv-contrib-python \
  --no-emit-package pikepdf --no-emit-package hf-xet "$@" -o requirements.lock.txt
```

- [ ] **Step 5: Create the first lock from the versions in use.** Write the running image's `name==version` list to `requirements.lock.txt`, then run the script without `--upgrade`: uv keeps those versions where `requirements.txt` allows them. Expected: `transformers` goes from 5.15.0 to 5.25.0, which `requirements.txt` already asks for. List every other change in the pull request.

- [ ] **Step 6: Run the tests.** Expected: PASS.

- [ ] **Step 7: Change the Dockerfile.** `docker/pip.txt` holds one exact pip version with its checksum. The four installs and the two uninstalls become:

```dockerfile
pip install --no-cache-dir --require-hashes -r /tmp/pip.txt <certificate, host and index arguments as today>; \
pip install --no-cache-dir --no-deps /opt/source-wheels/*.whl; \
pip install --no-cache-dir --no-deps --require-hashes -r requirements.lock.txt \
  --extra-index-url "${TORCH_CPU_INDEX}" <the same arguments>; \
```

  Keep the check for CPU PyTorch and OpenCV that follows.

- [ ] **Step 8: Add the `publish` input.** The sign-in and publish steps run when `github.event_name == 'push' || inputs.publish`. Copy the new lists into the test folder of the "Run regression tests" step.

- [ ] **Step 9: Commit.** `build: install exactly the libraries in the lock file`

### Task 2: The image holds the lock and nothing else

**Files:**
- Create: `requirements-test.txt`, `requirements-test.lock.txt`
- Modify: `scripts/library_lists.py`, `scripts/lock_libraries.sh`, `scripts/check_packaged_runtime.sh`, `requirements.txt` (remove the "Testing" part), `.github/workflows/docker-publish.yml`
- Test: `tests/test_scripts/test_library_lists.py`

**Interfaces:**
- Consumes: `read_list`.
- Produces: `differences(expected: dict[str, str], found: dict[str, str]) -> list[str]`, sorted lines `name: old -> new`, with `none` for a missing side. Command line: `library_lists.py check LIST...` compares the running Python with the lists and exits 1 on any line; `library_lists.py changes OLD NEW` prints the lines.

- [ ] **Step 1: Write the failing tests**

```python
def test_differences_name_what_is_missing_extra_or_another_version():
    assert differences({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"}) == [
        "b: 1 -> 2", "c: 1 -> none", "d: none -> 1"]

def test_the_image_gets_no_test_tools():
    assert not {"pytest", "pytest-asyncio"} & set(read_list("requirements.lock.txt"))
    assert {"pytest", "pytest-asyncio"} <= set(read_list("requirements-test.lock.txt"))
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement both, and move `pytest`, `pytest-asyncio` and `httpx` to `requirements-test.txt`.** `lock_libraries.sh` also compiles that file, with `-c requirements.lock.txt`. Run it.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Check the finished image.** `check_packaged_runtime.sh` mounts `requirements.lock.txt` and `docker/source-built-wheels.txt` read-only and runs `library_lists.py check` on them.
- [ ] **Step 6: Give CI its test tools from outside the image.** The test step installs `requirements-test.lock.txt` on the runner with `--target "$RUNNER_TEMP/test-tools" --no-deps --require-hashes`, mounts that folder read-only and adds it to the end of `PYTHONPATH`.
- [ ] **Step 7: Commit.** `build: keep test tools out of the image and check its libraries`
- [ ] **Step 8: Start a test build.** `gh workflow run docker-publish.yml --ref <branch> -f publish=false`. Expected: every step passes and "Publish the verified artifact" is skipped.

### Task 3: Fixed model versions, without unused formats

**Files:**
- Create: `docker/models.json`, `tests/test_scripts/test_model_list.py`
- Modify: `scripts/prefetch_hf_models.py`, `Dockerfile` and `scripts/entrypoint.sh` (`SENTENCE_TRANSFORMERS_HOME`), `scripts/check_packaged_runtime.sh`

**Interfaces:**
- Produces: `read_models(path) -> list[dict]` with `repo`, `revision`, `files` and optional `own_code`.
- Produces: `download_model(repo, revision, files) -> Path`; `revision=None` downloads everything and prints a warning.

`docker/models.json`:

| repo | revision | files |
|---|---|---|
| `nomic-ai/nomic-embed-text-v1` | `3ac47f125a41961d13b397d0332866be2f9152e1` | `*.json`, `vocab.txt`, `model.safetensors` |
| `nomic-ai/nomic-bert-2048` (`own_code: true`) | `7710840340a098cfb869c4f65e87cf2b1b70caca` | `*.py`, `config.json` |
| `cross-encoder/ms-marco-MiniLM-L-6-v2` | `233902d25c440f23af6f7d6e94d2946bac0bee0a` | `*.json`, `vocab.txt`, `model.safetensors` |
| `cross-encoder/ms-marco-TinyBERT-L-6` | `defbb7d2405cfb2a0f9db418cd8a377c97469552` | `*.json`, `vocab.txt`, `model.safetensors` |
| `unstructuredio/yolo_x_layout` | `7680d6f857780bcf8d49916aa2e8881bd49dee3e` | `label_map.json`, `yolox_l0.05.onnx`, `LICENSE.txt` |
| `microsoft/table-transformer-structure-recognition` | `f4d4bdc85c3fe4b1fa49658882a5d38bbdd0f343` | `*.json`, `model.safetensors` |

- [ ] **Step 1: Write the failing tests**, with a fixture `hub` that replaces `huggingface_hub.snapshot_download`, records its calls in `hub.calls`, raises `hub.fail` if set, and otherwise returns `<tmp>/models--org--model/snapshots/<revision>`:

```python
def test_every_model_has_a_fixed_revision_and_a_short_file_list():
    for m in read_models("docker/models.json"):
        assert re.fullmatch(r"[0-9a-f]{40}", m["revision"]) and m["files"]
        assert not [f for f in m["files"] if f in ("*", "pytorch_model.bin") or f.startswith(("onnx/", "openvino/"))]

def test_a_model_is_downloaded_at_its_revision_and_found_without_network(hub):
    path = download_model("org/model", "a" * 40, ["*.json"])
    assert hub.calls == [{"repo_id": "org/model", "revision": "a" * 40, "allow_patterns": ["*.json"]}]
    assert (path.parents[1] / "refs" / "main").read_text() == "a" * 40

def test_a_model_that_is_not_on_the_list_is_downloaded_with_a_warning(hub, capsys):
    download_model("org/other", None, None)
    assert "org/other has no fixed version" in capsys.readouterr().out

def test_a_missing_revision_names_the_model(hub):
    hub.fail = OSError("offline")
    with pytest.raises(RuntimeError, match="org/model.*" + "a" * 40):
        download_model("org/model", "a" * 40, ["*.json"])
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** `download_model` tries once; `_retry` around it keeps today's repeated attempts. `refs/main` is written because the libraries look a model up by that name when they are offline. A model named in a build argument that is not on the list gets `revision=None`.
- [ ] **Step 4: Load every model in a second process** started with `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`: both rerankers, the embedding model, the table model and the scanned test page. In the same process as the download, the libraries could still fetch a newer version. A table model that doesn't load now stops the build instead of printing a warning.
- [ ] **Step 5: Keep one copy of each model.** Set `SENTENCE_TRANSFORMERS_HOME=/opt/models/huggingface/hub` in the Dockerfile (twice), `entrypoint.sh` and the script. Today the rerankers are stored twice.
- [ ] **Step 6: Check the finished image.** `check_packaged_runtime.sh` asserts that `/opt/models` has no `pytorch_model.bin`, `*.msgpack` or `openvino` files and is under 1.5 GB.
- [ ] **Step 7: Run the tests.** Expected: PASS.
- [ ] **Step 8: Commit.** `build: fix the model versions and leave out formats that are never loaded`

### Task 4: An inventory without gaps

**Files:**
- Create: `scripts/build_inventory.py`, `tests/test_scripts/test_build_inventory.py`
- Modify: `.github/workflows/docker-publish.yml`

**Interfaces:**
- Consumes: `docker/native-sources.sha256`, `read_models`.
- Produces: `add_components(bom: dict, native: dict[str, str], models: list[dict]) -> dict`, where `native` maps archive name to SHA-256. Command line: `build_inventory.py TRIVY_JSON OUTPUT_JSON`.

- [ ] **Step 1: Write the failing tests**

```python
def test_source_built_tools_and_models_are_added():
    bom = add_components({"components": [{"name": "lxml"}]}, {"inkscape-1.4.4.tar.xz": "ab"},
                         [{"repo": "org/model", "revision": "a" * 40, "files": ["*.py"], "own_code": True}])
    lxml, inkscape, model = bom["components"]
    assert (inkscape["name"], inkscape["version"], inkscape["type"]) == ("inkscape", "1.4.4", "application")
    assert inkscape["hashes"] == [{"alg": "SHA-256", "content": "ab"}]
    assert (model["name"], model["version"], model["type"]) == ("org/model", "a" * 40, "machine-learning-model")
    assert model["properties"] == [{"name": "sauron:runs-its-own-code", "value": "true"}]

def test_an_archive_without_a_version_is_refused():
    with pytest.raises(ValueError, match="inkscape"):
        add_components({"components": []}, {"inkscape.tar.xz": "ab"}, [])
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3: Implement.** Each added component gets a `bom-ref`: `sauron:<name>@<version>`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Add it to CI after the scans.** `trivy image --format cyclonedx`, then the script. Upload `sauron-inventory.cdx.json` with the vulnerability reports.
- [ ] **Step 6: Commit.** `build: list source-built tools and models in the inventory`

### Task 5: Updates, a daily check and the documents

A fixed list is only safe if it keeps moving. Today nothing checks an image after it is published, and a new build is the only way fixes get in.

**Files:**
- Create: `.github/workflows/update-libraries.yml`, `.github/workflows/check-published-image.yml`
- Modify: `scripts/library_lists.py`, `README.md` ("Security: dependency installs", CPU-only PyTorch, running tests), `docs/RELEASE_CHECKLIST.md`, `docs/CONTAINER_CVE_REMEDIATION_PLAN.md` (section 4 and the finished items of phases 0 and 1)
- Test: `tests/test_scripts/test_library_lists.py`

**Interfaces:**
- Consumes: `lock_libraries.sh --upgrade`, `library_lists.py changes`, the `publish` input.
- Produces: `held_back(wanted: list[Requirement], newest: dict[str, str]) -> list[str]`, lines `name: newest is X, requirements.txt allows Y` for each library whose limit excludes its newest version. Command line: `library_lists.py held-back requirements.txt` reads the newest versions from PyPI.
- Produces: `fixes(report: dict) -> tuple[list[str], list[str]]`, the fixable Critical and High findings of a Trivy JSON report, for libraries and for system packages.

- [ ] **Step 1: Write the failing tests**

```python
def test_unchanged_lists_have_no_changes():
    assert differences({"a": "1"}, {"a": "1"}) == []

def test_a_library_that_is_held_back_is_named():
    wanted = [Requirement("a==1.0"), Requirement("b>=1,<2"), Requirement("c>=1")]
    assert held_back(wanted, {"a": "1.1", "b": "2.0", "c": "3.0"}) == [
        "a: newest is 1.1, requirements.txt allows ==1.0", "b: newest is 2.0, requirements.txt allows <2,>=1"]

def test_fixes_are_split_into_libraries_and_system_packages():
    def finding(name, severity, fixed):
        return {"PkgName": name, "InstalledVersion": "1", "FixedVersion": fixed, "Severity": severity, "VulnerabilityID": "CVE-1"}
    report = {"Results": [
        {"Class": "lang-pkgs", "Vulnerabilities": [finding("lxml", "HIGH", "2"), finding("rich", "LOW", "2")]},
        {"Class": "os-pkgs", "Vulnerabilities": [finding("openssl", "CRITICAL", "3"), finding("zlib", "HIGH", "")]}]}
    assert fixes(report) == (["lxml 1 -> 2 (CVE-1, high)"], ["openssl 1 -> 3 (CVE-1, critical)"])
```

- [ ] **Step 2: Run them, see them fail, then make them pass.**
- [ ] **Step 3: Write the update workflow.** Mondays at 06:00 UTC and by hand; permissions `contents: write`, `pull-requests: write`, `actions: write`. It renews the locks and stops if `changes` prints nothing. Otherwise it pushes the branch `update/libraries`, opens the pull request "Update libraries" or renews the open one, with the changes and the libraries that are held back as its text, and starts `docker-publish.yml` on that branch with `publish=false`. That last call is needed because GitHub does not run checks on pull requests that a workflow opens.
- [ ] **Step 4: Write the daily check.** Every day at 05:00 UTC and by hand. It scans the published `latest` image with Trivy. For a library with a fix, it starts the update workflow at once. For a system package, it says that a new build of the default branch fixes it. In both cases the run fails and names the findings, so GitHub notifies the owner.
- [ ] **Step 5: Update the documents.** Say how to add a library, that an update reaches a server only when its image is replaced, that GitHub switches off scheduled jobs in a public repository after 60 days without activity, that models are only changed by hand because a new embedding model means processing all documents again, that a package mirror has to serve the same files, and that a pre-filled `hf-cache/` needs the revisions in `docker/models.json`.
- [ ] **Step 6: Commit.** `ci: propose library updates and check the published image every day`

### Final check

- [ ] The full test suite passes, apart from failures that also happen without this change.
- [ ] A test build with `publish=false` passes, including both scanners, the library check, the models offline and the regression tests.
- [ ] The pull request says how the image size and the number of libraries changed, taken from that build.
- [ ] The owner turns on "Allow GitHub Actions to create and approve pull requests" in the repository settings. It is off today, and without it the weekly job can push its branch but not open the pull request. The job runs only once it is on the default branch.
