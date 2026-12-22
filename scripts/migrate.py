import os
from pathlib import Path
from dotenv import load_dotenv
import psycopg2

BASE_DIR = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = BASE_DIR / "migrations"


def main():
    load_dotenv(BASE_DIR / ".env")
    database_url = os.getenv("DATABASE_URL", "")
    if not database_url:
        raise SystemExit("DATABASE_URL belum diset di .env atau environment.")

    migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not migration_files:
        raise SystemExit("Tidak ada file migrasi .sql di folder migrations/.")

    # psycopg2 expects postgresql:// instead of postgresql+psycopg2://
    pg_dsn = database_url.replace("postgresql+psycopg2://", "postgresql://", 1)

    with psycopg2.connect(pg_dsn) as conn:
        with conn.cursor() as cur:
            for mig_file in migration_files:
                sql = mig_file.read_text(encoding="utf-8")
                cur.execute(sql)
                print(f"[OK] Migrasi {mig_file.name} berhasil dijalankan.")
        conn.commit()


if __name__ == "__main__":
    main()
