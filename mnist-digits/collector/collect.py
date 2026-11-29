"""Lambda behind https://nnplayground.dev/api/e: records one anonymous page event.

The page (web/metrics.js) sends GET /api/e?t=<type>&v=<visitor>&s=<session>[&r=<referrer host>]
[&src=<ref= tag>][&ms=<active ms>]. CloudFront signs the request (Origin Access Control),
so only the distribution can call this function.

Stored per event, in DynamoDB: the random visitor and session IDs, the event type, a
timestamp, and for page views the referring site's host name and any ?ref= tag. No IP
address, user agent or cookie is stored. Items expire after 400 days.

One item per (visitor, event type, session): repeats overwrite, so a session's "time"
item always holds its latest (largest) active-time total.
"""

import os
import re
import time

import boto3

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE"])
TYPES = {"view", "train", "epoch", "draw", "time"}
ID = re.compile(r"[A-Za-z0-9]{8,32}")
HOST = re.compile(r"[a-z0-9.-]{1,100}")
TAG = re.compile(r"[a-z0-9_.-]{1,40}")
BOT = re.compile(r"bot|crawl|spider|slurp|headless|preview|lighthouse", re.I)
TTL_SECONDS = 400 * 86400

NO_CONTENT = {"statusCode": 204, "headers": {"Cache-Control": "no-store"}}


def handler(event, context):
    q = event.get("queryStringParameters") or {}
    ua = (event.get("headers") or {}).get("user-agent", "")
    t, v, s = q.get("t", ""), q.get("v", ""), q.get("s", "")
    if t not in TYPES or not ID.fullmatch(v) or not ID.fullmatch(s) or BOT.search(ua):
        return NO_CONTENT  # ignore silently: nothing for a caller to learn from errors
    now = int(time.time())
    item = {"vid": v, "sk": f"{t}#{s}", "t": t, "sid": s,
            "ts": int(time.time() * 1000), "ttl": now + TTL_SECONDS}
    if t == "view":
        ref, tag = q.get("r", "").lower(), q.get("src", "").lower()
        if HOST.fullmatch(ref):
            item["ref"] = ref
        if TAG.fullmatch(tag):
            item["src"] = tag
    if t == "time":
        try:
            item["ms"] = max(0, min(int(q.get("ms", "0")), 12 * 3600 * 1000))
        except ValueError:
            return NO_CONTENT
    TABLE.put_item(Item=item)
    return NO_CONTENT
