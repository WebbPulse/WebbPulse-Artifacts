variable "aws_region" {
  description = "Region every resource in this root is created in."
  type        = string
  default     = "us-west-2"

  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[0-9]$", var.aws_region))
    error_message = "aws_region must be an AWS region name such as us-west-2."
  }
}

variable "environment" {
  description = "Which environment this workspace deploys. There is exactly one, and it is shared."
  type        = string
  default     = "shared"

  validation {
    condition     = var.environment == "shared"
    error_message = "environment must be \"shared\". The artifacts account holds one registry estate consumed by production and staging alike, so there is no second environment to name."
  }
}

variable "release_doorbell_repositories" {
  description = "Repositories whose green staging checks may start a release, mirroring tools/auto-release/repos.json in WebbPulse/.github. The receiver and the dispatcher both check it, and promote-hub.yml checks its own copy again."
  type        = list(string)
  default = [
    "WebbPulse/CarModPicker",
    "WebbPulse/Flagvane",
    "WebbPulse/Spanwake",
    "WebbPulse/Standupless",
    "WebbPulse/Watchlamp",
    "WebbPulse/WebbPulse-Portfolio",
    "WebbPulse/WebbPulse-Site",
    "WebbPulse/WebbPulse-Terraform",
  ]

  validation {
    condition     = length(var.release_doorbell_repositories) > 0 && alltrue([for repository in var.release_doorbell_repositories : can(regex("^WebbPulse/[A-Za-z0-9._-]+$", repository))])
    error_message = "release_doorbell_repositories must name at least one repository, each as WebbPulse/<name>."
  }
}

variable "release_doorbell_app_client_id" {
  description = "Client id of the GitHub App that dispatches promote-hub.yml. It is public, not a secret. Empty until the App exists, and until then every dispatch fails and is parked on the dead letter queue."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[0-9A-Za-z.]*$", var.release_doorbell_app_client_id))
    error_message = "release_doorbell_app_client_id must be a GitHub App client id, letters, digits and dots only."
  }
}
