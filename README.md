# WebbPulse-Artifacts

Terraform for the shared build services every WebbPulse project consumes and no
single project owns. It deploys into the AWS account `WebbPulse Artifacts`
(`432410731887`), in the `Infrastructure` OU of organization `o-dagzjjexew`.

## What this root owns

| | |
| --- | --- |
| **CodeArtifact** | The `webbpulse` domain and its five repositories: the first-party Python and npm packages, plus the upstream connections that proxy PyPI and npm |
| **ECR** | `webbpulse/python-lambda-base`, the base layer the per-domain FastAPI Lambdas are built on |
| **Publisher roles** | Three IAM roles assumed through GitHub OIDC, plus this account's GitHub OIDC provider |
| **Dependabot reader role** | One read-only IAM role Dependabot update jobs in the product repositories assume through GitHub OIDC |
| **Account housekeeping** | A tag-based resource group, Cost Explorer anomaly detection, two budgets |

No workloads run in this account: no Lambdas serving traffic, no databases, no
CloudFront. Those live in the application accounts, which read from this one
at build time.

There is one environment, `shared`, and one branch, `main`. A package registry
and a base image registry are consumed by production and staging alike; an
artifact is immutable and carries its own version, so what separates production
from staging is which version each deploys, not which registry it reads.

Naming: **Platform** is the control plane (the `WebbPulse-Platform` repository,
its workspace, and the HCP project holding the two Terraform roots). **Artifacts**
is this, the shared build services account. The words are not interchangeable.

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
3. Merge. The `WebbPulse-Artifacts` workspace queues a plan on `main`.
4. Confirm the held apply by hand on the WebbPulse control plane (`terraform.webbpulse.com`).

Credentials are never static. The workspace federates into an IAM run role in
this account through the control plane's run role credentials, and both
the role and the workspace are vended by the factory in `WebbPulse-Platform`.

### Publishing or refreshing the base image

`.github/workflows/python-lambda-base.yml` runs on a push to `main` touching
`images/python-lambda-base/**`, and on `workflow_dispatch`.

1. Edit `images/python-lambda-base/Dockerfile`. To bump the runtime or adapter
   pin, read the current digest of the tag from the public ECR registry and
   replace the one in the Dockerfile. Take the digest on the **index**, never on
   a per-platform manifest, or the build stops being multi-architecture.
2. Open a pull request, merge to `main`. The workflow assumes
   `artifacts-shared-base-image-publisher` through GitHub OIDC and pushes.
3. The build pushes exactly one tag, `sha-<full commit sha>`, as a
   multi-architecture manifest holding `linux/amd64` and `linux/arm64`. The
   workflow asserts the pushed manifest **is** an index and holds both platforms.
4. Take the digest from the workflow's job summary and paste it into the
   consuming `FROM` line.

To publish a version of a shared package, tag the package repository
(`WebbPulse/webbpulse-python` or `WebbPulse/webbpulse-typescript`). The release
job binds to that repository's `publish` GitHub Environment, which is what the
publisher role's trust is scoped to.

### Building a Python Lambda zip

