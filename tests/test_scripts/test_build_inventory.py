"""Scanners don't find tools built from source, or AI models. The inventory names them too."""
import pytest

from scripts.build_inventory import add_components, read_native_sources


def test_source_built_tools_and_models_are_added():
    bom = add_components({"components": [{"name": "lxml"}]}, {"inkscape-1.4.4.tar.xz": "ab"},
                         [{"repo": "org/model", "revision": "a" * 40, "files": ["*.py"], "own_code": True}])
    lxml, inkscape, model = bom["components"]
    assert (inkscape["name"], inkscape["version"], inkscape["type"]) == ("inkscape", "1.4.4", "application")
    assert inkscape["hashes"] == [{"alg": "SHA-256", "content": "ab"}]
    assert inkscape["bom-ref"] == "sauron:inkscape@1.4.4"
    assert (model["name"], model["version"], model["type"]) == ("org/model", "a" * 40, "machine-learning-model")
    assert model["properties"] == [{"name": "sauron:runs-its-own-code", "value": "true"}]


def test_an_archive_without_a_version_is_refused():
    with pytest.raises(ValueError, match="inkscape"):
        add_components({"components": []}, {"inkscape.tar.xz": "ab"}, [])


def test_every_source_built_tool_of_the_image_gets_a_name_and_version():
    sources = read_native_sources("docker/native-sources.sha256")
    added = add_components({}, sources, [])["components"]
    versions = {c["name"]: c["version"] for c in added}
    assert len(versions) == len(sources) == 10
    assert versions["libvisio"] == "0.1.8" and versions["libsigc++"] == "2.12.1" and versions["dejavu-fonts-ttf"] == "2.37"
