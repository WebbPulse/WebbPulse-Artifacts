# WebbPulse-Artifacts

Terraform for the shared build services every WebbPulse project consumes and no
single project owns: the private Python and npm package registry, the Python Lambda
base image, and the webhook that starts product releases. It is in daily use by the
WebbPulse products, and is public as a working example rather than as something to
install. It deploys into the AWS account `WebbPulse Artifacts`
(`432410731887`), in the `Infrastructure` OU of organization `o-dagzjjexew`.

## What this root owns

| | |
| --- | --- |
| **CodeArtifact** | The `webbpulse` domain and its five repositories: the first-party Python and npm packages, plus the upstream connections that proxy PyPI and npm |
| **ECR** | `webbpulse/python-lambda-base`, the base layer for the product backends' container images |
| **Publisher roles** | Three IAM roles assumed through GitHub OIDC, plus this account's GitHub OIDC provider |
| **CI reader role** | `github-ci-codeartifact-read`, a read-only IAM role CI in any WebbPulse repository can assume through GitHub OIDC |
| **Dependabot reader role** | One read-only IAM role Dependabot update jobs in the product repositories assume through GitHub OIDC |
| **Release doorbell** | Two small Lambdas, a queue and a table that start a production release when a product's staging checks go green |
| **Account housekeeping** | An alert topic, a tag-based resource group, Cost Explorer anomaly detection, two budgets, the Lambda concurrency quota |

No product workloads run in this account: no product Lambdas, no product
databases, no CloudFront. Those live in the application accounts, which read from
this one at build time. The release doorbell is the one exception that answers
requests, and it serves the release pipeline rather than a product.

There is one environment, `shared`, and one branch, `main`. A package registry
and a base image registry are consumed by production and staging alike; an
artifact is immutable and carries its own version, so what separates production
from staging is which version each deploys, not which registry it reads.

Naming: **Platform** is the private `WebbPulse-Platform` repository, which vends this
account's workspace and run role. **Artifacts** is this, the shared build services
account. The words are not interchangeable.

### The release doorbell

```
org webhook (check_run) -> receiver Lambda -> queue -> dispatcher Lambda -> promote-hub.yml
```

The receiver verifies the webhook's HMAC signature, keeps only a successful
`all-checks-passed` or `e2e (staging)` check on an enrolled repository's
`staging` branch, and queues that repository's name. A minute later the
dispatcher starts `promote-hub.yml` on `main` of `WebbPulse/.github`, which
re-reads everything from GitHub and decides whether to release. The doorbell
itself decides nothing.

When a release is held or a release workflow fails, a job named `Release needs
attention` fails on `main` of `WebbPulse/.github`. The same webhook delivers that
check, the receiver logs `release needs attention`, and the
`artifacts-shared-release-doorbell-release-held` alarm emails the
`artifacts-shared-alerts` topic. The failed run says which release and why.

The enrolled repositories are `release_doorbell_repositories` in
`terraform/variables.tf`. Keep it equal to `tools/auto-release/repos.json` in
`WebbPulse/.github`.

Terraform does not manage the two secret parameters, because the provider would
decrypt them on every plan. It owns their names and the KMS key they must use:

| Parameter | Holds | Read by |
| --- | --- | --- |
| `/artifacts-shared/release-doorbell/webhook-secret` | The organization webhook's secret | the receiver |
| `/artifacts-shared/release-doorbell/app-private-key` | The GitHub App's private key | the dispatcher |

Both are `SecureString` parameters encrypted with
`alias/artifacts-shared-release-doorbell`. The key policy lets an administrator
write them and nobody but the one Lambda read them. Until they exist the
receiver refuses every delivery and the dispatcher parks every request, and both
raise an alarm on the `artifacts-shared-alerts` topic.

### The registry layout

```
pypi-store   external connection -> public:pypi     the proxy, no first-party packages
npm-store    external connection -> public:npmjs    the proxy, no first-party packages
python       upstream -> pypi-store                 where webbpulse publishes
npm          upstream -> npm-store                  where @webbpulse publishes
shared       upstream -> python, npm                the single endpoint CI points at
```

