#!/usr/bin/env python3
"""Start CI Compose on a hosted runner and save its private checkpoint to OCI."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from copy import deepcopy
from pathlib import Path

import oci
from deploy import config


ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = "http://127.0.0.1:3000"
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
# The pinned CI Compose server uses app.listen(PORT); bind it to loopback on CI.
START = """
const http = require('node:http');
const listen = http.Server.prototype.listen;
http.Server.prototype.listen = function(port, callback) {
  return listen.call(this, port, '127.0.0.1', callback);
};
// OCI GET adds these Linux defaults even when the original CREATE omitted them.
// Some tenancies reject the optional CREATE field. Preserve configured settings.
const { OciAdapter } = require('./server/autoscaling/oci');
const createChild = OciAdapter.prototype.createChild;
const isEmpty = (context, defaults) => context && Object.entries(context).every(([key, value]) =>
  Object.hasOwn(defaults, key) && (value == null || JSON.stringify(value) === JSON.stringify(defaults[key])));
OciAdapter.prototype.createChild = function(details, token) {
  const instance = structuredClone(details);
  if (isEmpty(instance.securityContext, { securityContextType: 'LINUX', fsGroup: null,
    fsGroupChangePolicy: 'ALWAYS', supplementalGroups: [], sysctls: [] })) delete instance.securityContext;
  for (const container of instance.containers) {
    if (isEmpty(container.securityContext, { securityContextType: 'LINUX',
      isNonRootUserCheckEnabled: false, isRootFileSystemReadonly: false })) delete container.securityContext;
  }
  return createChild.call(this, instance, token);
};
require('./server.js');
"""


class Checkpoint:
    def __init__(self, client, namespace, bucket, group):
        self.client = client
        self.location = (namespace, bucket, f"php-cicd/ci-compose/{group}/checkpoint.json")
        self.etag = None
        self.value = None

    def load(self):
        try:
            response = self.client.get_object(*self.location)
        except oci.exceptions.ServiceError as error:
            if error.status == 404:
                return None
            raise
        self.etag = response.headers["etag"]
        self.value = json.loads(response.data.content)
        return self.value

    def save(self, value):
        if self.value == value:
            return
        condition = {"if_match": self.etag} if self.etag else {"if_none_match": "*"}
        response = self.client.put_object(*self.location, json.dumps(value).encode(), **condition)
        self.etag = response.headers["etag"]
        self.value = value


def wait_for_server(process):
    for _ in range(30):
        if process.poll() is not None:
            raise RuntimeError("The CI Compose process exited during startup.")
        try:
            with urllib.request.urlopen(f"{LOOPBACK}/api/health", timeout=2) as response:
                if json.load(response).get("status") == "OK":
                    return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("CI Compose did not become ready.")


def read_job(directory, config_id, group, baseline):
    paths = [path for path in directory.glob("*.json") if path.stem != baseline and UUID.fullmatch(path.stem)]
    if len(paths) > 1:
        raise RuntimeError("Several rollouts appeared on the CI runner.")
    if not paths:
        return None
    job = json.loads(paths[0].read_bytes())
    if job["configId"] != config_id or job["plan"]["settings"]["groupId"] != group:
        raise RuntimeError("Checkpoint is outside the configured group.")
    return job


def repair_rejected_master(job, auth, compartment, group):
    if (job.get("error") != "OCI or validation error 404: User not whitelisted to use securityContext parameter"
            or not job.get("imageRollout") or not job.get("originalDeleted") or job.get("replacementId")
            or any(step.get("newId") or step.get("removed") for step in job["steps"])):
        raise RuntimeError("The group's previous rollout failed. Review its private checkpoint before deploying again.")
    context = job["plan"]["details"].get("securityContext") or {}
    defaults = {"securityContextType": "LINUX", "fsGroup": None, "fsGroupChangePolicy": "ALWAYS",
                "supplementalGroups": [], "sysctls": []}
    if not context or any(key not in defaults or value not in (None, defaults[key]) for key, value in context.items()):
        raise RuntimeError("The rejected master has custom security settings; review it before resuming.")
    instances = oci.pagination.list_call_get_all_results(
        oci.container_instances.ContainerInstanceClient(auth).list_container_instances, compartment_id=compartment,
    ).data
    if any((item.freeform_tags or {}).get("ciComposeGroup") == group
           and item.freeform_tags.get("ciComposeRole") == "master" and item.lifecycle_state != "DELETED"
           for item in instances):
        raise RuntimeError("A master already exists; review before resuming the rejected create.")
    token = str(uuid.uuid4())
    job["plan"]["operation"]["t"] = token
    details = job["plan"]["details"]
    for resource in [details, *details["containers"]]:
        resource["freeformTags"]["ciComposeOperation"] = token
    job["status"] = "running"
    job.pop("error", None)
    print("Resuming the OCI-rejected master create with the original deployment settings.", flush=True)


def run():
    compose = Path(sys.argv[1]).resolve()
    group = os.environ["CI_COMPOSE_GROUP_ID"]
    if not UUID.fullmatch(group):
        raise ValueError("Invalid target group ID.")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", os.environ.get("IMAGE_DIGEST", "")):
        raise ValueError("Missing or invalid published OCIR image digest.")
    store = json.loads(os.environ["CI_COMPOSE_CONFIG_STORE"])
    entry, = store["configs"]
    config_id = entry["id"]
    if store["schemaVersion"] != 1 or not UUID.fullmatch(config_id):
        raise ValueError("The secret must be a CI Compose store with one saved configuration.")
    auth = config()
    selected = entry["config"]
    if selected["region"] != auth["region"] or selected["compartmentId"] != os.environ["OCI_COMPARTMENT_OCID"]:
        raise ValueError("The saved configuration is outside the deployment compartment or region.")
    os.umask(0o077)
    state = compose / ".ci-compose"
    checkpoints = state / "rolling-updates"
    checkpoints.mkdir(parents=True, exist_ok=True)
    saved = Checkpoint(oci.object_storage.ObjectStorageClient(auth), os.environ["OCI_NAMESPACE"],
                       os.environ["OCI_STATE_BUCKET"], group)
    previous = saved.load()
    previous_job = deepcopy(previous.get("job")) if previous else None
    if previous and previous.get("pending") and not previous_job:
        raise RuntimeError("The previous runner stopped before the first checkpoint was saved. Review the group in OCI.")
    if previous_job:
        if (previous_job["configId"] != config_id or previous_job["plan"]["settings"]["groupId"] != group
                or not UUID.fullmatch(previous_job["id"])):
            raise RuntimeError("The previous checkpoint belongs to a different configuration.")
        if previous_job["status"] == "failed":
            repair_rejected_master(previous_job, auth, selected["compartmentId"], group)
            saved.save({"pending": False, "job": previous_job})

    with tempfile.TemporaryDirectory(prefix="ci-compose-oci-") as temporary:
        key = Path(temporary) / "key.pem"
        key.write_text(auth.pop("key_content").rstrip() + "\n")
        profile = Path(temporary) / "config"
        profile.write_text("[DEFAULT]\n" + "".join(f"{name}={auth[name]}\n" for name in
                           ("tenancy", "user", "fingerprint", "region")) + f"key_file={key}\n")
        selected.update(ociConfigFile=str(profile), ociConfigProfile="DEFAULT")
        (state / "configs.json").write_text(json.dumps(store))
        auth_env = {name: value for name, value in os.environ.items()
                    if name not in {"OCI_CLI_CONFIG", "OCI_API_PRIVATE_KEY", "CI_COMPOSE_CONFIG_STORE"}}
        auth_env.update(PORT="3000", CONFIG_ID=config_id, GROUP_ID=group)
        baseline = None
        if previous_job and previous_job["status"] == "running":
            baseline = previous_job["id"]
            previous_job["requestConfig"].update(configPath=str(profile), profile="DEFAULT")
            (checkpoints / f"{baseline}.json").write_text(json.dumps(previous_job))

        with (state / "server.log").open("w") as log:
            server = subprocess.Popen(["node", "-e", START], cwd=compose, env=auth_env,
                                      stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_for_server(server)
            if baseline:
                path = checkpoints / f"{baseline}.json"
                while True:
                    job = json.loads(path.read_bytes())
                    saved.save({"pending": False, "job": job})
                    if job["status"] != "running":
                        break
                    if server.poll() is not None:
                        raise RuntimeError("CI Compose stopped while resuming the saved job.")
                    time.sleep(2)
                if job["status"] != "complete":
                    raise RuntimeError("The resumed rollout did not complete.")
            saved.save({"pending": True, "job": None})
            with subprocess.Popen(["bash", str(ROOT / "scripts/ci-compose-roll.sh")], env=auth_env) as rollout:
                while rollout.poll() is None:
                    job = read_job(checkpoints, config_id, group, baseline)
                    if job:
                        saved.save({"pending": False, "job": job})
                    time.sleep(1)
                job = read_job(checkpoints, config_id, group, baseline)
                # Exit 2 means Compose definitively rejected the submission before creating a job.
                saved.save({"pending": bool(rollout.returncode not in (0, 2) and not job), "job": job})
                return rollout.returncode
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


if __name__ == "__main__":
    try:
        sys.exit(run())
    except oci.exceptions.ServiceError as error:
        sys.exit(f"OCI checkpoint operation failed with HTTP {error.status} ({error.code}).")
    except (ValueError, RuntimeError) as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f"Hosted CI Compose failed ({type(error).__name__}).")
