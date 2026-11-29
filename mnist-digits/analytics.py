"""Anonymous usage metrics for nnplayground.dev: provisioning and the report.

    python analytics.py report               # the numbers, all time
    python analytics.py report --days 7      # only visitors first seen in the last 7 days

deploy.py calls ensure_collector() to set up, idempotently, in the site's region:
  * a DynamoDB table <site>-events (on-demand, items expire after 400 days)
  * a Lambda <site>-collector (collector/collect.py) that may only write to that table
  * a function URL that requires IAM auth, with only this site's CloudFront
    distribution allowed to invoke it (an Origin Access Control signs the requests)
deploy.py then routes https://nnplayground.dev/api/* to it, so the page's CSP can
stay connect-src 'self'. web/metrics.js sends the events.
"""

import argparse
import io
import json
import statistics
import subprocess
import sys
import time
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RETURN_GAP_MS = 30 * 60 * 1000  # a later page load counts as a return visit after 30 minutes


def aws(*args: str, check: bool = True):
    result = subprocess.run(["aws", *args, "--output", "json"], capture_output=True, text=True)
    if result.returncode != 0:
        if not check:
            return None
        sys.exit(f"aws {' '.join(args[:2])} failed:\n{result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def step(msg: str) -> None:
    print(f"- {msg}", flush=True)


# ---- provisioning ----------------------------------------------------------------

def ensure_table(name: str, region: str) -> str:
    found = aws("dynamodb", "describe-table", "--table-name", name, "--region", region, check=False)
    if found:
        step(f"table {name} exists")
        arn = found["Table"]["TableArn"]
    else:
        step(f"creating table {name}")
        arn = aws("dynamodb", "create-table", "--table-name", name, "--region", region,
                  "--billing-mode", "PAY_PER_REQUEST",
                  "--attribute-definitions", "AttributeName=vid,AttributeType=S", "AttributeName=sk,AttributeType=S",
                  "--key-schema", "AttributeName=vid,KeyType=HASH", "AttributeName=sk,KeyType=RANGE",
                  "--deletion-protection-enabled",
                  "--tags", "Key=project,Value=inside-a-neural-network")["TableDescription"]["TableArn"]
        aws("dynamodb", "wait", "table-exists", "--table-name", name, "--region", region)
    ttl = aws("dynamodb", "describe-time-to-live", "--table-name", name, "--region", region)
    if ttl["TimeToLiveDescription"]["TimeToLiveStatus"] not in ("ENABLED", "ENABLING"):
        aws("dynamodb", "update-time-to-live", "--table-name", name, "--region", region,
            "--time-to-live-specification", "Enabled=true,AttributeName=ttl")
    return arn


def ensure_role(name: str, account: str, table_arn: str, log_group_arn: str) -> str:
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"aws:SourceAccount": account}}}]}
    role = aws("iam", "get-role", "--role-name", name, check=False)
    if role:
        step(f"role {name} exists")
    else:
        step(f"creating role {name}")
        role = aws("iam", "create-role", "--role-name", name,
                   "--assume-role-policy-document", json.dumps(trust),
                   "--description", "nnplayground.dev metrics collector: write events, write its own logs")
        time.sleep(10)  # new roles take a few seconds before Lambda can assume them
    policy = {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": "dynamodb:PutItem", "Resource": table_arn},
        {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": f"{log_group_arn}:*"},
    ]}
    aws("iam", "put-role-policy", "--role-name", name, "--policy-name", "collector",
        "--policy-document", json.dumps(policy))
    return role["Role"]["Arn"]


def ensure_log_group(name: str, region: str, account: str) -> str:
    exists = aws("logs", "describe-log-groups", "--log-group-name-prefix", name, "--region", region,
                 "--query", f"logGroups[?logGroupName=='{name}'] | length(@)")
    if not exists:
        aws("logs", "create-log-group", "--log-group-name", name, "--region", region)
    aws("logs", "put-retention-policy", "--log-group-name", name, "--retention-in-days", "14", "--region", region)
    return f"arn:aws:logs:{region}:{account}:log-group:{name}"


def code_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(ROOT / "collector" / "collect.py", "collect.py")
    return buf.getvalue()


def ensure_function(name: str, region: str, role_arn: str, table: str, scratch: Path) -> str:
    zip_path = scratch / "collector.zip"
    zip_path.write_bytes(code_zip())
    env = json.dumps({"Variables": {"TABLE": table}})
    found = aws("lambda", "get-function", "--function-name", name, "--region", region, check=False)
    if found:
        step(f"updating Lambda {name}")
        aws("lambda", "update-function-code", "--function-name", name, "--region", region,
            "--zip-file", f"fileb://{zip_path}")
        aws("lambda", "wait", "function-updated-v2", "--function-name", name, "--region", region)
        aws("lambda", "update-function-configuration", "--function-name", name, "--region", region,
            "--environment", env, "--timeout", "5", "--memory-size", "128")
        arn = found["Configuration"]["FunctionArn"]
    else:
        step(f"creating Lambda {name}")
        for attempt in range(6):  # retry while the new role propagates
            created = aws("lambda", "create-function", "--function-name", name, "--region", region,
                          "--runtime", "python3.12", "--architectures", "arm64", "--handler", "collect.handler",
                          "--role", role_arn, "--zip-file", f"fileb://{zip_path}", "--environment", env,
                          "--timeout", "5", "--memory-size", "128",
                          "--tags", "project=inside-a-neural-network", check=attempt == 5)
            if created:
                break
            time.sleep(10)
        arn = created["FunctionArn"]
    aws("lambda", "wait", "function-updated-v2", "--function-name", name, "--region", region)
    return arn


