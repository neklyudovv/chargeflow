import hashlib
import hmac
import logging
import re
from decimal import Decimal, InvalidOperation
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

from django.conf import settings

from payments.application.gateway import ChargeRequest, ChargeResult


logger = logging.getLogger(__name__)

HOST = "https://auth.robokassa.ru"
RECURRING_PATH = "/Merchant/Recurring"
STATE_PATH = "/Merchant/WebService/Service.asmx/OpStateExt"
ID_PATTERN = re.compile(r"[1-9][0-9]{0,18}\Z")
AMOUNT_PATTERN = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,6})?\Z")
DIGEST_PATTERN = re.compile(r"[0-9a-fA-F]{64}\Z")
BINDING = "Shp_cf"


class RobokassaError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_form(path, fields):
    if path not in (RECURRING_PATH, STATE_PATH):
        raise RobokassaError("Unsupported Robokassa endpoint.")
    wire_fields = dict(fields)
    if path == RECURRING_PATH:
        wire_fields["InvoiceID"] = wire_fields.pop("InvId")
    request = Request(HOST + path, data=urlencode(wire_fields).encode(), method="POST")
    with build_opener(NoRedirect()).open(request, timeout=10) as response:
        body = response.read(65537)
    if len(body) > 65536:
        raise RobokassaError("Robokassa response is too large.")
    return body


def validate_config(merchant, test_mode, organization_id):
    if not (
        settings.ROBOKASSA_MERCHANT_LOGIN
        and settings.ROBOKASSA_PASSWORD_1
        and settings.ROBOKASSA_PASSWORD_2
        and merchant == settings.ROBOKASSA_MERCHANT_LOGIN
        and test_mode == settings.ROBOKASSA_TEST_MODE
        and (organization_id == settings.ROBOKASSA_PROJECT_ID or (settings.DEBUG and settings.ROBOKASSA_PROJECT_ID is None) or (settings.PAYMENT_ALLOW_LEGACY_SANDBOX and test_mode and settings.ROBOKASSA_PROJECT_ID is None))
        and (test_mode or settings.ROBOKASSA_PROJECT_ID is not None)
    ):
        raise RobokassaError("Robokassa configuration does not match the payment.")


def digest(*parts):
    return hashlib.sha256(":".join(parts).encode("utf-8")).hexdigest()


def credentials(request):
    if not hasattr(request, "password_1"):
        validate_config(request.merchant, request.test_mode, request.organization_id)
        return settings.ROBOKASSA_PASSWORD_1, settings.ROBOKASSA_PASSWORD_2
    if not request.password_1 or not request.password_2:
        raise RobokassaError("Payment connection is unavailable.")
    return request.password_1, request.password_2


def request_fields(request: ChargeRequest):
    password_1, _ = credentials(request)
    if (
        request.currency != "RUB" or request.amount <= 0
        or request.payment_id is None or not 1 <= request.payment_id <= 9223372036854775807
    ):
        raise RobokassaError("Robokassa requires a positive RUB payment.")
    fields = {
        "MerchantLogin": request.merchant,
        "OutSum": format(request.amount, ".2f"),
        "InvId": str(request.payment_id),
        "Description": "Subscription payment",
        BINDING: request.idempotency_key,
    }
    fields["SignatureValue"] = digest(
        request.merchant, fields["OutSum"], fields["InvId"], password_1,
        f"{BINDING}={fields[BINDING]}",
    )
    if request.test_mode:
        fields["IsTest"] = "1"
    if request.parent_id is None:
        fields["Recurring"] = "true"
        fields["IncCurrLabel"] = "BankCard"
    else:
        fields["PreviousInvoiceID"] = str(request.parent_id)
    return fields


def checkout_url(request: ChargeRequest):
    return HOST + "/Merchant/Index.aspx?" + urlencode(request_fields(request))


