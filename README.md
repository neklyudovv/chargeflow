# Chargeflow

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-6.0.11-092E20?logo=django&logoColor=white)
![DRF](https://img.shields.io/badge/DRF-3.18-A30000?logo=django&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-5.5-37814A?logo=celery&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql&logoColor=white)
![ClickHouse](https://img.shields.io/badge/ClickHouse-26.9-FFCC01?logo=clickhouse&logoColor=black)
![pytest](https://img.shields.io/badge/pytest-8.3-0A9EDC?logo=pytest&logoColor=white)

![CI](https://github.com/neklyudovv/chargeflow/actions/workflows/ci.yml/badge.svg)
![coverage](https://img.shields.io/badge/coverage-85%25-brightgreen)

Chargeflow is a self-hosted subscription billing backend for SaaS applications. It takes a customer from their first trial through renewal, handles declined payments, and shows how much recurring revenue each plan brings in.

## Features

- **Subscriptions and access** — create recurring plans, offer trials, and check whether a customer has access as their subscription changes.
- **Automated billing** — generate an invoice for each billing period, track payment attempts, and retry declined charges on days 1, 3 and 7 after the first failure.
- **Billing integrations** — deliver signed webhooks to your application and email customers about failed payments, upcoming renewals and cancellations.
- **Analytics** — see how monthly recurring revenue changes, how many customers churn, and how much revenue retries recover. Nine project-scoped endpoints expose revenue, payment health and cohort retention in JSON and CSV.

## Technology stack

| Component | Technologies |
| --- | --- |
| Billing API | Python, Django, Django REST Framework, PostgreSQL |
| Background jobs and events | Celery, Celery Beat, Redis, Redis Streams |
| Analytics | FastAPI, ClickHouse |
| Development and CI | Docker Compose, pytest, GitHub Actions |

## Architecture

Chargeflow has a modular Django billing core and a separate analytics service. Within the core, subscriptions, invoices and payments are domain modules that call each other synchronously. Related state changes and their billing events commit together in one PostgreSQL transaction.

Once the transaction commits, Celery workers handle payment processing, webhook delivery and email. Payment gateway calls run outside database transactions. A background relay publishes committed events from the PostgreSQL outbox to Redis Streams. The analytics consumer writes them to ClickHouse, and FastAPI serves project-scoped queries from there. Billing can keep accepting writes while analytics catches up.

## Quick start

Copy `.env.example` to `.env` and fill in the required secrets with a separate `openssl rand -hex 32` value for each. Start the stack from the repository root.

```sh
docker compose up --build --wait
```

To collect recurring RUB payments, follow the [Robokassa setup and checkout guide](docs/robokassa.md). Owners can select the test-only mock connector or configure a shop for each project; production projects must select a connection before creating subscriptions.

Explore the billing API in [Swagger UI](http://localhost:8000/api/docs/) or browse the [OpenAPI schema](openapi.yaml).
