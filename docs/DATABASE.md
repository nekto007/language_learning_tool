# Database

## Introduction

The primary database for this project is **PostgreSQL**. All production and staging deployments are expected to run on PostgreSQL, and the schema, indexing strategy, and migrations are designed around PostgreSQL behavior.

**SQLite is supported only for local development convenience and limited migration/utility scripts.** It should not be treated as the main application datastore for deployed environments.

## Supported Database Engines

- **PostgreSQL (primary):**
  - Required for production deployments.
  - Recommended for local development when you want production-like behavior.
- **SQLite (secondary / limited use):**
  - Acceptable for quick local setup.
  - May be used by one-off migration scripts and local tooling.
  - Not recommended as the primary storage backend.

## Environment Configuration

Use `DATABASE_URL` to configure the database connection:

```bash
# PostgreSQL (primary)
DATABASE_URL=postgresql://user:password@localhost:5432/language_learning

# SQLite (development only)
DATABASE_URL=sqlite:///instance/words.db
```

## Schema Management

**Alembic is the single supported way to create and update the database schema in production.**

Compose runs `flask prepare-release` in the one-shot `release` service. When
running Flask or Gunicorn directly, run the same command with the runtime's
database configuration before starting the process.

For first provisioning, restore a reviewed, initialized PostgreSQL schema
baseline together with its matching `alembic_version` rows. The currently
verified baseline is `20261204_dispute_reprocess`. The historical migration
graph fails on a database with no application tables because
`create_grammar_lab_tables` references `users` before it exists. An image or
empty PostgreSQL volume alone is insufficient for first provisioning. Keep
the schema and its revision record together during restore.

```bash
flask prepare-release

# Create admin user:
python create_admin.py
```

Preparation applies all Alembic heads and runs the existing idempotent seeders.
It holds a PostgreSQL session advisory lock from before migrations until both
seeders finish. Parallel preparation commands for the same database wait for
the lock. Run standalone `flask db upgrade heads` and `flask seed` only during
coordinated maintenance, outside a concurrent preparation. If preparation
fails, check `docker compose logs release`, correct the cause and retry.
Successful steps may already be committed and need no manual rollback to retry.

Legacy functions `init_db()` and `create_module_tables()` are deprecated no-ops kept only for backward compatibility. They will be removed in a future release.

In test mode (`TESTING=True`), the app factory calls `db.create_all()` directly so tests don't need to run migrations. This is intentional and does not affect production.

## Migration Notes

Alembic migrations should be authored and validated against PostgreSQL first. If a migration script is run against SQLite for local workflows, treat that as best-effort compatibility rather than the source of truth.
