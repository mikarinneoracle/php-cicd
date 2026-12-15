# PHP with MySQL and shared sessions on OCI

The PHP demo returns the name of the container that handled the request, a per-browser session counter, and a shared MySQL visit counter. Valkey stores PHP session data. The `/live` endpoint checks that PHP responds, and `/ready` checks the MySQL table and the Valkey connection. The demo stores no user information.

## Test locally

You need Docker, Compose v2, curl, and jq.

```sh
bash scripts/build.sh test
```

The test starts two PHP containers, MySQL 8.4, and Valkey 8.1. It sends a request to container A, stops A, and sends the next request to B with the same cookie. The container names must differ, the session counter must go from 1 to 2, and the MySQL counter must increase by one. The test uses a dedicated Compose project with automatically assigned loopback ports and removes the test containers afterward. The Compose passwords are for local testing only.

To leave the demo running for a browser test, run `docker build -t php-cicd:local .` and `docker compose up -d`. Find the local addresses with `docker compose port app-a 80` and `docker compose port app-b 80`.

## GitHub Actions

- **Build PHP image** tests pull requests without OCI credentials. On `main`, it tests and pushes the same Linux/AMD64 image to a private OCIR repository. The tag is the Git commit SHA, and the job summary shows the image digest.
- **OCI infrastructure** runs on demand from `main`. Choose `plan` to preview changes or `apply` to compute and apply a fresh plan. Public Actions logs show change counts and a generic message on failure. Run the same plan locally against the shared state to view resource-level details privately.

Create GitHub environments named `oci-infra` and `ocir`. Limit both environments to deployments from `main`. Scope the OCI signing identity and the OCIR publishing identity to their respective tasks. Pull requests from forks of a public source repository run only the test job.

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

## Deploy the application to Container Instances

1. Run [db/schema.sql](db/schema.sql) from inside the VCN or through an approved private connection. Put a temporary administration client in the app subnet with the app NSG, or grant it equivalent limited MySQL access. Use the administrator account to create the schema and a separate account at runtime. For example, create `'php_cicd'@'%'` with a strong password and grant it `SELECT, UPDATE ON php_cicd.counters`. The MySQL subnet's security list allows port 3306 only from the app subnet.
2. Create instances in the private app subnet and attach the app NSG. Reference the OCIR image as `eu-frankfurt-1.ocir.io/<namespace>/php-cicd@sha256:<digest>`. Grant the Container Instances pull access to the private repository. Deliver runtime credentials through a restricted secret delivery mechanism and keep them out of the image and source repository.
3. Set `DB_HOST` to the Terraform `mysql_host` output or to the private hostname on the MySQL certificate. Set `DB_USER=php_cicd`, `DB_PASSWORD`, and `DB_CA_FILE`. Mount the CA chain using a config-file volume. PHP verifies the MySQL certificate and server hostname. If you use an OCI Certificates certificate, include the DNS name used in `DB_HOST`. Set `CACHE_HOST` to the Terraform `cache_host` output and use the same `CACHE_PASSWORD` as the infrastructure. TLS and the Secure session cookie are enabled by default.
4. Register the instances on port 80 in an HTTPS Load Balancer backend set. Use the LB subnet and LB NSG, allow HTTPS ingress from the intended clients, and configure an HTTP health check on `/ready`. During a rolling update, register the new backend, wait for `OK`, and drain the old backend before removing it. Reuse the same browser session or curl cookie jar to verify that the session counter continues after the old backends are gone.

The build workflow produces the image. Provision the Container Instances and Load Balancer separately and use the steps above for a rolling deployment.

## Bitbucket

The OCI CLI Marketplace action is useful for individual OCI CLI commands. This project uses Docker for building and publishing the image, Terraform for provisioning, and Bash scripts that run in either CI system. Use a Linux/AMD64 Bitbucket runner with Docker, Compose v2, and access to locally published Compose ports. Use Terraform 1.15.8 for the infrastructure step. Store the corresponding secrets as secured deployment variables.

On the trusted branch, run `bash scripts/build.sh test` and then `IMAGE_TAG="$BITBUCKET_COMMIT" bash scripts/build.sh publish` in the same step. A manual infrastructure pipeline can run `bash scripts/infra.sh plan` or `bash scripts/infra.sh apply` with the same OCI state.

[OCIR Docker login](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrypushingimagesusingthedockercli.htm) · [Connecting to OCI Cache](https://docs.oracle.com/en-us/iaas/Content/ocicache/connecttocluster.htm) · [Terraform OCI backend](https://developer.hashicorp.com/terraform/language/backend/oci) · [Bitbucket variables and secrets](https://support.atlassian.com/bitbucket-cloud/docs/variables-and-secrets/)
