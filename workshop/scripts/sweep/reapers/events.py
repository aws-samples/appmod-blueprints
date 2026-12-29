"""EventBridge reaper (§9a): rules and CloudWatch Logs resource policies left by the
eksclusterevents.kro.run and eksclustereventsforwarder.kro.run RGDs (gitops/addons/charts/kro/
resource-groups/manifests/eks-cluster-events) when their instances were not deleted before the
hub went away.

Everything it creates carries platform.gitops.io/prefix=<prefix> and
platform.gitops.io/component=eks-cluster-events, except the log resource policy. This
reaper deletes, in order:

  * EventBridge rules: DeleteRule fails while targets remain, so targets are removed
    first. Only rules on the default bus named <prefix>-* AND tagged with the ownership
    tag are taken; a rule with an aws:cloudformation:* tag belongs to a stack and is left.
  * SQS queues and SNS topics named <prefix>-* that carry BOTH tags (so the untagged
    <prefix>-amp-incidents queues and topic of the aiops agent are not taken here).
  * CloudWatch Logs resource policies: account-level, untagged. Only a policy named
    <prefix>-* whose document names a log group under /aws/events/<prefix>- is taken.

The /aws/events/<prefix>-* log groups go with the §9 log-group reaper. The §16b final net
(handlers at the end) deletes any tagged rule, queue or topic still left, and the §17 gate
reports what remains.

Other Regions: an instance may live in another Region of the account (spec.region), and an
EksClusterEventsForwarder puts its rule and DLQ in a spoke Region. Both are swept here too:
after the home Region, the same steps run in every other enabled Region (ec2
DescribeRegions), plus the /aws/events/<prefix>-* log groups there, which must also carry the
prefix tag. SWEEP_EVENTS_REGIONS restricts it: "home" (home Region only) or a comma list.
The forwarder IAM roles are global and named <prefix>-*: the §7 IAM reaper takes them. The
§16b final net and the §17 gate stay in the home Region, so the per-Region lines logged here
are the record for the other Regions.
"""

import os

from ..context import name_is_ours
from ..resilience import retry_aws, run_delete

EVENTS_LOG_ROOT = "/aws/events/"
COMPONENT_TAG = "platform.gitops.io/component"
COMPONENT = "eks-cluster-events"


def _tags(ctx, arn):
    return {t["Key"]: t["Value"]
            for t in ctx.events.list_tags_for_resource(ResourceARN=arn).get("Tags", [])}


def rule_is_ours(ctx, name, tags):
    return (name_is_ours(name, ctx.prefix)
            and tags.get(ctx.OWNER_PREFIX_TAG) == ctx.prefix
            and not any(k.startswith("aws:cloudformation:") for k in tags))


def delete_rule(ctx, name, bus=None):
    """Remove every target, then the rule (DeleteRule refuses a rule that has targets).
    Raises on a real error, like the final-net handlers."""
    kw = {"EventBusName": bus} if bus else {}
    ids = []
    for page in ctx.events.get_paginator("list_targets_by_rule").paginate(Rule=name, **kw):
        ids += [t["Id"] for t in page.get("Targets", [])]
    for i in range(0, len(ids), 10):  # RemoveTargets takes at most 10 ids
        retry_aws(ctx.events.remove_targets, Rule=name, Ids=ids[i:i + 10], **kw)
    retry_aws(ctx.events.delete_rule, Name=name, **kw)


def list_owned_rules(ctx):
    owned, errors = [], 0
    for page in ctx.events.get_paginator("list_rules").paginate(NamePrefix=ctx.prefix + "-"):
        for rule in page.get("Rules", []):
            try:
                tags = _tags(ctx, rule["Arn"])
            except Exception as e:  # unreadable tags: fail closed, never delete
                errors += 1
                ctx.log(f"  EventBridge rule {rule['Name']}: tags unreadable ({e.__class__.__name__}), left")
                continue
            if rule_is_ours(ctx, rule["Name"], tags):
                owned.append(rule["Name"])
    return owned, errors


def component_is_ours(ctx, name, tags):
    return (name_is_ours(name, ctx.prefix)
            and tags.get(ctx.OWNER_PREFIX_TAG) == ctx.prefix
            and tags.get(COMPONENT_TAG) == COMPONENT)


