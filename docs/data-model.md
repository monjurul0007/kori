# Data model

The core schema from M1-05, plus budgets from M2-01. Models live in
`apps/api/src/kori/<feature>/models.py`. The core migration is
`apps/api/migrations/versions/0002_core_data_model.py`, and budgets are `0003_budgets.py`. Money and
date rules come from [ADR-0004](adr/0004-money-and-dates.md).

```mermaid
erDiagram
    users ||--o{ sessions : has
    users ||--o{ categories : owns
    users ||--o{ payment_methods : owns
    users ||--o{ transactions : owns
    users ||--o{ tags : owns
    users ||--o{ budgets : owns
    categories |o--o{ budgets : "budgeted"
    transactions ||--|{ transaction_lines : "split into"
    categories ||--o{ transaction_lines : classifies
    payment_methods |o--o{ transactions : "paid with"
    transactions ||--o{ transaction_tags : has
    tags ||--o{ transaction_tags : labels

    users {
        uuid id PK
        text email UK "lowercase"
        text password_hash
        text display_name
        text timezone "Asia/Dhaka"
        char3 currency "BDT"
    }
    sessions {
        uuid id PK
        uuid user_id FK
        bytea token_hash UK "SHA-256 of cookie token"
        timestamptz expires_at
        timestamptz revoked_at
    }
    login_attempts {
        bigint id PK
        text email
        timestamptz attempted_at
        bool succeeded
    }
    categories {
        uuid id PK
        uuid user_id FK
        text name
        category_kind kind
        bool is_fallback "one per user and kind"
        timestamptz archived_at
    }
    payment_methods {
        uuid id PK
        uuid user_id FK
        text name
        payment_method_kind kind
        timestamptz archived_at
    }
    transactions {
        uuid id PK
        uuid user_id FK
        transaction_type type
        date occurred_on "local date"
        bigint amount_minor "poisha"
        uuid payment_method_id FK
        uuid recurring_rule_id FK "NULL = not from a rule"
        transaction_source source
    }
    recurring_rules {
        uuid id PK
        uuid user_id FK
        text name
        transaction_type type
        bigint amount_minor "poisha"
        uuid category_id FK
        uuid payment_method_id FK
        recurrence_frequency frequency "weekly, monthly, yearly"
        smallint interval "1 to 12"
        date start_on "the anchor"
        date end_on
        date next_due_on "cursor, NULL = ended"
        timestamptz paused_at
        text last_error
    }
    transaction_lines {
        uuid id PK
        uuid transaction_id FK
        uuid category_id FK
        bigint amount_minor "poisha"
        smallint position
        category_source category_source
        real category_confidence
    }
    budgets {
        uuid id PK
        uuid user_id FK
        uuid category_id FK "NULL = overall limit"
        date effective_from "1st of a month"
        bigint amount_minor "poisha, NULL = cleared"
    }
    tags {
        uuid id PK
        uuid user_id FK
        text name UK "lowercase, per user"
    }
    transaction_tags {
        uuid transaction_id PK
        uuid tag_id PK
    }
```

## Design choices

- **Keys and timestamps.** UUID primary keys (`gen_random_uuid()`), `timestamptz` audit columns,
  and `updated_at` set by SQLAlchemy `onupdate`. Enums are native Postgres ENUM types, so the
  database rejects unknown values.
- **Money is integer poisha** (`amount_minor bigint`, `CHECK > 0`). Direction comes from
  `transactions.type`, never from a sign. Floats are never used.
- **`occurred_on` is a `date`**, the user's local calendar day, so "this month" never shifts with UTC.
- **Splits are lines.** Every transaction has one or more `transaction_lines`; a split is just more
  than one. Categories live on lines only, so there is one code path for split and unsplit.
