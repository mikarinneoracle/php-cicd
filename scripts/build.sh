#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  test)
    export APP_IMAGE=php-cicd:ci
    export COMPOSE_PROJECT_NAME="php-cicd-test-$$"
    docker build --provenance=false --tag "$APP_IMAGE" .
    docker run --rm "$APP_IMAGE" php -l /var/www/html/index.php
    trap 'docker compose down --volumes' EXIT
    docker compose up -d
    if ! bash scripts/test.sh; then
      docker compose logs --tail=30
      exit 1
    fi
    ;;
  publish)
    : "${OCI_REGION:?Set OCI_REGION}"
    : "${OCIR_USERNAME:?Set OCIR_USERNAME}"
    : "${OCIR_AUTH_TOKEN:?Set OCIR_AUTH_TOKEN}"
    : "${IMAGE_TAG:?Set IMAGE_TAG to the full commit SHA}"

    if [[ ! "$OCI_REGION" =~ ^[a-z]{2}-[a-z0-9-]+-[0-9]+$ || ! "$IMAGE_TAG" =~ ^[a-f0-9]{40}$ || "$OCIR_USERNAME" != */* ]]; then
      echo "Expected an OCI region identifier, a Git commit SHA and an OCIR login with namespace." >&2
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
      echo "Run the test build on a linux/amd64 runner before publishing." >&2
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
      printf 'image=%s@%s\n' "$image" "$digest" >> "$GITHUB_OUTPUT"
    fi
    ;;
  *)
    echo "Usage: bash scripts/build.sh test|publish" >&2
    exit 2
    ;;
esac
