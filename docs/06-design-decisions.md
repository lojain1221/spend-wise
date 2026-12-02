# 06 — Design Decisions

## Project Choice

SpendWise was chosen because managing personal expenses involves several connected functions, including transactions, budgets, and notifications.

## Microservice Architecture

Four microservices separate responsibilities and can be developed and tested independently. The API Gateway provides one entry point for the browser.

## Technology Choices

### Backend — FastAPI

FastAPI supports the project's REST and WebSocket endpoints in Python 3.12 with straightforward route handlers.

### Frontend — HTML, CSS, and JavaScript

These technologies were selected to build a browser-based interface without requiring a frontend framework.

### Database — SQLite

SQLite is lightweight and easy to configure for this local project. Each service owns a separate database and Docker volume, accessed through SQLAlchemy 2.x. Tables are created at startup without migrations. Blocking database and HTTP work runs in worker threads to keep event processing responsive.

### Money, Time, and Authentication

EUR amounts use integer cents to avoid rounding errors. The browser uses BigInt to convert input safely; timestamps and monthly boundaries use UTC.

Argon2 hashes passwords. HS256 JWTs carry the user ID in `sub` so services can authenticate users without sharing the User database. Tokens expire after 60 minutes, with no refresh tokens or server-side revocation on logout. Secrets come from environment variables; internal REST calls require a shared secret and are excluded from Gateway's public routes.

## Communication Decisions

### REST

REST provides immediate responses for browser actions and internal user and expense lookups. Gateway declares allowed public routes with FastAPI decorators and forwards them using HTTPX. Authentication and business validation stay in the owning services.

### RabbitMQ

RabbitMQ separates transaction saving from later budget and notification processing. Transaction publishes after committing and waits for broker confirmation. Budget retrieves authoritative expense totals, avoiding double counting when a new budget already includes queued expenses.

Processed event IDs protect Budget from duplicate processing; deterministic alert IDs and Notification's unique event ID prevent duplicate notifications. A change crossing both thresholds produces only 100%; falling below a threshold allows another alert on a later crossing.

Budget confirms alert publication before committing its spending and processed-event marker. Publication failure rolls back both for retry.

### WebSocket

WebSockets deliver alerts without a page reload. Notification stores each alert before delivery and authenticates the first message using JWT. Its in-memory mapping supports multiple sockets per user, with per-connection locks serializing sends. Gateway relays traffic in both directions and cleans up on closure.

The browser reconnects and retrieves missed alerts through REST. Bounded budget refreshes account for asynchronous updates.

### Local Docker Setup

Compose runs the four services, Gateway with the browser files, and RabbitMQ 4.4.1. Internal calls use service DNS names and environment configuration from `.env`; `.env.example` contains placeholders. Only Gateway and RabbitMQ management are published on localhost. Health checks order startup, and five volumes retain data across down/up. Commands are in the README.

## Design Trade-offs

- Four services and a broker require more configuration; asynchronous processing can delay budget updates.
- SQLite suits local use but limits concurrent writes. Each service runs one process and accesses only its own database.
- Database commits and broker publication are not atomic. Without an outbox, a committed transaction can lose its event. Known post-commit failures are reported; inspect saved data before retrying.
- An alert can arrive before Budget commits. Retries reuse its ID, while reconciliation can collapse intermediate threshold crossings during rapid changes.
- Notifications and processed-event records persist across restarts; live sockets must reconnect.
- APIs have no pagination. Browser amounts must fit JavaScript's exact integer range, and new dates use UTC midnight. Prolonged event delays may require manual Refresh.
- Health checks establish liveness and startup order, not continuous system readiness. Volumes are not backups. Direct dependencies are pinned, but Python image patches and indirect dependencies may change on fresh builds.
