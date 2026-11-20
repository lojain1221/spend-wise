# 05 — API Design

## API Overview

The web client accesses SpendWise services through the API Gateway.

Gateway serves `/`, `/style.css`, and `/app.js`. All applications have `GET /health`, returning `{"status":"ok"}`; Gateway's health route checks its own process. Service health routes are internal to Compose. Public endpoints below require `Authorization: Bearer <token>` except registration and login. Bodies and responses use JSON unless the response is `204`.

## API Endpoints

| Method | Path | Service | Purpose |
| --- | --- | --- | --- |
| POST | `/auth/register` | User Service | Create a new account |
| POST | `/auth/login` | User Service | Log in to an account |
| GET | `/users/me` | User Service | Get user profile |
| GET | `/transactions` | Transaction Service | View transactions |
| POST | `/transactions` | Transaction Service | Add income or expense |
| PUT | `/transactions/{id}` | Transaction Service | Update a transaction |
| DELETE | `/transactions/{id}` | Transaction Service | Delete a transaction |
| GET | `/categories` | Transaction Service | View categories |
| POST | `/categories` | Transaction Service | Create a category |
| GET | `/budgets` | Budget Service | View monthly budgets |
| POST | `/budgets` | Budget Service | Create a monthly budget |
| GET | `/notifications` | Notification Service | View notifications |
| PATCH | `/notifications/{id}/read` | Notification Service | Mark a notification as read |

## Request and Response Contracts

| Endpoint | Input | Success response |
| --- | --- | --- |
| `POST /auth/register` | `email`, `password` (at least 8 characters), nonempty `display_name` | `201`: `id`, `email`, `display_name`, `created_at` |
| `POST /auth/login` | `email`, `password` | `200`: `access_token`, `token_type: "bearer"` |
| `GET /users/me` | Bearer token | `200`: same public profile fields as registration |
| `POST /categories` | Nonempty `name` | `201`: `id`, `user_id`, `name` |
| `GET /categories` | No body | `200`: owned category array |
| `POST /transactions` | `category_id` (UUID), `type` (`income` or `expense`), positive integer `amount_cents`, timezone-aware `occurred_at`, optional nullable `note` | `201`: supplied fields plus `id`, `user_id`; timestamp normalized to UTC |
| `GET /transactions` | No body | `200`: owned transactions, newest occurrence first |
| `PUT /transactions/{id}` | Same required fields as creation; full replacement | `200`: updated transaction |
| `DELETE /transactions/{id}` | No body | `204`: empty body |
| `POST /budgets` | `category_id` (UUID), valid `month` (`YYYY-MM`, years 0001–9999), positive integer `limit_cents` | `201`: `id`, `user_id`, `category_id`, `month`, `limit_cents`, `spent_cents` |
| `GET /budgets` | Optional `month` query filter | `200`: owned budget array |
| `GET /notifications` | No body | `200`: newest first; `id`, `event_id`, `user_id`, `budget_id`, `kind`, `message`, `created_at`, nullable `read_at` |
| `PATCH /notifications/{id}/read` | No body | `200`: notification with its original or newly assigned read timestamp |

Clients do not supply ownership through `user_id` in public mutation bodies; services use the token subject. A transaction must reference an owned category. New budgets verify category ownership and include existing expenses. There is no pagination, transaction filter API, category editing/deletion, or budget editing/deletion. The browser filters the retrieved transactions by UTC month.

Common errors are `422` for invalid input, `401` for invalid credentials, `404` for missing or foreign resources, `409` for duplicate emails/categories/budgets, and `503` for unavailable downstream services. A transaction's post-commit publish failure returns `503` with `detail.committed: true`, `transaction_id`, and `event_id`; refresh stored data before considering another mutation.

## Internal REST Endpoints

These are called directly between services, never forwarded by Gateway. Both require `X-Internal-Service-Secret` matching the configured shared secret.

| Method and path | Input | Response |
| --- | --- | --- |
| `GET /internal/users/{user_id}` | User ID path value | `200`: `{"id":"<user ID>"}`; `404` if absent |
| `GET /internal/expenses/total` | Query `user_id`, `category_id` (UUIDs), and valid `month` | `200`: `{"total_cents":1234}`; excludes income and verifies category ownership; `404` for a missing/foreign category |

Missing or incorrect internal authentication returns `401`. Gateway returns `404` for internal paths.

## WebSocket Endpoint

| Protocol | Endpoint | Service | Purpose |
| --- | --- | --- | --- |
| WebSocket | `/ws/notifications` | Notification Service | Deliver real-time budget alerts |

## Authentication and Security

- Registration and login are handled by the User Service.
- Passwords use Argon2 hashes. JWT access tokens use HS256, a user ID subject, and a 60-minute expiry. Secrets come from environment variables; there are no refresh tokens.
- Access tokens are required for protected endpoints.
- Users can access only their own transactions, budgets, and notifications.
- WebSocket's first message must be `{"token":"<JWT>"}` within ten seconds. Authentication is checked before registration for delivery; success returns `{"type":"authenticated"}`, rejection closes with `1008`.
- Alerts contain `{"type":"notification","notification":{...}}`, using the same notification fields as REST. The Gateway relays both directions. Missed alerts remain available through `GET /notifications`.
- The browser stores its access token in `sessionStorage`, sends Bearer headers, and closes its socket and clears local data on logout or expiry. Logout does not revoke an already issued token; WebSocket server authentication occurs at connection setup.
