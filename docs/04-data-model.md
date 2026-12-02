# 04 — Data Model

## Database Structure

Each SpendWise microservice has its own database and manages its own data.

## Entities

| Service | Entity | Main Fields |
| --- | --- | --- |
| User Service | User | id, email, password_hash, display_name, created_at |
| Transaction Service | Transaction | id, user_id, category_id, type, amount_cents, occurred_at, note |
| Transaction Service | Category | id, user_id, name |
| Budget Service | Budget | id, user_id, category_id, month, limit_cents, spent_cents |
| Budget Service | ProcessedEvent | event_id, processed_at |
| Notification Service | Notification | id, event_id, user_id, budget_id, kind, message, created_at, read_at |

## Entity Relationship Diagram

The diagram shows the main entities and their logical relationships.

```mermaid
erDiagram
    USER {
        uuid id PK
        string email
        string password_hash
        string display_name
        datetime created_at
    }

    CATEGORY {
        uuid id PK
        uuid user_id
        string name
    }

    TRANSACTION {
        uuid id PK
        uuid user_id
        uuid category_id
        string type
        int amount_cents
        datetime occurred_at
        string note
    }

    BUDGET {
        uuid id PK
        uuid user_id
        uuid category_id
        string month
        int limit_cents
        int spent_cents
    }

    PROCESSED_EVENT {
        uuid event_id PK
        datetime processed_at
    }

    NOTIFICATION {
        uuid id PK
        uuid event_id UK
        uuid user_id
        uuid budget_id
        string kind
        string message
        datetime created_at
        datetime read_at
    }

    USER ||--o{ CATEGORY : creates
    USER ||--o{ TRANSACTION : records
    USER ||--o{ BUDGET : sets
    USER ||--o{ NOTIFICATION : receives
    CATEGORY ||--o{ TRANSACTION : classifies
    CATEGORY ||--o{ BUDGET : assigned_to
    BUDGET ||--o{ NOTIFICATION : generates
```

## Data Storage Rules

- Each service manages its own database.
- IDs are UUIDs stored as strings. Timestamps are UTC; budget months use `YYYY-MM`. Tables are created at startup without migration tools.
- Relationships between entities in different services are logical references, not database foreign keys.
- Monetary amounts are stored as integer cents, and EUR is the only supported currency.
- Transaction amounts are positive. The `type` field identifies income or expense.
- Budget spending starts with existing monthly expenses and is reconciled against Transaction Service when transaction events arrive.
- The `ProcessedEvent` entity stores event IDs to prevent duplicate processing.
- Notifications are stored so users can view them later.

## Data Constraints

- User email addresses must be unique.
- Emails are normalized to lowercase. Passwords are stored as Argon2 hashes and never returned.
- Each category belongs to one user.
- Category names are trimmed and nonempty, and preserve their original spelling. SQLite `NOCASE` prevents duplicate names for the same user that differ only by ASCII letter case.
- Each transaction must have a valid type (`income` or `expense`) and an amount greater than zero.
- Each budget is associated with one user, one category, and one month.
- A user can have only one budget per category per month.
- Budget limits must be greater than zero.
- Amounts and limits must fit SQLite's signed 64-bit integer range. The browser accepts monetary fields only within JavaScript's safe integer range and uses BigInt for exact sums.
- Notification event IDs are unique. Kinds are `budget_warning` and `budget_limit_reached`. `read_at` is nullable and preserves the first read timestamp.
