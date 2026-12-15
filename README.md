# PHP with MySQL and shared sessions on OCI

The PHP demo returns the name of the container that handled the request, a per-browser session counter, and a shared MySQL visit counter. Valkey stores PHP session data. The `/live` endpoint checks that PHP responds, and `/ready` checks the MySQL table and the Valkey connection. The demo stores no user information.

## Build and test

Build the image and check PHP syntax with Docker.

```sh
bash scripts/build.sh build
```

The [`test` branch](https://github.com/mikarinneoracle/php-cicd/tree/test) contains the Docker Compose integration test. It starts two PHP containers, MySQL and Valkey, then uses the same session cookie before and after stopping one PHP container. The main branch builds and publishes the OCI deployment image.

## GitHub Actions

- **Build PHP image** builds and checks PHP syntax for pull requests without OCI credentials. On `main`, it pushes the built Linux/AMD64 image to a private OCIR repository. The tag is the Git commit SHA, and the job summary shows the image digest.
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

## OCI environment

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

## Deploy and test on OCI

The Terraform stack supplies the private network, MySQL, Valkey, and the private OCIR repository. Run the infrastructure workflow before the first deployment. Container Instances can pull images through an OCI resource-principal policy or through the optional `OCIR_PULL_USERNAME` and `OCIR_PULL_TOKEN` deployment secrets. The workflow supplies those credentials to OCI image-pull settings, outside the PHP container environment.

In the GitHub `oci-infra` environment, set `DB_APP_PASSWORD` to a generated password with uppercase and lowercase letters, digits, and a special character for the least-privilege application user. Keep it stable during rolling updates. The deploy workflow reads the MySQL administrator password and Valkey password from the existing secrets, and the endpoint addresses from the private Terraform state. Only the ephemeral schema initializer receives the administrator credential.

| Workflow operation | What it does |
| --- | --- |
| `deploy` | Starts MySQL if necessary, initializes the schema on the first deployment, and places two Container Instances in different fault domains behind an HTTP Load Balancer. Requires an OCIR `sha256:…` digest. |
| `test` | Takes baseline and target image digests, sets up an isolated private load balancer, and sends requests with one session cookie through both generations. Cleans up the test instances and stops MySQL if the test started it. |
| `cleanup` | Removes the live demo instances and load balancer. Stops MySQL when `stop_mysql` is selected. Valkey is shared with the environment and continues running. |

During a rollout, the workflow registers a replacement, waits for its `/ready` check, drains the previous backend, and verifies the replacement again before removing the old instance. It finishes one slot before starting the next. To roll back, dispatch `deploy` with the previous image digest.

### Live browser test

1. Publish a baseline image, then run **OCI rolling deployment** with `deploy` and the baseline image digest.
2. The default listener is private and can be accessed through OCI Bastion port forwarding. For a public IP on this counter-only demo, set `OCI_BROWSER_HTTP_CIDR` in the `oci-infra` environment and apply Terraform before creating the live load balancer. Use your browser's public IPv4 address with a `/32` prefix to restrict access. Open the resulting HTTP URL and refresh it to see the session and database counters grow.
3. Commit and push a change to `main`. Wait for the new image to be published, then dispatch `deploy` with that build's digest. Environments approved for continuous deployment can set the repository variable `OCI_AUTO_DEPLOY_ENABLED` to `true` to trigger this step after every successful main build.
4. Keep refreshing the same browser session while the release and instance names change. `session_visits` should keep increasing. Run `cleanup` at the end of the live test. If continuous deployment is enabled, disable it before cleanup when the demo should stay stopped.

The demo listener uses HTTP and is intended for demonstration data. PHP still uses TLS to contact MySQL and Valkey. With the OCI-managed MySQL self-signed certificate, the workflow requires a negotiated TLS connection on the private network. To verify the MySQL host and CA as well, configure the database certificate and set `DB_CA_PEM` in the deployment environment. A production public endpoint needs an HTTPS listener, hostname, certificate, and appropriate ingress rules. [OCI Bastion port forwarding](https://docs.oracle.com/en-us/iaas/Content/Bastion/Tasks/create-session-port-forwarding.htm) · [OCI MySQL security certificates](https://docs.oracle.com/en-us/iaas/mysql-database/doc/updating-security-certificate.html)

## Bitbucket

The OCI CLI Marketplace action is useful for individual OCI CLI commands. This project uses Docker for building and publishing the image, Terraform for provisioning, and Bash scripts that run in either CI system. Use a Linux/AMD64 Bitbucket runner with Docker. Use Terraform 1.15.8 for the infrastructure step. Store the corresponding secrets as secured deployment variables.

On the trusted branch, run `bash scripts/build.sh build` and then `IMAGE_TAG="$BITBUCKET_COMMIT" bash scripts/build.sh publish` in the same step. A manual infrastructure pipeline can run `bash scripts/infra.sh plan` or `bash scripts/infra.sh apply` with the same OCI state.

[OCIR Docker login](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrypushingimagesusingthedockercli.htm) · [Connecting to OCI Cache](https://docs.oracle.com/en-us/iaas/Content/ocicache/connecttocluster.htm) · [Terraform OCI backend](https://developer.hashicorp.com/terraform/language/backend/oci) · [Bitbucket variables and secrets](https://support.atlassian.com/bitbucket-cloud/docs/variables-and-secrets/)