Two package groups make the first-party names internal-only. `/pypi//webbpulse~`
(`webbpulse` and any `webbpulse-*` name) and `/npm/webbpulse/*` (the whole
`@webbpulse` scope) block ingestion from the public registries in every repository
and allow publishing only into `python` and `npm` respectively. A public package
squatting one of those names can never enter the domain, so the store upstreams
are not a dependency-confusion path.

A `pip install` against `shared` walks `shared` to `python` to `pypi-store` and
out to PyPI, caching every asset on the way back. Storage is deduplicated and
billed once per domain.

Read access is granted to the application accounts at the domain and on
every repository. Publish access is granted only to the two publisher roles, and
only on the repository each one owns, in both the repository policy and the
role's own identity policy.

## How to run it

### A Terraform change

1. Branch from `main` and open a pull request. There is no `staging` branch. The
   control plane runs a plan-only run on it.
2. Read the plan action by action, not off the summary line. Zero destroys and
   zero replacements is the acceptance bar. A registry that is destroyed and
   recreated loses every artifact in it, and a published package version can
   never be republished under the same version.
3. Merge. The `WebbPulse-Artifacts` workspace on the WebbPulse control plane
   (`terraform.webbpulse.com`) plans on `main` and **applies without a confirmation**,
   so the pull request plan is the gate. A change outside `terraform/` starts no run.
4. Read the apply's own plan and confirm it did what the reviewed plan said.

Credentials are never static. The workspace federates into an IAM run role in
this account through the control plane's run role credentials, and both
the role and the workspace are vended by the factory in `WebbPulse-Platform`.

### Checks

CI runs the workflow lint, dependency pin, standards and Terraform lint checks, and
the release doorbell's own tests. `all-checks-passed` and the control plane's
`webbpulse-terraform` check are required on `main`. To run the doorbell checks
locally, with Python 3.13 in a virtual environment:

```sh
cd terraform/release_doorbell
python -m pip install --require-hashes --no-deps -r requirements-test.txt
ruff format --check . && ruff check . && pyright . && python -m pytest .
```

### Publishing or refreshing the base image

`.github/workflows/python-lambda-base.yml` runs on a push to `main` touching
`images/python-lambda-base/**`, and on `workflow_dispatch`.

1. Edit `images/python-lambda-base/Dockerfile`. To bump the runtime or adapter
   pin, read the current digest of the tag from its registry (Docker Hub for
   Python, public ECR for the adapter) and replace the one in the Dockerfile.
   Take the digest on the **index**, never on a per-platform manifest, or the
   build stops being multi-architecture.
2. Open a pull request, merge to `main`. The workflow runs in the `publish`
   environment, assumes `artifacts-shared-base-image-publisher` through GitHub
   OIDC and pushes.
3. The build pushes exactly one tag, `sha-<full commit sha>`, as a
   multi-architecture manifest holding `linux/amd64` and `linux/arm64`. The
   workflow asserts the pushed manifest **is** an index and holds both platforms.
4. Take the digest from the workflow's job summary and paste it into the
   consuming `FROM` line.

To publish a version of a shared package, tag the package repository
(`WebbPulse/webbpulse-python` or `WebbPulse/webbpulse-typescript`). The release
job binds to that repository's `publish` GitHub Environment, which is what the
publisher role's trust is scoped to.

### Building and deploying a Python Lambda zip

The reusable `python-lambda-zip.yml` and `lambda-api-deploy.yml` workflows live in
the org `.github` repository. Call them as
`WebbPulse/.github/.github/workflows/<name>.yml@v3`; their inputs, outputs and
behaviour are documented there.

### Granting a consumer account access

1. Add the account id to `local.consumer_account_ids` in `terraform/locals.tf` and
   apply this root. That list feeds the CodeArtifact domain and repository policies
   and the ECR repository policy.
2. In the consumer's own root, set `codeartifact_read = {}` on the
   `github-actions-role` module. It grants read access to this domain and its five
   repositories. A role not built with that module can attach the statements in this
   root's `codeartifact_consumer_policy_statements` output. Base image pulls need ECR
   grants too; the `consumer_policy_json` output has the full policy.
