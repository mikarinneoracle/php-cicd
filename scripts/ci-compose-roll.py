#!/usr/bin/env python3
"""Preview or roll the application image in an existing CI Compose group."""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


SECRET_FILE = "/secrets/connection.txt"
APP_LOG_DIR = "/var/log/php-cicd"
LOG_FILE = "/var/log/app.log"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def fields(source, keys):
    return {key: source[key] for key in keys.split() if source.get(key) is not None}


def image_repository(image):
    host, _, artifact = image.partition("/")
    if host == "fra.ocir.io":
        host = "eu-frankfurt-1.ocir.io"
    return host + "/" + artifact.split("@", 1)[0].split(":", 1)[0]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalCompose:
    def __init__(self, base, config_id):
        url = urllib.parse.urlsplit(base)
        require(url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
                and not (url.username or url.password or url.path.rstrip("/") or url.query or url.fragment),
                "Run the workflow on a trusted runner with the CI Compose API on loopback")
        self.base = base.rstrip("/")
        self.query = {"configId": config_id}
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def call(self, endpoint, payload=None, **params):
        req = urllib.request.Request(
            f"{self.base}{endpoint}?{urllib.parse.urlencode({**self.query, **params})}",
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.http.open(req, timeout=60) as response:
            result = json.load(response)
        require(result.get("success", True), "The CI Compose request did not succeed")
        return result

    def master(self, group_id, compartment_id):
        items = self.call("/api/oci/container-instances", compartmentId=compartment_id)["data"]
        matches = [item for item in items if item["lifecycleState"] == "ACTIVE"
                   and item["compartmentId"] == compartment_id
                   and (item.get("freeformTags") or {}).get("ciComposeGroup") == group_id
                   and (item.get("freeformTags") or {}).get("ciComposeRole") == "master"]
        require(len(matches) == 1, "Expected exactly one active master in the configured group")
        return matches[0]

    def snapshot(self, instance_id):
        instance = self.call(f"/api/oci/container-instances/{instance_id}")["data"]
        containers = [self.call(f"/api/oci/containers/{item['containerId']}")["data"]
                      for item in instance["containers"]]
        vnics = [self.call(f"/api/oci/networking/vnics/{item['vnicId']}")["data"]
                 for item in instance["vnics"]]
        return instance, containers, vnics


def check_health(api, instance, group):
    health = api.call(f'/api/oci/container-instances/{instance["id"]}/autoscaling')
    members = health["members"]
    require(health["groupId"] == group and health["stateMode"] == "runtime"
            and not health.get("stale") and not health["rollingUpdate"]
            and health["loadBalancerState"] == "ACTIVE" and len(members) >= 2
            and all(m["backendHealth"] == "OK" and m["lifecycleState"] == "ACTIVE" for m in members),
            "The CI Compose group must have at least two healthy backends and no active rollout")
    return health


def find_app(containers, app_name):
    matches = [container for container in containers if container["displayName"] == app_name]
    require(len(matches) == 1, "The selected application container is missing or ambiguous")
    return matches[0]


def sidecar_mounts(containers, app, volumes):
    def sidecar(image_fragment):
        matches = [c for c in containers if image_fragment in c["imageUrl"]]
        require(len(matches) == 1, "The expected VaultReader or application LogWriter is missing or ambiguous")
        return matches[0]

    def mounted_volume(container, mount_path):
        matches = [m["volumeName"] for m in container.get("volumeMounts") or [] if m["mountPath"] == mount_path]
        require(len(matches) == 1, "A required sidecar mount is missing")
        return matches[0]

    vault, log = sidecar("/ci-sidecar-vault:"), sidecar("/ci-sidecar-log:")
    vault_env, log_env = vault["environmentVariables"], log["environmentVariables"]
    require(vault_env.get("secret_ocid", "").startswith("ocid1.vaultsecret.")
            and vault_env.get("secrets_file") == SECRET_FILE,
            "VaultReader needs a Secret OCID and /secrets/connection.txt")
    require(log_env.get("log_ocid", "").startswith("ocid1.log.")
            and log_env.get("log_file") == LOG_FILE and log_env.get("log_header"),
            "LogWriter needs its log OCID, header and /var/log/app.log")
    secret_volume = mounted_volume(app, "/secrets")
    log_volume = mounted_volume(app, APP_LOG_DIR)
    volume_names = {volume["name"] for volume in volumes}
    require(secret_volume != log_volume and {secret_volume, log_volume} <= volume_names,
            "Use distinct shared connection and log volumes")
    app_env = app.get("environmentVariables") or {}
    require(not any(key.startswith(("DB_", "CACHE_")) and key not in ("DB_TLS_MODE", "DB_CA_FILE") for key in app_env)
            and "PHP_CICD_CONNECTION_FILE" not in app_env,
            "Keep application connection settings in Vault")
    require(app_env.get("PHP_CICD_VAULT_CONFIG_FILE", SECRET_FILE) == SECRET_FILE
            and app_env.get("PHP_CICD_APP_LOG", f"{APP_LOG_DIR}/app.log") == f"{APP_LOG_DIR}/app.log"
            and not app.get("command") and not app.get("arguments"),
            "Use the documented sidecar paths and the default application startup command")

    def mount(volume, path, read_only=False):
        return {"volumeName": volume, "mountPath": path, "isReadOnly": read_only}

    expected = {
        app["displayName"]: [mount(secret_volume, "/secrets", True), mount(log_volume, APP_LOG_DIR)],
        vault["displayName"]: [mount(secret_volume, "/secrets")],
        log["displayName"]: [mount(log_volume, "/var/log")],
    }
    return expected, {secret_volume, log_volume}


def apply_sidecar_mounts(containers, expected, shared):
    for container in containers:
        intended = expected.get(container["displayName"], [])
        existing = container["volumeMounts"]
        if not intended:
            continue
        other = [mount for mount in existing if mount["volumeName"] not in shared]
        require({m["mountPath"] for m in other}.isdisjoint(m["mountPath"] for m in intended),
                "A custom mount conflicts with the expected sidecar path")
        container["volumeMounts"] = other + intended


def create_container(container, tags):
    context = {key: value for key, value in (container.get("securityContext") or {}).items() if value is not None}
    if context.get("seLinuxOptions") == {"type": None}:
        context.pop("seLinuxOptions")
    require(all(value is False or value in ([], {}, "LINUX") for value in context.values())
            and not container.get("isResourcePrincipalDisabled")
            and not container.get("healthChecks") and not container.get("workingDirectory"),
            "The CI Compose rolling API cannot preserve this container's advanced options")
    result = fields(container, "displayName imageUrl environmentVariables command arguments resourceConfig")
    result["volumeMounts"] = [fields(mount, "volumeName mountPath subPath isReadOnly partition")
                             for mount in container.get("volumeMounts") or []]
    result["freeformTags"] = tags
    return result


def prepare(snapshot, config, app_name, repository, digest):
    instance, containers, vnics = snapshot
    require(instance["compartmentId"] == config["compartmentId"] and instance["lifecycleState"] == "ACTIVE",
            "The master must still be active in the selected compartment")
    require(len(vnics) == 1 and not vnics[0].get("publicIp") and vnics[0]["subnetId"] == config["subnetId"],
            "The active master must use the private subnet in the selected configuration")
    require(not instance.get("imagePullSecrets") and not instance.get("dnsConfig"),
            "Use resource-principal image pulls and the default instance DNS settings")
    volumes = instance.get("volumes") or []
    require(all(v["volumeType"] == "EMPTYDIR" for v in volumes), "This workflow supports EMPTYDIR volumes")
    containers = [c for c in containers if "CI_COMPOSE_AUTOSCALING" not in (c.get("environmentVariables") or {})]
    app = find_app(containers, app_name)
    require(image_repository(app["imageUrl"]) == image_repository(repository),
            "The live application uses a different image repository")
    expected_mounts, shared_volumes = sidecar_mounts(containers, app, volumes)
    tags = {key: value for key, value in instance["freeformTags"].items() if not key.startswith("ciCompose")}
    encoded_name = urllib.parse.quote(app_name, safe="").replace(".", "%2E")
    require(str(tags.get(app_name, tags.get(encoded_name))) == "80", "Configure the app HTTP port as 80")
    payload = {
        "redeployMasterId": instance["id"],
        "displayName": instance["displayName"],
        "compartmentId": config["compartmentId"],
        "shape": instance["shape"],
        "shapeConfig": fields(instance["shapeConfig"], "ocpus memoryInGBs"),
        "vnics": [{**fields(vnics[0], "subnetId nsgIds skipSourceDestCheck"), "purpose": "PRIMARY"}],
        "containers": [create_container(c, tags) for c in containers],
        "volumes": [fields(volume, "name volumeType backingStore") for volume in volumes],
        "freeformTags": tags,
        "logGroupId": config["logGroupId"],
        "containerRestartPolicy": instance["containerRestartPolicy"],
    }
    desired_image = f"{repository}@{digest}"
    replacement = find_app(payload["containers"], app_name)
    replacement["imageUrl"] = desired_image
    replacement["environmentVariables"] = {
        **(replacement.get("environmentVariables") or {}), "RELEASE_ID": digest.split(":")[1][:16],
    }
    apply_sidecar_mounts(payload["containers"], expected_mounts, shared_volumes)
    return payload, desired_image, expected_mounts, shared_volumes


def verify_members(api, health, app_name, desired_image, nsg_ids, expected_mounts, shared_volumes):
    def mount_signature(mount):
        return (mount["volumeName"], mount["mountPath"], bool(mount.get("isReadOnly")),
                mount.get("subPath"), mount.get("partition"))

    for member in health["members"]:
        _, containers, vnics = api.snapshot(member["id"])
        observed_image = find_app(containers, app_name)["imageUrl"]
        if "@" not in observed_image or image_repository(observed_image) != image_repository(desired_image) \
                or observed_image.split("@", 1)[1] != desired_image.split("@", 1)[1]:
            return False
        for name, mounts in expected_mounts.items():
            observed = find_app(containers, name).get("volumeMounts") or []
            actual = [mount_signature(m) for m in observed if m["volumeName"] in shared_volumes]
            if len(actual) != len(mounts) or set(actual) != {mount_signature(m) for m in mounts}:
                return False
        require(len(vnics) == 1 and set(vnics[0].get("nsgIds") or []) == nsg_ids,
                "A backend does not have the original application NSGs")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["preview", "roll"])
    parser.add_argument("--digest", required=True)
    args = parser.parse_args()
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", args.digest), "Use a sha256 image digest")
    group, config_id = os.environ["CI_COMPOSE_GROUP_ID"], os.environ["CI_COMPOSE_CONFIG_ID"]
    region, compartment = os.environ["OCI_REGION"], os.environ["OCI_COMPARTMENT_OCID"]
    app_name, repository = os.environ["CI_COMPOSE_APP_NAME"], os.environ["OCI_APP_IMAGE_REPOSITORY"]
    require(re.fullmatch(r"[a-z0-9-]+\.ocir\.io/[a-z0-9]+/[a-z0-9][a-z0-9._/-]*", repository),
            "Use an OCIR repository path without a tag or digest")
    api = LocalCompose(os.getenv("CI_COMPOSE_URL") or "http://127.0.0.1:3000", config_id)
    api.call("/api/health")
    config_endpoint = f"/api/configs/{urllib.parse.quote(config_id, safe='')}"
    selected = api.call(config_endpoint)["config"]
    config = selected["config"]
    require(config.get("region") == region and config.get("compartmentId") == compartment,
            "The selected CI Compose configuration is outside the expected scope")
    api.query["region"] = region
    if config.get("ociConfigProfile"):
        api.query["profile"] = config["ociConfigProfile"]
    if config_path := config.get("ociConfigFile") or config.get("ociConfigPath"):
        api.query["configPath"] = config_path

    master = api.master(group, compartment)
    health = check_health(api, master, group)
    settings = api.call(f'/api/oci/container-instances/{master["id"]}/autoscaling/configuration')["settings"]
    require(settings.get("health", {}).get("path") == "/ready" and settings["health"].get("port") == 80
            and settings["health"].get("status") == 200 and not selected["projectResources"].get("apiGateway"),
            "This workflow expects the demo's HTTP /ready group without an API Gateway")
    snapshot = api.snapshot(master["id"])
    payload, desired_image, expected_mounts, shared_volumes = prepare(snapshot, config, app_name, repository, args.digest)
    nsg_ids = set(snapshot[2][0].get("nsgIds") or [])
    api.call("/api/oci/container-instances/validate", payload)
    print(f"Validated CI Compose deployment with {len(health['members'])} healthy backends.", flush=True)
    if verify_members(api, health, app_name, desired_image, nsg_ids, expected_mounts, shared_volumes):
        print("All backends already use the requested digest and expected sidecar mounts.")
        return
    if args.operation == "preview":
        print("The live group is ready to roll to the requested digest.")
        return

    require(api.call(config_endpoint)["config"]["revision"] == selected["revision"],
            "The selected CI Compose configuration changed during validation; preview again")
    submitted = api.call("/api/oci/container-instances", payload)["job"]
    require(submitted["groupId"] == group, "Unexpected CI Compose rollout group")
    job_id = submitted["id"]
    print(f"Queued CI Compose rollout {job_id}.", flush=True)
    deadline = time.monotonic() + 70 * 60
    while time.monotonic() < deadline:
        job = api.call(f"/api/autoscaling/rolling-updates/{job_id}")["job"]
        if job["status"] == "complete":
            final = check_health(api, api.master(group, compartment), group)
            require(final["loadBalancerId"] == health["loadBalancerId"], "The load balancer changed")
            require(len(final["members"]) == len(health["members"]), "The backend count changed")
            require(verify_members(api, final, app_name, desired_image, nsg_ids, expected_mounts, shared_volumes),
                    "A backend has an unexpected digest or sidecar mount")
            print(f"Verified the digest, sidecar mounts and NSGs on {len(final['members'])} healthy backends behind the same LB.")
            return
        require(job["status"] == "running", "CI Compose stopped the rollout; inspect its progress and resume there")
        time.sleep(10)
    raise ValueError("Timed out waiting for CI Compose; inspect the saved job before dispatching again")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Avoid writing OCI errors or live deployment data to GitHub logs.
        if isinstance(error, urllib.error.HTTPError):
            print(f"CI Compose API returned HTTP {error.code}.", file=sys.stderr)
        elif type(error) is ValueError:
            print(str(error), file=sys.stderr)
        else:
            print(f"CI Compose deployment failed ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
