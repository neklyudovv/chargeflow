import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


base_url = os.environ.get("DASHBOARD_URL", "http://127.0.0.1:8080")
key = os.environ["DASHBOARD_TEST_TOKEN"]
organization_id = os.environ["DASHBOARD_TEST_ORG"]
token_request = Request(
    base_url + "/api/v1/analytics/token/",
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
        base_url + "/analytics/v1/overview?" + query,
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urlopen(req, timeout=10) as response:
            overview = json.load(response)["data"]
        if overview["collected"] == "19.9900" or overview["collected"] == "19.99":
            break
    except HTTPError as exc:
        if exc.code not in (429, 503):
            raise
    time.sleep(1)
else:
    raise RuntimeError("analytics projection did not contain the settled payment")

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
