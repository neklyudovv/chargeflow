import argparse
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


parser = argparse.ArgumentParser()
parser.add_argument("--base-url", default="http://127.0.0.1:8000")
parser.add_argument("--env-file", required=True)
args = parser.parse_args()


def request(path, body=None, headers=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    req = Request(args.base_url + path, data=data, headers=request_headers, method=method or ("POST" if body is not None else "GET"))
    try:
        with urlopen(req, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"{path} returned {exc.code}: {exc.read().decode()}") from None


_, registered = request("/api/v1/auth/register/", {
    "email": "stage11-owner@fixtures.invalid",
    "password": "synthetic-stage11-password",
})
human_headers = {"Authorization": f"Token {registered['token']}"}
_, created = request("/api/v1/organizations/", {"name": "Stage 11 CI"}, human_headers)
organization_id = created["organization"]["id"]
project_headers = {**human_headers, "X-Organization-Id": str(organization_id)}
request("/api/v1/payment-connection/", {"provider": "mock", "test_mode": True}, project_headers, method="PUT")
_, analytics_key = request("/api/v1/api-keys/", {
    "name": "Stage 11 analytics",
    "scope": "read",
}, project_headers)
api_key = analytics_key["key"]
_, customer = request("/api/v1/customers/", {
    "email": "stage11-customer@fixtures.invalid",
    "name": "Stage 11 Customer",
    "provider_customer_id": "synthetic-provider-customer",
    "provider_payment_method_id": "synthetic-provider-payment-method",
}, project_headers)
_, plan = request("/api/v1/plans/", {
    "name": "Stage 11 Monthly",
    "price": "19.99",
    "currency": "USD",
    "interval": "month",
    "trial_period_days": 0,
}, project_headers)
_, subscription = request("/api/v1/subscriptions/", {
    "customer_id": customer["id"],
    "plan_id": plan["id"],
}, {**project_headers, "Idempotency-Key": "stage11-compose-subscription"})

attempt = None
deadline = time.monotonic() + 90
while time.monotonic() < deadline:
    _, attempts = request("/api/v1/payment-attempts/?status=success", headers=project_headers)
    matching = [row for row in attempts["results"] if row["invoice_id"]]
    if matching:
        attempt = matching[0]
        break
    time.sleep(1)
if attempt is None:
    raise RuntimeError("billing worker did not settle the seeded subscription")

webhook_body = {
    "provider": "mock",
    "provider_event_id": "synthetic-stage11-provider-event",
    "event_type": "payment.updated",
    "payload": {
        "payment_attempt_id": attempt["id"],
        "status": "success",
        "provider_charge_id": attempt["provider_charge_id"],
    },
}
encoded = json.dumps(webhook_body, separators=(",", ":")).encode()
timestamp = str(int(time.time()))
signature = hmac.new(os.environ["WEBHOOK_SECRET"].encode(), timestamp.encode() + b"." + encoded, hashlib.sha256).hexdigest()
req = Request(
    args.base_url + "/api/v1/webhooks/payments/",
    data=encoded,
    headers={"Content-Type": "application/json", "X-Webhook-Signature": f"t={timestamp},v1={signature}"},
    method="POST",
)
with urlopen(req, timeout=10) as response:
    if response.status not in (200, 201):
        raise RuntimeError(f"signed provider webhook returned {response.status}")

request(f"/api/v1/subscriptions/{subscription['id']}/cancel/", {}, project_headers)

env_path = Path(args.env_file)
env_path.write_text(
    f"ANALYTICS_TEST_KEY={api_key}\n"
    f"ANALYTICS_TEST_ORG={organization_id}\n"
    f"STAGE11_FROM={time.strftime('%Y-%m-%d', time.gmtime(time.time() - 86400))}\n"
    f"STAGE11_TO={time.strftime('%Y-%m-%d', time.gmtime(time.time() + 86400))}\n"
)
env_path.chmod(0o600)
