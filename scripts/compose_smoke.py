import json
import os
import time
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


routes = (
    "overview", "revenue/timeseries", "mrr/movement", "subscriptions/timeseries",
    "subscriptions/funnel", "churn", "payments/health", "plans/breakdown", "cohorts/retention",
)
backend_url = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000")
analytics_url = os.environ.get("ANALYTICS_URL", "http://127.0.0.1:8100")
key = os.environ["ANALYTICS_TEST_KEY"]
organization_id = os.environ["ANALYTICS_TEST_ORG"]
token_request = Request(
    backend_url + "/api/v1/analytics/token/",
    data=b"{}",
    headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "X-Organization-Id": organization_id,
    },
    method="POST",
)
with urlopen(token_request, timeout=10) as response:
    token = json.load(response)["access_token"]

query = urlencode({
    "from": os.environ["STAGE11_FROM"],
    "to": os.environ["STAGE11_TO"],
    "currency": "USD",
})
deadline = time.monotonic() + 90
while time.monotonic() < deadline:
    req = Request(
        analytics_url + "/v1/overview?" + query,
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urlopen(req, timeout=10) as response:
            overview = json.load(response)["data"]
        if Decimal(overview["collected"]) == Decimal("19.99") and Decimal(overview["mrr"]) == 0:
            churn_request = Request(
                analytics_url + "/v1/churn?" + query,
                headers={"Authorization": f"Bearer {token}"},
            )
            with urlopen(churn_request, timeout=10) as response:
                churn = json.load(response)["data"]
            if churn["voluntary_cancellations"] == 1:
                break
    except HTTPError as exc:
        if exc.code not in (429, 503):
            raise
    time.sleep(1)
else:
    raise RuntimeError("analytics projection did not contain the seeded payment and cancellation")

for route in routes:
    for format_name in ("json", "csv"):
        metric_request = Request(
            analytics_url + f"/v1/{route}?" + query + f"&format={format_name}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urlopen(metric_request, timeout=10) as response:
            if response.status != 200:
                raise RuntimeError(f"{route} {format_name} returned {response.status}")
            if format_name == "json":
                body = json.load(response)
                if body["currency"] != "USD" or body["data"] is None:
                    raise RuntimeError(f"{route} returned an invalid JSON report")
            elif "text/csv" not in response.headers.get("Content-Type", ""):
                raise RuntimeError(f"{route} returned an invalid CSV report")

invalid_request = Request(
    analytics_url + "/v1/overview?" + query,
    headers={"Authorization": "Bearer invalid"},
)
try:
    urlopen(invalid_request, timeout=10)
except HTTPError as exc:
    if exc.code != 401:
        raise
else:
    raise RuntimeError("analytics API accepted an invalid token")

smtp_fixture_port = os.environ.get("SMTP_FIXTURE_PORT", "8025")
deadline = time.monotonic() + 45
while time.monotonic() < deadline:
    with urlopen(f"http://127.0.0.1:{smtp_fixture_port}/api/v1/messages", timeout=10) as response:
        mailbox = json.load(response)
    if mailbox.get("total", 0) >= 1:
        break
    time.sleep(1)
else:
    raise RuntimeError("notification worker did not deliver to the loopback SMTP fixture")
