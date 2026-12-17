#!/usr/bin/env python3
"""Roll a CI Compose group using its Resource Manager export as the template."""

import argparse
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile


APP_FILE = "/secrets/connection.txt"
LOG_FILE = "/var/log/app.log"
APP_LOG_MOUNT = "/var/log/php-cicd"
LIMIT = 5 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def stack_document(archive_bytes):
    require(len(archive_bytes) <= LIMIT, "The stack archive is too large")
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        entries = [item for item in archive.infolist() if item.filename == "main.tf.json"]
        require(len(entries) == 1 and entries[0].file_size <= LIMIT,
                "Export a managed CI Compose group with main.tf.json at the ZIP root")
        return json.loads(archive.read(entries[0]))


def fetch_stack(stack_id, compartment_id):
    from deploy import config
    import oci

    client = oci.resource_manager.ResourceManagerClient(config())
    stack = client.get_stack(stack_id).data
    require(stack.compartment_id == compartment_id and stack.lifecycle_state == "ACTIVE",
            "The active Resource Manager stack must be in the selected compartment")
    require(stack.config_source.config_source_type == "ZIP_UPLOAD", "Use a ZIP-upload stack")
    jobs = oci.pagination.list_call_get_all_results(
        client.list_jobs, compartment_id=compartment_id, stack_id=stack_id
    ).data
    require(not any(job.operation == "APPLY" for job in jobs),
            "Use the export as a template stack with no Terraform Apply jobs")
    return stack_document(client.get_stack_tf_config(stack_id).data.content)


def application_containers(master):
    return [c for c in master["containers"]
            if "CI_COMPOSE_AUTOSCALING" not in c.get("environment_variables", {})]


def master_template(document, compartment_id, region):
    require(document["variable"]["region"]["default"] == region,
            "The exported template must target the selected region")
    resources = document["resource"]["oci_container_instances_container_instance"]
    master = resources["master"]
    require(master["compartment_id"] == compartment_id, "The template is outside the selected compartment")
    require(resources["replica"]["count"] >= 1, "The exported group must have at least two instances")
    health = document["locals"]["controller_settings"]["health"]
    require(health["path"] == "/ready" and health["port"] == 80 and health["status"] == 200,
            "Configure the exported LB readiness check as HTTP /ready on port 80")
    return master


def image_repository(image):
    host, _, artifact = image.partition("/")
    return host + "/" + artifact.split("@", 1)[0].split(":", 1)[0]


def validate_sidecars(containers, app, volumes):
    def one_sidecar(image_fragment, path_key, path):
        matches = [c for c in containers if image_fragment in c["image_url"]
                   and c.get("environment_variables", {}).get(path_key) == path]
        require(len(matches) == 1, "The expected VaultReader or application LogWriter is missing or ambiguous")
        return matches[0]

    def mounted_volume(container, mount_path):
        matches = [m["volume_name"] for m in container.get("volume_mounts", []) if m["mount_path"] == mount_path]
        require(len(matches) == 1, "A required sidecar mount is missing")
        return matches[0]

    vault = one_sidecar("/ci-sidecar-vault:", "secrets_file", APP_FILE)
    log = one_sidecar("/ci-sidecar-log:", "log_file", LOG_FILE)
    ve, le = vault["environment_variables"], log["environment_variables"]
    require(ve.get("secret_ocid", "").startswith("ocid1.vaultsecret.") and ve.get("secrets_file") == APP_FILE,
            "VaultReader needs a Secret OCID and /secrets/connection.txt")
    require(le.get("log_ocid", "").startswith("ocid1.log.") and le.get("log_file") == LOG_FILE
            and le.get("log_header"), "LogWriter needs its log OCID, header and /var/log/app.log")
    secret_volume = mounted_volume(app, "/secrets")
    log_volume = mounted_volume(app, APP_LOG_MOUNT)
    require(secret_volume == mounted_volume(vault, "/secrets") and
            log_volume == mounted_volume(log, "/var/log") and secret_volume != log_volume,
            "The app and sidecars must share the two designated volumes")
    by_name = {v["name"]: v for v in volumes}
    require(all(by_name[name]["volume_type"] == "EMPTYDIR" for name in (secret_volume, log_volume)),
            "Use EMPTYDIR for the connection and log volumes")
    app_env = app.get("environment_variables", {})
    require(not any(key in app_env for key in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME",
                                               "CACHE_HOST", "CACHE_PASSWORD", "PHP_CICD_CONNECTION_FILE")),
            "Keep connection settings in Vault and use the sidecar image entrypoint")
    require(app_env.get("PHP_CICD_VAULT_CONFIG_FILE", APP_FILE) == APP_FILE
            and app_env.get("PHP_CICD_APP_LOG", f"{APP_LOG_MOUNT}/app.log") == f"{APP_LOG_MOUNT}/app.log",
            "Use the documented Vault and application log paths")
    require(not app.get("command") and not app.get("arguments"),
            "The app container must use the sidecar image startup command")


