# SpendWise — Personal Budget Management

Neptun Code: BNERC9

SpendWise is a microservice-based web application for tracking income and expenses, managing monthly budgets, and receiving real-time spending alerts. It uses REST APIs, RabbitMQ events, and WebSockets to connect four independent services.

This is a university Programming 5 project. It uses Python 3.12, FastAPI, SQLAlchemy, separate SQLite databases, and a browser client written in HTML, CSS, and vanilla JavaScript. Amounts are integer EUR cents; dates and monthly boundaries use UTC.

## Run with Docker Compose

Install Docker Desktop with Docker Compose and start Docker. From the repository root, on a fresh checkout:

```sh
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

Run the Python command three times. Put a different generated value into each empty `JWT_SECRET`, `INTERNAL_SERVICE_SECRET`, and `RABBITMQ_DEFAULT_PASS` entry in `.env`. Keep `RABBITMQ_DEFAULT_USER=spendwise`. Use hexadecimal values so the broker password is safe in its URL. Do not overwrite an existing configured `.env`, and never publish it.

If a standalone `spendwise-rabbitmq` container is running, stop it with `docker stop spendwise-rabbitmq` to free port 15672. Its data remains intact. Also stop any host-based SpendWise processes occupying port 8000.

```sh
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 120
docker compose ps
```

Open [SpendWise](http://localhost:8000) and register an account. [RabbitMQ management](http://localhost:15672) uses the broker credentials from `.env`. Business service ports are internal to Docker. The Gateway serves the frontend and forwards only public API routes.

```sh
docker compose logs --tail 30
docker compose stop
docker compose up -d --wait --wait-timeout 120
```

Each business service has its own named database volume; RabbitMQ has a fifth volume. Ordinary `docker compose down` also preserves these volumes. Do not use `down --volumes` when keeping data. Local development database files are separate from Compose data. Changing the broker password in `.env` does not change an account already stored in its volume.

## Tests

For local tests, use Python 3.12 and install the pinned requirements into a virtual environment:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r services/user-service/requirements.txt -r services/transaction-service/requirements.txt -r services/budget-service/requirements.txt -r services/notification-service/requirements.txt -r gateway/requirements.txt
.venv/bin/python -m pytest -q
```

The default run skips the three opt-in system tests. With Compose running, its test verifies the full flow and recreates the project's containers to check persistence. It retains volumes and adds a disposable demo account:

```sh
SPENDWISE_COMPOSE_INTEGRATION=1 .venv/bin/python -m pytest tests/test_compose_integration.py -q
```

Host-based integration tests need Compose stopped, free host ports 8000–8004, and a standalone RabbitMQ broker on 5672/15672. They read its credentials from a private root `.env.rabbitmq` containing `RABBITMQ_DEFAULT_USER` and `RABBITMQ_DEFAULT_PASS`. Use that broker's actual credentials, which may differ from Compose's.

```sh
SPENDWISE_RABBITMQ_INTEGRATION=1 SPENDWISE_GATEWAY_INTEGRATION=1 .venv/bin/python -m pytest -q
```

Previous full-suite verification passed 180 tests, including RabbitMQ and Gateway integration. A separate Compose persistence test also passed, and all six containers became healthy.

After the latest source changes, 102 targeted Python tests, one live Gateway integration test, and 12 JavaScript equivalence checks passed. JavaScript syntax validation also passed. The full suite and Compose persistence test were not rerun after those changes.

## Limitations

- Budget updates are asynchronous. The browser briefly polls after transaction changes; prolonged delays may require Refresh.
- A database commit and RabbitMQ publication are separate. A failed transaction publish returns `503` with `detail.committed: true`; inspect saved data before retrying. A crash can lose an event because there is no outbox.
- This local project uses SQLite, one process per service, no pagination, and 60-minute access tokens without refresh tokens. Volume persistence is not a backup. More details are in [Design Decisions](docs/06-design-decisions.md).

## Components

- Browser client (HTML/CSS/JavaScript)
- API Gateway (FastAPI; not counted among the four services)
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
