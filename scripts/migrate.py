import os
from pathlib import Path
from dotenv import load_dotenv
import psycopg2

BASE_DIR = Path(__file__).resolve().parent.parent
MIGRATION_FILE = BASE_DIR / "migrations" / "001_gmaps_reviews_rls.sql"


def main():
    load_dotenv(BASE_DIR / ".env")
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        raise SystemExit("DATABASE_URL belum diset di .env atau environment.")

    # psycopg2 expects postgresql:// instead of postgresql+psycopg2://
    pg_dsn = database_url.replace("postgresql+psycopg2://", "postgresql://", 1)
    sql = MIGRATION_FILE.read_text(encoding="utf-8")

    with psycopg2.connect(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    print(f"[OK] Migrasi {MIGRATION_FILE.name} berhasil dijalankan.")


if __name__ == "__main__":
    main()
