#!/usr/bin/env bash
# Set WOLFI_IMAGE in the Dockerfile to the newest base image and print the change, if there is one.
#
# The base image holds glibc, OpenSSL and zlib. Nothing else updates those.
set -euo pipefail
cd "$(dirname "$0")/.."

token="$(curl -fsS "https://cgr.dev/token?scope=repository:chainguard/wolfi-base:pull" \
  | sed -E 's/.*"token" *: *"([^"]+)".*/\1/')"
newest="$(curl -fsSI -H "Authorization: Bearer $token" -H "Accept: application/vnd.oci.image.index.v1+json" \
  "https://cgr.dev/v2/chainguard/wolfi-base/manifests/latest" \
  | tr -d '\r' | sed -nE 's/^[Dd]ocker-[Cc]ontent-[Dd]igest: (sha256:[0-9a-f]{64})$/\1/p')"
current="$(sed -nE 's/^ARG WOLFI_IMAGE=.*@(sha256:[0-9a-f]{64})$/\1/p' Dockerfile)"
if [ -z "$newest" ] || [ -z "$current" ]; then
  echo "could not read the newest base image or the one in the Dockerfile" >&2
  exit 1
fi
if [ "$newest" != "$current" ]; then
  sed -i.bak "s/$current/$newest/" Dockerfile && rm Dockerfile.bak
  echo "base image: ${current:7:12} -> ${newest:7:12}"
fi
