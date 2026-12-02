# SpendWise — Personal Budget Management

Neptun Code: BNERC9

SpendWise is a microservice-based web application for tracking income and expenses, managing monthly budgets, and receiving real-time spending alerts. It uses REST APIs, RabbitMQ events, and WebSockets to connect four independent services.

This is a university Programming 5 project. It uses Python 3.12, FastAPI, SQLAlchemy, separate SQLite databases, and a browser client written in HTML, CSS, and vanilla JavaScript. Amounts are integer EUR cents; dates and monthly boundaries use UTC.

## Main Features

- Register, log in, and manage personal categories and transactions.
- Track monthly income, expenses, balance, and budget progress.
- Receive live 80% and 100% budget alerts, view saved notifications, and mark them as read.

## Run with Docker Compose

Start Docker Desktop with Compose and free ports 8000 and 15672. From the repository root, create `.env` only if it does not already exist:

```sh
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

Run the Python command three times and use different generated values for `JWT_SECRET`, `INTERNAL_SERVICE_SECRET`, and `RABBITMQ_DEFAULT_PASS` in `.env`. Keep `RABBITMQ_DEFAULT_USER=spendwise`; hexadecimal passwords are safe in the broker URL. Never publish `.env`.

```sh
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 120
docker compose ps
```

Open [SpendWise](http://localhost:8000) and register an account. [RabbitMQ management](http://localhost:15672) uses the credentials from `.env`. Only Gateway and management ports are published; the Gateway serves the frontend and public API.

```sh
docker compose stop
docker compose up -d --wait --wait-timeout 120
```

Four database volumes and one RabbitMQ volume retain Compose data separately from local development files. `docker compose down` preserves them; do not add `--volumes` when keeping data. Changing `.env` does not update broker credentials already stored in its volume.

## Tests

Use Python 3.12 and the pinned requirements for local tests:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r services/user-service/requirements.txt -r services/transaction-service/requirements.txt -r services/budget-service/requirements.txt -r services/notification-service/requirements.txt -r gateway/requirements.txt
.venv/bin/python -m pytest -q
```

The default run skips three opt-in system tests. With Compose running, this check recreates containers to verify the full flow and persistence, retains volumes, and adds a disposable account:

```sh
SPENDWISE_COMPOSE_INTEGRATION=1 .venv/bin/python -m pytest tests/test_compose_integration.py -q
```

Host-based integration tests require Compose stopped, free ports 8000–8004, and RabbitMQ on 5672/15672. Put that broker's actual `RABBITMQ_DEFAULT_USER` and `RABBITMQ_DEFAULT_PASS` in the ignored root `.env.rabbitmq`:

```sh
SPENDWISE_RABBITMQ_INTEGRATION=1 SPENDWISE_GATEWAY_INTEGRATION=1 .venv/bin/python -m pytest -q
```

Recorded results (the full suite and Compose persistence check were not rerun on the latest source):

- Full suite: 180 passed, including RabbitMQ and Gateway integration; separate Compose persistence test: 1 passed.
- Latest source: 102 targeted Python tests, 1 live Gateway integration test, and 12 JavaScript equivalence checks passed; JavaScript syntax validation passed.

## Limitations

- Budget updates are asynchronous. The browser briefly polls after transaction changes; prolonged delays may require Refresh.
- A database commit and RabbitMQ publication are separate. A failed transaction publish returns `503` with `detail.committed: true`; inspect saved data before retrying. A crash can lose an event because there is no outbox.
- This local project uses SQLite, one process per service, no pagination, and 60-minute access tokens without refresh tokens. Volume persistence is not a backup. More details are in [Design Decisions](docs/06-design-decisions.md).

## Components

- Browser client (HTML/CSS/JavaScript)
- API Gateway (FastAPI)
- User Service
- Transaction Service
- Budget Service
- Notification Service
- RabbitMQ for asynchronous events and WebSocket for real-time alerts

## Documentation

1. [Overview](docs/01-overview.md)
2. [Architecture](docs/02-architecture.md)
3. [Communication](docs/03-communication.md)
4. [Data Model](docs/04-data-model.md)
5. [API Design](docs/05-api-design.md)
6. [Design Decisions](docs/06-design-decisions.md)

Architecture, communication, and data model diagrams use Mermaid.
