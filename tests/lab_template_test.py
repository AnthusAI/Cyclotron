import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from decision_flywheel.canary import CANARY_EVENT, CANARY_INTERVAL_SECONDS

_PATH = Path(__file__).resolve().parents[1] / "scripts/dev/check_lab_template.py"
_SPEC = importlib.util.spec_from_file_location("check_lab_template", _PATH)
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)


REVIEWED_PENDING_PATHS: list[str] = [
    "/Resources/RetrainingTaskDefinition/Properties/ContainerDefinitions/0/Environment/-",
    "/Resources/RetrainingTaskDefinition/Properties/ContainerDefinitions/0/Environment/-",
    "/Resources/RetrainingTaskDefinition/Properties/ContainerDefinitions/0/Environment/-",
    "/Parameters/AlertEmail",
    "/Parameters/MonthlyBudgetDollars",
    "/Conditions/HasAlertEmail",
    "/Resources/StuckRunTopicEmailSubscription",
    "/Resources/CommandDeadLetterAlarm",
    "/Resources/WorkerErrorsAlarm",
    "/Resources/ConsoleApiServerErrorsAlarm",
    "/Resources/MonthlyBudget",
    "/Resources/BffLogGroup/Properties/RetentionInDays",
    "/Resources/BffLogGroup/Properties/RetentionInDays",
    "/Resources/WorkerLogGroup/Properties/RetentionInDays",
    "/Resources/WorkerLogGroup/Properties/RetentionInDays",
    "/Resources/RetrainingLogGroup/Properties/RetentionInDays",
    "/Resources/RetrainingLogGroup/Properties/RetentionInDays",
    "/Parameters/CanaryBindingId",
    "/Conditions/HasCanary",
    "/Resources/CanaryDecisionSchedule",
    "/Resources/CanaryDecisionPermission",
    "/Resources/CanaryDecisionAlarm",
    "/Resources/WorkerFunction/Properties/Environment/Variables/CYCLOTRON_CANARY_BINDING",
]
VERIFIER_ARN = {"Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/cyclotron-lab-verifier"}


def expected():
    return check.expected_template(check.load_snapshot(), check.load_pending())


def test_lab_template_equals_the_deployed_snapshot_plus_the_reviewed_pending_changes():
    assert check.diff_paths(check.load_template(), expected()) == []


def test_the_lab_template_has_no_yaml_aliases_because_cloudformation_refuses_them():
    events = yaml.parse(Path("infra/lab/template.yaml").read_text())
    assert not any(isinstance(event, yaml.AliasEvent) for event in events)


def test_pending_changes_are_exactly_the_reviewed_set():
    pending = check.load_pending()
    assert [operation["path"] for operation in pending] == REVIEWED_PENDING_PATHS
    assert {operation["op"] for operation in pending} <= {"add", "remove"}


def test_the_retired_request_cap_is_gone_from_the_template_and_the_deployed_snapshot():
    for document in (check.load_template(), check.load_snapshot()):
        assert "PredictionMaxRequests" not in json.dumps(document)
        assert "CYCLOTRON_PREDICTION_MAX_REQUESTS" not in json.dumps(document)


def test_the_journal_byte_budget_is_gone_from_the_template():
    document = json.dumps(check.load_template())
    assert "JournalMaxBytes" not in document and "CYCLOTRON_MAX_BYTES" not in document


def test_pending_changes_are_each_described_in_the_reviewer_note():
    note = (Path(check.PENDING).with_suffix(".md")).read_text()
    for path in REVIEWED_PENDING_PATHS:
        assert path in note


def test_an_unlisted_change_to_the_template_cannot_hide():
    template = check.load_template()
    template["Resources"]["BffFunction"]["Properties"]["Timeout"] = 29
    assert any("Timeout" in problem for problem in check.diff_paths(template, expected()))
    template = check.load_template()
    template["Resources"]["LabVerifierRole"]["Properties"]["MaxSessionDuration"] = 43200
    assert any("MaxSessionDuration" in problem for problem in check.diff_paths(template, expected()))


