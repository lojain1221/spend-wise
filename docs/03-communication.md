# 03 — Communication

## Communication Styles

SpendWise uses three communication methods:

- **REST:** Handles public requests through the Gateway, Transaction-to-User validation, and Budget-to-Transaction expense lookups. Internal routes require a shared secret and are not forwarded by Gateway.
- **RabbitMQ:** Transfers transaction and budget events between microservices asynchronously.
- **WebSocket:** Delivers real-time budget notifications to the web client through the API Gateway.

## Add Expense Sequence

The diagram shows how an expense is saved, processed by the Budget Service, and may trigger a notification.

```mermaid
sequenceDiagram
    actor Person as User
    participant Web as Web Client
    participant GW as API Gateway
    participant TX as Transaction Service
    participant US as User Service
    participant MQ as RabbitMQ
    participant BU as Budget Service
    participant NO as Notification Service

    Person->>Web: Enter €30 grocery expense
    Web->>GW: POST /transactions
    GW->>TX: Forward request
    TX->>US: Validate user
    US-->>TX: User validated
    TX->>TX: Save expense
    TX->>MQ: Publish TransactionCreated and await confirmation
    TX-->>GW: Transaction saved
    GW-->>Web: Confirm transaction
    MQ-->>BU: Deliver TransactionCreated
    BU->>TX: Retrieve authoritative monthly expense total
    TX-->>BU: Total in cents
    BU->>BU: Reconcile stored spending and check thresholds

    opt Budget threshold crossed
        BU->>MQ: Publish BudgetThresholdReached
        MQ-->>NO: Deliver event
        NO->>NO: Save notification
        NO-->>GW: WebSocket message
        GW-->>Web: Forward notification
        Web-->>Person: Display budget alert
    end
```

## Events

RabbitMQ is used to exchange the following events:

| Event | Publisher | Consumer | Purpose |
| --- | --- | --- | --- |
| TransactionCreated | Transaction Service | Budget Service | Reconcile the affected expense budget |
| TransactionUpdated | Transaction Service | Budget Service | Reconcile old/new category and month combinations |
| TransactionDeleted | Transaction Service | Budget Service | Reconcile spending after deletion |
| BudgetThresholdReached | Budget Service | Notification Service | Create a budget notification |

Income transactions do not increase expense-based budget totals.

One durable topic exchange, `spendwise.events`, routes `transaction.created`, `transaction.updated`, and `transaction.deleted` to the durable `spendwise.budget` queue through `transaction.*`. The durable `spendwise.notification` queue binds to `budget.threshold_reached`. Messages are persistent and publishers await broker confirmation. Names and the broker URL can be set through environment variables.

Reconciliation reads Transaction Service's current total instead of adding the event amount. This avoids counting expenses twice when a budget already included events still waiting in the queue. Several rapid changes can be combined into one observed total. Consumer execution may overlap the HTTP response in the diagram.

## Event Data

Each event includes an `event_id` to identify the message.

### TransactionCreated

- event_id
- transaction_id
- user_id
- category_id
- type
- amount_cents
- occurred_at

### TransactionUpdated

- event_id
- transaction_id
- user_id
- old_category_id
- new_category_id
- old_type
- new_type
- old_amount_cents
- new_amount_cents
- old_occurred_at
- new_occurred_at

### TransactionDeleted

- event_id
- transaction_id
- user_id
- category_id
- type
- amount_cents
- occurred_at

### BudgetThresholdReached

- event_id
- budget_id
- user_id
- month
- threshold
- spent_cents
- limit_cents

All monetary values are stored in integer cents, and the application uses EUR.

## Error Handling

- REST requests return an appropriate response when an operation fails.
- RabbitMQ messages are acknowledged after successful processing. Malformed or unsupported events are rejected without requeue; temporary failures retry with requeue after a two-second delay.
- Budget records processed event IDs. Notification's unique `event_id` prevents duplicate stored alerts. Alert IDs are deterministically derived from the transaction event, budget, and threshold.
- If the WebSocket connection is lost, the client can reconnect and retrieve saved notifications through REST.
- Budget totals may take a short time to update because transaction events are processed asynchronously.
- Transaction publication follows its database commit. Failure returns `503` with `detail.committed: true`, transaction ID, and event ID; clients must not blindly retry. A crash between commit and publish can lose an event.
- Budget publishes alerts before committing its spending and processed-event marker. Publication failure rolls back processing for retry. A confirmed alert followed by a failed commit can be redelivered with the same ID; Notification deduplicates it. An alert can arrive before Budget's commit.
- Notification commits its record before attempting WebSocket delivery. Delivery failure does not remove stored history.

## Budget Thresholds

SpendWise generates notifications when spending reaches the following thresholds:

| Threshold | Notification |
| --- | --- |
| 80% | Warning that the budget is almost reached |
| 100% | Alert that the budget limit has been reached or exceeded |

Notifications are generated when spending crosses a threshold, rather than for every transaction while spending remains above it.

If one change crosses both thresholds, only 100% is reported. Falling below a threshold allows another alert when it is crossed again. Creating a budget initializes spending but does not itself publish an alert.

WebSocket clients send `{"token":"<access token>"}` as their first message within ten seconds. A valid token receives `{"type":"authenticated"}`; invalid or missing authentication closes with code `1008`. Alerts use `{"type":"notification","notification":{...}}`. Multiple connections per user are supported. The browser retries after three seconds and retrieves missed notifications through REST after authenticating.
