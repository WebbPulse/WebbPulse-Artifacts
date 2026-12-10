locals {
  ci_codeartifact_reader_subject_owners = [
    "repo:WebbPulse",
    "repo:WebbPulse@${local.github_org_id}",
  ]

  ci_codeartifact_reader_subject_claims = [
    "pull_request",
    "ref:refs/heads/staging",
    "ref:refs/heads/main",
  ]

  ci_codeartifact_reader_release_repositories = {
    "Flagvane" = "1489550319"
  }

  ci_codeartifact_reader_release_subjects = [
    for name, id in local.ci_codeartifact_reader_release_repositories :
    "repo:WebbPulse@${local.github_org_id}/${name}@${id}:ref:refs/tags/v*"
  ]

  ci_codeartifact_reader_subjects = sort(concat(
    flatten([
      for owner in local.ci_codeartifact_reader_subject_owners : [
        for claim in local.ci_codeartifact_reader_subject_claims : "${owner}/*:${claim}"
      ]
    ]),
    local.ci_codeartifact_reader_release_subjects,
  ))
}

resource "aws_iam_role" "ci_codeartifact_reader" {
  name                 = "github-ci-codeartifact-read"
  description          = "Read-only CodeArtifact access for CI in every WebbPulse repository, assumed through GitHub OIDC by pull request runs, pushes to staging and main, and v* release tags in the listed release repositories, so backend CI runs before a product has its own CI role."
  max_session_duration = 3600

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "WebbPulseCiRuns"
        Effect = "Allow"
        Principal = {
          Federated = module.python_publisher_role.oidc_provider_arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "token.actions.githubusercontent.com:aud"                 = "sts.amazonaws.com"
            "token.actions.githubusercontent.com:repository_owner_id" = local.github_org_id
          }
          StringLike = {
            "token.actions.githubusercontent.com:sub" = local.ci_codeartifact_reader_subjects
          }
        }
      }
    ]
  })
}

resource "aws_iam_role_policy" "ci_codeartifact_reader" {
  name = "codeartifact-read"
  role = aws_iam_role.ci_codeartifact_reader.id

  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = module.codeartifact.consumer_policy_statements
  })
}