def compare_templates(exported, live, app_name):
    def relevant(template):
        containers = sorted(application_containers(template), key=lambda c: c["display_name"])
        normal = []
        for container in containers:
            item = {k: v for k, v in container.items() if k != "freeform_tags"}
            if item["display_name"] == app_name:
                item.pop("image_url")
                item["environment_variables"] = {
                    k: v for k, v in item.get("environment_variables", {}).items() if k != "RELEASE_ID"
                }
            normal.append(item)

        return {
            "shape": template["shape"],
            "shape_config": template["shape_config"],
            "vnics": template["vnics"],
            "volumes": template.get("volumes", []),
            "containers": normal,
            "ordinary_tags": ordinary_tags(template),
        }
    require(relevant(exported) == relevant(live),
            "The stack differs from the current CI Compose group; export it again before rolling")


def ordinary_tags(template):
    # The server assigns a new revision and controller metadata for each rollout.
    return {k: v for k, v in template.get("freeform_tags", {}).items() if not k.startswith("ciCompose")}


def camel(key):
    return "".join(part if i == 0 else {"gbs": "GBs"}.get(part, part.title())
                   for i, part in enumerate(key.split("_")))


def fields(source, keys):
    return {camel(k): source[k] for k in keys.split() if k in source}


def create_container(block, tags):
    data = fields(block, "display_name image_url environment_variables command arguments")
    if "environmentVariables" in data:
        data["environmentVariables"] = {
            k: v.replace("$${", "${").replace("%%{", "%{") for k, v in data["environmentVariables"].items()
        }
    data["freeformTags"] = tags
    if block.get("resource_config"):
        data["resourceConfig"] = fields(block["resource_config"][0], "memory_limit_in_gbs vcpus_limit")
    data["volumeMounts"] = [fields(m, "volume_name mount_path sub_path is_read_only partition")
                            for m in block.get("volume_mounts", [])]
    # The current rolling REST route does not round-trip these container options.
    security = block.get("security_context") or []
    require(not any(any(v not in (False, None, [], {}, "LINUX") for v in item.values()) for item in security)
            and not block.get("health_checks") and not block.get("working_directory")
            and not block.get("is_resource_principal_disabled"),
            "The CI Compose rolling API cannot preserve this container's advanced options")
    return data


def prepare(exported, live, instance, config, app_name, repository, digest):
    compare_templates(exported, live, app_name)
    containers = application_containers(exported)
    apps = [c for c in containers if c["display_name"] == app_name]
    require(len(apps) == 1, "The selected application container is missing or ambiguous")
    validate_sidecars(containers, apps[0], exported.get("volumes", []))
    require(image_repository(apps[0]["image_url"]) == repository, "The image repository differs from the export")

    live_app = next(c for c in application_containers(live) if c["display_name"] == app_name)
    require(image_repository(live_app["image_url"]) == repository, "The live app uses another image repository")
    if live_app["image_url"] == f"{repository}@{digest}":
        return None

    require(len(exported["vnics"]) == 1 and not exported["vnics"][0].get("is_public_ip_assigned"),
            "This workflow requires a single private app VNIC")
    require(all(v["volume_type"] == "EMPTYDIR" for v in exported["volumes"]),
            "This workflow supports EMPTYDIR volumes")
    require(not exported.get("dns_config"), "This workflow cannot preserve custom DNS settings")

    tags = ordinary_tags(exported)
    require(str(tags.get(app_name, tags.get(urllib.parse.quote(app_name, safe="")))) == "80",
            "Export the app with its HTTP port tag set to 80")
    payload = {
        "redeployMasterId": instance["id"],
        "displayName": instance["displayName"],
        "compartmentId": config["compartmentId"],
        "shape": exported["shape"],
        "shapeConfig": fields(exported["shape_config"][0], "ocpus memory_in_gbs"),
        "vnics": [fields(exported["vnics"][0], "subnet_id nsg_ids skip_source_dest_check")],
        "containers": [create_container(c, tags) for c in containers],
        "volumes": [fields(v, "name volume_type backing_store") for v in exported["volumes"]],
        "freeformTags": tags,
        "logGroupId": config.get("logGroupId"),
        "containerRestartPolicy": live["container_restart_policy"],
    }
    app = next(c for c in payload["containers"] if c["displayName"] == app_name)
    app["imageUrl"] = f"{repository}@{digest}"
    app["environmentVariables"] = {
        **app.get("environmentVariables", {}),
        "RELEASE_ID": digest.removeprefix("sha256:")[:16],
    }
    return payload