def test_a_pending_remove_deletes_exactly_the_named_mapping_key():
    snapshot = check.load_snapshot()
    result = check.apply_pending(snapshot, [{"op": "remove", "path": "/Parameters/PredictionModel"}])
    assert set(result["Parameters"]) == set(snapshot["Parameters"]) - {"PredictionModel"}
    assert "PredictionModel" in snapshot["Parameters"]


def test_a_pending_remove_must_name_an_existing_mapping_key_with_no_value():
    snapshot = check.load_snapshot()
    for bad in (
        {"op": "remove", "path": "/Parameters/NoSuchParameter"},
        {"op": "remove", "path": "/Resources/BffRole/Properties/Policies/0"},
        {"op": "remove", "path": "/Parameters/PredictionModel", "value": 1},
        {"op": "remove"},
    ):
        with pytest.raises((ValueError, KeyError)):
            check.apply_pending(snapshot, [bad])


def test_pending_operations_may_only_add_new_paths():
    snapshot = check.load_snapshot()
    for bad in (
        {"op": "replace", "path": "/Description", "value": "x"},
        {"op": "add", "path": "/Description", "value": "x"},
        {"op": "add", "path": "/Resources/BffRole/Properties/Policies/0/PolicyDocument/Statement/0", "value": {}},
        {"op": "add", "path": "/Parameters/Extra", "value": 1, "extra": True},
    ):
        with pytest.raises(ValueError):
            check.apply_pending(snapshot, [bad])
    assert check.apply_pending(snapshot, []) == snapshot


def test_live_check_compares_the_deployed_stack_with_the_snapshot_not_the_pending_template(monkeypatch, capsys):
    snapshot = check.load_snapshot()
    monkeypatch.setattr(check, "fetch_live", lambda stack, region: snapshot)
    assert check.main(["--live"]) == 0
    assert "snapshot vs deployed cyclotron-console (Original): MATCH" in capsys.readouterr().out
    drifted = json.loads(json.dumps(snapshot))
    drifted["Resources"]["BffFunction"]["Properties"]["Timeout"] = 29
    monkeypatch.setattr(check, "fetch_live", lambda stack, region: drifted)
    assert check.main(["--live"]) == 1
    assert "live" in capsys.readouterr().out


def test_lab_verifier_role_trusts_only_the_bff_role_and_may_invoke_only_two_routes():
    role = check.load_template()["Resources"]["LabVerifierRole"]["Properties"]
    assert role["RoleName"] == "cyclotron-lab-verifier" and "Path" not in role
    assert role["AssumeRolePolicyDocument"]["Statement"] == [
        {
            "Effect": "Allow",
            "Principal": {"AWS": {"Fn::GetAtt": ["BffRole", "Arn"]}},
            "Action": "sts:AssumeRole",
        }
    ]
    (policy,) = role["Policies"]
    assert policy["PolicyDocument"]["Statement"] == [
        {
            "Effect": "Allow",
            "Action": "execute-api:Invoke",
            "Resource": [
                "arn:aws:execute-api:us-east-1:712236451410:bnh9mctvo9/api/GET/v1/identities/me",
                "arn:aws:execute-api:us-east-1:712236451410:bnh9mctvo9/api/POST/v1/accounts/*/authorize",
            ],
        }
    ]


def _statements(statements):
    """Policy statements with each conditional statement's branches expanded (AWS::NoValue dropped)."""
    for statement in statements:
        if "Fn::If" in statement:
            _, *branches = statement["Fn::If"]
            yield from _statements([b for b in branches if b != {"Ref": "AWS::NoValue"}])
        else:
            yield statement


def test_the_retraining_task_runs_the_same_package_as_the_worker():
    resources = check.load_template()["Resources"]
    container = resources["RetrainingTaskDefinition"]["Properties"]["ContainerDefinitions"][0]
    values = {row["Name"]: row["Value"] for row in container["Environment"]}
    code = resources["WorkerFunction"]["Properties"]["Code"]
    assert values["CYCLOTRON_PACKAGE_KEY"] == code["S3Key"]
    assert values["CYCLOTRON_PACKAGE_BUCKET"] == code["S3Bucket"]


