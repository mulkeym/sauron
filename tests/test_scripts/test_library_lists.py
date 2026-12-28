"""The image is built from lists of exact versions. These tests keep the lists honest."""
import json

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from scripts.library_lists import differences, fixes, held_back, main, read_list, wanted_libraries

# Built from source, or replaced by a library that is.
REPLACED = {"opencv-python", "opencv-contrib-python", "pikepdf", "hf-xet"}


def test_a_line_without_an_exact_version_or_checksum_is_refused(tmp_path):
    for line in ("lxml>=6.0", "lxml==6.1.3"):
        (tmp_path / "list.txt").write_text(line + "\n")
        with pytest.raises(ValueError, match="lxml"):
            read_list(tmp_path / "list.txt")


def test_a_list_is_read_with_its_comments_and_wrapped_lines(tmp_path):
    (tmp_path / "list.txt").write_text(
        "# made by a script\nPy_Yaml==6.0.3 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n    # via lxml\ntorch==2.14.0+cpu --hash=sha256:cc\n")
    assert read_list(tmp_path / "list.txt") == {"py-yaml": "6.0.3", "torch": "2.14.0+cpu"}


def test_every_wanted_library_is_locked_within_its_limits():
    locked = read_list("requirements.lock.txt")
    wanted = wanted_libraries("requirements.txt")
    assert [r.name for r in wanted if canonicalize_name(r.name) not in locked] == []
    limits = wanted + wanted_libraries("constraints-security.txt")
    assert [f"{r} but {locked[n]}" for r in limits
            if (n := canonicalize_name(r.name)) in locked and locked[n] not in r.specifier] == []


def test_only_the_cpu_build_of_pytorch_is_locked():
    locked = read_list("requirements.lock.txt")
    assert locked["torch"].endswith("+cpu") and locked["torchvision"].endswith("+cpu")
    assert not [n for n in locked if n.startswith(("nvidia", "cuda"))]
    assert not REPLACED & set(locked)


def test_differences_name_what_is_missing_extra_or_another_version():
    assert differences({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"}) == [
        "b: 1 -> 2", "c: 1 -> none", "d: none -> 1"]


def test_the_image_gets_no_test_tools():
    assert not {"pytest", "pytest-asyncio"} & set(read_list("requirements.lock.txt"))
    assert {"pytest", "pytest-asyncio"} <= set(read_list("requirements-test.lock.txt"))


def test_an_image_that_differs_from_its_lists_is_refused(tmp_path, monkeypatch, capsys):
    (tmp_path / "libraries.txt").write_text("a==1 --hash=sha256:aa\n")
    (tmp_path / "built.txt").write_text("B_b==2 --hash=sha256:bb\n")
    check = ["check", str(tmp_path / "libraries.txt"), str(tmp_path / "built.txt")]
    monkeypatch.setattr("scripts.library_lists.installed", lambda: {"a": "1", "b-b": "2"})
    assert main(check) == 0
    monkeypatch.setattr("scripts.library_lists.installed", lambda: {"a": "1", "b-b": "2", "extra": "3"})
    assert main(check) == 1 and "extra: none -> 3" in capsys.readouterr().out


def test_unchanged_lists_have_no_changes(tmp_path, capsys):
    (tmp_path / "list.txt").write_text("a==1 --hash=sha256:aa\n")
    assert main(["changes", str(tmp_path / "list.txt"), str(tmp_path / "list.txt")]) == 0
    assert capsys.readouterr().out == ""


def test_a_library_that_is_held_back_is_named():
    wanted = [Requirement("a==1.0"), Requirement("b>=1,<2"), Requirement("c>=1")]
    assert held_back(wanted, {"a": "1.1", "b": "2.0", "c": "3.0"}) == [
        "a: newest is 1.1, requirements.txt allows ==1.0", "b: newest is 2.0, requirements.txt allows <2,>=1"]


def _finding(name, severity, fixed):
    return {"PkgName": name, "InstalledVersion": "1", "FixedVersion": fixed, "Severity": severity, "VulnerabilityID": "CVE-1"}


REPORT = {"Results": [
    {"Class": "lang-pkgs", "Vulnerabilities": [_finding("lxml", "HIGH", "2"), _finding("rich", "LOW", "2")]},
    {"Class": "os-pkgs", "Vulnerabilities": [_finding("openssl", "CRITICAL", "3"), _finding("zlib", "HIGH", "")]},
    {"Class": "os-pkgs"}]}


def test_fixes_are_split_into_libraries_and_system_packages():
    assert fixes(REPORT) == (["lxml 1 -> 2 (CVE-1, high)"], ["openssl 1 -> 3 (CVE-1, critical)"])


def test_the_daily_check_prints_what_can_be_fixed(tmp_path, capsys):
    (tmp_path / "report.json").write_text(json.dumps(REPORT))
    assert main(["fixes", str(tmp_path / "report.json")]) == 0
    assert capsys.readouterr().out == "library lxml 1 -> 2 (CVE-1, high)\nsystem openssl 1 -> 3 (CVE-1, critical)\n"
    (tmp_path / "report.json").write_text(json.dumps({"Results": []}))
    assert main(["fixes", str(tmp_path / "report.json")]) == 0
    assert capsys.readouterr().out == ""