3. Confirm `sts:GetServiceBearerToken` is in the consumer's identity policy. Both
   routes include it, pinned with an `sts:AWSServiceName` condition.
4. In a workflow, the job exchanges its GitHub OIDC token for its own account's
   role, and that role fetches a CodeArtifact token scoped to the job:
   `aws codeartifact login --tool pip --domain webbpulse --domain-owner "$CODEARTIFACT_DOMAIN_OWNER" --repository shared`.

CI that only reads packages does not need a product role. `github-ci-codeartifact-read`
trusts pull request runs and pushes to `staging` and `main` in every repository of the
organization, plus `v*` tags in the repositories listed in `terraform/iam_ci_reader.tf`.
Platform sets its ARN as the `CODEARTIFACT_READ_ROLE_ARN` Actions variable.

### Letting Dependabot read CodeArtifact

Dependabot jobs run behind a proxy that only reaches hosts named in a
`registries` entry, so without one every `uv` update that has to resolve
`webbpulse`, and every `npm` update whose lockfile holds CodeArtifact `resolved`
URLs, fails with a 403. The `registries` entries authenticate through OIDC: the
proxy mints a GitHub Actions token with audience `sts.amazonaws.com`, calls
`AssumeRoleWithWebIdentity` on `artifacts-shared-dependabot-reader` in this
account with session name `dependabot-update`, then calls
`codeartifact:GetAuthorizationToken`. No secret or long-lived key is stored, and
the role lives in the domain owner's account, so no consumer account is involved.

To add a repository, add it to `dependabot_reader_repositories` in `locals.tf`
with its repository id and, under `subjects`, the exact subject its update jobs
carry: `<sub_claim_prefix>:ref:refs/heads/<target-branch>`, with the prefix from
`gh api repos/WebbPulse/<repo>/actions/oidc/customization/sub`. Apply this root,
then add the entries below to the repository's `.github/dependabot.yml`:

```yaml
registries:
  codeartifact-python:
    type: python-index
    url: https://webbpulse-432410731887.d.codeartifact.us-west-2.amazonaws.com/pypi/python/simple/
    aws-region: us-west-2
    account-id: "432410731887"
    role-name: artifacts-shared-dependabot-reader
    domain: webbpulse
    domain-owner: "432410731887"
  codeartifact-npm:
    type: npm-registry
    url: https://webbpulse-432410731887.d.codeartifact.us-west-2.amazonaws.com/npm/npm/
    aws-region: us-west-2
    account-id: "432410731887"
    role-name: artifacts-shared-dependabot-reader
    domain: webbpulse
    domain-owner: "432410731887"
```

Each `updates` entry then names the registry it needs: `registries:
[codeartifact-python]` on the `uv` entry and `registries: [codeartifact-npm]` on
each `npm` entry. Leave `replaces-base` unset on both. The uv index is
`explicit`, so only `webbpulse` resolves from it, and `.npmrc` routes only the
`@webbpulse` scope to the npm repository; everything else keeps the public
registries. `audience` is left unset, which the proxy defaults to
`sts.amazonaws.com`.

For npm, give each directory its own `updates` entry and attach
`codeartifact-npm` only to the directories that depend on `@webbpulse/*`. Each of
those directories needs a committed, token-free `.npmrc` with the scope line
below. A directory with the registry attached but no such `.npmrc` fails the
whole job with `private_registry_config_not_found`, so leave `registries` off the
directories that use only public packages.

```ini
@webbpulse:registry=https://webbpulse-432410731887.d.codeartifact.us-west-2.amazonaws.com/npm/npm/
```

CI is unaffected: the reusable workflows add the CodeArtifact token over OIDC,
and public lockfile entries keep their `registry.npmjs.org` `resolved` URLs.

## Identifiers

