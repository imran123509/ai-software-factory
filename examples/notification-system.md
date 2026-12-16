# Notification management system

Build a notification management system with REST APIs, Kafka, Redis, PostgreSQL, retry
mechanisms and idempotency.

- Clients create a notification with a recipient and a body, and can read it back.
- A request carrying an `Idempotency-Key` that was seen before must not send again.
- Each notification is published to a Kafka topic. A failed publish is retried, at most three
  attempts in total, after which the notification is marked failed.
- The service reports its health and exposes metrics.
