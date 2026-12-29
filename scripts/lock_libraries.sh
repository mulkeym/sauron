#!/usr/bin/env bash
# Write the lists of exact library versions that the image is built from.
#
#   scripts/lock_libraries.sh             keep today's versions where requirements.txt allows them
#   scripts/lock_libraries.sh --upgrade   take the newest versions it allows
#
# Run it after changing requirements.txt. It needs Python 3 with pip, on any system.
set -euo pipefail
cd "$(dirname "$0")/.."
UV_VERSION=0.14.0

tools="$(mktemp -d)"
trap 'rm -rf "$tools"' EXIT
python3 -m pip install --quiet --disable-pip-version-check --target "$tools" "uv==${UV_VERSION}"

lock() {
  "$tools/bin/uv" pip compile --quiet --no-config --python-version 3.13 \
    --python-platform x86_64-manylinux_2_28 --torch-backend cpu --generate-hashes \
    --custom-compile-command scripts/lock_libraries.sh "$@"
}

# Left out: opencv-python and pikepdf are built from source (docker/source-built-wheels.txt),
# and Sauron does not use hf-xet, a second way to download models.
lock requirements.txt -c constraints-security.txt -c docker/source-built-wheels.txt \
  --no-emit-package opencv-python --no-emit-package opencv-contrib-python \
  --no-emit-package pikepdf --no-emit-package hf-xet \
  "$@" -o requirements.lock.txt

# The test tools, without the libraries that the image has anyway.
in_image="$(sed -nE 's/^([a-z0-9._-]+)==.*/--no-emit-package \1/p' requirements.lock.txt)"
# shellcheck disable=SC2086
lock requirements-test.txt -c requirements.lock.txt $in_image "$@" -o requirements-test.lock.txt

# The tools that install the list. langdetect has no ready-made package, so pip builds it
# with this setuptools instead of fetching the newest one unchecked.
printf 'pip\nsetuptools\n' | lock - -c requirements.lock.txt -c constraints-security.txt \
  "$@" -o docker/install-tools.txt