| Thing | Value |
| --- | --- |
| AWS account | `432410731887`, `WebbPulse Artifacts` |
| Region | `us-west-2`. Lambda cannot pull an image across regions, so a consumer function has to run here |
| Control plane workspace | `WebbPulse-Artifacts` on `terraform.webbpulse.com`, bound to `main`, working directory `terraform/` |
| CodeArtifact domain | `webbpulse` |
| CodeArtifact repositories | `pypi-store`, `npm-store`, `python`, `npm`, `shared` |
| ECR repository | `webbpulse/python-lambda-base`, `IMMUTABLE` tags |
| Consumer accounts | `local.consumer_account_ids` in `terraform/locals.tf` |
| Role name prefix | `artifacts-shared-`, except the CI reader role |
| Publisher roles | `artifacts-shared-python-publisher`, `artifacts-shared-npm-publisher`, `artifacts-shared-base-image-publisher`, each `arn:aws:iam::432410731887:role/<name>` |
| Dependabot reader role | `artifacts-shared-dependabot-reader`, trusted by the repositories in `local.dependabot_reader_repositories` |
| CI reader role | `github-ci-codeartifact-read` |
| GitHub organization id | `185014056` |
| Shared modules | `terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/<name>`, pinned to an exact version |

GitHub Actions variables and secrets read by the workflows:

| Name | Where | Value from output |
| --- | --- | --- |
| `BASE_IMAGE_PUBLISHER_ROLE_ARN` | repository variable, this repo | `base_image_publisher_role_arn` |
| `CODEARTIFACT_PUBLISH_ROLE_ARN` | `publish` environment secret, each package repo | `python_publisher_role_arn` or `npm_publisher_role_arn` |
| `CODEARTIFACT_DOMAIN_OWNER` | `publish` environment secret, each package repo | `codeartifact_domain_owner`, which is `432410731887` |

Neither publish secret is a credential; a role ARN is a name and the domain owner
is an account id. They are secrets because the reusable workflow declares them
so, which keeps them out of forked pull request runs.

## Gotchas

- **CodeArtifact package-level IAM actions need the PACKAGE ARN, not the
  repository ARN.** `codeartifact:DescribePackage`, `PublishPackageVersion` and
  `PutPackageMetadata` are scoped at the package. `locals.tf` derives the package
  ARN by rewriting `:repository/` to `:package/` and appending `/*`. Scoping them
  to the repository ARN fails at publish time, not at apply time.
- **A GitHub Actions rerun reuses the old reusable-workflow ref.** Rerunning a
  failed job after the org workflow in `WebbPulse/.github` has moved replays the
  ref the original run resolved. Dispatch a fresh run instead.
- **Newer GitHub repositories get immutable OIDC subjects**, of the form
  `repo:WebbPulse@185014056/<repo>@<id>:...`, not the legacy
  `repo:WebbPulse/<repo>:...`. All three publisher roles here use the immutable
  form. Read the repository's `sub_claim_prefix` before writing any trust policy
  against it.
- **The Dependabot role pins `repository_id`, `repository_owner_id` and `sub`.**
  GitHub does not document the subject a Dependabot update job carries; the job
  runs as the dynamic workflow `dynamic/dependabot/dependabot-updates` with actor
  `dependabot[bot]`, and CloudTrail shows its subject as
  `<sub_claim_prefix>:ref:refs/heads/<branch>`. Entries with `subjects` trust
  exactly those values, which refuses pull request and environment tokens. They
  do not single out Dependabot: another job on the same branch without an
  environment carries the same subject. Entries with `sub_prefixes` are older and
  trust `<sub_claim_prefix>:*`, any subject the repository issues. A refused
  assume shows up in this account's CloudTrail, in us-east-1, as
  `AssumeRoleWithWebIdentity`, with the token's subject in `userIdentity`.
- **The publisher roles are scoped to the `publish` GitHub Environment**, so a
  workflow not bound to that environment cannot assume the role however its other
  workflows are written. The environment must exist in the publishing repository,
  declared in WebbPulse-Platform with its deployment policy, before the role is
  used, or the token carries no `environment:publish` subject and the assume is
  refused. The package repositories limit `publish` to release tags; this
  repository limits it to `main`, because every product Lambda builds on the
  base image.
- **Nothing publishes into a store repository or into `shared`.** A first-party
  package in a repository that proxies a public registry, or in the fan-in, would
  shadow the public package of the same name for everything downstream. The store
  split exists for that reason, and the grants enforce it.