class LocalCompose:
    def __init__(self, base, config_id):
        url = urllib.parse.urlsplit(base)
        require(url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
                and not (url.username or url.password or url.path.rstrip("/") or url.query or url.fragment),
                "Run the workflow on a trusted runner with the CI Compose API on loopback")
        self.base = base.rstrip("/")
        self.query = {"configId": config_id}
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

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
        masters = [i for i in items if i["lifecycleState"] == "ACTIVE" and i["compartmentId"] == compartment_id
                   and (i.get("freeformTags") or {}).get("ciComposeGroup") == group_id
                   and (i.get("freeformTags") or {}).get("ciComposeRole") == "master"]
        require(len(masters) == 1, "Expected exactly one active master in the configured group")
        return masters[0]


def check_health(api, instance, group):
    health = api.call(f'/api/oci/container-instances/{instance["id"]}/autoscaling')
    members = health["members"]
    require(health["groupId"] == group and health["stateMode"] == "runtime"
            and not health.get("stale") and not health["rollingUpdate"]
            and health["loadBalancerState"] == "ACTIVE" and len(members) >= 2
            and all(m["backendHealth"] == "OK" and m["lifecycleState"] == "ACTIVE" for m in members),
            "The CI Compose group must have at least two healthy backends and no active rollout")
    return health


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["preview", "roll"])
    parser.add_argument("--digest", required=True)
    args = parser.parse_args()
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", args.digest), "Use a sha256 image digest")
    group, config_id = os.environ["CI_COMPOSE_GROUP_ID"], os.environ["CI_COMPOSE_CONFIG_ID"]
    region, compartment = os.environ["OCI_REGION"], os.environ["OCI_COMPARTMENT_OCID"]
    app_name, repository = os.environ["CI_COMPOSE_APP_NAME"], os.environ["OCI_APP_IMAGE_REPOSITORY"]
    api = LocalCompose(os.getenv("CI_COMPOSE_URL", "http://127.0.0.1:3000"), config_id)
    api.call("/api/health")
    config = api.call(f"/api/configs/{urllib.parse.quote(config_id, safe='')}")["config"]["config"]
    require(config.get("region") == region and config.get("compartmentId") == compartment,
            "The selected CI Compose configuration is outside the expected scope")
    api.query["region"] = region
    if config.get("ociConfigProfile"):
        api.query["profile"] = config["ociConfigProfile"]
    if config_path := config.get("ociConfigFile") or config.get("ociConfigPath"):
        api.query["configPath"] = config_path

    instance = api.master(group, compartment)
    health = check_health(api, instance, group)
    stack = fetch_stack(os.environ["OCI_RM_STACK_ID"], compartment)
    live_export = api.call(f'/api/oci/container-instances/{instance["id"]}/autoscaling/terraform-export')
    exported = master_template(stack, compartment, region)
    live = master_template(json.loads(live_export["terraformConfig"]), compartment, region)
    payload = prepare(exported, live, instance, config, app_name, repository, args.digest)
    if payload is None:
        print("The requested digest is already deployed.")
        return

    print(f"Validated stack and CI Compose scope with {len(health['members'])} healthy backends.", flush=True)
    if args.operation == "preview":
        return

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
            for member in final["members"]:
                details = api.call(f'/api/oci/container-instances/{member["id"]}')["data"]
                refs = [c["containerId"] for c in details["containers"] if c["displayName"] == app_name]
                require(len(refs) == 1, "Expected one app container on each backend")
                container = api.call(f"/api/oci/containers/{refs[0]}")["data"]
                require(container["imageUrl"] == f"{repository}@{args.digest}", "A backend has an unexpected digest")
            print(f"Verified the new digest on all {len(final['members'])} healthy backends.")
            return
        require(job["status"] == "running", "CI Compose stopped the rollout; inspect its progress and resume there")
        time.sleep(10)
    raise ValueError("Timed out waiting for CI Compose; inspect the saved job before dispatching again")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # OCI errors and export/API payloads can contain deployment configuration.
        if isinstance(error, urllib.error.HTTPError):
            print(f"CI Compose API returned HTTP {error.code}.", file=sys.stderr)
        elif type(error) is ValueError:
            print(str(error), file=sys.stderr)
        else:
            print(f"CI Compose deployment failed ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
