# python-lambda-base

The base layer for the product backends' container images: Python 3.13, the Lambda
Web Adapter, and the non-root `app` user. Standupless deploys these images to Lambda.
CarModPicker and WebbPulse-Terraform deploy their Lambdas as zip archives and build
the image for local containers. It carries no `webbpulse` package and no
application dependencies, has no `ENTRYPOINT` and no `CMD`. See the repository
[README](../../README.md) for how it is published and pinned.

## Why there is no builder image or builder stage

The three product backends (`CarModPicker/backend`, `Standupless/backend`,
`WebbPulse-Terraform/backend`) have nearly identical builder stages: an
`ARG BASE_IMAGE`, a digest-pinned `uv`, the same `UV_*` environment, and the same
two-layer install from the lockfile: a `uv sync` that excludes `webbpulse`, then a
CodeArtifact-authenticated `uv sync` that adds it.

That duplication is deliberate. Publishing a second `python-lambda-builder` image,
or a `builder` target of this one, was evaluated and rejected for two reasons.

**It would defeat the base image cache.** `WebbPulse/.github/actions/base-image-cache`
reads a single reference out of the Dockerfile:

```
sed -n 's/^[[:space:]]*ARG[[:space:]][[:space:]]*BASE_IMAGE=\(.*\)$/\1/p' "$DOCKERFILE" | head -n 1
```

It emits one `<reference>=oci-layout://<dir>@<digest>` build context. A product
pinning a builder image as well as this one gets a cache entry for the first and a
registry pull for the second. A deploy that builds one image per domain would make
one extra cross-account ECR pull per domain, to remove lines that do not change
between deploys.

**`ONBUILD` cannot express the install.** `ONBUILD` triggers run as part of the
child's `FROM`, before any instruction in the child stage. The install needs
`pyproject.toml` and `uv.lock` in the build context, which the child copies in
*after* `FROM`. An `ONBUILD RUN` would resolve against an empty `/build`. Ordering
the child as `COPY` then `RUN <script>` works, but then the trigger is doing
nothing and the shared artifact is only a shell script.

The product would also still have to mount `codeartifact_token` itself. What is shared
here, a pinned `uv`, a set of `UV_*` values and a two-layer install, is small and
stable. Removing the duplication would cost slower builds and a weaker cache.

Revisit this if `base-image-cache` learns to serve more than one reference.
