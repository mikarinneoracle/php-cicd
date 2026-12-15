#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  plan|apply|output) ;;
  *) echo "Usage: bash scripts/infra.sh plan|apply|output" >&2; exit 2 ;;
esac

: "${OCI_REGION:?Set OCI_REGION}"
: "${OCI_STATE_BUCKET:?Set OCI_STATE_BUCKET}"
: "${OCI_NAMESPACE:?Set OCI_NAMESPACE}"

umask 077
workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT

profile=$(python3 - "$workdir" <<'PY'
import configparser
import os
from pathlib import Path
import sys

workdir = Path(sys.argv[1])
config = configparser.ConfigParser(interpolation=None)
config_text = os.environ.get("OCI_CLI_CONFIG")
config_path = Path(os.environ.get("OCI_CONFIG_PATH", "~/.oci/config")).expanduser()
profile_name = os.environ.get("OCI_CONFIG_PROFILE") or "DEFAULT"

if config_text:
    config.read_string(config_text)
else:
    with config_path.open() as config_file:
        config.read_file(config_file)

profile = config[profile_name]
if profile.get("security_token_file") or profile.get("pass_phrase"):
    sys.exit("Use an OCI API signing key profile without a session token or key passphrase.")

key = workdir / "api-key.pem"
if config_text:
    key_text = os.environ.get("OCI_API_PRIVATE_KEY")
    if not key_text:
        sys.exit("Set OCI_API_PRIVATE_KEY with the PEM for the selected OCI profile.")
    key.write_text(key_text.rstrip() + "\n")
else:
    key_path = Path(profile["key_file"]).expanduser()
    if not key_path.is_absolute():
        key_path = config_path.parent / key_path
    key.write_bytes(key_path.read_bytes())

if b"ENCRYPTED" in key.read_bytes().splitlines()[0]:
    sys.exit("Use an unencrypted OCI API signing key for this workflow.")

print(profile["tenancy"], profile["user"], profile["fingerprint"])
PY
)

read -r OCI_TENANCY_OCID OCI_USER_OCID OCI_FINGERPRINT <<< "$profile"
export OCI_TENANCY_OCID OCI_USER_OCID OCI_FINGERPRINT
export OCI_PRIVATE_KEY_PATH="$workdir/api-key.pem"
export OCI_tenancy_ocid="$OCI_TENANCY_OCID" OCI_user_ocid="$OCI_USER_OCID"
export OCI_fingerprint="$OCI_FINGERPRINT" OCI_private_key_path="$OCI_PRIVATE_KEY_PATH"
export OCI_region="$OCI_REGION"
unset OCI_CLI_CONFIG OCI_API_PRIVATE_KEY

export TF_IN_AUTOMATION=true
export TF_DATA_DIR="$workdir/terraform"
export TF_VAR_ocir_repository="${OCIR_REPOSITORY:-php-cicd}"

run_tf() {
  if [[ "${CI:-}" == "true" ]]; then
    if ! terraform -chdir=infra "$@" > "$workdir/terraform.log" 2>&1; then
      printf 'Terraform %s failed. Run it locally against the same state to inspect the diagnostic privately.\n' "$1" >&2
      return 1
    fi
  else
    terraform -chdir=infra "$@"
  fi
}

run_tf init -input=false -no-color \
  -backend-config="bucket=$OCI_STATE_BUCKET" \
  -backend-config="namespace=$OCI_NAMESPACE"

if [[ "$1" == output ]]; then
  terraform -chdir=infra output runtime
  exit
fi

export TF_VAR_compartment_id="${OCI_COMPARTMENT_OCID:?Set OCI_COMPARTMENT_OCID}"
: "${TF_VAR_mysql_admin_password:?Set TF_VAR_mysql_admin_password}"
: "${TF_VAR_cache_password:?Set TF_VAR_cache_password}"

plan="$workdir/infra.tfplan"
run_tf plan -input=false -no-color -lock-timeout=5m -out="$plan"
terraform -chdir=infra show -json "$plan" | jq -r '
  [.resource_changes[]? | select(.change.actions != ["no-op"])] |
  group_by(.change.actions | join("+")) |
  if length == 0 then "No resource changes."
  else .[] | "\(.[0].change.actions | join("+")): \(length)" end
'

if [[ "$1" == apply ]]; then
  run_tf apply -input=false -no-color -lock-timeout=5m "$plan"
fi
