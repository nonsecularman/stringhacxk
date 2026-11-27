"""State storage: Postgres agar DATABASE_URL ho, warna local file."""
import json
import os
from pathlib import Path


class LocalStore:
    def __init__(self, path="accounts.json"):
        self.path = Path(path)

    async def load(self):
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {}

    async def save(self, data):
        self.path.write_text(json.dumps(data, indent=2))


class PgStore:
    def __init__(self, dsn):
        self.dsn = dsn
        self.pool = None

    async def init(self):
        import asyncpg
        self.pool = await asyncpg.create_pool(
            self.dsn, ssl="require", min_size=1, max_size=2, timeout=30
        )
        await self.pool.execute(
            "CREATE TABLE IF NOT EXISTS state (k text primary key, v text)"
        )

    async def load(self):
        row = await self.pool.fetchrow("SELECT v FROM state WHERE k='accounts'")
        return json.loads(row["v"]) if row else {}

    async def save(self, data):
        await self.pool.execute(
            "INSERT INTO state(k,v) VALUES('accounts',$1) "
            "ON CONFLICT (k) DO UPDATE SET v=$1",
            json.dumps(data),
        )


def make_store():
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return PgStore(url.replace("postgres://", "postgresql://", 1))
    return LocalStore()
