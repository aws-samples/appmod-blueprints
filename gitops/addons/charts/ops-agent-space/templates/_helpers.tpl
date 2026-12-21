{{- define "ops-agent-space.trust" -}}
{{- /* args: dict "actions" list, "sourceAccount" str, "sourceArn" str */ -}}
{{- dict "Version" "2012-10-17" "Statement" (list (dict "Effect" "Allow" "Principal" (dict "Service" "aidevops.amazonaws.com") "Action" .actions "Condition" (dict "StringEquals" (dict "aws:SourceAccount" .sourceAccount) "ArnLike" (dict "aws:SourceArn" .sourceArn)))) | toJson -}}
{{- end -}}

{{- define "ops-agent-space.slr" -}}
{{- /* args: dict "partition" str "account" str. Resource Explorer service-linked role, as in the AWS CloudFormation getting-started template. */ -}}
{{- dict "Version" "2012-10-17" "Statement" (list (dict "Sid" "AllowCreateServiceLinkedRoles" "Effect" "Allow" "Action" (list "iam:CreateServiceLinkedRole") "Resource" (list (printf "arn:%s:iam::%s:role/aws-service-role/resource-explorer-2.amazonaws.com/AWSServiceRoleForResourceExplorer" .partition .account)))) | toJson -}}
{{- end -}}
