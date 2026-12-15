"""Create/verify the configured database and write demo data if empty.

    .venv\\Scripts\\python setup_db.py

Reads backend/.env automatically (see .env.example). Safe to re-run.
"""

from app import config
from app.db import init_db


def main() -> None:
    init_db()
    if config.DB_DRIVER == "mysql":
        target = (
            f"{config.MYSQL_USER}@{config.MYSQL_HOST}:{config.MYSQL_PORT}"
            f"/{config.MYSQL_DATABASE}"
        )
        print(f"MySQL ready: {target}")
    else:
        print(f"SQLite ready: {config.DB_PATH}")
    print("Demo data is seeded only when the database has no assets.")


if __name__ == "__main__":
    main()