def list_owned_queues(ctx):
    """[(name, url)] of our queues. Unreadable tags: the queue is left (fail closed)."""
    owned, token = [], None
    while True:
        kw = {"NextToken": token} if token else {}
        resp = ctx.sqs.list_queues(QueueNamePrefix=ctx.prefix + "-", **kw)
        for url in resp.get("QueueUrls") or []:
            name = url.rstrip("/").rsplit("/", 1)[-1]
            try:
                tags = ctx.sqs.list_queue_tags(QueueUrl=url).get("Tags") or {}
            except Exception as e:
                ctx.log(f"  SQS queue {name}: tags unreadable ({e.__class__.__name__}), left")
                continue
            if component_is_ours(ctx, name, tags):
                owned.append((name, url))
        token = resp.get("NextToken")
        if not token:
            return owned


def list_owned_topics(ctx):
    owned = []
    for page in ctx.sns.get_paginator("list_topics").paginate():
        for t in page.get("Topics", []):
            arn = t["TopicArn"]
            name = arn.rsplit(":", 1)[-1]
            if not name_is_ours(name, ctx.prefix):
                continue
            try:
                tags = {x["Key"]: x["Value"] for x in ctx.sns.list_tags_for_resource(ResourceArn=arn).get("Tags", [])}
            except Exception as e:
                ctx.log(f"  SNS topic {name}: tags unreadable ({e.__class__.__name__}), left")
                continue
            if component_is_ours(ctx, name, tags):
                owned.append(arn)
    return owned


def policy_is_ours(ctx, policy):
    doc = policy.get("policyDocument") or ""
    return (name_is_ours(policy.get("policyName", ""), ctx.prefix)
            and f"log-group:{EVENTS_LOG_ROOT}{ctx.prefix}-" in doc)


def list_owned_log_policies(ctx):
    owned, token = [], None
    while True:
        kw = {"nextToken": token} if token else {}
        resp = ctx.logs.describe_resource_policies(**kw)
        owned += [p["policyName"] for p in (resp.get("resourcePolicies") or []) if policy_is_ours(ctx, p)]
        token = resp.get("nextToken")
        if not token:
            return owned


def other_regions(ctx):
    """Regions to sweep besides ctx.region. Default: every Region enabled for the account.
    A context without ec2 or regional_client (unit-test fakes) has none."""
    env = os.environ.get("SWEEP_EVENTS_REGIONS", "").strip()
    if env.lower() == "home" or not hasattr(ctx, "regional_client"):
        return []
    home = getattr(ctx, "region", None)
    if env and env.lower() != "all":
        regions = [r.strip() for r in env.split(",") if r.strip()]
    else:
        try:
            # Without AllRegions, DescribeRegions lists only the Regions enabled for the
            # account, so an opt-in Region that is off is never called.
            regions = [r["RegionName"] for r in ctx.ec2.describe_regions().get("Regions", [])]
        except Exception as e:
            ctx.log(f"EventBridge: other Regions not listed ({e.__class__.__name__}), home Region only")
            return []
    return sorted(set(regions) - {home})


class RegionalContext:
    """The fields the steps below use, with clients of one other Region."""

    def __init__(self, ctx, region):
        self.region, self.prefix, self.OWNER_PREFIX_TAG = region, ctx.prefix, ctx.OWNER_PREFIX_TAG
        self.events = ctx.regional_client("events", region)
        self.sqs = ctx.regional_client("sqs", region)
        self.sns = ctx.regional_client("sns", region)
        self.logs = ctx.regional_client("logs", region)
        self.log = lambda msg: ctx.log(f"[{region}] {msg}")


