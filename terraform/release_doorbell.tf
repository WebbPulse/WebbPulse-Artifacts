locals {
  release_doorbell_name             = "${local.prefix}-release-doorbell"
  release_doorbell_receiver_name    = "${local.release_doorbell_name}-receiver"
  release_doorbell_dispatcher_name  = "${local.release_doorbell_name}-dispatcher"
  release_doorbell_parameter_prefix = "/${local.prefix}/release-doorbell"

  release_doorbell_webhook_secret_parameter = "${local.release_doorbell_parameter_prefix}/webhook-secret"
  release_doorbell_private_key_parameter    = "${local.release_doorbell_parameter_prefix}/app-private-key"

  release_doorbell_parameter_arn_prefix = "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter"
  release_doorbell_account_root_arn     = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"
  release_doorbell_owner_role_pattern   = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/aws-reserved/sso.amazonaws.com/*AWSReservedSSO_AdministratorAccess_*"

  release_doorbell_secret_readers = {
    receiver = {
      role_arn      = aws_iam_role.release_doorbell["receiver"].arn
      parameter_arn = "${local.release_doorbell_parameter_arn_prefix}${local.release_doorbell_webhook_secret_parameter}"
    }
    dispatcher = {
      role_arn      = aws_iam_role.release_doorbell["dispatcher"].arn
      parameter_arn = "${local.release_doorbell_parameter_arn_prefix}${local.release_doorbell_private_key_parameter}"
    }
  }

  release_doorbell_functions = {
    receiver   = local.release_doorbell_receiver_name
    dispatcher = local.release_doorbell_dispatcher_name
  }

  release_doorbell_debounce_seconds   = 60
  release_doorbell_dedupe_seconds     = 604800
  release_doorbell_dispatcher_timeout = 60

  release_doorbell_layer_arn     = "arn:aws:lambda:us-west-2:017000801446:layer:AWSLambdaPowertoolsPythonV3-python313-arm64"
  release_doorbell_layer_version = 47
  release_doorbell_layer_sha256  = "e4zkpq07PvbJYg1a7CA2oD0a+RjSEVdxeDYUlPdtn/8="

  release_doorbell_metric_namespace = "ReleaseDoorbell"
  release_doorbell_held_metric      = "ReleaseNeedsAttention"

  release_doorbell_alarms = {
    "dead-letters" = {
      description = "A release request failed three times and is parked on the dead letter queue. Read the dispatcher's log, fix the cause and redrive the queue."
      namespace   = "AWS/SQS"
      metric_name = "ApproximateNumberOfMessagesVisible"
      dimensions  = { QueueName = module.release_doorbell_queue.dead_letter_queue_name }
      statistic   = "Maximum"
      threshold   = 0
    }
    "dispatcher-errors" = {
      description = "The dispatcher failed to start promote-hub.yml."
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.release_doorbell_dispatcher.function_name }
      statistic   = "Sum"
      threshold   = 0
    }
    "release-held" = {
      description = "A release is held or a release workflow failed. Open the newest failed promote-hub or auto-release run in WebbPulse/.github: its log names the repository and the gate that held it."
      namespace   = local.release_doorbell_metric_namespace
      metric_name = local.release_doorbell_held_metric
      dimensions  = {}
      statistic   = "Sum"
      threshold   = 0
    }
    "receiver-errors" = {
      description = "The receiver failed closed: its webhook secret is missing or unusable, or the table or queue refused it. The delivery was lost unless it is redelivered from the webhook's page."
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.release_doorbell_receiver.function_name }
      statistic   = "Sum"
      threshold   = 0
    }
    "receiver-refusals" = {
      description = "The receiver refused more than 20 requests in five minutes, nearly always for a bad signature. Either the webhook secret no longer matches or someone is probing the URL."
      namespace   = "AWS/Lambda"
      metric_name = "Url4xxCount"
      dimensions  = { FunctionName = aws_lambda_function.release_doorbell_receiver.function_name }
      statistic   = "Sum"
      threshold   = 20
    }
    "receiver-throttles" = {
      description = "The receiver ran out of its reserved concurrency, so deliveries were dropped."
      namespace   = "AWS/Lambda"
      metric_name = "Throttles"
      dimensions  = { FunctionName = aws_lambda_function.release_doorbell_receiver.function_name }
      statistic   = "Sum"
      threshold   = 0
    }
    "dispatcher-throttles" = {
      description = "The dispatcher was throttled, so release requests are waiting."
      namespace   = "AWS/Lambda"
      metric_name = "Throttles"
      dimensions  = { FunctionName = aws_lambda_function.release_doorbell_dispatcher.function_name }
      statistic   = "Sum"
      threshold   = 0
    }
  }
}

data "aws_iam_policy_document" "release_doorbell_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "release_doorbell" {
  for_each = local.release_doorbell_functions

  name               = each.value
  description        = "Execution role of the ${each.value} Lambda and nothing else"
  assume_role_policy = data.aws_iam_policy_document.release_doorbell_trust.json
}

data "aws_iam_policy_document" "release_doorbell_key" {
  statement {
    sid    = "AdministerWithoutUsing"
    effect = "Allow"
    actions = [
      "kms:CancelKeyDeletion",
      "kms:CreateAlias",
      "kms:DeleteAlias",
      "kms:DescribeKey",
      "kms:DisableKey",
      "kms:DisableKeyRotation",
      "kms:EnableKey",
      "kms:EnableKeyRotation",
      "kms:GetKeyPolicy",
      "kms:GetKeyRotationStatus",
      "kms:ListAliases",
      "kms:ListGrants",
      "kms:ListKeyPolicies",
      "kms:ListKeyRotations",
      "kms:ListResourceTags",
      "kms:PutKeyPolicy",
      "kms:RevokeGrant",
      "kms:RotateKeyOnDemand",
      "kms:ScheduleKeyDeletion",
      "kms:TagResource",
      "kms:UntagResource",
      "kms:UpdateAlias",
      "kms:UpdateKeyDescription",
    ]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = [local.release_doorbell_account_root_arn]
    }
  }

  statement {
    sid       = "OwnerEncryptsParameters"
    effect    = "Allow"
    actions   = ["kms:Encrypt"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = [local.release_doorbell_account_root_arn]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:PrincipalArn"
      values   = [local.release_doorbell_owner_role_pattern]
    }

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${var.aws_region}.amazonaws.com"]
    }
  }

  dynamic "statement" {
    for_each = local.release_doorbell_secret_readers

    content {
      sid       = "${title(statement.key)}DecryptsItsParameter"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = ["*"]

      principals {
        type        = "AWS"
        identifiers = [statement.value.role_arn]
      }

      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = ["ssm.${var.aws_region}.amazonaws.com"]
      }

      condition {
        test     = "StringEquals"
        variable = "kms:EncryptionContext:PARAMETER_ARN"
        values   = [statement.value.parameter_arn]
      }
    }
  }

  statement {
    sid       = "NobodyElseDecrypts"
    effect    = "Deny"
    actions   = ["kms:Decrypt", "kms:ReEncryptFrom"]
    resources = ["*"]

    principals {
      type        = "AWS"
      identifiers = ["*"]
    }

    condition {
      test     = "ArnNotEquals"
      variable = "aws:PrincipalArn"
      values   = [for reader in local.release_doorbell_secret_readers : reader.role_arn]
    }
  }
}

resource "aws_kms_key" "release_doorbell" {
  description             = "Encrypts the release doorbell's webhook secret and GitHub App private key in SSM"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.release_doorbell_key.json
}

resource "aws_kms_alias" "release_doorbell" {
  name          = "alias/${local.release_doorbell_name}"
  target_key_id = aws_kms_key.release_doorbell.key_id
}

module "release_doorbell_table" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/dynamodb-tables"
  version = "2.98.0"

  name_prefix = local.prefix

  tables = {
    "release-doorbell" = {
      attributes             = [{ name = "pk", type = "S" }]
      hash_key               = "pk"
      ttl_attribute          = "expires_at"
      point_in_time_recovery = false
      deletion_protection    = false
    }
  }
}

module "release_doorbell_queue" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/sqs-queue"
  version = "2.98.0"

  name                       = local.release_doorbell_name
  delay_seconds              = local.release_doorbell_debounce_seconds
  consumer_timeout_seconds   = local.release_doorbell_dispatcher_timeout
  visibility_timeout_seconds = 6 * local.release_doorbell_dispatcher_timeout
  max_receive_count          = 3
}

resource "aws_cloudwatch_log_group" "release_doorbell" {
  for_each = local.release_doorbell_functions

  name              = "/aws/lambda/${each.value}"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_metric_filter" "release_doorbell_held" {
  name           = "${local.release_doorbell_name}-release-held"
  log_group_name = aws_cloudwatch_log_group.release_doorbell["receiver"].name
  pattern        = "\"release needs attention\""

  metric_transformation {
    namespace = local.release_doorbell_metric_namespace
    name      = local.release_doorbell_held_metric
    value     = "1"
  }
}

data "aws_iam_policy_document" "release_doorbell_runtime" {
  for_each = local.release_doorbell_functions

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.release_doorbell[each.key].arn}:*"]
  }

  statement {
    sid       = "ReadOwnSecret"
    actions   = ["ssm:GetParameter"]
    resources = [local.release_doorbell_secret_readers[each.key].parameter_arn]
  }

  statement {
    sid       = "DecryptOwnSecret"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.release_doorbell.arn]

    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:PARAMETER_ARN"
      values   = [local.release_doorbell_secret_readers[each.key].parameter_arn]
    }
  }

  dynamic "statement" {
    for_each = each.key == "receiver" ? [1] : []

    content {
      sid       = "RememberDeliveries"
      actions   = ["dynamodb:PutItem"]
      resources = module.release_doorbell_table.table_arns_list
    }
  }

  dynamic "statement" {
    for_each = each.key == "receiver" ? [1] : []

    content {
      sid       = "QueueReleaseRequests"
      actions   = ["sqs:SendMessage"]
      resources = [module.release_doorbell_queue.queue_arn]
    }
  }
}

resource "aws_iam_role_policy" "release_doorbell" {
  for_each = local.release_doorbell_functions

  name   = "runtime"
  role   = aws_iam_role.release_doorbell[each.key].id
  policy = data.aws_iam_policy_document.release_doorbell_runtime[each.key].json
}

data "archive_file" "release_doorbell" {
  for_each = local.release_doorbell_functions

  type        = "zip"
  source_file = "${path.module}/release_doorbell/${each.key}.py"
  output_path = "${path.module}/.terraform/release_doorbell_${each.key}.zip"
}

data "aws_lambda_layer_version" "release_doorbell_crypto" {
  layer_name = local.release_doorbell_layer_arn
  version    = local.release_doorbell_layer_version

  lifecycle {
    postcondition {
      condition     = self.code_sha256 == local.release_doorbell_layer_sha256
      error_message = "The signing layer's content does not match its pinned SHA-256."
    }
  }
}

resource "aws_lambda_function" "release_doorbell_receiver" {
  function_name    = local.release_doorbell_receiver_name
  description      = "Verifies the WebbPulse organization webhook and queues a release request for a green staging check"
  role             = aws_iam_role.release_doorbell["receiver"].arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "receiver.handler"
  filename         = data.archive_file.release_doorbell["receiver"].output_path
  source_code_hash = data.archive_file.release_doorbell["receiver"].output_base64sha256
  memory_size      = 256
  timeout          = 10

  reserved_concurrent_executions = 50

  environment {
    variables = {
      TABLE_NAME               = module.release_doorbell_table.table_names["release-doorbell"]
      QUEUE_URL                = module.release_doorbell_queue.queue_url
      WEBHOOK_SECRET_PARAMETER = local.release_doorbell_webhook_secret_parameter
      REPOSITORIES             = jsonencode(var.release_doorbell_repositories)
      DEDUPE_SECONDS           = local.release_doorbell_dedupe_seconds
      DEBOUNCE_SECONDS         = local.release_doorbell_debounce_seconds
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.release_doorbell["receiver"].name
  }

  depends_on = [aws_iam_role_policy.release_doorbell]
}

resource "aws_lambda_function_url" "release_doorbell_receiver" {
  function_name      = aws_lambda_function.release_doorbell_receiver.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "release_doorbell_receiver_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.release_doorbell_receiver.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "release_doorbell_receiver_invoke" {
  statement_id             = "AllowPublicInvokeThroughFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.release_doorbell_receiver.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_lambda_function" "release_doorbell_dispatcher" {
  function_name    = local.release_doorbell_dispatcher_name
  description      = "Dispatches promote-hub.yml in WebbPulse/.github for one queued repository"
  role             = aws_iam_role.release_doorbell["dispatcher"].arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "dispatcher.handler"
  filename         = data.archive_file.release_doorbell["dispatcher"].output_path
  source_code_hash = data.archive_file.release_doorbell["dispatcher"].output_base64sha256
  layers           = [data.aws_lambda_layer_version.release_doorbell_crypto.arn]
  memory_size      = 256
  timeout          = local.release_doorbell_dispatcher_timeout

  environment {
    variables = {
      APP_CLIENT_ID         = var.release_doorbell_app_client_id
      PRIVATE_KEY_PARAMETER = local.release_doorbell_private_key_parameter
      REPOSITORIES          = jsonencode(var.release_doorbell_repositories)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.release_doorbell["dispatcher"].name
  }

  depends_on = [aws_iam_role_policy.release_doorbell]
}

module "release_doorbell_event_source" {
  source  = "terraform.webbpulse.com/WebbPulse/platform-modules/aws//modules/lambda-event-source"
  version = "2.98.0"

  function_name            = aws_lambda_function.release_doorbell_dispatcher.function_name
  function_timeout_seconds = local.release_doorbell_dispatcher_timeout
  role_name                = aws_iam_role.release_doorbell["dispatcher"].name

  event_sources = {
    "release-requests" = {
      source_arn                       = module.release_doorbell_queue.queue_arn
      batch_size                       = 1
      maximum_concurrency              = 2
      function_response_types          = []
      queue_visibility_timeout_seconds = module.release_doorbell_queue.visibility_timeout_seconds
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "release_doorbell" {
  for_each = local.release_doorbell_alarms

  alarm_name          = "${local.release_doorbell_name}-${each.key}"
  alarm_description   = each.value.description
  namespace           = each.value.namespace
  metric_name         = each.value.metric_name
  dimensions          = each.value.dimensions
  statistic           = each.value.statistic
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.threshold
  period              = 300
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
