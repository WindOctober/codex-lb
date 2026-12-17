# Reset-credit selection

The dashboard lists available credits in expiry order with missing deadlines last.
An explicit consume request without a deadline selects the first entry in that order.
A caller can send `expectedExpiresAt` to protect a specific credit against changes
between reading the list and confirming consumption. Timestamps are compared in UTC.

For example, if a credit due at 10:00 disappears while a second one due at 14:00
remains, a request targeting 10:00 returns `no_credit` and can still report one
available credit. Retry the same operation with its original idempotency key.
Keep account identifiers, credit IDs and one-off schedules in local records.
