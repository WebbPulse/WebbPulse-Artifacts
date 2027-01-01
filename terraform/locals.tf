locals {
  project = "Artifacts"

  prefix = "${lower(local.project)}-${var.environment}"

  common_tags = {
    Project     = local.project
    Environment = var.environment
    ManagedBy   = "terraform"
  }

  notification_emails = ["tyler@webbpulse.com"]

  codeartifact_domain = "webbpulse"

  consumer_account_ids = [
    "036807648992",
    "621554169154",
    "734702670403",
    "748861776298",
    "870550636948",
    "897427573432",
    "212598081999",
    "147741822161",
    "167557610890",
    "832896310536",
    "747730630105",
    "564612156413",
    "860922940110",
    "774098480052",
    "658652553960",
    "105223175157",
    "244525753875",
    "004170646619",
    "229844518062",
    "217411213310",
  ]

  python_publish_repository_arn = module.codeartifact.repository_arns["python"]
  npm_publish_repository_arn    = module.codeartifact.repository_arns["npm"]

  publisher_token_statements = [
    {
      sid       = "CodeArtifactToken"
      actions   = ["codeartifact:GetAuthorizationToken"]
      resources = [module.codeartifact.domain_arn]
    },
    {
      sid       = "CodeArtifactBearerToken"
      actions   = ["sts:GetServiceBearerToken"]
      resources = ["*"]
      condition = {
        StringEquals = {
          "sts:AWSServiceName" = ["codeartifact.amazonaws.com"]
        }
      }
    },
  ]

  publisher_package_actions = [
    "codeartifact:DescribePackageVersion",
    "codeartifact:ListPackageVersions",
    "codeartifact:PublishPackageVersion",
    "codeartifact:PutPackageMetadata",
  ]

  publisher_repository_actions = [
    "codeartifact:DescribeRepository",
    "codeartifact:GetRepositoryEndpoint",
    "codeartifact:ListPackages",
    "codeartifact:ReadFromRepository",
  ]

  python_publish_package_arn = "${replace(local.python_publish_repository_arn, ":repository/", ":package/")}/*"
  npm_publish_package_arn    = "${replace(local.npm_publish_repository_arn, ":repository/", ":package/")}/*"

  python_publisher_policy_statements = concat(
    local.publisher_token_statements,
    [
      {
        sid       = "CodeArtifactPublishPythonPackages"
        actions   = local.publisher_package_actions
        resources = [local.python_publish_package_arn]
      },
      {
        sid       = "CodeArtifactPublishPythonRepository"
        actions   = local.publisher_repository_actions
        resources = [local.python_publish_repository_arn]
      },
    ],
  )

  npm_publisher_policy_statements = concat(
    local.publisher_token_statements,
    [
      {
        sid       = "CodeArtifactPublishNpmPackages"
        actions   = local.publisher_package_actions
        resources = [local.npm_publish_package_arn]
      },
      {
        sid       = "CodeArtifactPublishNpmRepository"
        actions   = local.publisher_repository_actions
        resources = [local.npm_publish_repository_arn]
      },
    ],
  )

  github_org_id = "185014056"

  dependabot_reader_repositories = {
    "Standupless" = {
      id           = "1375434030"
      sub_prefixes = ["repo:WebbPulse@185014056/Standupless@1375434030"]
    }
    "CarModPicker" = {
      id           = "1034793334"
      sub_prefixes = ["repo:WebbPulse@185014056/CarModPicker@1034793334"]
    }
    "WebbPulse-Portfolio" = {
      id           = "1029410045"
      sub_prefixes = ["repo:WebbPulse@185014056/WebbPulse-Portfolio@1029410045"]
    }
    "WebbPulse-Site" = {
      id           = "1431798864"
      sub_prefixes = ["repo:WebbPulse@185014056/WebbPulse-Site@1431798864"]
    }
    "Flagvane" = {
      id       = "1489550319"
      subjects = ["repo:WebbPulse@185014056/Flagvane@1489550319:ref:refs/heads/staging"]
    }
    "Watchlamp" = {
      id       = "1489550415"
      subjects = ["repo:WebbPulse@185014056/Watchlamp@1489550415:ref:refs/heads/staging"]
    }
    "Waxtrail" = {
      id       = "1489611435"
      subjects = ["repo:WebbPulse@185014056/Waxtrail@1489611435:ref:refs/heads/staging"]
    }
    "Spanwake" = {
      id       = "1489611338"
      subjects = ["repo:WebbPulse@185014056/Spanwake@1489611338:ref:refs/heads/staging"]
    }
    "WebbPulse-Terraform" = {
      id       = "1375403660"
      subjects = ["repo:WebbPulse@185014056/WebbPulse-Terraform@1375403660:ref:refs/heads/staging"]
    }
  }

  dependabot_reader_repository_actions = [
    "codeartifact:DescribeRepository",
    "codeartifact:GetRepositoryEndpoint",
    "codeartifact:ListPackages",
    "codeartifact:ReadFromRepository",
  ]

  dependabot_reader_package_actions = [
    "codeartifact:DescribePackageVersion",
    "codeartifact:GetPackageVersionAsset",
    "codeartifact:GetPackageVersionReadme",
    "codeartifact:ListPackageVersionAssets",
    "codeartifact:ListPackageVersionDependencies",
    "codeartifact:ListPackageVersions",
  ]

  base_image_repository_arn = module.ecr.repository_arns["python-lambda-base"]

  base_image_publisher_policy_statements = [
    {
      sid       = "EcrAuth"
      actions   = ["ecr:GetAuthorizationToken"]
      resources = ["*"]
    },
    {
      sid = "EcrPushBaseImage"
      actions = [
        "ecr:BatchCheckLayerAvailability",
        "ecr:BatchGetImage",
        "ecr:CompleteLayerUpload",
        "ecr:DescribeImages",
        "ecr:DescribeRepositories",
        "ecr:GetDownloadUrlForLayer",
        "ecr:InitiateLayerUpload",
        "ecr:PutImage",
        "ecr:UploadLayerPart",
      ]
      resources = [local.base_image_repository_arn]
    },
  ]
}
