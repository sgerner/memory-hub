import os
import psycopg2
import pytest
from psycopg2.extras import RealDictCursor

if "POSTGRES_PASSWORD" not in os.environ:
    pytest.skip("requires a live Postgres (POSTGRES_PASSWORD unset)", allow_module_level=True)

try:
    conn = psycopg2.connect(
        dbname=os.getenv("POSTGRES_DB", "agentmemory"),
        user=os.getenv("POSTGRES_USER", "admin"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "memory-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432"))
    )
except psycopg2.OperationalError as exc:
    pytest.skip(f"requires a live Postgres: {exc}", allow_module_level=True)
conn.autocommit = True

cur = conn.cursor()

# Get a category that exists and has rows
cur.execute("SELECT table_name FROM information_schema.tables WHERE table_name = 'memory_emails'")
tables = cur.fetchall()

if tables:
    table = tables[0][0]
    print(f"Using table: {table}")

    # Check if cols exist
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s AND column_name='account'", (table,))
    if cur.fetchone():
        try:
            # Drop the index if it exists to test without it
            cur.execute(f"DROP INDEX IF EXISTS {table}_account_message_id_idx")
            print("--- Query without Index ---")
            cur.execute(f"EXPLAIN ANALYZE SELECT id FROM {table} WHERE account = 'test@example.com' AND message_id = '<12345@example.com>' ORDER BY id DESC LIMIT 1")
            for row in cur.fetchall():
                print(row[0])
            
            # Create index
            print("Creating index...")
            cur.execute(f"CREATE INDEX {table}_account_message_id_idx ON {table} (account, message_id)")
            
            print("--- Query with Index ---")
            cur.execute(f"EXPLAIN ANALYZE SELECT id FROM {table} WHERE account = 'test@example.com' AND message_id = '<12345@example.com>' ORDER BY id DESC LIMIT 1")
            for row in cur.fetchall():
                print(row[0])
        except Exception as e:
            print(f"Error: {e}")
else:
    print("Table memory_emails not found.")

cur.close()
conn.close()
