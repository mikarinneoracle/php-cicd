#!/usr/bin/env python3
"""Roll PHP backends behind a private OCI Load Balancer."""

import argparse
import base64
import configparser
import json
import os
import re
import signal
import sys
import time

import oci


BACKEND_SET = "web"
SLOTS = ("1", "2")


def config():
    profile = os.environ.get("OCI_CONFIG_PROFILE") or "DEFAULT"
    config_text = os.environ.get("OCI_CLI_CONFIG")
    if not config_text:
        local = oci.config.from_file(
            file_location=os.environ.get("OCI_CONFIG_PATH", "~/.oci/config"), profile_name=profile
        )
        return {**local, "region": os.environ["OCI_REGION"]}
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(config_text)
    return {
        "tenancy": parser[profile]["tenancy"],
        "user": parser[profile]["user"],
        "fingerprint": parser[profile]["fingerprint"],
        "key_content": os.environ["OCI_API_PRIVATE_KEY"],
        "region": os.environ["OCI_REGION"],
    }


def wait(description, condition, timeout=900, interval=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(interval)
    raise RuntimeError(f"Timed out waiting for {description}")


def items(method, *args, **kwargs):
    data = oci.pagination.list_call_get_all_results(method, *args, **kwargs).data
    return data if isinstance(data, list) else data.items


def if_found(method, *args):
    try:
        return method(*args).data
    except oci.exceptions.ServiceError as exc:
        if exc.status != 404:
            raise
        return None


class Deployment:
    def __init__(self, scope):
        cfg = config()
        self.ci = oci.container_instances.ContainerInstanceClient(cfg)
        self.lb = oci.load_balancer.LoadBalancerClient(cfg)
        self.db = oci.mysql.DbSystemClient(cfg)
        self.net = oci.core.VirtualNetworkClient(cfg)
        storage = oci.object_storage.ObjectStorageClient(cfg)
        state = storage.get_object(
            os.environ["OCI_NAMESPACE"], os.environ["OCI_STATE_BUCKET"], "php-cicd/terraform.tfstate"
        ).data.content
        self.runtime = json.loads(state)["outputs"]["runtime"]["value"]
        self.compartment = os.environ["OCI_COMPARTMENT_OCID"]
        self.registry = f"{cfg['region']}.ocir.io"
        self.repo = f"{self.registry}/{self.runtime['ocir_namespace']}/{self.runtime['ocir_repo']}"
        self.scope = scope
        self.prefix = f"php-cicd-{scope}"
        self.tags = {"application": "php-cicd", "deployment-scope": scope}
        identity = oci.identity.IdentityClient(cfg)
        self.ad = identity.list_availability_domains(self.compartment).data[0].name
        self.fault_domains = sorted(
            fd.name for fd in identity.list_fault_domains(self.compartment, self.ad).data
        )

    def mysql_state(self):
        return self.db.get_db_system(self.runtime["mysql_id"]).data.lifecycle_state

    def start_mysql(self):
        state = self.mysql_state()
        if state == "INACTIVE":
            self.db.start_db_system(self.runtime["mysql_id"])
        elif state != "ACTIVE":
            raise RuntimeError(f"MySQL needs to be active or inactive, got {state}")
        wait("MySQL ACTIVE", lambda: self.mysql_state() == "ACTIVE", timeout=1800)

    def stop_mysql(self):
        if self.mysql_state() == "ACTIVE":
            self.db.stop_db_system(
                self.runtime["mysql_id"], oci.mysql.models.StopDbSystemDetails(shutdown_type="FAST")
            )
        wait("MySQL INACTIVE", lambda: self.mysql_state() == "INACTIVE", timeout=900)

    def instances(self, role=None):
        instances = items(self.ci.list_container_instances, self.compartment)
        return [
            instance for instance in instances
            if instance.lifecycle_state not in {"DELETED", "DELETING"}
            and all((instance.freeform_tags or {}).get(k) == v for k, v in self.tags.items())
            and (role is None or instance.freeform_tags.get("role") == role)
        ]

    def image_url(self, digest):
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError("Use an immutable OCI image digest")
        return f"{self.repo}@{digest}"

    def db_settings(self, user, password):
        pem = os.environ.get("DB_CA_PEM")
        db_system = self.db.get_db_system(self.runtime["mysql_id"]).data
        if not db_system.endpoints or not db_system.endpoints[0].ip_address:
            raise RuntimeError("The MySQL DB system has no private endpoint")
        endpoint = db_system.endpoints[0]
        env = {
            "DB_HOST": self.runtime["mysql_host"] if pem else endpoint.ip_address,
            "DB_PORT": str(endpoint.port or 3306),
            "DB_USER": user,
            "DB_PASSWORD": password,
            "DB_TLS_MODE": "verify" if pem else "required",
        }
        if pem:
            env["DB_CA_FILE"] = "/etc/php-cicd/tls/mysql.pem"
        return env

    def image_pull_secrets(self):
        username = os.environ.get("OCIR_PULL_USERNAME")
        token = os.environ.get("OCIR_PULL_TOKEN")
        if not username and not token:
            return []
        if not username or not token:
            raise RuntimeError("Both OCIR pull credentials are required")
        return [oci.container_instances.models.CreateBasicImagePullSecretDetails(
            registry_endpoint=self.registry,
            username=base64.b64encode(username.encode()).decode(),
            password=base64.b64encode(token.encode()).decode(),
        )]

    def create_instance(self, name, role, digest, env, program=None, extra_tags=None):
        m = oci.container_instances.models
        pem = os.environ.get("DB_CA_PEM") if "DB_CA_FILE" in env else None
        volumes = []
        mounts = []
        if pem:
            volumes = [m.CreateContainerConfigFileVolumeDetails(
                name="mysql-ca", configs=[m.ContainerConfigFile(
                    file_name="mysql.pem", data=base64.b64encode(pem.encode()).decode()
                )]
            )]
            mounts = [m.CreateVolumeMountDetails(
                volume_name="mysql-ca", mount_path="/etc/php-cicd/tls", is_read_only=True
            )]

        if program:
            program_config = {"command": ["php"], "arguments": [f"/opt/php-cicd/{program}"]}
        else:
            program_config = {}
        fault_domain = self.fault_domains[int(extra_tags["slot"]) - 1] if role == "web" else None
        instance = self.ci.create_container_instance(
            m.CreateContainerInstanceDetails(
                display_name=name,
                compartment_id=self.compartment,
                availability_domain=self.ad,
                fault_domain=fault_domain,
                shape="CI.Standard.E4.Flex",
                shape_config=m.CreateContainerInstanceShapeConfigDetails(ocpus=1, memory_in_gbs=1),
                container_restart_policy="NEVER" if program else "ALWAYS",
                graceful_shutdown_timeout_in_seconds=10,
                containers=[m.CreateContainerDetails(
                    display_name=role, image_url=self.image_url(digest),
                    environment_variables=env, volume_mounts=mounts, **program_config,
                )],
                volumes=volumes,
                image_pull_secrets=self.image_pull_secrets(),
                vnics=[m.CreateContainerVnicDetails(
                    subnet_id=self.runtime["app_subnet_id"], nsg_ids=[self.runtime["app_nsg_id"]],
                    is_public_ip_assigned=False,
                )],
                freeform_tags={**self.tags, "role": role, **(extra_tags or {})},
            )
        ).data
        print(f"Requested {role} instance {name}", flush=True)
        return instance

    def active_instance(self, instance_id):
        instance = self.ci.get_container_instance(instance_id).data
        if instance.lifecycle_state in {"FAILED", "DELETED"}:
            raise RuntimeError(f"Container Instance entered {instance.lifecycle_state}")
        return instance if instance.lifecycle_state == "ACTIVE" else None

    def private_ip(self, instance):
        vnic = self.net.get_vnic(instance.vnics[0].vnic_id).data
        return vnic.private_ip

    def delete_instance(self, instance):
        self.ci.delete_container_instance(instance.id)
        wait("Container Instance deletion", lambda: self.instance_deleted(instance.id), timeout=600)

    def instance_deleted(self, instance_id):
        instance = if_found(self.ci.get_container_instance, instance_id)
        return instance is None or instance.lifecycle_state == "DELETED"

    def instance_marker(self, instance_id, marker, timeout=600):
        def read_marker():
            instance = self.ci.get_container_instance(instance_id).data
            if instance.lifecycle_state == "FAILED":
                raise RuntimeError("Utility instance failed")
            if not instance.containers:
                return None
            container_id = instance.containers[0].container_id
            if instance.lifecycle_state == "INACTIVE":
                container = self.ci.get_container(container_id).data
                if container.exit_code == 0 and marker in {"SCHEMA_READY", "PROBE_PASSED"}:
                    return marker
                raise RuntimeError(f"Cloud utility exited before reporting {marker} (exit {container.exit_code})")
            try:
                logs = self.ci.retrieve_logs(container_id).data.content.decode()
            except oci.exceptions.ServiceError as exc:
                if exc.status in {404, 409}:
                    return None
                raise
            for line in logs.splitlines():
                if "FAILED " in line:
                    raise RuntimeError("Cloud utility check failed: " + line.split("FAILED ", 1)[1][:100])
                if marker in line:
                    return line[line.index(marker):]
            return None

        return wait(marker, read_marker, timeout=timeout)

    def bootstrap(self, digest):
        password = os.environ["DB_APP_PASSWORD"]
        env = self.db_settings("phpadmin", os.environ["MYSQL_ADMIN_PASSWORD"])
        env["DB_APP_PASSWORD"] = password
        instance = self.create_instance(f"{self.prefix}-schema", "schema", digest, env, "bootstrap.php")
        try:
            print(self.instance_marker(instance.id, "SCHEMA_READY"), flush=True)
        finally:
            self.delete_instance(instance)

    def find_lb(self):
        balancers = [
            lb for lb in items(self.lb.list_load_balancers, self.compartment)
            if lb.display_name == self.prefix
            and all((lb.freeform_tags or {}).get(k) == v for k, v in self.tags.items())
            and lb.lifecycle_state not in {"DELETED", "DELETING"}
        ]
        if len(balancers) > 1:
            raise RuntimeError("Multiple load balancers match this deployment scope")
        return balancers[0] if balancers else None

    def wait_lb_work(self, response):
        request_id = response.headers["opc-work-request-id"]

        def finished():
            work = self.lb.get_work_request(request_id).data
            if work.lifecycle_state == "FAILED":
                raise RuntimeError("Load Balancer work request failed")
            return work if work.lifecycle_state == "SUCCEEDED" else None

        return wait("Load Balancer work request", finished, timeout=900)

    def ensure_lb(self):
        lb = self.find_lb()
        private = self.scope != "live" or not self.runtime.get("browser_http")
        if not lb:
            m = oci.load_balancer.models
            self.wait_lb_work(self.lb.create_load_balancer(m.CreateLoadBalancerDetails(
                compartment_id=self.compartment,
                display_name=self.prefix,
                shape_name="flexible",
                shape_details=m.ShapeDetails(minimum_bandwidth_in_mbps=10, maximum_bandwidth_in_mbps=10),
                is_private=private,
                subnet_ids=[self.runtime["app_subnet_id"] if private else self.runtime["lb_subnet_id"]],
                network_security_group_ids=[self.runtime["lb_nsg_id"]],
                backend_sets={BACKEND_SET: m.BackendSetDetails(
                    policy="ROUND_ROBIN", backends=[],
                    health_checker=m.HealthCheckerDetails(
                        protocol="HTTP", url_path="/ready", port=80, return_code=200,
                        retries=2, interval_in_millis=5000, timeout_in_millis=3000,
                    ),
                )},
                listeners={"http": m.ListenerDetails(
                    default_backend_set_name=BACKEND_SET, protocol="HTTP", port=80,
                )},
                freeform_tags=self.tags,
            )))
            lb = self.find_lb()
        if lb is None or lb.is_private != private:
            raise RuntimeError("The load balancer does not match the configured visibility")
        return lb

    def register(self, lb_id, ip):
        backend = if_found(self.lb.get_backend, lb_id, BACKEND_SET, f"{ip}:80")
        if not backend:
            self.wait_lb_work(self.lb.create_backend(
                oci.load_balancer.models.CreateBackendDetails(ip_address=ip, port=80),
                lb_id, BACKEND_SET,
            ))
        elif backend.drain or backend.offline or backend.backup:
            raise RuntimeError("The replacement backend has an unexpected routing state")

    def healthy(self, lb_id, backend_name):
        return self.lb.get_backend_health(lb_id, BACKEND_SET, backend_name).data.status == "OK"

    def update_drain(self, lb_id, backend, drain):
        self.wait_lb_work(self.lb.update_backend(
            oci.load_balancer.models.UpdateBackendDetails(
                drain=drain, backup=backend.backup, offline=backend.offline,
                weight=backend.weight, max_connections=backend.max_connections,
            ),
            lb_id, BACKEND_SET, backend.name,
        ))

    def retire(self, lb_id, instance, replacement):
        instance = self.ci.get_container_instance(instance.id).data
        if instance.vnics:
            ip = self.private_ip(instance)
            backend = if_found(self.lb.get_backend, lb_id, BACKEND_SET, f"{ip}:80")
            if backend:
                self.update_drain(lb_id, backend, True)
                try:
                    time.sleep(10)
                    wait("replacement health after draining", lambda: self.healthy(lb_id, replacement), timeout=45)
                except BaseException:
                    self.update_drain(lb_id, backend, backend.drain)
                    raise
                self.wait_lb_work(self.lb.delete_backend(lb_id, BACKEND_SET, backend.name))
        self.delete_instance(instance)

    def roll(self, lb, digest, release):
        for slot in SLOTS:
            name = f"{self.prefix}-{release}-{slot}"
            current = [i for i in self.instances("web") if i.freeform_tags.get("slot") == slot]
            matches = [i for i in current if i.display_name == name]
            if len(matches) > 1:
                raise RuntimeError(f"Duplicate candidates in slot {slot}")
            if matches and matches[0].lifecycle_state == "FAILED":
                self.retire_failed_candidate(lb.id, matches.pop())
                current = [i for i in self.instances("web") if i.freeform_tags.get("slot") == slot]
            if matches:
                candidate = matches[0]
                if candidate.freeform_tags.get("digest") != digest:
                    raise RuntimeError("A release identifier already belongs to a different digest")
            else:
                env = self.db_settings("php_cicd", os.environ["DB_APP_PASSWORD"])
                env.update({
                    "INSTANCE_NAME": name, "RELEASE_ID": release,
                    "CACHE_HOST": self.runtime["cache_host"], "CACHE_PASSWORD": os.environ["CACHE_PASSWORD"],
                    "COOKIE_SECURE": "false",
                })
                candidate = self.create_instance(
                    name, "web", digest, env,
                    extra_tags={"slot": slot, "release": release, "digest": digest},
                )
            instance = wait("replacement Container Instance", lambda: self.active_instance(candidate.id), timeout=900)
            ip = self.private_ip(instance)
            self.register(lb.id, ip)
            backend_name = f"{ip}:80"
            wait("replacement /ready", lambda: self.healthy(lb.id, backend_name), timeout=300)
            print(f"Slot {slot} /ready passed for {name}", flush=True)
            for previous in current:
                if previous.id != candidate.id:
                    self.retire(lb.id, previous, backend_name)

        backends = self.lb.list_backends(lb.id, BACKEND_SET).data
        if len(backends) != 2 or not all(self.healthy(lb.id, backend.name) for backend in backends):
            raise RuntimeError("Expected two healthy replacement backends")
        print(f"Release {release} has two healthy backends", flush=True)

    def retire_failed_candidate(self, lb_id, instance):
        instance = self.ci.get_container_instance(instance.id).data
        if instance.vnics:
            name = f"{self.private_ip(instance)}:80"
            if if_found(self.lb.get_backend, lb_id, BACKEND_SET, name):
                self.wait_lb_work(self.lb.delete_backend(lb_id, BACKEND_SET, name))
        self.delete_instance(instance)

    def cleanup(self):
        lb = self.find_lb()
        if lb:
            self.wait_lb_work(self.lb.delete_load_balancer(lb.id))
        for instance in self.instances():
            self.delete_instance(instance)

    def test(self, baseline, target):
        original_mysql_state = self.mysql_state()
        try:
            self.start_mysql()
            self.bootstrap(target)
            lb = self.ensure_lb()
            self.roll(lb, baseline, "baseline")
            address = lb.ip_addresses[0].ip_address
            probe = self.create_instance(
                f"{self.prefix}-probe", "probe", target,
                {"PROBE_URL": f"http://{address}/", "BASELINE_RELEASE": "baseline", "TARGET_RELEASE": "replacement"},
                "probe.php",
            )
            print(self.instance_marker(probe.id, "PROBE_BASELINE_OK", timeout=300), flush=True)
            self.roll(lb, target, "replacement")
            print(self.instance_marker(probe.id, "PROBE_PASSED", timeout=120), flush=True)
        finally:
            try:
                self.cleanup()
            finally:
                if original_mysql_state == "INACTIVE":
                    self.stop_mysql()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["deploy", "test", "cleanup"])
    parser.add_argument("--scope", default="live")
    parser.add_argument("--image")
    parser.add_argument("--baseline")
    parser.add_argument("--stop-mysql", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:live|test-[0-9]+-[0-9]+)", args.scope):
        parser.error("Use live or a test-<run-id>-<attempt> scope")
    if args.operation != "cleanup" and not args.image:
        parser.error("This operation requires an image digest")
    if args.operation == "test" and (not args.scope.startswith("test-") or not args.baseline):
        parser.error("Test requires a separate test scope and baseline digest")

    deployment = Deployment(args.scope)
    if args.operation == "test":
        deployment.test(args.baseline, args.image)
    elif args.operation == "deploy":
        deployment.image_url(args.image)
        deployment.start_mysql()
        if not deployment.find_lb():
            deployment.bootstrap(args.image)
        balance = deployment.ensure_lb()
        deployment.roll(balance, args.image, args.image.removeprefix("sha256:")[:16])
        print("Application listener is ready", flush=True)
    else:
        deployment.cleanup()
        if args.stop_mysql:
            deployment.stop_mysql()


def interrupted(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except oci.exceptions.ServiceError as error:
        print(f"OCI {error.operation_name}: HTTP {error.status} {error.code}", file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, ValueError, KeyError) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
