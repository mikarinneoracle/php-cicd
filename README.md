# PHP with MySQL and shared sessions on OCI

The PHP demo returns the name of the container that handled the request, a per-browser session counter, and a shared MySQL visit counter. Valkey stores PHP session data. The `/live` endpoint checks that PHP responds, and `/ready` checks the MySQL table and the Valkey connection. The demo stores no user information.

## Build and test

Build the image and check PHP syntax with Docker.

```sh
bash scripts/build.sh build
```

The [`test` branch](https://github.com/mikarinneoracle/php-cicd/tree/test) contains the Docker Compose integration test. It starts two PHP containers, MySQL and Valkey, then uses the same session cookie before and after stopping one PHP container. The main branch builds and publishes the OCI deployment image.

## Part 1 — OCI rolling deployment with GitHub Actions

Terraform provisions the shared OCI infrastructure. A GitHub Actions workflow deploys two Container Instances behind an OCI Load Balancer, and the repository's deployment script manages readiness checks and rolling replacement. PHP sessions live in shared Valkey storage so they can continue as traffic moves between backends.

### GitHub Actions

- **Build PHP image** builds and checks PHP syntax for pull requests without OCI credentials. Run it manually on `main` to publish the Part 1 Linux/AMD64 image to a private OCIR repository. The tag is the Git commit SHA, and the job summary shows the image digest.
- **OCI infrastructure** runs on demand from `main`. Choose `plan` to preview changes or `apply` to compute and apply a fresh plan. Public Actions logs show change counts and a generic message on failure. Run the same plan locally against the shared state to view resource-level details privately.

Create GitHub environments named `oci-infra` and `ocir`. Limit both environments to deployments from `main`. Scope the OCI signing identity and the OCIR publishing identity to their respective tasks. Pull requests from forks of a public source repository run only the build job.

| Environment | Secret | Value |
| --- | --- | --- |
| Both | `OCI_REGION` | `eu-frankfurt-1` |
| `oci-infra` | `OCI_COMPARTMENT_OCID` | Compartment OCID from the OCI Console |
| `oci-infra` | `OCI_CLI_CONFIG` | One API key profile from `~/.oci/config` |
| `oci-infra` | `OCI_API_PRIVATE_KEY` | Contents of the selected profile's API signing key PEM file |
| `oci-infra` | `OCI_NAMESPACE` | Tenancy Object Storage namespace |
| `oci-infra` | `OCI_STATE_BUCKET` | Private Terraform state bucket in Frankfurt |
| `oci-infra` | `MYSQL_ADMIN_PASSWORD` | Strong MySQL administrator password of 8 to 32 characters |
| `oci-infra` | `CACHE_PASSWORD` | Generated Valkey password of at least 24 characters |
| `oci-infra` | `MYSQL_CERTIFICATE_OCID` | Optional OCI Certificates certificate OCID |
| `ocir` | `OCIR_USERNAME` | Full OCIR login starting with the namespace, for example `namespace/domain/user` |
| `ocir` | `OCIR_AUTH_TOKEN` | OCI auth token for Docker login |

The default OCI profile is `DEFAULT`. To use a named profile, set the `OCI_CONFIG_PROFILE` environment variable in GitHub. If you change the default OCIR repository name from `php-cicd`, set the same `OCIR_REPOSITORY` variable in both environments. GitHub CLI can read secret values from standard input. Replace the example PEM path below with the selected profile's `key_file` path. If your config contains several profiles, extract the profile for this workflow into its own file before uploading it.

```sh
gh secret set OCI_CLI_CONFIG --env oci-infra < ~/.oci/config
gh secret set OCI_API_PRIVATE_KEY --env oci-infra < ~/.oci/php-cicd-api-key.pem
```

The infrastructure script reads the user OCID, tenancy OCID, and fingerprint from the selected profile. It writes the signing key to a temporary directory. In CI, it reads the region and signing key from their dedicated secrets. A local run can read `~/.oci/config` directly. Use an API key profile with an unencrypted PEM.

### OCI environment

Create or select a private Object Storage bucket in Frankfurt before running the first plan. Enable object versioning and limit access to the infrastructure identity. Terraform state can contain the MySQL administrator password. Terraform locks the state in the bucket. Keep the same bucket and object key if you move to Bitbucket.

Terraform defines the following resources.

- A VCN, private application, MySQL and Valkey subnets, a NAT route for OCIR access, and a subnet and NSG for a future public Load Balancer.
- A standalone MySQL `MySQL.2` DB System with 64 GB of storage, seven days of automatic backups, and a private endpoint.
- A private, password-protected OCI Cache Valkey 8.1 cluster with a primary node and one replica, each with 2 GB of memory.
- A private OCI Container Registry repository.

The first infrastructure apply creates the OCIR repository. If a build runs before the repository exists, rerun **Build PHP image** after the apply. Check OCI pricing and the target compartment's service limits before applying. To run a plan locally, set the same infrastructure environment variables as the workflow and run the following commands.

```sh
bash scripts/infra.sh plan
bash scripts/infra.sh output
```

Run `output` once the infrastructure exists to get the subnet IDs, NSG IDs, and endpoints. Keep outputs, Terraform state, and plan files private.

After testing, you can stop the MySQL DB System to pause compute charges while preserving the database. Storage charges continue while it is stopped. OCI Cache has no stop operation and continues to incur charges while the cluster exists. Deleting the cluster removes its session data. [Stopping a MySQL DB System](https://docs.oracle.com/en-us/iaas/mysql-database/doc/starting-stopping-or-restarting-db-system.html) · [Managing OCI Cache clusters](https://docs.oracle.com/en-us/iaas/Content/ocicache/managingclusters.htm)

### Deploy and test on OCI

The Terraform stack supplies the private network, MySQL, Valkey, and the private OCIR repository. Run the infrastructure workflow before the first deployment. Container Instances can pull images through an OCI resource-principal policy or through the optional `OCIR_PULL_USERNAME` and `OCIR_PULL_TOKEN` deployment secrets. The workflow supplies those credentials to OCI image-pull settings, outside the PHP container environment.

In the GitHub `oci-infra` environment, set `DB_APP_PASSWORD` to a generated password with uppercase and lowercase letters, digits, and a special character for the least-privilege application user. Keep it stable during rolling updates. The deploy workflow reads the MySQL administrator password and Valkey password from the existing secrets, and the endpoint addresses from the private Terraform state. Only the ephemeral schema initializer receives the administrator credential.

| Workflow operation | What it does |
| --- | --- |
| `deploy` | Starts MySQL if necessary, initializes the schema on the first deployment, and places two Container Instances in different fault domains behind an HTTP Load Balancer. Requires an OCIR `sha256:…` digest. |
| `test` | Takes baseline and target image digests, sets up an isolated private load balancer, and sends requests with one session cookie through both generations. Cleans up the test instances and stops MySQL if the test started it. |
| `cleanup` | Removes the live demo instances and load balancer. Stops MySQL when `stop_mysql` is selected. Valkey is shared with the environment and continues running. |

During a rollout, the workflow registers a replacement, waits for its `/ready` check, drains the previous backend, and verifies the replacement again before removing the old instance. It finishes one slot before starting the next. To roll back, dispatch `deploy` with the previous image digest.

#### Live browser test

1. Publish a baseline image, then run **OCI rolling deployment** with `deploy` and the baseline image digest.
2. The default listener is private and can be accessed through OCI Bastion port forwarding. For a public IP on this counter-only demo, set `OCI_BROWSER_HTTP_CIDR` in the `oci-infra` environment and apply Terraform before creating the live load balancer. Use your browser's public IPv4 address with a `/32` prefix to restrict access. Open the resulting HTTP URL and refresh it to see the session and database counters grow.
3. Commit and push a change to `main`. Run **Build PHP image** manually on `main`, then dispatch **OCI rolling deployment** with `deploy` and the published digest.
4. Keep refreshing the same browser session while the release and instance names change. `session_visits` should keep increasing. Run `cleanup` at the end of the live test. If continuous deployment is enabled, disable it before cleanup when the demo should stay stopped.

The demo listener uses HTTP and is intended for demonstration data. PHP still uses TLS to contact MySQL and Valkey. With the OCI-managed MySQL self-signed certificate, the workflow requires a negotiated TLS connection on the private network. To verify the MySQL host and CA as well, configure the database certificate and set `DB_CA_PEM` in the deployment environment. A production public endpoint needs an HTTPS listener, hostname, certificate, and appropriate ingress rules. [OCI Bastion port forwarding](https://docs.oracle.com/en-us/iaas/Content/Bastion/Tasks/create-session-port-forwarding.htm) · [OCI MySQL security certificates](https://docs.oracle.com/en-us/iaas/mysql-database/doc/updating-security-certificate.html)

### Bitbucket

The OCI CLI Marketplace action is useful for individual OCI CLI commands. This project uses Docker for building and publishing the image, Terraform for provisioning, and Bash scripts that run in either CI system. Use a Linux/AMD64 Bitbucket runner with Docker. Use Terraform 1.15.8 for the infrastructure step. Store the corresponding secrets as secured deployment variables.

On the trusted branch, run `bash scripts/build.sh build` and then `IMAGE_TAG="$BITBUCKET_COMMIT" bash scripts/build.sh publish` in the same step. A manual infrastructure pipeline can run `bash scripts/infra.sh plan` or `bash scripts/infra.sh apply` with the same OCI state.

[OCIR Docker login](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrypushingimagesusingthedockercli.htm) · [Connecting to OCI Cache](https://docs.oracle.com/en-us/iaas/Content/ocicache/connecttocluster.htm) · [Terraform OCI backend](https://developer.hashicorp.com/terraform/language/backend/oci) · [Bitbucket variables and secrets](https://support.atlassian.com/bitbucket-cloud/docs/variables-and-secrets/)

## Part 2 — CI Compose, VaultReader and LogWriter

![Three-step CI Compose workflow. Build a sidecar-ready app container with Codex skills, deploy and test high availability with the CI Compose UI or skills, then automate rolling updates with GitHub Actions and headless CI Compose.](docs/images/ci-compose-delivery-process.png)

### Part 1 and Part 2 compared

| Area | Part 1 · Repository-managed deployment | Part 2 · CI Compose-managed deployment |
| --- | --- | --- |
| Deployment configuration | Terraform provisions shared infrastructure. This repository's deployment script defines the application instances, load balancer, and readiness checks. | When load balancing is enabled in the HA configuration, CI Compose creates the OCI Load Balancer and manages the backends and readiness checks. The same saved configuration defines the volumes and sidecars for manual and headless updates. |
| Rolling updates | The deployment script creates replacements, probes readiness, drains the old backends, and removes the old instances. | CI Compose runs the rolling update on the existing load balancer. Its image-only API takes a container name and image digest. CI Compose verifies backend health and the requested digest on every member before reporting success. |
| GitHub Actions | Pull requests run a build check. Publishing and deployment are separate manual workflows. | A push to `main` that changes application or build files builds and publishes the image, starts CI Compose with the saved configuration, submits the rollout, and follows its status. The runner also persists rollout state so a later run can resume an interrupted job. |
| MySQL and Valkey credentials | The deployment workflow supplies connection settings to PHP through container environment variables. | The reusable VaultReader sidecar fetches the connection URIs from OCI Vault and writes them to a shared volume that PHP mounts read-only. PHP uses its standard MySQL and Redis clients. |
| Application logs | PHP and Apache write container logs. Forwarding to a custom OCI log would require a separate integration. | PHP writes a local log file. The reusable LogWriter sidecar ships it from the shared volume to OCI Logging. |
| OCI integration | The deployment script uses the OCI SDK with the deployment identity. PHP connects to MySQL and Valkey using standard clients and connection settings. | VaultReader and LogWriter encapsulate OCI authentication and API calls. PHP reads a connection file and writes to a log file using ordinary file I/O. |

### Why use sidecars for OCI integrations?

The demo exercises two reusable sidecars. VaultReader fetches the MySQL and Valkey connection URIs from OCI Vault, and LogWriter forwards application logs to OCI Logging. PHP reads the connection file, connects using standard drivers, and writes to a local log file. The sidecars handle OCI authentication and service calls, so application developers can use these integrations without learning the OCI SDK or implementing request signing.

In the CI Compose editor for the PHP container, turn on **Disable OCI resource principal access**. Keep access enabled for VaultReader, LogWriter, and the managed controller, which use the Container Instance identity for their OCI calls. This blocks PHP from using that identity if the application container is compromised. Scope the instance's IAM policies to the OCI operations the sidecars and controller need. [CI Compose resource principal controls](https://github.com/mikarinneoracle/ci-compose#latest-updates)

For an existing group, apply the setting through **Edit → Save** on the managed master. CI Compose records the setting in the deployment's `ciComposeResourcePrincipals` tag. The GitHub Actions image-only rollout preserves each container's live access setting.

Run **CI Compose sidecar deployment → publish** on `main` to build the sidecar image and publish `ci-compose-<commit-sha>` to the same OCIR repository. The workflow summary shows the digest. Use that tag or digest when creating the CI Compose group.

### Configure the CI Compose group

Create a dedicated CI Compose configuration with a private application subnet. In **LB and Auto Scaling → + Add**, enable load balancing and choose **OCI Load Balancer**. Set a minimum of two instances total, an HTTP backend on port 80, and a health check that expects HTTP 200 from `/ready`. Save the card and create the group. [CI Compose load balancing setup](https://github.com/mikarinneoracle/ci-compose#lb-and-auto-scaling)

Use the image's default startup command and keep the default Linux security context. The entrypoint copies the VaultReader file to a location readable by the Apache workers with restricted permissions, then starts Apache.

Before creating the group, create the `php-cicd-connections` secret in OCI Vault and a custom log in OCI Logging. Store both connection URIs in the secret as JSON. Enter the Secret OCID for VaultReader and the custom Log OCID for LogWriter. The sidecars use these existing resources at runtime.

```json
{
  "mysql": "mysql://php_cicd:<encoded-password>@<mysql-host>:3306/php_cicd",
  "cache": "rediss://:<encoded-password>@<cache-host>:6379"
}
```

Percent-encode special characters in usernames and passwords. The MySQL database and restricted user must already exist. Initialize the table from `db/schema.sql` once if it is missing. Valkey uses TLS, the default Cache user, database 0 and the `php-cicd:session:` key prefix. Set `DB_TLS_MODE=verify` and provide `DB_CA_FILE` for certificate identity checks. For an isolated demo with the service-managed self-signed MySQL certificate, `DB_TLS_MODE=required` requires a negotiated TLS connection.

| Container | Volume mounts | Environment |
| --- | --- | --- |
| App, port 80 | `secret` at `/secrets` read-only and `logs` at `/var/log/php-cicd` | `DB_TLS_MODE` and, when needed, `DB_CA_FILE` |
| VaultReader | `secret` at `/secrets` | `secret_ocid`, `secrets_file=/secrets/connection.txt` |
| LogWriter | `logs` at `/var/log` | `log_ocid`, `log_file=/var/log/app.log`, `log_header=php-cicd` |

Both volumes are `EMPTYDIR`. The app and LogWriter see the same `app.log` through their respective mounts. Log entries contain request status and release metadata. Keep the Vault secret, log and sidecars in the same OCI region, with the Container Instance resource principal granted access to the selected secret and log. The current VaultReader reads the CURRENT secret at startup, so roll the group to pick up a new secret version. Keep both credential versions valid during a credential rollover.

### Network

For `php-cicd-compose`, reuse the demo VCN. Configure the new OCI Load Balancer in subnet `php-cicd-lb` and place the Container Instances in private subnet `php-cicd-app`. For the demo's NSG-based setup, attach the `php-cicd-app` NSG to the application VNICs.

#### Allow backend readiness probes before deployment

The CI Compose controller probes each replica's private IP on `/ready` before registering it with the LB. Allow that traffic in the application subnet's security list or, for the demo's NSG-based setup, add these two stateful rules to the existing `php-cicd-app` NSG once. Those NSG rules also apply to any Part 1 instances attached to that group.

| Direction | Source or destination type | Source or destination | Protocol | Destination port |
| --- | --- | --- | --- | --- |
| Ingress | Network security group | `php-cicd-app` | TCP | 80 |
| Egress | Network security group | `php-cicd-app` | TCP | 80 |

If the master becomes healthy and an active replica stays `NOT_REGISTERED`, check both rules. [OCI network security group rules](https://docs.oracle.com/en-us/iaas/Content/Network/Concepts/networksecuritygroups.htm)

#### Attach the LB NSG after creation

Attaching an NSG is optional. Skip this step if the subnet security lists already allow client traffic to the listener and traffic from the load balancer to the backends, including health checks. [OCI Load Balancer security rules](https://docs.oracle.com/en-us/iaas/Content/Balance/Concepts/load_balancer_types.htm)

If you use the demo's `php-cicd-lb` NSG, attach it with OCI CLI after CI Compose creates the load balancer and before waiting for the `/ready` backend checks to pass.

```bash
oci lb nsg update \
  --config-file ~/.oci/config \
  --profile DEFAULT \
  --region eu-frankfurt-1 \
  --load-balancer-id '<new-load-balancer-ocid>' \
  --nsg-ids '["<php-cicd-lb-nsg-ocid>"]' \
  --wait-for-state SUCCEEDED
```

The command replaces the full NSG list. Include the OCIDs of any other NSGs that should stay attached. Once the update succeeds, verify that both backends report healthy in CI Compose. This is a one-time step per load balancer. CI Compose rolling updates reuse the same load balancer.

[OCI CLI reference for `lb nsg update`](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/lb/nsg/update.html)

### Run a headless rolling update from GitHub Actions

Push an application change to `main`. **CI Compose sidecar deployment** builds the image, publishes it to OCIR and starts a fresh CI Compose process on a GitHub-hosted runner. The rollout step sends the published digest to the image-only REST endpoint and follows the returned job. CI Compose preserves the existing load balancer, each member's NSGs, and the per-container mounts. Completion requires all backends to be healthy with the requested digest.

The `oci-infra` GitHub environment supplies the existing OCI profile, API key, region, compartment and private state bucket. Add `CI_COMPOSE_CONFIG_STORE` with the saved configuration-store JSON containing only the selected entry and its original ID. Add `CI_COMPOSE_GROUP_ID` with the managed group ID. Both are environment secrets. The runner writes its own OCI config path and profile into the temporary Compose configuration. VaultReader still retrieves the app credentials from OCI Vault.

The runner restores and saves the group's checkpoint in the private OCI Object Storage bucket. A previously interrupted job with a saved running checkpoint continues before another rollout starts. If the runner stopped before it could save the first checkpoint, review the group before another deployment. Use the same saved configuration ID and avoid editing the group from another CI Compose server during the rollout.

The runner includes a compatibility workaround for the pinned CI Compose version. OCI returned default `securityContext` fields for an existing instance but rejected those fields when CI Compose sent them on replacement creation. The workaround omits default-only settings from the create request and preserves explicit settings.

The workflow also supports manual `publish`, `roll` and `publish-and-roll` runs on `main`. `roll` takes the published `sha256:…` digest. [CI Compose image-only rollout API](https://github.com/mikarinneoracle/ci-compose/blob/3ac06d6b63d290c7f0f33819860c8ef2bce24900/LOCAL_REST_ENDPOINTS.md#image-only-rolling-updates-from-ci)

### Live rolling update test

The manual CI Compose rollout replaced the master and replica in order. Both replacements retained the application NSG and passed readiness on the same OCI Load Balancer. All 230 sampled requests succeeded, and `session_visits` increased from 1 to 230 on one cookie as traffic moved between the backends.

The GitHub-hosted follow-up deployed a change to the application's `change-description` field. Both backends ended healthy on the existing load balancer with the image digest published by the workflow. A single-cookie probe recorded 256 successful requests with no session counter resets or gaps while traffic moved between instances. The new instances served requests using the VaultReader-supplied connections, and OCI Logging received application records from LogWriter. [GitHub Actions test run](https://github.com/mikarinneoracle/php-cicd/actions/runs/50044152273)

![CI Compose dashboard showing the two healthy backends and the redacted public load balancer address](docs/images/ci-compose-healthy-group.png)

![Two consecutive PHP responses showing distinct private backend IPs and an incrementing session counter](docs/images/ci-compose-session-across-backends.png)