def reap_journals(ctx):
    """/aws/events/<prefix>-* log groups of another Region: name AND prefix tag (stricter
    than the home-Region §9 reaper, which goes by name)."""
    root = f"{EVENTS_LOG_ROOT}{ctx.prefix}-"
    for page in ctx.logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=root):
        for lg in page.get("logGroups", []):
            name = lg["logGroupName"]
            if not name_is_ours(name[len(EVENTS_LOG_ROOT):], ctx.prefix):
                continue
            arn = lg.get("logGroupArn") or lg.get("arn", "")
            if arn.endswith(":*"):  # describe_log_groups "arn" ends with :*, the tag API wants none
                arn = arn[:-2]
            try:
                tags = ctx.logs.list_tags_for_resource(resourceArn=arn).get("tags") or {}
            except Exception as e:
                ctx.log(f"  log group {name}: tags unreadable ({e.__class__.__name__}), left")
                continue
            if tags.get(ctx.OWNER_PREFIX_TAG) != ctx.prefix:
                continue
            kind, code, _msg = run_delete(lambda n=name: ctx.logs.delete_log_group(logGroupName=n))
            ctx.log(f"  log group {name}: {kind}{(' ' + code) if code else ''}")


def reap(ctx):
    reap_region(ctx)
    for region in other_regions(ctx):
        try:
            rctx = RegionalContext(ctx, region)
            reap_region(rctx)
            reap_journals(rctx)
        except Exception as e:
            ctx.log(f"[{region}] EventBridge sweep: {e.__class__.__name__}: {e}")


def reap_region(ctx):
    log = ctx.log
    try:
        rules, _ = list_owned_rules(ctx)
        deleted = denied = failed = 0
        for name in rules:
            kind, code, _msg = run_delete(lambda n=name: delete_rule(ctx, n))
            if kind in ("deleted", "gone"):
                deleted += 1
            elif kind == "access_denied":
                denied += 1
                log(f"  EventBridge rule {name}: ACCESS DENIED ({code})")
            else:
                failed += 1
                log(f"  EventBridge rule {name}: failed ({kind}) {code}")
        if not rules:
            log("EventBridge: no owned rules to delete")
        else:
            log(f"EventBridge: deleted {deleted}/{len(rules)} rule(s); {denied} access-denied, {failed} failed")
    except Exception as e:
        log(f"EventBridge rules: {e}")
    for label, lister, delete in (
        ("SQS queue", lambda: list_owned_queues(ctx), lambda q: ctx.sqs.delete_queue(QueueUrl=q[1])),
        ("SNS topic", lambda: list_owned_topics(ctx), lambda t: ctx.sns.delete_topic(TopicArn=t)),
    ):
        try:
            items = lister()
            for it in items:
                kind, code, _msg = run_delete(lambda i=it: delete(i))
                log(f"  {label} {it[0] if isinstance(it, tuple) else it}: {kind}{(' ' + code) if code else ''}")
            if not items:
                log(f"EventBridge targets: no owned {label}s")
        except Exception as e:
            log(f"{label}s: {e}")
    try:
        policies = list_owned_log_policies(ctx)
        for name in policies:
            kind, code, _msg = run_delete(lambda n=name: ctx.logs.delete_resource_policy(policyName=n))
            log(f"  CloudWatch Logs resource policy {name}: {kind}{(' ' + code) if code else ''}")
        if not policies:
            log("CloudWatch Logs: no owned /aws/events resource policies")
    except Exception as e:
        log(f"CloudWatch Logs resource policies: {e}")


# ── §16b final-net handlers (tag-owned leftovers) ─────────────────────────────

def del_rule_handler(ctx, rid, arn):
    # rule ARN: arn:aws:events:<r>:<a>:rule/<name> (default bus) or rule/<bus>/<name>.
    bus, _, name = rid.rpartition("/")
    delete_rule(ctx, name, bus or None)


def del_queue_handler(ctx, rid, arn):
    # queue ARN: arn:aws:sqs:<r>:<a>:<name> (bare resource, rid == name).
    account = arn.split(":")[4]
    url = ctx.sqs.get_queue_url(QueueName=rid, QueueOwnerAWSAccountId=account)["QueueUrl"]
    retry_aws(ctx.sqs.delete_queue, QueueUrl=url)


def del_topic_handler(ctx, rid, arn):
    # topic ARN: arn:aws:sns:<r>:<a>:<name>; a subscription ARN has a ':' after the topic
    # name, so it parses with a non-empty type and never reaches this handler.
    retry_aws(ctx.sns.delete_topic, TopicArn=arn)
