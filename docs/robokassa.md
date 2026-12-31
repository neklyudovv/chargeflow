# Robokassa subscriptions

Chargeflow can collect recurring RUB payments for an authorized Chargeflow project through one Robokassa shop per installation. The customer pays the first invoice on Robokassa's hosted page. After confirmation, the billing worker can collect renewals for that subscription. The default `mock` gateway works locally without a merchant account.

With the development database configured, run `python -m pytest tests/test_robokassa_acceptance.py` to exercise the Robokassa contract offline. The tests use synthetic shop credentials and simulate the provider.

## Connect a shop

1. Create your Chargeflow project and record its organization ID. Register a shop with Robokassa and arrange recurring payments with its support team. Choose SHA-256 in the shop's technical settings. Set the Result URL to `https://<billing-host>/api/v1/webhooks/robokassa/result/` with method **POST**. Point the browser's Success URL and Fail URL at pages in your application.
2. Use the shop identifier and its **test** Password #1 and Password #2 for the first setup. Supply the following settings to Chargeflow's billing API and billing worker through the deployment's secret configuration.

   | Setting | Value |
   | --- | --- |
   | `PAYMENT_PROVIDER` | `robokassa` for newly created subscriptions in the authorized project |
   | `ROBOKASSA_PROJECT_ID` | Numeric ID of the project authorized to use the shop. Required for live collection |
   | `ROBOKASSA_MERCHANT_LOGIN` | Your shop identifier |
   | `ROBOKASSA_PASSWORD_1` | Password for outgoing payment requests |
   | `ROBOKASSA_PASSWORD_2` | Separate password for server confirmations and status queries |
   | `ROBOKASSA_TEST_MODE` | `True` for test payments (default) |

3. Apply migrations and restart the services. With the provided stack, run `docker compose up -d --build --wait`. For live operation, use an activated shop, the live password pair and `ROBOKASSA_TEST_MODE=False`. Use a dedicated shop and invoice-number sequence for each installation. Chargeflow sends the payment attempt ID as Robokassa's invoice number.

Robokassa's guides describe [shop setup](https://docs.robokassa.ru/ru/quick-start), [test credentials](https://docs.robokassa.ru/ru/testing-mode) and [approval for recurring payments](https://docs.robokassa.ru/ru/recurring-payments). The adapter sends the amount in RUB. The merchant handles itemized fiscal receipts and refunds separately. Check the shop's fiscal receipt setup before enabling live checkout.

## Upgrade an existing installation

First upgrade with `PAYMENT_PROVIDER=mock`. Pause incoming subscription writes and stop the old API and beat. Drain the active billing tasks and stop every old worker consuming `io` or `batch`, including workers on other hosts. Start the new version with its migrations, then verify every billing worker and API replica is running that release before enabling Robokassa for new subscriptions. A legacy worker can consume a new invoice and record a simulated payment against it.

Keep an adapter-capable billing release running for existing Robokassa subscriptions when changing the default for new signups. Rolling back to a pre-adapter worker with live or pending Robokassa invoices can misrecord payment. To pause collection during a rollback investigation, stop billing dispatch and resolve open operations against the shop before resuming.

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

Changing `PAYMENT_PROVIDER` selects the gateway for new subscriptions. Existing subscriptions retain their provider. A Robokassa subscription is bound to the shop and mode in which it was created. To continue billing it, retain the matching configuration. Test mandates cannot be reused for live collection. Begin a new live subscription and obtain the customer's first live payment.
