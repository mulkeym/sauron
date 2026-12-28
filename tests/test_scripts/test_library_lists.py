"""The image is built from lists of exact versions. These tests keep the lists honest."""
import pytest
from packaging.utils import canonicalize_name

from scripts.library_lists import read_list, wanted_libraries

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
