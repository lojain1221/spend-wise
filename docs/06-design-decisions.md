# 06 — Design Decisions

## Project Choice

SpendWise was chosen because managing personal expenses involves several connected functions, including transactions, budgets, and notifications.

These functions provide a practical example of how microservices can work together in one application.

## Microservice Architecture

The application is divided into four microservices to separate different responsibilities.

This structure allows each service to be developed and tested independently.

An API Gateway is used to provide a single entry point for the web client.

## Technology Choices

### Backend — FastAPI

FastAPI was selected because it supports REST APIs and WebSocket communication using Python.

It is also relatively simple to use for developing small web services.

### Frontend — HTML, CSS, and JavaScript

These technologies were selected to build a browser-based interface without requiring a frontend framework.

### Database — SQLite

SQLite was chosen because it is lightweight and easy to configure for development.

Each microservice uses its own database to keep its data independent from other services.

SQLAlchemy 2.x handles database access. Each SQLite file is mounted in its own Docker volume. Startup creates tables; migrations are outside this assignment. Python 3.12 is used locally and in images.

### Money, Time, and Authentication

The only currency is EUR. Integer cents avoid floating-point rounding in stored amounts. All timestamps and monthly budget boundaries use UTC. The browser converts decimal text to cents using BigInt before sending a safe integer to the API.

Passwords use Argon2. HS256 JWT access tokens expire after 60 minutes and carry the user ID in `sub`. There are no refresh tokens. Internal REST calls use a shared environment secret; internal paths are excluded from Gateway's explicit public routes.

## Communication Decisions

### REST

REST is used for operations that require an immediate response, such as creating a transaction or retrieving user information.

### RabbitMQ

RabbitMQ allows services to exchange events without waiting for other services to complete their processing.

This means budget calculations can happen after a transaction has been saved.

Transaction publishes after commit, with publisher confirmation. Budget retrieves authoritative expense totals rather than applying event amounts directly, preventing double counting of expenses already included in a newly created budget. Processed event IDs protect Budget, and deterministic alert IDs plus Notification's unique event ID protect stored notifications. Only the highest crossed threshold is emitted for one change; decreasing below it allows a later crossing.

### WebSocket

WebSocket was selected to display budget notifications immediately without requiring users to refresh the page.

Notification persists before delivery. A JWT is sent in the first message, keeping authentication in Notification Service. Connections are held in a simple in-memory mapping, including multiple sockets per user. REST history recovers missed alerts after reconnecting.

### Local Docker Setup

Compose runs the four services, Gateway with the browser files, and RabbitMQ 4.4.1. Service DNS names replace host-based internal URLs. The root `.env` supplies private configuration; `.env.example` contains empty placeholders. Only Gateway and RabbitMQ management ports are published on localhost. Health checks coordinate startup, and five independent named volumes retain data after ordinary down/up. The root README contains startup and test commands.

## Design Trade-offs

- Using separate microservices requires more configuration than a single application.
- RabbitMQ adds an additional component that needs to be managed.
- Budget totals may not update immediately because events are processed asynchronously.
- Separate databases prevent services from directly accessing each other's data.
- SQLite is suitable for this project's development needs but has limitations for applications with many concurrent users.
- Database commits and broker publication cannot be atomic here. There is no outbox: a transaction can commit without its event being delivered. The API reports known post-commit failures explicitly; clients must inspect saved data before retrying.
- Budget may publish an alert before its database commit. Retries reuse the alert ID, but a visible notification can briefly precede updated spending. Reconciliation can collapse intermediate crossings during rapid changes.
- Notifications and processed event IDs are persistent; live sockets are not. One worker per service is used. Logout clears the client but does not revoke tokens server-side.
- APIs return complete lists without pagination. Browser monetary fields are limited to JavaScript's exact integer range, and new dates have day-level precision at UTC midnight. The frontend may require manual Refresh after prolonged event delays.
- Health checks establish local liveness and startup order, not continuous distributed readiness. Volumes are not backups. Python minor-version image tags and indirect dependencies may change on fresh builds, while direct dependencies remain pinned.


## Keeping the Code Explainable

Gateway declares its public paths with FastAPI decorators on one forwarding function. Budget update events name the old and new payload fields directly. Header filtering, response buffering, and browser budget refresh scheduling use explicit loops rather than dynamic field mapping or nested comprehensions.

Worker threads and the publishing callback remain necessary to keep synchronous database work off the event loop while rolling back event processing on publish failure. Two WebSocket relay tasks, send locks, deterministic event IDs, and bounded recovery checks preserve bidirectional communication, deduplication, and asynchronous updates. Their behavior and API contracts are unchanged.