`.github/workflows/python-lambda-zip.yml` is a reusable workflow that packages a
Python Lambda as a zip and uploads it to the environment's artifact bucket. It
replaces the per-application Dockerfile and ECR image build for functions that
move to the managed Python runtime. The packaging logic is
`scripts/python-lambda-zip/build_lambda_zip.py`; the workflow checks out this
repository at the exact commit it was called from (the `job_workflow_sha` claim
of the job's OIDC token), so a caller pinned to a commit gets the matching script.

What one run does, on an `ubuntu-24.04-arm` runner bound to the caller's
GitHub Environment:

1. Assumes the deploy role through OIDC and mints a CodeArtifact token, exactly
   as the image builds do. Every package installs from the CodeArtifact `python`
   repository, the one the apps' `deploy-backend.yml` workflows and
   `[[tool.uv.index]]` entries use; `--require-hashes` holds the install to the
   lockfile.
2. Exports `uv.lock` to pinned requirements (or takes a `requirements.txt`
   as is) and installs binary wheels only, for `aarch64-manylinux_2_28` and the
   given Python version, into a flat package directory, then removes the `.lock`
   file and the `bin/` console-script launchers `uv pip install --target` leaves
   at the root (their shebangs name the runner's interpreter). `dist-info`
   directories stay, `RECORD` included, because `importlib.metadata` reads them;
   a `bin/` holding `__init__.py` is a package and stays. A dependency with no
   matching wheel fails the build. The platform is `manylinux_2_28` rather than
   `manylinux2014` because some dependencies (Pillow 13, cbor2) publish aarch64
   wheels only for glibc 2.28 and later. The `python3.13` Lambda runtime runs on
   Amazon Linux 2023, glibc 2.34, so any `manylinux_2_28` wheel loads there.
   Lower it only for an older runtime on Amazon Linux 2 (glibc 2.26).
3. Copies each source path in under its basename (see Source paths below), checks the handler is there
   (a handler file such as `run.sh` must be a regular file with an execute bit;
   a dotted handler's module must exist), checks every `import-targets` module
   is there, and strips `__pycache__`, bytecode, `tests`/`test` directories below
   the package root, any `exclude-patterns`, and `boto3`, `botocore` and
   `s3transfer` unless the project declares `boto3` or `botocore` itself.
4. Compiles every module to `__pycache__/*.pyc` with the job's interpreter,
   whose major.minor must equal `python-version`, using `compileall
   --invalidation-mode unchecked-hash`, source paths rewritten to `/var/task`
   and `PYTHONHASHSEED=0`. `/var/task` is read-only, so without bytecode every
   cold start compiles every imported module from source. Unchecked-hash pycs
   are trusted as they are, which the fixed zip timestamps require, and the
   bytes do not depend on where the build ran. The `.py` files stay for
   tracebacks; a file that does not compile is reported and imports from
   source. `compile-bytecode: false` turns this off.
5. Fails when the unzipped size, bytecode included, passes `max-unzipped-mb`
   (200 by default), naming the largest entries.
6. Writes a deterministic zip: entries sorted, every timestamp 1980-01-01, modes
   reduced to 0644 or 0755 (any execute bit in the checkout gives 0755, so a
   committed `run.sh` stays executable in Lambda). The content hash is a sha256 over the sorted paths,
   modes and file digests, so it is stable across runs and machines. It then
   reads the built zip back and fails unless a file handler, and every `*.sh`
   at the root of a source path (a `backend/run_worker.sh` entry, or
   `app/*.sh` for a `backend/app` entry), carries an execute bit in its zip
   entry. A script that `exclude-patterns` removed is not required.
7. Imports each `import-targets` module under `python -X importtime`, fails if
   any cannot be imported, and writes the slowest imports of each to the job
   summary. Every target is probed even after one fails, so one run names every
   broken entrypoint. With no targets and a dotted handler, it imports the
   handler's module and also fails if the attribute is not callable.
8. Uploads to `<key-prefix>/<artifact-name>/<content-hash>.zip` with
   `If-None-Match: *`, skipping the upload when the key already exists. The
   upload is skipped altogether when `upload` is `false`, or when no bucket is
   set (see Skipping the upload below).
9. With `seed-bootstrap-key` set and the upload not skipped, copies the zip to
   that key when the object does not exist yet (see Seeding the bootstrap
   object below).

The key is content-addressed, so a commit that changes nothing in the package
reuses the existing object and Terraform sees no change.

Inputs:

| Input | Default | |
| --- | --- | --- |
| `environment` | required | GitHub Environment the job binds to |
| `artifact-name` | required | key segment, for example `standupless-workspaces` |
| `source-paths` | required | one per line, relative to the repository root; `backend/app` lands as `app/` |
| `handler` | required | a file in the package, for example `run.sh` for the Lambda Web Adapter, which must be executable; or `module.attribute` |
| `import-targets` | empty | dotted modules for the import check, separated by spaces or newlines, for example `app.common.composition.api app.common.composition.worker`; list every entrypoint the zip serves; required with a file handler unless `import-check` is `false` |
| `import-target` | empty | deprecated alias of `import-targets`, kept for existing callers; its modules are checked alongside `import-targets`' |
| `lockfile` | `backend/uv.lock` | a `uv.lock` with `pyproject.toml` beside it, or a requirements `.txt` |
| `python-version` | `3.13` | |
| `python-platform` | `aarch64-manylinux_2_28` | uv target platform; see step 2 for why 2_28 |
| `runner` | `ubuntu-24.04-arm` | keep it on the target architecture, or the import smoke cannot load the wheels |
| `uv-version` | `0.12.10` | |
| `max-unzipped-mb` | `200` | |
| `keep-aws-sdk` | `auto` | `auto`, `true` or `false` |
| `upgrade-packages` | empty | one per line, re-resolved to the newest version first, as the image builds do for `webbpulse`; pass `webbpulse` (see below) |
| `uv-export-args` | empty | one per line, for example `--extra=lambda` |
| `exclude-patterns` | empty | fnmatch patterns against package-relative paths |
| `compile-bytecode` | `true` | ship unchecked-hash `.pyc` files (step 4); `false` ships sources only |
| `import-check` | `true` | |
| `import-env` | empty | `KEY=VALUE` lines for the import smoke only |
| `importtime-top` | `25` | |
| `upload` | `true` | `false` builds and checks the zip but writes nothing to S3 |
| `require-bucket` | `false` | `true` fails the job when no bucket is set, instead of skipping the upload |
| `artifact-bucket` / `artifact-bucket-variable` | empty / `LAMBDA_ARTIFACT_BUCKET` | literal bucket, else the environment variable; both empty skips the upload |
| `seed-bootstrap-key` | empty | full key of the `lambda-api` bootstrap object, for example `lambda/<artifact-name>/bootstrap.zip`; seeded only when missing |
| `key-prefix` | `lambda` | |
| `role-to-assume` / `role-arn-variable` | empty / `AWS_DEPLOY_ROLE_ARN` | literal role ARN, else the environment variable |
| `aws-region` | `us-west-2` | |
| `codeartifact-domain` | `webbpulse` | empty installs from public PyPI |
| `codeartifact-repository` | `python` | what every app's backend deploy uses |
| `codeartifact-domain-owner` / `codeartifact-domain-owner-variable` | empty / `CODEARTIFACT_DOMAIN_OWNER` | |
| `uv-index-name` | `codeartifact` | the `[[tool.uv.index]]` name `upgrade-packages` authenticates to |

Outputs:

| Output | |
| --- | --- |
| `s3-bucket` | bucket holding the zip, empty when the upload was skipped |
| `s3-key` | `<key-prefix>/<artifact-name>/<content-hash>.zip`, empty when the upload was skipped |
| `s3-object-version` | version id, empty on an unversioned bucket |
| `content-hash` | hex sha256 of the package contents |
| `source-code-hash` | base64 sha256 of the stored zip's bytes, for `source_code_hash` |
| `unzipped-bytes` | unzipped size |
| `uploaded` | `true` when this run uploaded, `false` when the key existed or the upload was skipped |
| `skipped` | `true` when no upload was attempted, because `upload` is `false` or no bucket is set |
| `bootstrap-seeded` | `true` when this run copied the zip to `seed-bootstrap-key` because it was missing, otherwise `false` |

`content-hash`, `unzipped-bytes` and the import check are reported whether or
not the upload runs. `source-code-hash` and `s3-object-version` are empty on a
skip.

#### Seeding the bootstrap object

The `lambda-api` module in `platform-modules` creates each function from
`var.artifact` (`{ s3_bucket, s3_key }`), and that object must exist before the
first `terraform apply`. Pass the key as `seed-bootstrap-key` and the workflow
seeds it from the zip it just uploaded (or found at its content-addressed key):

```yaml
  zip:
    uses: WebbPulse/WebbPulse-Artifacts/.github/workflows/python-lambda-zip.yml@<sha>
    with:
      environment: staging
      artifact-name: webbpulse-portfolio-api
      seed-bootstrap-key: lambda/webbpulse-portfolio-api/bootstrap.zip
      # ...
```

The seed does a HeadObject on the key. On 404 or `NoSuchKey` it copies the zip
there with CopyObject and sets `bootstrap-seeded` to `true`. When the object
exists it is never overwritten, since Terraform ignores code changes after
creation and `lambda-api-deploy.yml` publishes later versions. Any other
HeadObject failure, such as a 403, fails the job. The seed is skipped when the
upload is skipped. The role needs `s3:GetObject` and `s3:PutObject` on the
bootstrap key as well as the zip's prefix, and `s3:ListBucket` on the bucket,
or S3 answers a missing key with 403.

#### Source paths flatten to their basenames

Each `source-paths` entry is copied to the zip root under its own basename,
whatever directories it sits in: `backend/run.sh` becomes `run.sh`, and
`backend/app` becomes `app/`. The handler and `import-targets` are written
against that flattened layout (`run.sh`, `app.domains.workspaces.entrypoint`),
not the repository's. Two entries with the same basename, such as
`backend/app` and `worker/app`, fail the build rather than merge.

#### Pass `upgrade-packages: webbpulse`

The image builds re-resolve `webbpulse` to its newest version at build time. The
zip installs exactly what `uv.lock` pins unless `upgrade-packages` names the
package, so a caller that leaves it empty ships the locked `webbpulse` in the
zip while the image of the same commit ships the newest one. Every app that
depends on `webbpulse` passes `upgrade-packages: webbpulse`. The default stays
empty because the workflow also serves projects that do not depend on
`webbpulse`, and naming a package the lock does not hold makes `uv lock` fail.

#### Skipping the upload

When `artifact-bucket` is empty and the Environment does not set
`LAMBDA_ARTIFACT_BUCKET`, the job builds and checks the zip, skips the upload,
sets `skipped` to `true` and `uploaded` to `false`, leaves `s3-bucket` and
`s3-key` empty, and writes the reason to the job summary. It succeeds. This
replaces a caller-side gate job: a caller's `if: vars.LAMBDA_ARTIFACT_BUCKET`
cannot see Environment-scoped variables, but this job runs inside the
Environment and can. `upload: false` skips the same way on purpose, for example
a pull-request build. `require-bucket: true` restores the hard failure.

A skip needs no AWS credentials unless `codeartifact-domain` is set, in which
case the role is still assumed to mint the CodeArtifact token. A bucket that is
set but unreachable, or a role that cannot read or write it, still fails the
job. `lambda-api-deploy.yml` skips on an empty `s3-key`, so it can follow this
job with no `if:`.

A caller:

```yaml
jobs:
  zip:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/WebbPulse-Artifacts/.github/workflows/python-lambda-zip.yml@main
    with:
      environment: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
      artifact-name: standupless-workspaces
      source-paths: |
        backend/app
        backend/run.sh
      handler: run.sh
      import-targets: app.domains.workspaces.entrypoint
      lockfile: backend/uv.lock
      upgrade-packages: webbpulse

  apply:
    if: needs.zip.outputs.skipped != 'true'
    needs: zip
    runs-on: ubuntu-latest
    steps:
      - run: |
          echo "bucket=${{ needs.zip.outputs.s3-bucket }}"
          echo "key=${{ needs.zip.outputs.s3-key }}"
          echo "hash=${{ needs.zip.outputs.source-code-hash }}"
```

`backend/run.sh` is committed with mode 0755 (`git update-index --chmod=+x`)
and execs the app behind the Lambda Web Adapter layer:

```sh
#!/bin/sh
exec python -m app.domains.workspaces.entrypoint
```

The environment needs `AWS_DEPLOY_ROLE_ARN`, `CODEARTIFACT_DOMAIN_OWNER` and
`LAMBDA_ARTIFACT_BUCKET`. The role needs the rendered CodeArtifact consumer
statements, `s3:GetObject` and `s3:PutObject` on the artifact prefix, and
`s3:ListBucket` on the bucket: without `ListBucket`, S3 answers a missing key
with 403 rather than 404, and the workflow treats that as a failure.

The packaging script runs locally too, with `UV_INDEX_URL` pointing at
CodeArtifact:

```
python3 scripts/python-lambda-zip/build_lambda_zip.py build \
  --lockfile backend/uv.lock --source backend/app \
  --source backend/run.sh --handler run.sh \
  --import-targets app.domains.workspaces.entrypoint --out-dir /tmp/lambda-zip
python3 -m unittest discover -s scripts/python-lambda-zip
python3 -m unittest discover -s scripts/lambda-api-deploy
```

### Deploying a lambda-api function

`.github/workflows/lambda-api-deploy.yml` is a reusable workflow that puts a zip
built by `python-lambda-zip.yml` live on the functions of the `lambda-api`
Terraform module in `platform-modules`. Terraform creates each function and its
aliases from a bootstrap key and ignores the code and the alias versions after
that; this workflow is the only thing that publishes a version or moves an alias.

What one run does, bound to the caller's GitHub Environment, with one run per
environment at a time (`concurrency: lambda-api-deploy-<environment>`, queued,
never cancelled):

1. Checks `deploy-targets` is a JSON object of function name to a list of alias
   names, then looks each function up with `GetFunction`. A function Lambda
   answers `ResourceNotFoundException` for is skipped with a `::notice::`
   naming it: Terraform has not created it yet, and the first deploy after the
   apply that creates it ships it. Any other error from the lookup, such as
   access denied, fails the job. It then reads the current version of every
   alias of the functions that exist. A missing alias, or a role that cannot
   read one, fails here, before anything changes.
2. For each function, waits for any update in flight (`function-updated-v2`),
   calls `UpdateFunctionCode` with the bucket, key and object version and
   `--publish`, waits for `$LATEST` to settle and for the new version to be
   `Active`, then reads the published version's `CodeSha256`. When
   `source-code-hash` is given and does not match, the job fails and no alias
   moves.
3. Only once every function has published, moves each alias to its function's
   new version with `UpdateAlias`, clearing any weighted routing on it. The first
   alias that fails stops the job; the error names the aliases already moved and
   those that were not.
4. Reads every alias back with `GetAlias`, then the `CodeSha256` of the version
   it points at with `GetFunctionConfiguration`. The job fails unless every
   alias is on the version this run published and that version's `CodeSha256`
   equals `source-code-hash` (or, without it, the hash read at publish time). A
   green run means the aliases serve the published zip.
5. With `smoke-invoke-function` set, invokes each alias of that function
   directly with an HTTP API payload v2 `GET` event for `smoke-invoke-path`, the
   shape the Lambda Web Adapter accepts, until it answers `statusCode` 200,
   `smoke-attempts` times five seconds apart. A function error, a response that
   is not JSON or any other status fails the job, as does `AccessDeniedException`,
   at once and whatever `allow-unprovisioned` says. A function
   this run skipped as not provisioned is not invoked. This smokes the version
   just published even while the HTTP API still routes to other functions, as it
   does before a lambda-api cutover.
6. With `smoke-url` set, requests `smoke-url` + `smoke-path` until it answers 2xx,
   `smoke-attempts` times five seconds apart. A failure here fails the job, but
   the aliases have already moved.
7. Writes a job summary, on failure too: every alias with its version before and
   after, whether it moved, the alias check, the smokes, and an `aws lambda update-alias`
   rollback command for each alias that did.

When none of the target functions exist yet, the job succeeds with a notice per
function: nothing is published, no alias moves, and the smoke check is skipped.
`deployed-functions` is then `[]` and `skipped-functions` lists them all.
Functions that exist are deployed exactly as before.

That does not cover a product's very first deploy, which runs before the
Terraform apply that creates the functions and their `deploy_targets` output.
By default it fails, because `LAMBDA_DEPLOY_TARGETS` is not set yet, and a
caller cannot gate itself on the variable: `if: vars.X` in the calling job does
not see Environment variables. Set `allow-unprovisioned: true` instead: an empty
`deploy-targets` with the variable unset, and a target function Lambda answers
`ResourceNotFoundException` for, are then skipped with a notice as not
provisioned yet, the job succeeds, and `skipped` is `true` when nothing was
deployed. The switch never covers an empty `s3-key` or a failed publish.

`AccessDeniedException` is never treated as not provisioned, whatever the
switch says: a deploy that cannot read its functions fails, so a permissions
regression cannot turn every later deploy into a green no-op. A deploy role
whose policy is attached by the same apply that creates the functions must be
able to read a function that does not exist yet: grant it `lambda:GetFunction`
on the planned function ARN before that first deploy, so Lambda answers
`ResourceNotFoundException`.

With `require-deploy: true` a run that would publish nothing fails instead: an
empty `s3-key` fails in the first step, and any target function that does not
exist fails the lookup before anything is published or moved. Turn it on once
the functions exist, so a stale `LAMBDA_DEPLOY_TARGETS` or a zip job that
skipped its upload goes red rather than green with nothing deployed. The
default, `false`, keeps the skips described here. With both switches on, the
not-provisioned cases above still skip with a notice, and an empty `s3-key`
still fails.

When `s3-key` is empty the job skips the deploy: it writes a skip line to the
job summary, sets `skipped` to `true`, and succeeds without assuming the role or
making any AWS call. `deploy-targets` is not checked on a skip. A zip job that
skipped its upload, because `upload` is `false` or the Environment sets no
`LAMBDA_ARTIFACT_BUCKET`, reports an empty `s3-key`, so this job can follow it
with no `if:` on the caller. A set `s3-key` with an empty `s3-bucket` still fails.

Publishing happens even when the key is unchanged. A re-deploy after a
configuration change on `$LATEST` (an environment variable, memory, a layer)
still gets a new version, because `PublishVersion` compares the code and the
configuration against the last published version. When neither has changed,
Lambda returns the existing latest version and the aliases stay where they are.

Inputs:

| Input | Default | |
| --- | --- | --- |
| `environment` | required | GitHub Environment the job binds to, and the concurrency key |
| `s3-bucket` | required | `python-lambda-zip.yml`'s `s3-bucket`; may be empty only when `s3-key` is |
| `s3-key` | required | `python-lambda-zip.yml`'s `s3-key`; empty skips the deploy and the job succeeds |
| `s3-object-version` | empty | `python-lambda-zip.yml`'s `s3-object-version`; empty deploys the current object |
| `source-code-hash` | empty | `python-lambda-zip.yml`'s `source-code-hash`; when set, each published `CodeSha256` must equal it |
| `deploy-targets` / `deploy-targets-variable` | empty / `LAMBDA_DEPLOY_TARGETS` | JSON object of function name to alias list, the module's `deploy_targets` output, for example `{"app-production-api": ["live"]}`; literal value, else the environment variable |
| `aws-region` | `us-west-2` | region of the functions and the bucket |
| `role-to-assume` / `role-arn-variable` | empty / `AWS_DEPLOY_ROLE_ARN` | literal role ARN, else the environment variable |
| `smoke-url` / `smoke-url-variable` | empty / empty | base URL checked after the aliases move; literal value, else the environment variable named, for example `API_URL`; both empty skips the check |
| `smoke-path` | `/health` | appended to `smoke-url` |
| `smoke-invoke-function` | empty | a function in `deploy-targets` whose aliases are invoked after the move with a `GET` event and must answer `statusCode` 200; empty skips the invoke smoke |
| `smoke-invoke-path` | `/health` | path of the invoke smoke's `GET` event, starting with `/` |
| `smoke-attempts` | `6` | tries of each smoke, five seconds apart |
| `require-deploy` | `false` | `true` fails the job on an empty `s3-key` or a target function that does not exist, instead of skipping with a notice |
| `allow-unprovisioned` | `false` | `true` skips with a notice, and succeeds, when the targets variable is unset or a target function answers `ResourceNotFoundException`; takes precedence over `require-deploy` for those cases only. `AccessDeniedException` always fails |
| `runner` | `ubuntu-24.04` | |

Outputs:

| Output | |
| --- | --- |
| `published-versions` | JSON object of function name to the version this run published |
| `alias-moves` | JSON list of `{function, alias, from, to}` for every alias this run moved |
| `skipped` | `true` when `s3-key` was empty and nothing was deployed; with `allow-unprovisioned`, also when the targets were unset or no target function was provisioned |
| `deployed-functions` | JSON list of the target functions that exist and that this run deployed to; `[]` when nothing was deployed |
| `skipped-functions` | JSON list of the target functions skipped because they do not exist yet |

A caller, chained after the zip build:

```yaml
jobs:
  zip:
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/WebbPulse-Artifacts/.github/workflows/python-lambda-zip.yml@main
    with:
      environment: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
      artifact-name: standupless-workspaces
      source-paths: |
        backend/app
        backend/run.sh
      handler: run.sh
      import-targets: app.domains.workspaces.entrypoint

  deploy:
    needs: zip
    permissions:
      contents: read
      id-token: write
    uses: WebbPulse/WebbPulse-Artifacts/.github/workflows/lambda-api-deploy.yml@main
    with:
      environment: ${{ github.ref_name == 'main' && 'production' || 'staging' }}
      s3-bucket: ${{ needs.zip.outputs.s3-bucket }}
      s3-key: ${{ needs.zip.outputs.s3-key }}
      s3-object-version: ${{ needs.zip.outputs.s3-object-version }}
      source-code-hash: ${{ needs.zip.outputs.source-code-hash }}
      smoke-url-variable: API_URL
      smoke-path: /health
```

`LAMBDA_DEPLOY_TARGETS` holds `terraform output -json deploy_targets` for that
environment, set on the GitHub Environment like the other deploy variables.
Pass Environment variables by name (`deploy-targets-variable`,
`smoke-url-variable`, `role-arn-variable`), never as `${{ vars.X }}` in `with:`:
`with:` is evaluated in the calling job, which is bound to no Environment and so
sees only repository and organization variables. The deploy job reads the named
variables from inside the Environment. An explicit `deploy-targets`, `smoke-url`
or `role-to-assume` wins over its variable.

The deploy role needs, for every function in `deploy-targets`:

| Action | Resource |
| --- | --- |
| `lambda:UpdateFunctionCode`, `lambda:PublishVersion`, `lambda:GetFunction`, `lambda:GetFunctionConfiguration` | `arn:aws:lambda:<region>:<account>:function:<function_name>` and `...:function:<function_name>:*` (the published version is read by qualifier) |
| `lambda:UpdateAlias`, `lambda:GetAlias` | `arn:aws:lambda:<region>:<account>:function:<function_name>:<alias>`; the alias check after the move reads each alias again with `GetAlias` and its version with `GetFunctionConfiguration`, both already granted here |
| `lambda:InvokeFunction` | `arn:aws:lambda:<region>:<account>:function:<function_name>:<alias>`, only with `smoke-invoke-function`, for that function's aliases. The module's `deploy_policy_json` does not grant it; add it to the deploy role yourself, for example the `module.lambda_api.alias_arn` values through the github-actions-role module's `lambda_image_deploy.invoke_function_arns` |
| `s3:GetObject` | `arn:aws:s3:::<bucket>/<key-prefix>/<artifact-name>/*` |
| `s3:GetObjectVersion` | the same, when `s3-object-version` is passed |
| `kms:Decrypt` | the bucket's key, on an SSE-KMS bucket |

Lambda fetches the zip with the caller's credentials, not as a service, which is
why the S3 grants belong on the deploy role. The module's `deploy_policy_json`
output renders these statements for its functions; attach it rather than writing
them by hand.

### Granting a consumer account access

1. Apply this root first. A consumer that applies first reads an empty remote
   state and drops the statements from its role, which fails closed: its builds
   keep working against the public registries until the role is reapplied.
2. In the consumer's own root, read this workspace's remote state and feed
   `codeartifact_consumer_policy_statements` into the `github-actions-role`
   module's `policy_statements`. Do not reconstruct the statements by hand.
3. Confirm `sts:GetServiceBearerToken` is in the consumer's identity policy. It
   is in the rendered statements, pinned with an `sts:AWSServiceName` condition.
4. In a workflow, the job exchanges its GitHub OIDC token for its own account's
   role, and that role fetches a CodeArtifact token scoped to the job:
   `aws codeartifact login --tool pip --domain webbpulse --domain-owner "$CODEARTIFACT_DOMAIN_OWNER" --repository shared`.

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
with its repository id and its `sub_claim_prefix`
(`gh api repos/WebbPulse/<repo>/actions/oidc/customization/sub`), apply this
root, then add the entries below to the repository's `.github/dependabot.yml`:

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
| Consumer accounts | `036807648992`, `621554169154`, `734702670403`, `748861776298`, `870550636948`, `897427573432`, `212598081999`, `147741822161`, `167557610890`, `832896310536` |
| Role name prefix | `artifacts-shared-` |
| Publisher roles | `artifacts-shared-python-publisher`, `artifacts-shared-npm-publisher`, `artifacts-shared-base-image-publisher`, each `arn:aws:iam::432410731887:role/<name>` |
| Dependabot reader role | `artifacts-shared-dependabot-reader`, trusted by Standupless (`1375434030`), CarModPicker (`1034793334`) and WebbPulse-Portfolio (`1029410045`) |
| GitHub organization id | `185014056` |
| Shared modules | `terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/<name>`, `~> 2.0` |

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
- **The Dependabot role pins `repository_id` and `repository_owner_id`, and
  wildcards only the end of `sub`.** GitHub does not document the subject a
  Dependabot update job carries; the job runs as the dynamic workflow
  `dynamic/dependabot/dependabot-updates` on the `target-branch`, with actor
  `dependabot[bot]`. IAM refuses a GitHub trust policy without a `sub`
  condition, so the role matches `<sub_claim_prefix>:*` and lets the immutable
  id claims carry the real check. Every trusted repository issues the
  immutable prefix; each records its own as a list, so a repository can be
  moved between prefixes with both trusted for the cut. A refused assume shows up in this account's CloudTrail as
  `AssumeRoleWithWebIdentity`, with the token's subject in `userIdentity`.
- **The two package roles are scoped to the `publish` GitHub Environment**, so a
  workflow not bound to that environment cannot assume the role however its other
  workflows are written. The environment must exist in the package repository
  before the first release, or the token carries no `environment:publish` subject
  and the assume is refused. The base image role is scoped to
  `ref:refs/heads/main` instead: its tag is the commit sha, cannot move, and a
  bad image is superseded by the next commit rather than burning a version.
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
  stages are byte identical. A second pinned image defeats `base-image-cache`,
  which resolves one `ARG BASE_IMAGE=` only; `ONBUILD` runs before the child copies
  its lockfile in; and `ARG DEPENDENCY_RESOLUTION` has to stay next to the
  CodeArtifact `RUN` in the product, because the stamp is per build and per
  environment. `images/python-lambda-base/README.md` has the full reasoning.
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
│   ├── python-lambda-base.yml   builds and pushes the shared base image
│   ├── python-lambda-zip.yml    reusable: builds and uploads a Python Lambda zip
│   └── lambda-api-deploy.yml    reusable: publishes the zip and moves the lambda-api aliases
├── images/
│   └── python-lambda-base/
│       ├── Dockerfile           Python 3.13 plus the Lambda Web Adapter, both pinned by digest
│       └── README.md            what the image carries, and why there is no builder image
├── scripts/
│   ├── lambda-api-deploy/       the target check the deploy workflow runs, and its tests
│   └── python-lambda-zip/       the packaging script the zip workflow runs, and its tests
└── terraform/
    ├── versions.tf        required_version and providers; the runner writes the backend
    ├── providers.tf       the aws provider and its default tags, and awscc
    ├── variables.tf       aws_region and environment
    ├── locals.tf          the prefix, common tags, the publisher policy statements, and the Dependabot repositories
    ├── data.tf            caller identity and region
    ├── codeartifact.tf    the domain, its five repositories, and the first-party package groups
    ├── ecr.tf             the base image repository and its policy
    ├── iam_publishers.tf  the three GitHub OIDC publisher roles
    ├── iam_dependabot.tf  the read-only CodeArtifact role Dependabot assumes through OIDC
    ├── management.tf      the resource group, anomaly detection and budgets
    └── outputs.tf         ARNs, ids, and the rendered consumer policy
```
