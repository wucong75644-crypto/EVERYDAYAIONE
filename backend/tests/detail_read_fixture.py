"""Install the current read model without replacing legacy recovery functions."""
from pathlib import Path

import psycopg
import pytest


@pytest.fixture(scope='module')
def detail_read_schema(delivery_db):
    migrations = Path(__file__).parents[1] / 'migrations'
    with psycopg.connect(delivery_db) as db:
        # These tests exercise 285/286 functions (including their historical retry
        # semantics). Replacing those RPCs with 403 would invalidate their scope.
        db.execute("ALTER TABLE detail_projects ADD COLUMN IF NOT EXISTS title TEXT NOT NULL DEFAULT ''")
        guard = (migrations/'403_detail_execution_guard.sql').read_text()
        db.execute('ALTER TABLE public.ecom_image_plans '+guard[guard.index('ADD COLUMN execution_guard'):].split(';',1)[0])
        start = guard.index('CREATE FUNCTION public.detail_unresolved(')
        db.execute(guard[start:guard.index('$$;', start)+3])
        db.execute((migrations/'404_detail_runtime_summary.sql').read_text())
    return delivery_db
