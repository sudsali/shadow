"""Parameter, resource and output names of the CFN Launch Stack are a public contract for adopters."""
import re
from pathlib import Path

import pytest
import yaml

CFN_PATH = Path(__file__).resolve().parents[2] / "infrastructure/shadow-iam-stack.yaml"


class _CfnLoader(yaml.SafeLoader):
    """PyYAML loader that tolerates CloudFormation short-form tags."""


def _cfn_tag(loader, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return None


for _tag in (
    "!Ref", "!Sub", "!If", "!GetAtt", "!Equals", "!Not", "!And", "!Or", "!Join",
):
    _CfnLoader.add_constructor(_tag, _cfn_tag)


@pytest.fixture(scope="module")
def doc():
    with CFN_PATH.open() as f:
        loader = _CfnLoader(f)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()


def test_template_top_level_shape(doc):
    assert doc["AWSTemplateFormatVersion"] == "2010-09-09"
    assert "Description" in doc
    assert set(doc["Resources"].keys()) == {
        "GitHubOidcProvider", "ShadowBotRole", "ShadowMetricsRole",
        "ShadowMonthlyBudget",
        "ShadowGuardrail", "ShadowGuardrailVersion",
        "ShadowAlarmTopic", "ShadowEscalationSpikeAlarm",
        "ShadowInvocationSpikeAlarm", "ShadowApprovalSpikeAlarm",
        "ShadowHighRiskApprovalAlarm",
        "ShadowKbBucket", "ShadowKbBucketPolicy", "ShadowKbLogBucket", "ShadowKbLogBucketPolicy",
        "ShadowKbWriterRole",
    }


def test_required_parameters_present(doc):
    # Renaming a parameter breaks every existing Launch Stack link.
    expected = {"GitHubOrg", "GitHubRepo", "ShadowSourceRepo",
                "ShadowWorkflowRef", "BedrockRegion",
                "ExistingOidcProviderArn",
                "MonthlyBudgetLimit", "BudgetEmailAddress",
                "EscalationSpikeThreshold", "InvocationSpikeThreshold",
                "ApprovalSpikeThreshold", "HighRiskApprovalThreshold",
                "ProvisionGuardrail",
                "KnowledgeBaseBucketName", "KnowledgeBaseWriterRef", "PromptSecretPrefix"}
    assert set(doc["Parameters"].keys()) == expected


def test_required_outputs_present(doc):
    expected = {"ShadowRoleArn", "MetricsRoleArn", "OidcProviderArn",
                "TrustPolicyScope", "BedrockRegion", "NextSteps",
                "GuardrailId", "GuardrailVersion", "AlarmTopicArn", "KnowledgeBaseBucket",
                "KnowledgeBaseWriterRoleArn"}
    assert set(doc["Outputs"].keys()) == expected


def test_role_names_are_keyed_on_the_org(doc):
    # Role names are account-global; a bare constant makes a second org's stack fail with EntityAlreadyExists.
    for res, prefix in (("ShadowBotRole", "shadow-bot-ci"), ("ShadowMetricsRole", "shadow-bot-metrics")):
        name = doc["Resources"][res]["Properties"]["RoleName"]
        assert name == prefix + "-${GitHubOrg}", res  # the loader flattens !Sub to its string


def test_trust_policy_uses_job_workflow_ref(doc):
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    statement = role["AssumeRolePolicyDocument"]["Statement"][0]
    string_like = statement["Condition"]["StringLike"]
    # Both claims together are the whole trust model.
    assert "token.actions.githubusercontent.com:sub" in string_like
    assert "token.actions.githubusercontent.com:job_workflow_ref" in string_like


def test_bedrock_actions_are_allow_invoke_only(doc):
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    bedrock_policy = next(
        p for p in role["Policies"] if p["PolicyName"] == "BedrockInvoke"
    )
    statement = bedrock_policy["PolicyDocument"]["Statement"][0]
    assert statement["Effect"] == "Allow"
    # Invoke-only limits blast radius if the role is compromised.
    assert set(statement["Action"]) == {
        "bedrock:InvokeModel",
        "bedrock:Converse",
        "bedrock:InvokeModelWithResponseStream",
    }


def test_bedrock_resources_scope_to_anthropic_only(doc):
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    bedrock_policy = next(
        p for p in role["Policies"] if p["PolicyName"] == "BedrockInvoke"
    )
    resources = bedrock_policy["PolicyDocument"]["Statement"][0]["Resource"]
    # A wildcard model resource would let a compromised role invoke other providers.
    for arn in resources:
        assert "anthropic." in arn, arn


def test_bedrock_region_parameter_is_constrained(doc):
    region = doc["Parameters"]["BedrockRegion"]
    # An open parameter would let adopters pick regions without the needed Anthropic models.
    assert set(region["AllowedValues"]) == {"us-east-1", "us-west-2", "us-east-2"}


def test_monthly_budget_parameter_present(doc):
    """Cost-protection parameters keep their names and types so a re-launch is idempotent."""
    params = doc["Parameters"]
    assert params["MonthlyBudgetLimit"]["Type"] == "Number"
    assert params["MonthlyBudgetLimit"]["Default"] == 0
    # MinValue blocks -1 as a "disable" value.
    assert params["MonthlyBudgetLimit"]["MinValue"] == 0
    assert params["BudgetEmailAddress"]["Type"] == "String"
    assert params["BudgetEmailAddress"]["Default"] == ""


def test_metrics_role_is_putmetricdata_only(doc):
    """The emit job's role grants only cloudwatch:PutMetricData in namespace Shadow, nothing from the engine role."""
    role = doc["Resources"]["ShadowMetricsRole"]["Properties"]
    policies = role["Policies"]
    assert len(policies) == 1, "metrics role must carry exactly one policy"
    statements = policies[0]["PolicyDocument"]["Statement"]
    assert len(statements) == 1
    stmt = statements[0]
    assert stmt["Effect"] == "Allow"
    assert stmt["Action"] == "cloudwatch:PutMetricData", \
        "metrics role must grant ONLY PutMetricData"
    assert stmt["Condition"]["StringEquals"]["cloudwatch:namespace"] == "Shadow"
    blob = str(policies)
    for forbidden in ("bedrock:", "secretsmanager:", "s3:"):
        assert forbidden not in blob, f"metrics role leaked {forbidden}"
    cond = role["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]["StringLike"]
    jwr = cond["token.actions.githubusercontent.com:job_workflow_ref"]
    assert "auto-approve.yml" in jwr and "shadow-review.yml" not in jwr


def test_approval_alarm_threshold_defaults(doc):
    """HighRiskApprovalThreshold=0 with GreaterThanThreshold pages on the first high-risk auto-approval."""
    params = doc["Parameters"]
    assert params["ApprovalSpikeThreshold"]["Type"] == "Number"
    assert params["ApprovalSpikeThreshold"]["Default"] == 5
    assert params["ApprovalSpikeThreshold"]["MinValue"] == 1
    assert params["HighRiskApprovalThreshold"]["Type"] == "Number"
    assert params["HighRiskApprovalThreshold"]["Default"] == 0
    assert params["HighRiskApprovalThreshold"]["MinValue"] == 0
    # Default 0 only means "page on the first" under this operator and treat-missing-data.
    for name in ("ShadowApprovalSpikeAlarm", "ShadowHighRiskApprovalAlarm"):
        props = doc["Resources"][name]["Properties"]
        assert props["ComparisonOperator"] == "GreaterThanThreshold"
        assert props["TreatMissingData"] == "notBreaching"


def test_monthly_budget_resource_present_when_set(doc):
    """The Budget filters on Bedrock spend only, not the whole account."""
    budget = doc["Resources"]["ShadowMonthlyBudget"]
    assert budget["Type"] == "AWS::Budgets::Budget"
    # A limit of 0 must not create a Budget.
    assert budget["Condition"] == "CreateBudget"
    props = budget["Properties"]
    assert props["Budget"]["BudgetType"] == "COST"
    assert props["Budget"]["TimeUnit"] == "MONTHLY"
    assert props["Budget"]["CostFilters"]["Service"] == ["Amazon Bedrock"]
    notifications = props["NotificationsWithSubscribers"]
    thresholds = sorted(n["Notification"]["Threshold"] for n in notifications)
    assert thresholds == [80, 100]
    for n in notifications:
        assert n["Notification"]["NotificationType"] == "ACTUAL"
        assert n["Notification"]["ComparisonOperator"] == "GREATER_THAN"
        for sub in n["Subscribers"]:
            assert sub["SubscriptionType"] == "EMAIL"


def test_behavioral_alarms_aggregate_the_emitted_metrics(doc):
    """Each alarm aggregates an emitted metric via a Metrics Insights query, since a bare MetricName matches nothing and alarms reject SEARCH."""
    root = Path(__file__).resolve().parents[2]
    emitter_src = (root / "src/scripts/shadow/cloudwatch.py").read_text()
    # ApprovalGranted and HighRiskApproval come from auto-approve.yml, not the engine.
    workflow_src = (root / "examples/auto-approve.yml").read_text()
    alarms = {
        "ShadowEscalationSpikeAlarm": ("Escalations", "EscalationSpikeThreshold", emitter_src, "engine"),
        "ShadowInvocationSpikeAlarm": ("Invocations", "InvocationSpikeThreshold", emitter_src, "engine"),
        "ShadowApprovalSpikeAlarm": ("ApprovalGranted", "ApprovalSpikeThreshold", workflow_src, "workflow"),
        "ShadowHighRiskApprovalAlarm": ("HighRiskApproval", "HighRiskApprovalThreshold", workflow_src, "workflow"),
    }
    for name, (metric, threshold_param, src, kind) in alarms.items():
        if kind == "engine":
            assert re.search(rf'_datum\(\s*[\'"]{metric}[\'"]', src), \
                f"{name} targets {metric}, which cloudwatch.py does not emit"
        else:
            # The trailing comma stops a superstring rename (ApprovalGrantedV2) from matching.
            assert f"MetricName={metric}," in src, \
                f"{name} targets {metric}, which auto-approve.yml does not emit"
        alarm = doc["Resources"][name]
        assert alarm["Type"] == "AWS::CloudWatch::Alarm"
        assert alarm["Condition"] == "CreateAlarms"
        props = alarm["Properties"]
        assert "MetricName" not in props, f"{name} uses bare MetricName (dead-alarm risk)"
        exprs = [m.get("Expression", "") for m in props.get("Metrics", [])]
        joined = " ".join(exprs)
        assert "SEARCH(" not in joined, f"{name} uses SEARCH (illegal in a CloudWatch alarm)"
        assert "SELECT" in joined and "SUM(" in joined.upper(), \
            f"{name} is not a SELECT SUM(...) Metrics Insights query"
        assert f'"{metric}"' in joined, f"{name} does not aggregate {metric}"
        assert props["Threshold"] == threshold_param, \
            f"{name} Threshold is not !Ref {threshold_param}"
        assert '"Shadow"' in joined, f"{name} not scoped to the Shadow namespace"
        # _CfnLoader renders !Ref as the bare scalar.
        assert alarm["Properties"]["AlarmActions"] == ["ShadowAlarmTopic"]


def test_shadow_source_repo_default_and_threading(doc):
    """ShadowSourceRepo defaults to sudsali/shadow and is substituted into job_workflow_ref so forks need no template edit."""
    params = doc["Parameters"]
    assert params["ShadowSourceRepo"]["Default"] == "sudsali/shadow"
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    statement = role["AssumeRolePolicyDocument"]["Statement"][0]
    job_ref = statement["Condition"]["StringLike"][
        "token.actions.githubusercontent.com:job_workflow_ref"
    ]
    flat = str(job_ref)  # the optional writer ref makes this a flattened !If
    assert "${ShadowSourceRepo}" in flat
    assert "sudsali/shadow/" not in flat


def test_guardrail_provisioned_by_default(doc):
    """ProvisionGuardrail defaults to "true" so new adopters keep prompt-injection defense."""
    assert doc["Parameters"]["ProvisionGuardrail"]["Default"] == "true"
    assert doc["Conditions"]["CreateGuardrail"]


def test_guardrail_blocks_prompt_attack_at_high_strength(doc):
    """The PROMPT_ATTACK input filter stays at the strongest (HIGH) strength."""
    guardrail = doc["Resources"]["ShadowGuardrail"]["Properties"]
    filters = guardrail["ContentPolicyConfig"]["FiltersConfig"]
    prompt_attack = next(f for f in filters if f["Type"] == "PROMPT_ATTACK")
    assert prompt_attack["InputStrength"] == "HIGH"


def test_guardrail_denies_system_prompt_extraction(doc):
    """The denied topics include system-prompt extraction and instruction override."""
    guardrail = doc["Resources"]["ShadowGuardrail"]["Properties"]
    topics = guardrail["TopicPolicyConfig"]["TopicsConfig"]
    names = {t["Name"] for t in topics}
    assert "SystemPromptExtraction" in names
    assert "InstructionOverride" in names
    for topic in topics:
        assert topic["Type"] == "DENY"


def test_guardrail_blocks_aws_keys(doc):
    """AWS keys are blocked at the guardrail as well as by the local sanitizer."""
    guardrail = doc["Resources"]["ShadowGuardrail"]["Properties"]
    pii = guardrail["SensitiveInformationPolicyConfig"]["PiiEntitiesConfig"]
    aws_keys = [p for p in pii if p["Type"] in ("AWS_ACCESS_KEY", "AWS_SECRET_KEY")]
    assert len(aws_keys) == 2
    for entry in aws_keys:
        assert entry["Action"] == "BLOCK"


def test_apply_guardrail_permission_granted_when_provisioned(doc):
    """BedrockInvoke grants bedrock:ApplyGuardrail, else Converse calls naming the guardrail get AccessDenied."""
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    bedrock_policy = next(
        p for p in role["Policies"] if p["PolicyName"] == "BedrockInvoke"
    )
    statements = bedrock_policy["PolicyDocument"]["Statement"]
    found = False
    for s in statements:
        # The statement is behind an !If, which the loader renders as a list of branches.
        if isinstance(s, list):
            for branch in s:
                if isinstance(branch, dict) and "bedrock:ApplyGuardrail" in branch.get("Action", []):
                    found = True
        elif isinstance(s, dict) and "bedrock:ApplyGuardrail" in s.get("Action", []):
            found = True
    assert found, "bedrock:ApplyGuardrail permission missing from BedrockInvoke policy"


def test_cloudwatch_policy_scoped_to_shadow_namespace(doc):
    """CloudWatch metrics are limited to the Shadow namespace."""
    role = doc["Resources"]["ShadowBotRole"]["Properties"]
    cw_policy = next(
        (p for p in role["Policies"] if p["PolicyName"] == "CloudWatchMetrics"),
        None,
    )
    assert cw_policy is not None, "CloudWatchMetrics policy missing"
    statement = cw_policy["PolicyDocument"]["Statement"][0]
    assert statement["Action"] == "cloudwatch:PutMetricData"
    assert statement["Effect"] == "Allow"
    cond = statement["Condition"]["StringEquals"]
    assert cond["cloudwatch:namespace"] == "Shadow"


def test_trust_policy_pins_audience_and_repo(doc):
    cond = doc["Resources"]["ShadowBotRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]
    assert cond["StringEquals"] == {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com"}
    assert cond["StringLike"]["token.actions.githubusercontent.com:sub"] == "repo:${GitHubOrg}/${GitHubRepo}:*"


def test_apply_guardrail_is_scoped_to_the_provisioned_guardrail(doc):
    statements = doc["Resources"]["ShadowBotRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    grant = next(s[1] for s in statements if isinstance(s, list))
    # GetGuardrail is what `shadow doctor` calls; its hint says the template grants it.
    assert grant["Action"] == ["bedrock:ApplyGuardrail", "bedrock:GetGuardrail"]
    assert grant["Resource"] == "ShadowGuardrail.GuardrailArn"  # never "*"


def test_guardrail_is_only_provisioned_in_the_bedrock_region(doc):
    # The guardrail is created in the stack's region and Converse runs in BedrockRegion; they must match.
    rule = doc["Rules"]["GuardrailInBedrockRegion"]
    assert rule["RuleCondition"] == ["ProvisionGuardrail", "true"]
    assert [a["Assert"] for a in rule["Assertions"]] == [["AWS::Region", "BedrockRegion"]]


def test_workflow_ref_is_required_and_cannot_be_a_wildcard(doc):
    # `*` lets any version of the workflow, including a compromised upstream tag, assume the role.
    p = doc["Parameters"]["ShadowWorkflowRef"]
    assert "Default" not in p
    pattern = re.compile(p["AllowedPattern"])
    for ok in ("refs/tags/v1.10", "a" * 40):
        assert pattern.fullmatch(ok), ok
    for bad in ("*", "refs/tags/v1.*", "refs/heads/main", "main", "a" * 39, "refs/tags/*"):
        assert not pattern.fullmatch(bad), bad


def _role_policies(doc):
    """The loader flattens !If to [condition, then, else], so unwrap the optional policy entries."""
    out = []
    for entry in doc["Resources"]["ShadowBotRole"]["Properties"]["Policies"]:
        out += [b for b in entry[1:] if isinstance(b, dict)] if isinstance(entry, list) else [entry]
    return out


def test_knowledge_base_buckets_are_hardened(doc):
    for name in ("ShadowKbBucket", "ShadowKbLogBucket"):
        res = doc["Resources"][name]
        props = res["Properties"]
        assert props["PublicAccessBlockConfiguration"] == {
            "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}, name
        assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256", name
        assert res["DeletionPolicy"] == "Retain" and res["UpdateReplacePolicy"] == "Retain", name
    kb = doc["Resources"]["ShadowKbBucket"]
    assert kb["Properties"]["VersioningConfiguration"] == {"Status": "Enabled"}
    assert "LoggingConfiguration" in kb["Properties"] and kb["DependsOn"] == "ShadowKbLogBucketPolicy"
    assert "LoggingConfiguration" not in doc["Resources"]["ShadowKbLogBucket"]["Properties"]


def test_both_buckets_deny_plain_http(doc):
    for name in ("ShadowKbBucketPolicy", "ShadowKbLogBucketPolicy"):
        statements = doc["Resources"][name]["Properties"]["PolicyDocument"]["Statement"]
        deny = next(s for s in statements if s["Sid"] == "DenyInsecureTransport")
        assert deny["Effect"] == "Deny" and deny["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}, name


def test_log_bucket_only_accepts_logs_from_this_account_and_bucket(doc):
    allow = next(s for s in doc["Resources"]["ShadowKbLogBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
                 if s["Sid"] == "S3ServerAccessLogs")
    assert allow["Principal"] == {"Service": "logging.s3.amazonaws.com"} and allow["Action"] == "s3:PutObject"
    assert set(allow["Condition"]) == {"StringEquals", "ArnLike"}


def test_bot_role_only_reads_the_knowledge_base(doc):
    kb = next(p for p in _role_policies(doc) if p["PolicyName"] == "KnowledgeBase")
    statements = kb["PolicyDocument"]["Statement"]
    assert statements[0]["Action"] == "s3:GetObject" and statements[1]["Action"] == "s3:ListBucket"
    flat = str(doc["Resources"]["ShadowBotRole"]["Properties"]["Policies"])
    assert "s3:PutObject" not in flat and "s3:DeleteObject" not in flat and "s3:*" not in flat


def test_the_knowledge_base_writer_has_its_own_role_that_can_only_put_objects(doc):
    res = doc["Resources"]["ShadowKbWriterRole"]
    assert res["Condition"] == "KbWriterEnabled"
    props = res["Properties"]
    assert props["RoleName"] == "shadow-kb-writer-${GitHubOrg}"
    (policy,) = props["Policies"]
    (statement,) = policy["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow" and statement["Action"] == "s3:PutObject"
    assert statement["Resource"] == "arn:aws:s3:::${KnowledgeBaseBucketName}/*"
    cond = props["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]
    assert cond["StringLike"]["token.actions.githubusercontent.com:job_workflow_ref"].endswith(
        "/.github/workflows/update-kb.yml@${KnowledgeBaseWriterRef}")
    assert "Bedrock" not in str(props) and "secretsmanager" not in str(props) and "cloudwatch" not in str(props)


def test_prompt_secrets_are_limited_to_one_prefix(doc):
    secrets = next(p for p in _role_policies(doc) if p["PolicyName"] == "PromptSecrets")
    statement = secrets["PolicyDocument"]["Statement"][0]
    assert statement["Action"] == "secretsmanager:GetSecretValue"
    assert statement["Resource"].endswith("secret:${PromptSecretPrefix}/*")


def test_the_bot_role_trusts_only_the_shadow_workflow(doc):
    refs = doc["Resources"]["ShadowBotRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0][
        "Condition"]["StringLike"]["token.actions.githubusercontent.com:job_workflow_ref"]
    assert isinstance(refs, str) and refs.endswith("/.github/workflows/shadow-review.yml@${ShadowWorkflowRef}")


def test_the_writer_ref_needs_a_bucket_and_cannot_be_a_wildcard(doc):
    pattern = re.compile(doc["Parameters"]["KnowledgeBaseWriterRef"]["AllowedPattern"])
    assert pattern.fullmatch("") and pattern.fullmatch("refs/heads/main") and pattern.fullmatch("refs/tags/v1")
    for bad in ("*", "refs/heads/*", "main", "refs/pull/1/merge"):
        assert not pattern.fullmatch(bad), bad
    assert "KnowledgeBaseWriterNeedsBucket" in doc["Rules"]
