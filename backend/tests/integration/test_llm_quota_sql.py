"""SQL: db/llm_usage_migration.sql on a THROWAWAY PostgreSQL — the quota counter is atomic under
concurrency, per user, per group, per day, and only the service role may call it.

Skipped unless LLM_QUOTA_TEST_DATABASE_URL points at a scratch server you can create databases on
(never Supabase), e.g.

    LLM_QUOTA_TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres pytest tests/integration/test_llm_quota_sql.py
"""
import os
import threading
import uuid
from urllib.parse import urlparse, urlunparse

import pytest

URL = os.environ.get("LLM_QUOTA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set LLM_QUOTA_TEST_DATABASE_URL to a scratch Postgres")

MIGRATION = os.path.join(os.path.dirname(__file__), "..", "..", "db", "llm_usage_migration.sql")
DB = "llm_quota_test"

PRELUDE = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname = 'anon')          then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role')  then create role service_role nologin; end if;
end $$;
grant usage on schema public to anon, authenticated, service_role;
"""


@pytest.fixture(scope="module")
def dsn():
    assert "supabase" not in URL.lower(), "refusing to create/drop databases on Supabase"
    import psycopg2
    admin = psycopg2.connect(URL)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
        cur.execute(f"create database {DB}")
    test_dsn = urlunparse(urlparse(URL)._replace(path=f"/{DB}"))
    conn = psycopg2.connect(test_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(PRELUDE)
        sql = open(MIGRATION).read()
        cur.execute(sql)
        cur.execute(sql)                                    # idempotent: applying twice is fine
    conn.close()
    yield test_dsn
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
    admin.close()


def consume(dsn, user, group="drafts", day="2026-12-02", limit=3):
    import psycopg2
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("select allowed, used from public.consume_llm_quota(%s, %s, %s, %s)", (user, group, day, limit))
            return cur.fetchone()
    finally:
        conn.close()


def test_counts_up_to_the_limit_then_refuses(dsn):
    u = str(uuid.uuid4())
    assert [consume(dsn, u) for _ in range(4)] == [(True, 1), (True, 2), (True, 3), (False, 3)]


def test_per_user_group_and_day(dsn):
    u1, u2 = str(uuid.uuid4()), str(uuid.uuid4())
    assert consume(dsn, u1, limit=1) == (True, 1)
    assert consume(dsn, u1, limit=1) == (False, 1)
    assert consume(dsn, u2, limit=1) == (True, 1)                       # another user
    assert consume(dsn, u1, group="analysis", limit=1) == (True, 1)     # another group
    assert consume(dsn, u1, day="2026-12-03", limit=1) == (True, 1)     # the next UTC day


def test_zero_limit_refuses_without_writing(dsn):
    u = str(uuid.uuid4())
    assert consume(dsn, u, limit=0) == (False, 0)
    assert consume(dsn, u, limit=1) == (True, 1)


def test_parallel_requests_cannot_bypass_the_limit(dsn):
    u, limit, workers = str(uuid.uuid4()), 5, 40
    barrier = threading.Barrier(workers)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        r = consume(dsn, u, limit=limit)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for allowed, _ in results if allowed) == limit
    assert sorted(used for allowed, used in results if allowed) == list(range(1, limit + 1))
    assert consume(dsn, u, limit=limit) == (False, limit)


def test_only_service_role_may_execute(dsn):
    import psycopg2
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("set role authenticated")
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cur.execute("select * from public.consume_llm_quota(%s, 'drafts', '2026-12-02', 3)", (str(uuid.uuid4()),))
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("set role service_role")
            cur.execute("select allowed from public.consume_llm_quota(%s, 'drafts', '2026-12-02', 3)", (str(uuid.uuid4()),))
            assert cur.fetchone() == (True,)
    finally:
        conn.close()