def test_only_the_bff_worker_and_retraining_task_may_list_the_books_bucket_and_nothing_else():
    resources = check.load_template()["Resources"]
    listed = {}
    for name, resource in resources.items():
        if resource["Type"] != "AWS::IAM::Role":
            continue
        for policy in resource["Properties"].get("Policies", []):
            for statement in _statements(policy["PolicyDocument"]["Statement"]):
                actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
                if "s3:ListBucket" in actions:
                    listed.setdefault(name, []).append(statement["Resource"])
    bucket = {"Fn::Sub": "arn:${AWS::Partition}:s3:::${BooksBucket}"}
    assert listed == {"BffRole": [bucket], "WorkerRole": [bucket], "RetrainingTaskRole": [bucket]}


def test_only_the_bff_role_may_assume_the_verifier_and_the_worker_may_not():
    resources = check.load_template()["Resources"]
    grants = {}
    for name, resource in resources.items():
        if resource["Type"] != "AWS::IAM::Role":
            continue
        for policy in resource["Properties"].get("Policies", []):
            for statement in _statements(policy["PolicyDocument"]["Statement"]):
                actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
                if "sts:AssumeRole" in actions:
                    grants.setdefault(name, []).append(statement["Resource"])
    assert grants == {"BffRole": [VERIFIER_ARN]}


def test_verifier_configuration_is_absent_from_the_bff_environment_unless_enabled_and_never_reaches_the_worker():
    template = check.load_template()
    assert template["Parameters"]["LabVerifierEnabled"]["Default"] == "false"
    bff = template["Resources"]["BffFunction"]["Properties"]["Environment"]["Variables"]
    worker = template["Resources"]["WorkerFunction"]["Properties"]["Environment"]["Variables"]
    for name in ("CYCLOTRON_LAB_VERIFIER_ROLE_ARN", "CYCLOTRON_ACCOUNTS_API_URL"):
        assert bff[name]["Fn::If"][0] == "HasLabVerifier" and bff[name]["Fn::If"][2] == {"Ref": "AWS::NoValue"}
        assert name not in worker
    assert bff["CYCLOTRON_LAB_VERIFIER_ROLE_ARN"]["Fn::If"][1] == VERIFIER_ARN
    assert bff["CYCLOTRON_ACCOUNTS_API_URL"]["Fn::If"][1] == "https://bnh9mctvo9.execute-api.us-east-1.amazonaws.com/api/"


def test_lab_template_keeps_the_machine_route_on_iam_auth():
    paths = check.load_template()["Resources"]["ConsoleApi"]["Properties"]["Body"]["paths"]
    assert paths["/machine/{proxy+}"]["x-amazon-apigateway-any-method"]["security"] == [{"AWS_IAM": []}]


def test_the_worker_sweep_runs_once_a_minute_and_only_its_rule_may_invoke_the_worker_this_way():
    resources = check.load_template()["Resources"]
    rule = resources["WorkerSweepSchedule"]["Properties"]
    assert rule["ScheduleExpression"] == "rate(1 minute)" and rule["State"] == "ENABLED"
    assert rule["Targets"] == [{"Id": "worker-sweep", "Arn": {"Fn::GetAtt": ["WorkerFunction", "Arn"]}}]
    permission = resources["WorkerSweepPermission"]["Properties"]
    assert permission["Principal"] == "events.amazonaws.com"
    assert permission["SourceArn"] == {"Fn::GetAtt": ["WorkerSweepSchedule", "Arn"]}


def test_the_api_stage_throttles_only_at_the_accounts_own_api_gateway_quota():
    # A stage keeps its last throttle when the property is dropped, so it is set to the account quota.
    stage = check.load_template()["Resources"]["ConsoleApiApiGatewayDefaultStage"]["Properties"]
    assert stage["DefaultRouteSettings"] == {"ThrottlingBurstLimit": 5000, "ThrottlingRateLimit": 10000}
    assert "RouteSettings" not in stage


