# Robokassa subscriptions

Owners configure payment connections independently for each project. Robokassa collects positive RUB subscriptions: the customer pays the first invoice on its hosted page and the billing worker collects later renewals. Mock is an explicit test-only connector. use a separate sandbox organization because existing sandbox subscriptions retain access after switching providers.

## Connect a shop

1. Register a shop with Robokassa, arrange recurring payments, and choose SHA-256 in its technical settings. Set the Result URL to `https://<billing-host>/api/v1/webhooks/robokassa/result/` with method POST. Point Success and Fail URLs at pages in your application.
2. Generate a Fernet key securely with `python -c 'from cryptography.fernet import Fernet. print(Fernet.generate_key().decode())'`. Supply it as `PAYMENT_CONNECTION_KEY` to the billing API and billing workers, outside the database. Back it up securely. losing it prevents use of encrypted revisions. Apply migrations and restart those services.
3. Sign in as the project owner. In `/api/docs/`, use Authorize with `Token <human-token>`. Call `GET /api/v1/payment-connectors/` to see installed connectors. For multiple memberships, specify the numeric project ID in `X-Organization-Id`.
4. Submit `PUT /api/v1/payment-connection/` as a form or JSON with `provider=robokassa`, `merchant_login`, `password_1`, `password_2`, and an explicit `test_mode=true` for a test shop. The passwords are separate request and result credentials and are never returned by the API. To use mock, send `provider=mock` and `test_mode=true`.
5. For live collection, activate the shop and submit a live revision with `test_mode=false` and the live password pair. Use different test and live passwords. Test mandates cannot be reused for live collection. start a new live subscription and obtain the customer's first live payment.

Swagger hides the curl command for connection updates. entered passwords can remain in the browser until the page is reloaded. Swagger assets are served locally. Consult Robokassa's [shop setup](https://docs.robokassa.ru/ru/quick-start), [test credentials](https://docs.robokassa.ru/ru/testing-mode), and [recurring payments](https://docs.robokassa.ru/ru/recurring-payments) guides. The merchant handles fiscal receipts and refunds separately.

Replacing a connection affects new subscriptions only. Existing subscriptions and pending attempts use their original credentials. keep those credentials valid until payments drain. Revoking them can prevent checkout, callbacks, and recovery. Rotating the encryption key requires an operational migration, not merely replacing this setting.

## Legacy installations

Global `PAYMENT_PROVIDER` and `ROBOKASSA_*` settings support existing subscriptions. Live legacy credentials must be restricted by `ROBOKASSA_PROJECT_ID`. `PAYMENT_ALLOW_LEGACY_SANDBOX=True` enables unconfigured projects and unscoped test credentials only in a dedicated sandbox deployment. never enable it in a multi-tenant live deployment. Development mode also permits unscoped test credentials.

Before upgrading, pause subscription writes and stop old API, beat, and billing workers. Apply migrations and verify every replica runs the new release before enabling new connections. Old workers can misrecord provider payments as simulated payments. Keep the matching legacy credentials available for existing subscriptions and outstanding operations. stop billing dispatch before rolling back and resolve open operations before resuming.

## Send the customer to checkout

Create a customer, a plan with a positive RUB price, and a subscription through the [billing API](../openapi.yaml). A trial starts billing when it activates. Your **server** can find the first invoice at `GET /api/v1/invoices/?subscription_id=…`. Once the billing worker has prepared its payment attempt, `GET /api/v1/payment-attempts/?invoice_id=…` returns the attempt ID.

Use a project key with write scope, or an owner or admin token, to get the hosted link. While the first attempt is pending, the same endpoint returns the same link. Authorize the customer in your application before redirecting them to the returned `url`. Keep the billing credential on your server.

```sh
curl --fail-with-body --request POST \
  --header "Authorization: Bearer ${CHARGEFLOW_API_KEY}" \
  --header 'Content-Type: application/json' --data '{}' \
  "${CHARGEFLOW_URL}/api/v1/payment-attempts/${ATTEMPT_ID}/checkout/"
```

The customer confirms the first payment by card. Your return page can display the invoice status from your server. A signed ResultURL notification settles the first invoice and unlocks paid access. The first paid interval starts at confirmation, including after a trial or a delayed checkout. Later renewals start at the previous period end. Repeated notifications return the same acknowledgement. Use `GET /api/v1/customers/{id}/entitlement/` for the access decision, including trials and other subscriptions belonging to the customer.

## Renewals and recovery

An established subscription retains its normal access during an in-progress renewal. A confirmed decline puts it overdue. The engine waits for the unresolved invoice before advancing another period. Each renewal gets its own payment attempt ID. The worker sends that ID and the original confirmed parent ID to Robokassa. The attempt stays pending when Robokassa accepts the request, or when the response is lost. A signed notification can settle it after a worker restart. In live mode the reconciliation job also queries the existing operation with `OpStateExt`. A confirmed decline follows the billing engine's day 1, 3 and 7 retry schedule. Each subsequent collection uses the same original parent.

When a payment stays pending, use its attempt ID to check the operation with the shop or Robokassa support. Check ResultURL reachability, the selected mode and the password pair. Request redelivery of an available confirmation. For an ambiguous recurring submission, keep the same attempt pending while resolving its status. This includes a worker stop between recording the submission and sending the HTTP request. A fresh payment request could collect the invoice twice. If support confirms that the operation was never created, an operator can cancel the unresolved subscription and start a new one with the customer's approval. Robokassa's status query covers live operations only. See [server notifications](https://docs.robokassa.ru/ru/notifications-and-redirects) and [operation states](https://docs.robokassa.ru/ru/xml-interfaces).

Changing the project connection selects the gateway for new subscriptions. Existing subscriptions retain their provider. A Robokassa subscription is bound to the shop and mode in which it was created. To continue billing it, retain the matching configuration. Test mandates cannot be reused for live collection. Begin a new live subscription and obtain the customer's first live payment.

The entitlement endpoint aggregates access across the project's plans, including trials. For tiered features, the application server must check the intended plan, customer, paid status and period. Project credentials can access other customers in the same project and must stay on the server.

Retain old merchant credentials while pinned subscriptions can renew and until pending operations settle. Creating a revision does not rotate passwords in the provider cabinet. If the provider accepts only one password pair, changing it strands old subscriptions and notifications. use a different shop and staged drainage, or stop renewals, resolve outstanding payments and obtain a new authorized first payment. There is no automatic migration or retry with replacement credentials. Merchant password rotation is separate from encryption key rotation.