- **Split integrity is enforced in the database.** A deferred constraint trigger
  (`check_transaction_lines_sum`) runs at commit and requires at least one line and
  `SUM(lines) = transactions.amount_minor`, raising SQLSTATE `23514`. It fires on line
  INSERT/UPDATE/DELETE and on transaction INSERT or `amount_minor` UPDATE, and skips transactions that
  no longer exist. Writers must insert the transaction and its lines in one transaction.
- **AI provenance.** `transactions.source` and `transaction_lines.category_source` /
  `category_confidence` mark values the AI set, per the "AI never writes directly" rule.
  `source = ai` means the AI drafted the transaction and the user confirmed it (clients send
  `origin = ai`; they can never set `recurring`, `import` or `seed`). A line the user left to
  "Let Kori choose" is saved on the fallback category with `category_source = default`; those lines
  are the only ones the background categorizer (M3-09, M7) may change. Any edit makes every line
  `category_source = user`.
- **Fallback categories (M3-08).** `categories.is_fallback` marks the one category per user and
  kind ("Other", "Other Income") that uncategorized lines land on. A partial unique index enforces
  one per user and kind, it can be renamed but not archived, and migration `0006` flags existing
  ones (or creates them).
- **Archiving, not deleting, categories and payment methods.** Names are unique per user among active
  rows only (partial unique index on `lower(name)`), so an archived name can be reused.
- **`ON DELETE` rules.** User-owned tables cascade from `users`. `transaction_lines` and
  `transaction_tags` cascade from their transaction. `lines.category_id` and
  `transactions.payment_method_id` are `RESTRICT` so history is never silently orphaned.
- **Sessions store only a SHA-256 hash** of the cookie token. `login_attempts` has no `user_id`
  because attempts can name an unknown email; it supports throttling.
- **Search and pagination indexes.** `(user_id, occurred_on DESC, created_at DESC, id DESC)` serves
  keyset pagination; `gin_trgm_ops` indexes on `merchant` and `note` serve fuzzy search.
- **Budgets carry forward.** A `budgets` row says "from this month on, this category's budget is X".
  The budget in effect for a month is the latest row on or before its 1st; a NULL `amount_minor` means
  cleared, so history is never deleted. `category_id IS NULL` is the overall limit, and the unique
  constraint is `NULLS NOT DISTINCT` so that slot also has one row per month. `effective_from` is
  checked to be the 1st of a month. See [ADR-0007](adr/0007-budgets.md).
- **Recurring rules.** A `recurring_rules` row is a template: what to add (name, type, amount,
  category, payment method, merchant, note) and when (`frequency` weekly, monthly or yearly, every
  `interval` units, anchored on `start_on`, optionally until `end_on`). Every occurrence is computed
  from the anchor, never from the previous one, so a monthly rule on the 31st falls on Apr 30 and
  returns to May 31, and a yearly rule on Feb 29 falls on Feb 28 in non-leap years.
  `next_due_on` is the materializer's cursor (M2-09): the next occurrence not yet created, NULL once
  the rule has ended. Creating a rule never backfills past dates, and resuming a paused rule skips
  what was missed. A partial index on `next_due_on WHERE paused_at IS NULL AND next_due_on IS NOT NULL`
  serves the scan. `transactions.recurring_rule_id` (`ON DELETE SET NULL`) links a transaction to its
  rule, and `UNIQUE (recurring_rule_id, occurred_on)` stops one rule creating the same date twice;
  manual transactions have a NULL rule and are unaffected, since NULLs are distinct.

## Known consequences and open questions

- **Deleting a user.** `RESTRICT` is checked immediately, so `DELETE FROM users` fails while the user
  still has transactions (the cascade reaches `categories` before the lines are gone). Account deletion
  must delete the user's transactions first. Switching those two foreign keys to `NO ACTION` would
  allow a single cascading delete while still rejecting deletes of in-use categories. Owner to decide.
- **Cross-user references.** The service layer (M1-08) checks that the category, payment method and
  tags belong to the transaction's user. Composite `(user_id, id)` foreign keys would make this a
  database guarantee, at the cost of extra unique indexes and wider keys. Left open for review.
