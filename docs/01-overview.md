# 01 — Overview

## What is SpendWise?

SpendWise is a web application for tracking income and expenses, managing monthly budgets, and receiving real-time spending notifications.

## How It Works

1. The user creates an account or signs in.
2. The user creates categories and sets monthly budgets, such as €200 for groceries. Existing expenses for that category and month are included.
3. When adding an income or expense, the user selects a category and enters the amount.
4. The transaction is saved and an event is published. Budget Service then retrieves the current expense total and updates its budget asynchronously.
5. Crossing 80% or 100% produces a stored notification and a real-time alert when the user is connected.
6. The dashboard displays income, expenses, balance, recent transactions, and budget progress for the selected UTC month. Notification history covers all months.

## Main Features

- User registration and login
- Add, view, update, and delete transactions
- Organize income and expenses into categories
- Create and view monthly budgets
- Track spending against budget limits
- Receive real-time budget notifications
- View transactions and budget summaries on a dashboard

The application supports EUR only, stores money as integer cents, and uses UTC. Categories can be created and listed; there are no category edit or delete routes. Users can mark notifications as read and retrieve missed alerts after reconnecting. Docker Compose starts the complete local application; see the root README for commands.