def test_the_worker_runs_for_lambdas_own_maximum_and_the_queue_hides_a_delivery_for_longer():
    resources = check.load_template()["Resources"]
    assert resources["WorkerFunction"]["Properties"]["Timeout"] == 900
    assert resources["CommandQueue"]["Properties"]["VisibilityTimeout"] >= 900


def test_the_worker_is_told_its_own_timeout_so_it_knows_when_an_engine_owner_is_dead():
    worker = check.load_template()["Resources"]["WorkerFunction"]["Properties"]
    assert worker["Environment"]["Variables"]["CYCLOTRON_WORKER_TIMEOUT_SECONDS"] == str(worker["Timeout"])


def test_a_stuck_run_alarms_on_its_own_topic_with_no_address_in_the_template():
    template = check.load_template()
    alarm = template["Resources"]["StuckRunAlarm"]["Properties"]
    assert (alarm["Namespace"], alarm["MetricName"]) == ("Cyclotron/Lab", "StuckRunMinutes")
    assert alarm["Threshold"] == 20 and alarm["EvaluationPeriods"] == 2 and alarm["TreatMissingData"] == "breaching"
    assert alarm["AlarmActions"] == [{"Ref": "StuckRunTopic"}]
    assert "Subscription" not in template["Resources"]["StuckRunTopic"].get("Properties", {})
    assert template["Outputs"]["StuckRunTopicArn"] == {"Value": {"Ref": "StuckRunTopic"}}
    assert "@" not in json.dumps(template["Resources"]["StuckRunAlarm"])


def test_every_alarm_reports_to_the_one_topic_that_the_alert_address_subscribes_to():
    template = check.load_template()
    resources = template["Resources"]
    alarms = {name for name, resource in resources.items() if resource["Type"] == "AWS::CloudWatch::Alarm"}
    assert alarms == {
        "StuckRunAlarm",
        "CommandDeadLetterAlarm",
        "WorkerErrorsAlarm",
        "ConsoleApiServerErrorsAlarm",
        "CanaryDecisionAlarm",
    }
    for name in alarms:
        assert resources[name]["Properties"]["AlarmActions"] == [{"Ref": "StuckRunTopic"}]
    subscription = resources["StuckRunTopicEmailSubscription"]
    assert subscription["Condition"] == "HasAlertEmail"
    assert subscription["Properties"]["Endpoint"] == {"Ref": "AlertEmail"}
    assert template["Parameters"]["AlertEmail"]["Default"] == ""


def test_the_deployer_must_choose_the_budget_and_every_log_group_keeps_ninety_days():
    template = check.load_template()
    assert "Default" not in template["Parameters"]["MonthlyBudgetDollars"]
    budget = template["Resources"]["MonthlyBudget"]["Properties"]
    assert budget["Budget"]["CostFilters"] == {"TagKeyValue": ["user:Product$cyclotron"]}
    condition, notifications, otherwise = budget["NotificationsWithSubscribers"]["Fn::If"]
    assert condition == "HasAlertEmail" and otherwise == {"Ref": "AWS::NoValue"}
    assert [entry["Notification"]["Threshold"] for entry in notifications] == [50, 80, 100]
    retentions = [
        r["Properties"]["RetentionInDays"] for r in template["Resources"].values() if r["Type"] == "AWS::Logs::LogGroup"
    ]
    assert retentions == [90, 90, 90]


def test_the_canary_exists_only_when_a_binding_is_named_and_alarms_after_45_quiet_minutes():
    template = check.load_template()
    resources = template["Resources"]
    for name in ("CanaryDecisionSchedule", "CanaryDecisionPermission", "CanaryDecisionAlarm"):
        assert resources[name]["Condition"] == "HasCanary"
    assert template["Parameters"]["CanaryBindingId"]["Default"] == ""
    [target] = resources["CanaryDecisionSchedule"]["Properties"]["Targets"]
    assert json.loads(target["Input"]) == {"operation": CANARY_EVENT}
    alarm = resources["CanaryDecisionAlarm"]["Properties"]
    assert alarm["Period"] == CANARY_INTERVAL_SECONDS and alarm["Period"] * alarm["EvaluationPeriods"] == 45 * 60
    assert alarm["TreatMissingData"] == "breaching"


