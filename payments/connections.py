import json
import uuid
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models


@lru_cache
def mock_gateway():
    from payments.infrastructure.mock_gateway import MockPaymentGateway
    return MockPaymentGateway()


@lru_cache
def robokassa_gateway():
    from payments.infrastructure.robokassa import RobokassaGateway
    return RobokassaGateway()


def robokassa_credentials(subscription):
    from payments.application.robokassa import _credentials
    return _credentials(subscription)


def robokassa_legacy(merchant, test_mode, organization_id):
    from payments.infrastructure.robokassa import validate_config
    return validate_config(merchant, test_mode, organization_id)


def robokassa_prepare(payment_id):
    from payments.application.robokassa import prepare
    return prepare(payment_id)


def robokassa_checkout(payment):
    from payments.application.robokassa import checkout_url
    return checkout_url(payment)


def validate_robokassa_plan(plan):
    if plan.currency != "RUB" or plan.price <= 0:
        raise ValueError("Robokassa requires a positive RUB plan price.")


def validate_mock_plan(plan):
    pass


def validate_mock(data):
    if not data["test_mode"]:
        raise ValueError


def validate_robokassa(data):
    if data["password_1"] == data["password_2"]:
        raise ValueError


CONNECTORS = {
    "mock": {
        "validate_config": validate_mock,
        "requires_confirmation": False,
        "validate_plan": validate_mock_plan,
        "gateway": mock_gateway,
        "customer_tokens": True,
        "prepare": None,
        "checkout": None,
        "validate_existing": None,
        "validate_legacy": None,
        "fields": [
            {"name": "test_mode", "type": "boolean", "required": True, "secret": False},
        ],
    },
    "robokassa": {
        "validate_config": validate_robokassa,
        "requires_confirmation": True,
        "validate_plan": validate_robokassa_plan,
        "gateway": robokassa_gateway,
        "customer_tokens": False,
        "prepare": robokassa_prepare,
        "checkout": robokassa_checkout,
        "validate_existing": robokassa_credentials,
        "validate_legacy": robokassa_legacy,
        "fields": [
            {"name": "merchant_login", "type": "string", "required": True, "secret": False},
            {"name": "password_1", "type": "string", "required": True, "secret": True},
            {"name": "password_2", "type": "string", "required": True, "secret": True},
            {"name": "test_mode", "type": "boolean", "required": True, "secret": False},
        ],
    },
}


class ConnectionUnavailable(ValueError):
    pass


def cipher():
    try:
        return Fernet(settings.PAYMENT_CONNECTION_KEY.encode())
    except (ValueError, TypeError, AttributeError):
        raise ConnectionUnavailable("Payment connection is unavailable.") from None


class PaymentConnection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE)
    provider = models.CharField(max_length=50)
    merchant_login = models.CharField(max_length=255, blank=True)
    test_mode = models.BooleanField()
    ciphertext = models.BinaryField()
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["organization"], condition=models.Q(active=True), name="one_active_payment_connection")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Payment connection revisions are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Payment connection revisions cannot be deleted.")

    def seal(self, secrets):
        if self.provider == "mock":
            self.ciphertext = b""
            return
        payload = {"id": str(self.pk), "organization_id": self.organization_id,
                   "provider": self.provider, "merchant_login": self.merchant_login,
                   "test_mode": self.test_mode, "secrets": secrets}
        self.ciphertext = cipher().encrypt(json.dumps(payload).encode())

    def credentials(self):
        if self.provider == "mock" and not self.ciphertext and self.test_mode and not self.merchant_login:
            return {}
        try:
            payload = json.loads(cipher().decrypt(bytes(self.ciphertext)))
            if any(payload[key] != value for key, value in {
                "id": str(self.pk), "organization_id": self.organization_id,
                "provider": self.provider, "merchant_login": self.merchant_login,
                "test_mode": self.test_mode,
            }.items()):
                raise ValueError
            return payload["secrets"]
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise ConnectionUnavailable("Payment connection is unavailable.") from None


def replace_connection(organization, data):
    from django.db import transaction
    from accounts.models import Organization

    secret_names = [field["name"] for field in CONNECTORS[data["provider"]]["fields"] if field["secret"]]
    secrets = {name: data[name] for name in secret_names if name in data}
    with transaction.atomic():
        Organization.objects.select_for_update(no_key=True).get(pk=organization.pk)
        previous = PaymentConnection.objects.filter(organization=organization, active=True).first()
        if previous:
            old_secrets = previous.credentials()
            if (previous.provider == data["provider"] and previous.test_mode == data["test_mode"]
                    and previous.merchant_login == data.get("merchant_login", "") and old_secrets == secrets):
                return previous
        if data["provider"] == "robokassa":
            legacy_available = (
                settings.ROBOKASSA_PROJECT_ID == organization.pk
                or (settings.ROBOKASSA_PROJECT_ID is None and settings.ROBOKASSA_TEST_MODE
                    and (settings.DEBUG or settings.PAYMENT_ALLOW_LEGACY_SANDBOX))
            )
            if (legacy_available
                    and settings.ROBOKASSA_MERCHANT_LOGIN == data["merchant_login"]
                    and settings.ROBOKASSA_TEST_MODE != data["test_mode"]
                    and set(secrets.values()) & {settings.ROBOKASSA_PASSWORD_1, settings.ROBOKASSA_PASSWORD_2}):
                raise ValueError("Invalid payment connection.")
            opposite = PaymentConnection.objects.filter(organization=organization, provider="robokassa",
                merchant_login=data["merchant_login"], test_mode=not data["test_mode"])
            for revision in opposite:
                if set(secrets.values()) & set(revision.credentials().values()):
                    raise ValueError("Invalid payment connection.")
        PaymentConnection.objects.filter(organization=organization, active=True).update(active=False)
        current = PaymentConnection(organization=organization, provider=data["provider"],
                                    test_mode=data["test_mode"], merchant_login=data.get("merchant_login", ""))
        current.seal(secrets)
        current.save()
        return current
