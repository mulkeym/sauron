"""What the Helm chart installs. Needs the helm program; skipped without it."""
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).parents[1] / "charts/sauron"
pytestmark = pytest.mark.skipif(not shutil.which("helm"), reason="helm is not installed")


def helm(*arguments):
    return subprocess.run(["helm", "template", "docs", str(CHART), "-n", "sauron", *arguments], capture_output=True, text=True, timeout=60)


def made(*settings, files=()):
    answer = helm(*(part for file in files for part in ("-f", str(CHART / file))), *(part for one in settings for part in ("--set", one)))
    assert answer.returncode == 0, answer.stderr
    return {thing["kind"]: thing for thing in yaml.safe_load_all(answer.stdout) if thing}


def container(things):
    return things["Deployment"]["spec"]["template"]["spec"]["containers"][0]


def test_removing_sauron_keeps_the_documents():
    assert made()["PersistentVolumeClaim"]["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert "annotations" not in made("persistence.keep=false")["PersistentVolumeClaim"]["metadata"]
    both = made("persistence.annotations.team=docs")["PersistentVolumeClaim"]["metadata"]["annotations"]
    assert both == {"helm.sh/resource-policy": "keep", "team": "docs"}


def test_every_installation_has_a_signing_secret_of_its_own():
    def secret(*settings):
        return made(*settings)["Secret"]["stringData"]["JWT_SECRET_KEY"]
    first, second = secret(), secret()
    assert len(first) >= 48 and first != second
    assert secret("secrets.jwtSecretKey=chosen-by-the-engineer") == "chosen-by-the-engineer"
    assert secret("secrets.jwtSecretKey=change-me-in-production") != "change-me-in-production"


def test_sauron_gets_no_access_to_the_cluster():
    things = made()
    assert things["ServiceAccount"]["automountServiceAccountToken"] is False
    assert things["Deployment"]["spec"]["template"]["spec"]["automountServiceAccountToken"] is False


def test_finished_helpers_are_cleared_away():
    """Programs that read a file can leave children behind when they are stopped."""
    assert made()["Deployment"]["spec"]["template"]["spec"]["shareProcessNamespace"] is True


def test_a_slow_start_is_not_taken_for_a_failure():
    probe = container(made())["startupProbe"]
    assert probe["periodSeconds"] * probe["failureThreshold"] >= 300 and probe["httpGet"]["path"] == "/admin/login"


def test_visitors_keep_their_own_address_behind_the_entry_point():
    assert "FORWARDED_ALLOW_IPS" not in made()["ConfigMap"]["data"]
    data = made("config.proxyNetwork=10.42.0.0/16")["ConfigMap"]["data"]
    assert data["FORWARDED_ALLOW_IPS"] == "127.0.0.1,10.42.0.0/16" and data["TRUSTED_PROXIES"] == "10.42.0.0/16"


@pytest.mark.parametrize("network", ["*", "0.0.0.0/0", "::/0"])
def test_not_everybody_may_be_believed(network):
    answer = helm("--set-string", f"config.proxyNetwork={network}")
    assert answer.returncode and "proxyNetwork" in answer.stderr


def test_certificates_of_the_company_are_trusted():
    things = made("trustedCertificates.configMap=company-ca")
    spec, one = things["Deployment"]["spec"]["template"]["spec"], container(things)
    told = {e["name"]: e["value"] for e in one["env"]}
    place = next(m for m in one["volumeMounts"] if m["name"] == "trusted-certificates")
    assert set(told) == {"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"} and set(told.values()) == {f"{place['mountPath']}/ca.crt"}
    assert place["readOnly"] and next(v for v in spec["volumes"] if v["name"] == "trusted-certificates")["configMap"]["name"] == "company-ca"
    assert "env" not in container(made())


def test_only_one_copy_may_run():
    answer = helm("--set", "replicaCount=2")
    assert answer.returncode and "one copy" in answer.stderr
    assert made("replicaCount=0")["Deployment"]["spec"]["replicas"] == 0, "to pause it"


def test_the_example_for_rancher():
    things = made(files=["values-rancher.yaml"])
    way = things["Ingress"]["spec"]
    assert way["ingressClassName"] == "traefik" and way["tls"][0]["hosts"] == [way["rules"][0]["host"]]
    assert "Secret" not in things, "its secrets are made by hand, outside of the chart"
    assert things["ConfigMap"]["data"]["CONTROL_PANEL_ADDRESS"] == f"https://{way['rules'][0]['host']}"
    used = container(things)["envFrom"][1]["secretRef"]["name"]
    assert used == "sauron-secrets" and things["PersistentVolumeClaim"]["spec"]["storageClassName"]


def test_the_other_example_still_works():
    made("imagePullSecretsCreate.password=made-up", files=["values-airgapped.yaml"])


def test_the_example_keeps_to_https_and_keeps_the_originals():
    things = made(files=["values-rancher.yaml"])
    assert things["Ingress"]["metadata"]["annotations"] == {"traefik.ingress.kubernetes.io/router.entrypoints": "websecure"}
    assert things["ConfigMap"]["data"]["SOURCE_ORIGINALS_DIR"].startswith("/app/data/"), "on the volume"


def test_the_guide_and_the_example_name_the_same_things():
    guide, example = (CHART.parents[1] / "docs/rancher.md").read_text(), (CHART / "values-rancher.yaml").read_text()
    for name in ("sauron-secrets", "sauron-tls", "company-ca", "registry-login", "LLM_REASONING_ADAPTER", "proxyNetwork", "CONTROL_PANEL_ADDRESS", "sha-1a2b3c4"):
        assert name in guide and name in example, name
    things = made(files=["values-rancher.yaml"])
    renamed = {"docs-data": "sauron-data", "docs-sauron-data": "sauron-data"}
    assert renamed[things["PersistentVolumeClaim"]["metadata"]["name"]] in guide
