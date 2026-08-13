from contextlib import contextmanager

import oracledb

from app.config import settings


class ReadOnlyViolation(Exception):
    pass


@contextmanager
def get_connection():
    """Read-only Oracle/Canias baglantisi acar. Baglanti bilgileri app/config.py -> Settings uzerinden .env'den okunur."""
    connection = oracledb.connect(
        user=settings.oracle_user,
        password=settings.oracle_password,
        dsn=settings.oracle_dsn,
    )
    try:
        yield connection
    finally:
        connection.close()


def fetch_all(query: str, params: dict | None = None) -> list[dict]:
    """Sadece SELECT sorgularina izin veren read-only fetch fonksiyonu."""
    if settings.read_only and not query.strip().upper().startswith("SELECT"):
        raise ReadOnlyViolation("Bu uygulama read-only modda calisiyor, sadece SELECT sorgularina izin verilir.")

    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(query, params or {})
        columns = [col[0] for col in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]