def parse_result(data):
    required = ("OutSum", "InvId", "SignatureValue", BINDING)
    if any(len(data.getlist(name)) != 1 for name in required):
        raise RobokassaError("Invalid payment result.")
    if any(name.startswith("Shp_") and name != BINDING for name in data):
        raise RobokassaError("Invalid payment result.")
    raw_id = data["InvId"]
    amount = data["OutSum"]
    signature = data["SignatureValue"]
    binding = data[BINDING]
    if (
        not ID_PATTERN.fullmatch(raw_id)
        or int(raw_id) > 9223372036854775807
        or not AMOUNT_PATTERN.fullmatch(amount)
        or not DIGEST_PATTERN.fullmatch(signature)
        or not re.fullmatch(r"[a-f0-9]{32}", binding)
    ):
        raise RobokassaError("Invalid payment result.")
    return int(raw_id), Decimal(amount), binding


def verify_result(data, password):
    expected = digest(data["OutSum"], data["InvId"], password, f"{BINDING}={data[BINDING]}")
    if not hmac.compare_digest(data["SignatureValue"].lower(), expected):
        raise RobokassaError("Invalid payment result.")


class RobokassaGateway:
    def charge(self, request: ChargeRequest) -> ChargeResult | None:
        if request.parent_id is None:
            raise RobokassaError("Recurring payment requires a confirmed parent.")
        fields = request_fields(request)
        try:
            response = post_form(RECURRING_PATH, fields)
            if response.strip() != f"OK{request.payment_id}".encode():
                logger.warning("Robokassa recurring submission %s has an ambiguous response", request.payment_id)
        except (OSError, URLError, RobokassaError):
            logger.warning("Robokassa recurring submission %s has an ambiguous outcome", request.payment_id)
            return None
        return None

    def status(self, request: ChargeRequest) -> ChargeResult | None:
        if request.test_mode:
            return None
        _, password_2 = credentials(request)
        fields = {
            "MerchantLogin": request.merchant,
            "InvoiceID": str(request.payment_id),
            "Signature": digest(request.merchant, str(request.payment_id), password_2),
        }
        try:
            body = post_form(STATE_PATH, fields)
            root = ElementTree.fromstring(body)
            ns = "{http://merchant.roboxchange.com/WebService/}"
            if root.tag != f"{ns}OperationStateResponse":
                raise RobokassaError("Invalid status response.")
            def unique(path):
                values = root.findall(path)
                if len(values) != 1 or values[0].text is None:
                    raise RobokassaError("Invalid status response.")
                return values[0].text
            def require_section(name):
                if len(root.findall(f"{ns}{name}")) != 1:
                    raise RobokassaError("Invalid status response.")
            require_section("Result")
            if unique(f"{ns}Result/{ns}Code") != "0":
                return None
            require_section("State")
            state = unique(f"{ns}State/{ns}Code")
            if state not in ("10", "60", "100"):
                return None
            require_section("Info")
            require_section("UserFields")
            entries = root.findall(f"{ns}UserFields/{ns}Field")
            bindings = []
            for entry in entries:
                names = entry.findall(f"{ns}Name")
                values = entry.findall(f"{ns}Value")
                if len(names) != 1 or len(values) != 1:
                    raise RobokassaError("Invalid status response.")
                if names[0].text == BINDING:
                    bindings.append(values[0].text)
            amount = unique(f"{ns}Info/{ns}OutSum")
            currency = unique(f"{ns}Info/{ns}OutCurrLabel")
            if (
                len(bindings) != 1
                or bindings[0] != request.idempotency_key
                or not AMOUNT_PATTERN.fullmatch(amount)
                or Decimal(amount) != request.amount
                or currency != "RUB"
            ):
                raise RobokassaError("Invalid status response.")
            return ChargeResult(state == "100", str(request.payment_id),
                                {"status": "ok" if state == "100" else "declined"})
        except (OSError, URLError, RobokassaError, ElementTree.ParseError, InvalidOperation):
            logger.warning("Robokassa status response for %s could not be verified", request.payment_id)
            return None
