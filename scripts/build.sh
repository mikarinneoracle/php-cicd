#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  build)
    artifact=${APP_IMAGE:-php-cicd:ci}
    revision=$(git rev-parse HEAD)
    docker build --target "${APP_BUILD_TARGET:-classic}" --provenance=false --label "org.opencontainers.image.revision=$revision" --tag "$artifact" .
    docker run --rm --entrypoint php "$artifact" -l /var/www/html/index.php
    for script in database bootstrap probe sidecar-config app-log; do
      docker run --rm --entrypoint php "$artifact" -l "/opt/php-cicd/$script.php"
    done
    ;;
  publish)
    : "${OCI_REGION:?Set OCI_REGION}"
    : "${OCIR_USERNAME:?Set OCIR_USERNAME}"
    : "${OCIR_AUTH_TOKEN:?Set OCIR_AUTH_TOKEN}"
    : "${IMAGE_TAG:?Set IMAGE_TAG to the full commit SHA or ci-compose-<SHA>}"

    if [[ ! "$OCI_REGION" =~ ^[a-z]{2}-[a-z0-9-]+-[0-9]+$ || ! "$IMAGE_TAG" =~ ^(ci-compose-)?[a-f0-9]{40}$ || "$OCIR_USERNAME" != */* ]]; then
      echo "Expected an OCI region identifier, an optionally prefixed Git commit SHA and an OCIR login with namespace." >&2
      exit 1
    fi

    host="${OCI_REGION}.ocir.io"
    image="$host/${OCIR_USERNAME%%/*}/${OCIR_REPOSITORY:-php-cicd}"
    if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
      printf '::add-mask::%s\n' "${OCIR_USERNAME%%/*}"
    fi
    workdir=$(mktemp -d)
    export DOCKER_CONFIG="$workdir/docker"
    trap 'rm -rf "$workdir"' EXIT
    mkdir -m 700 "$DOCKER_CONFIG"

    printf '%s' "$OCIR_AUTH_TOKEN" | docker login "$host" -u "$OCIR_USERNAME" --password-stdin
    artifact=${APP_IMAGE:-php-cicd:ci}
    if [[ "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$artifact")" != "linux/amd64" ]]; then
      echo "Build the image on a linux/amd64 runner before publishing." >&2
      exit 1
    fi
    docker image tag "$artifact" "$image:$IMAGE_TAG"
    docker image push "$image:$IMAGE_TAG" | tee "$workdir/push.log"
    digest=$(awk '$2 == "digest:" { print $3 }' "$workdir/push.log")
    if [[ ! "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]; then
      echo "Could not read the pushed image digest." >&2
      exit 1
    fi
    printf '%s@%s\n' "$image" "$digest"
    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      printf 'image=%s@%s\ndigest=%s\n' "$image" "$digest" "$digest" >> "$GITHUB_OUTPUT"
    fi
    ;;
  *)
    echo "Usage: bash scripts/build.sh build|publish" >&2
    exit 2
    ;;
esac