def test_the_bff_may_read_but_never_write_the_output_runtimes():
    resources = check.load_template()["Resources"]
    runtime = "arn:${AWS::Partition}:s3:::${BooksBucket}/*/console/coordination/runtime/*"
    found = {}
    for name in ("BffRole", "WorkerRole"):
        for policy in resources[name]["Properties"]["Policies"]:
            for statement in _statements(policy["PolicyDocument"]["Statement"]):
                resource = statement.get("Resource")
                listed = resource if isinstance(resource, list) else [resource]
                if any(isinstance(r, dict) and r.get("Fn::Sub") == runtime for r in listed):
                    actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
                    found.setdefault(name, set()).update(actions)
    assert found["BffRole"] == {"s3:GetObject"}
    assert "s3:PutObject" in found["WorkerRole"]


def test_the_retraining_task_may_mint_only_openai_audience_tokens_of_five_minutes_and_reads_the_optimizer_secret():
    resources = check.load_template()["Resources"]
    statements = resources["RetrainingTaskRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    [grant] = [s for s in statements if s["Action"] == "sts:GetWebIdentityToken"]
    assert grant["Condition"] == {
        "ForAllValues:StringEquals": {"sts:IdentityTokenAudience": "https://api.openai.com/v1"},
        "NumericLessThanEquals": {"sts:DurationSeconds": 300},
    }
    assert any(
        "secret:cyclotron/providers/openai-optimizer-" in json.dumps(s["Resource"])
        for s in statements
        if s["Action"] == "secretsmanager:GetSecretValue"
    )
    for name, role in ((n, r) for n, r in resources.items() if r["Type"] == "AWS::IAM::Role" and n != "RetrainingTaskRole"):
        assert "sts:GetWebIdentityToken" not in json.dumps(role), name


def test_the_retraining_task_defaults_to_the_stored_key_so_nothing_changes_until_the_identity_ids_exist():
    template = check.load_template()
    assert template["Parameters"]["OpenAIAuthMode"]["Default"] == "stored_key"
    assert template["Parameters"]["OpenAIIdentityProviderId"]["Default"] == ""
    assert template["Parameters"]["OpenAIServiceAccountId"]["Default"] == ""
    container = template["Resources"]["RetrainingTaskDefinition"]["Properties"]["ContainerDefinitions"][0]
    assert {row["Name"]: row["Value"] for row in container["Environment"]}["OPENAI_AUTH_MODE"] == {"Ref": "OpenAIAuthMode"}


def test_the_retraining_task_always_carries_its_limits():
    container = check.load_template()["Resources"]["RetrainingTaskDefinition"]["Properties"]["ContainerDefinitions"][0]
    settings = {entry["Name"]: entry["Value"] for entry in container["Environment"]}
    assert settings["CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS"] == "10"
    assert settings["CYCLOTRON_RETRAIN_MINIMUM_NEW_DISAGREEMENTS"] == "10"
    assert settings["CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN"] == "24"
    assert settings["CYCLOTRON_RETRAIN_RUN_SECONDS"] == "5400"
    assert settings["CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT"] == "1000"
    assert settings["CYCLOTRON_DECISION_CONCURRENCY"] == "24"
    assert settings["CYCLOTRON_RETRAIN_UNVOTED_SAMPLE"] == "300"
    assert settings["CYCLOTRON_RETRAIN_MAXIMUM_LABEL_SHARE_SHIFT"] == "0.15"
    assert settings["CYCLOTRON_RETRAIN_MAXIMUM_FLIP_RATE"] == "0.35"
    assert settings["CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS"] == "0"
    assert settings["CYCLOTRON_RETRAIN_TOGETHER"] == "1"
    assert settings["CYCLOTRON_RETRAIN_FINAL_REFIT"] == "0"