- **Package groups come from `awscc`, not `aws`.** The `hashicorp/aws` provider has
  no package group resource (upstream issue 36528), so `awscc_codeartifact_package_group`
  goes through Cloud Control. `awscc` has no `default_tags`; the tags are passed
  explicitly. A `BLOCK` on a group always wins over a package's own origin control.
- **CodeArtifact refuses to combine an external connection with upstreams** on
  one repository. That is why `pypi-store` and `npm-store` exist separately.
- **ECR tags here are immutable, and that is repository-level.** There is no
  moving `py3.13` or `latest` tag and there cannot be one, because a second push
  of a moving tag would be refused. Consumers pin `sha-<commit>` or the digest.
- **Lambda does not support multi-architecture container images**, but that
  constraint is on the image Lambda pulls for a function, not on the parent an
  application image is built `FROM`. An application build resolves the one
  manifest matching its own `--platform`. This is why the shared
  `container-image.yml` reusable workflow cannot build this image: it asserts the
  pushed manifest is not an index, which is right for an application image and
  wrong for a base.
- **The base image contains no `webbpulse` package and no application
  dependencies**, on purpose. Dependencies install in each application's own
  build, so bumping a shared package never requires a base rebuild. It has no
  `ENTRYPOINT` and no `CMD`; every application image sets its own.
- **There is no builder image and no builder stage**, although the product builder
  stages are nearly identical. A second pinned image defeats `base-image-cache`,
  which resolves one `ARG BASE_IMAGE=` only, and `ONBUILD` runs before the child
  copies its lockfile in. `images/python-lambda-base/README.md` has the reasoning.
- **`AWS_LWA_PORT` and `PORT` are both set to `8080`.** The adapter reads the
  first and most frameworks read the second; an application binding one while the
  adapter polls the other hangs on every invoke instead of failing loudly.
  `AWS_LWA_READINESS_CHECK_PATH` is deliberately unset, because the adapter blocks
  the first invoke until that path answers, so each entrypoint sets its own.
- **Pass the CodeArtifact token into `docker build` as a BuildKit secret mount**,
  never a build arg or an `ENV`. Both of those are recorded in image history and
  ship with the image.
- **`--duration-seconds 0` on a raw `get-authorization-token`** ties the token to
  the remaining time in the assumed-role session. Without it the token defaults to
  twelve hours regardless of the role's maximum session duration.

## Layout

```
.
├── .github/workflows/
│   ├── ci.yml                   the checks above
│   ├── code-scanning.yml        code scanning
│   └── python-lambda-base.yml   builds and pushes the shared base image
├── images/
│   └── python-lambda-base/
│       ├── Dockerfile           Python 3.13 plus the Lambda Web Adapter, both pinned by digest
│       └── README.md            what the image carries, and why there is no builder image
└── terraform/
    ├── versions.tf        required_version and providers; the runner writes the backend
    ├── providers.tf       the aws provider and its default tags, and awscc
    ├── variables.tf       region, environment, and the release doorbell's repositories and App
    ├── locals.tf          the prefix, common tags, consumer accounts, publisher policies and Dependabot repositories
    ├── data.tf            caller identity and region
    ├── codeartifact.tf    the domain, its five repositories, and the first-party package groups
    ├── ecr.tf             the base image repository and its policy
    ├── iam_publishers.tf  the three GitHub OIDC publisher roles
    ├── iam_dependabot.tf  the read-only CodeArtifact role Dependabot assumes through OIDC
    ├── iam_ci_reader.tf   the read-only CodeArtifact role CI assumes through OIDC
    ├── release_doorbell.tf  the receiver, dispatcher, queue, table, key and alarms
    ├── release_doorbell/  the two Lambda handlers and their tests
    ├── alerts.tf          the alert topic and its email subscriptions
    ├── lambda_quota.tf    the account's Lambda concurrency quota
    ├── management.tf      the resource group, anomaly detection and budgets
    └── outputs.tf         ARNs, ids, and the rendered consumer policy
```

## License

[PolyForm Strict License 1.0.0](LICENSE).