def ensure_function_url(name: str, region: str, distribution_arn: str) -> str:
    """IAM-auth function URL; only the distribution may invoke it. Returns the URL's host."""
    url = aws("lambda", "get-function-url-config", "--function-name", name, "--region", region, check=False)
    if not url:
        step("creating the function URL (IAM auth)")
        url = aws("lambda", "create-function-url-config", "--function-name", name, "--region", region,
                  "--auth-type", "AWS_IAM")
    policy = aws("lambda", "get-policy", "--function-name", name, "--region", region, check=False)
    sids = {s["Sid"] for s in json.loads(policy["Policy"])["Statement"]} if policy else set()
    if "cloudfront-url" not in sids:
        aws("lambda", "add-permission", "--function-name", name, "--region", region,
            "--statement-id", "cloudfront-url", "--action", "lambda:InvokeFunctionUrl",
            "--principal", "cloudfront.amazonaws.com", "--source-arn", distribution_arn,
            "--function-url-auth-type", "AWS_IAM")
    if "cloudfront-invoke" not in sids:
        aws("lambda", "add-permission", "--function-name", name, "--region", region,
            "--statement-id", "cloudfront-invoke", "--action", "lambda:InvokeFunction",
            "--principal", "cloudfront.amazonaws.com", "--source-arn", distribution_arn,
            "--invoked-via-function-url")
    return url["FunctionUrl"].split("//", 1)[1].rstrip("/")


def ensure_lambda_oac(site: str) -> str:
    name = f"{site}-collector-oac"
    items = aws("cloudfront", "list-origin-access-controls",
                "--query", f"OriginAccessControlList.Items[?Name=='{name}'].Id") or []
    if items:
        return items[0]
    step("creating Origin Access Control for the collector")
    return aws("cloudfront", "create-origin-access-control", "--origin-access-control-config", json.dumps({
        "Name": name, "Description": "CloudFront signs requests to the metrics Lambda",
        "SigningProtocol": "sigv4", "SigningBehavior": "always",
        "OriginAccessControlOriginType": "lambda"}))["OriginAccessControl"]["Id"]


def ensure_collector(site: str, region: str, account: str, distribution_arn: str, scratch: Path):
    """Set up the table, Lambda and URL. Returns (function URL host, OAC id)."""
    table = f"{site}-events"
    fn = f"{site}-collector"
    table_arn = ensure_table(table, region)
    log_arn = ensure_log_group(f"/aws/lambda/{fn}", region, account)
    role_arn = ensure_role(fn, account, table_arn, log_arn)
    ensure_function(fn, region, role_arn, table, scratch)
    host = ensure_function_url(fn, region, distribution_arn)
    return host, ensure_lambda_oac(site)


# ---- report ----------------------------------------------------------------------

def is_reddit(view: dict) -> bool:
    ref, src = view.get("ref", ""), view.get("src", "")
    return ref == "reddit.com" or ref.endswith(".reddit.com") or ref == "redd.it" or "reddit" in src


def source(view: dict) -> str:
    if is_reddit(view):
        return "reddit"
    if view.get("src"):
        return f"tag:{view['src']}"
    ref = view.get("ref", "")
    return ref.removeprefix("www.") if ref else "direct / unknown"


def scan(table: str, region: str) -> list[dict]:
    items, token = [], None
    while True:
        args = ["dynamodb", "scan", "--table-name", table, "--region", region]
        if token:
            args += ["--starting-token", token]
        page = aws(*args)
        for raw in page.get("Items", []):
            items.append({k: (int(v["N"]) if "N" in v else v["S"]) for k, v in raw.items()})
        token = page.get("NextToken")
        if not token:
            return items


def pct(n: int, d: int) -> str:
    return f"{n / d:.0%}" if d else "n/a"


def minutes(ms: float) -> str:
    s = round(ms / 1000)
    return f"{s // 60}m {s % 60:02d}s"


def summarize(items: list[dict], days: int | None = None) -> list[dict]:
    """One record per visitor (browser): where they came from and what they did."""
    by_visitor: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        by_visitor[it["vid"]].append(it)

    visitors = []
    cutoff = (time.time() - days * 86400) * 1000 if days else 0
    for vid, evs in by_visitor.items():
        views = sorted((e for e in evs if e["t"] == "view"), key=lambda e: e["ts"])
        if not views or views[0]["ts"] < cutoff:
            continue
        types = {e["t"] for e in evs}
        active = sum(e.get("ms", 0) for e in evs if e["t"] == "time")
        # Return visits: page loads at least 30 minutes after the visitor's previous one.
        returns = [b for a, b in zip(views, views[1:]) if b["ts"] - a["ts"] >= RETURN_GAP_MS]
        visitors.append({
            "first": views[0], "source": source(views[0]), "reddit": any(is_reddit(v) for v in views),
            "trained": "train" in types, "epoch": "epoch" in types, "drew": "draw" in types,
            "active": active, "returns": returns,
            "independent": [r for r in returns if not r.get("ref") and not r.get("src")],
        })
    return visitors


def export(site: str, region: str, out: Path) -> None:
    """Write the per-visitor records (no IDs) as JSON for the metrics dashboard."""
    items = scan(f"{site}-events", region)
    rows = [{
        "first_seen": datetime.fromtimestamp(v["first"]["ts"] / 1000, timezone.utc).strftime("%Y-%m-%d"),
        "source": v["source"], "reddit": v["reddit"],
        "trained": v["trained"], "finished_epoch": v["epoch"], "drew": v["drew"],
        "active_seconds": round(v["active"] / 1000),
        "returned": bool(v["returns"]), "returned_on_own": bool(v["independent"]),
    } for v in summarize(items)]
    rows.sort(key=lambda r: r["first_seen"])
    out.write_text(json.dumps({"rows": rows, "meta": [
        {"label": "analytics.py", "value": Path(__file__).read_text(encoding="utf-8"), "type": "code", "lang": "python"},
        {"label": "Input", "value": f"DynamoDB table {site}-events ({len(items)} events), exported "
                                     f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"},
    ]}, indent=0), encoding="utf-8")
    print(f"Wrote {len(rows)} visitors to {out}")


def report(site: str, region: str, days: int | None) -> None:
    items = scan(f"{site}-events", region)
    visitors = summarize(items, days)

    span = f"last {days} days" if days else "all time"
    print(f"nnplayground.dev metrics ({span}, {len(items)} events, as of "
          f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)\n")
    n = len(visitors)
    if not n:
        print("No visitors recorded yet.")
        return

    def block(title: str, group: list[dict]) -> None:
        g = len(group)
        times = sorted(v["active"] for v in group)
        engaged = [t for t in times if t > 0]
        print(f"{title}: {g} unique visitors")
        print(f"  trained a network      {sum(v['trained'] for v in group):>5}  ({pct(sum(v['trained'] for v in group), g)})"
              f"   finished a full epoch: {sum(v['epoch'] for v in group)} ({pct(sum(v['epoch'] for v in group), g)})")
        print(f"  drew their own digit   {sum(v['drew'] for v in group):>5}  ({pct(sum(v['drew'] for v in group), g)})")
        if engaged:
            q = statistics.quantiles(engaged, n=4, method="inclusive") if len(engaged) > 1 else [engaged[0]] * 3
            print(f"  active time            median {minutes(statistics.median(engaged))}, "
                  f"middle half {minutes(q[0])} to {minutes(q[2])}, mean {minutes(statistics.mean(engaged))}, "
                  f"longest {minutes(engaged[-1])}  ({len(engaged)} with any active time)")
            for lo, hi, label in [(0, 10e3, "under 10s"), (10e3, 60e3, "10s-1m"), (60e3, 300e3, "1-5m"),
                                  (300e3, float("inf"), "over 5m")]:
                c = sum(lo <= t < hi for t in times)
                print(f"    {label:<10} {c:>5}  {'#' * round(40 * c / g)}")
        came_back = [v for v in group if v["returns"]]
        independent = [v for v in group if v["independent"]]
        print(f"  came back later        {len(came_back):>5}  ({pct(len(came_back), g)})"
              f"   on their own (typed / bookmark, no referrer): {len(independent)} ({pct(len(independent), g)})")
        print()

    block("All visitors", visitors)
    reddit = [v for v in visitors if v["reddit"]]
    block("From Reddit", reddit)

    counts: dict[str, int] = defaultdict(int)
    for v in visitors:
        counts[v["source"]] += 1
    print("First arrived from:")
    for src, c in sorted(counts.items(), key=lambda kv: -kv[1])[:15]:
        print(f"  {src:<28} {c:>5}  ({pct(c, n)})")
    print("\nNotes: Reddit's apps often hide the referrer, so post links as "
          "https://nnplayground.dev/?ref=reddit to count those visits. Visitors with GPC/DNT, "
          "blocked storage or ?notrack aren't counted. Each browser counts as one visitor.")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="print the usage metrics")
    r.add_argument("--days", type=int, help="only visitors first seen in the last N days")
    r.add_argument("--site", default="inside-a-neural-network")
    r.add_argument("--region", default="us-east-1")
    e = sub.add_parser("export", help="write per-visitor records as JSON for the dashboard")
    e.add_argument("--out", type=Path, default=ROOT / "build" / "visitors.json")
    e.add_argument("--site", default="inside-a-neural-network")
    e.add_argument("--region", default="us-east-1")
    args = parser.parse_args()
    if args.cmd == "export":
        export(args.site, args.region, args.out)
    else:
        report(args.site, args.region, args.days)


if __name__ == "__main__":
    main()
