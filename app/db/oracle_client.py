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


def get_columns(table_name: str) -> list[dict]:
    """Verilen tablonun kolon adi/tipi/uzunluk/nullable bilgisini USER_TAB_COLUMNS uzerinden okur (read-only, metadata sorgusu)."""
    rows = fetch_all(
        """
        SELECT column_name, data_type, data_length, data_precision, data_scale, nullable
        FROM user_tab_columns
        WHERE table_name = :table_name
        ORDER BY column_id
        """,
        {"table_name": table_name.upper()},
    )
    if not rows:
        raise ValueError(f"Tablo bulunamadi veya kolon bilgisi okunamadi: {table_name}")
    return rows


def bulk_insert(table_name: str, columns: list[str], rows: list[tuple], batch_size: int = 1000) -> int:
    """Verilen tabloya toplu (executemany) insert yapar. READ_ONLY=true iken calismaz."""
    if settings.read_only:
        raise ReadOnlyViolation(
            "Bu uygulama read-only modda calisiyor (.env -> READ_ONLY=true). Yazma islemi icin READ_ONLY=false yapin."
        )
    if not rows:
        return 0

    placeholders = ", ".join(f":{i + 1}" for i in range(len(columns)))
    column_list = ", ".join(columns)
    insert_sql = f"INSERT INTO {table_name} ({column_list}) VALUES ({placeholders})"

    inserted = 0
    with get_connection() as conn:
        cursor = conn.cursor()
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            cursor.executemany(insert_sql, batch)
            inserted += len(batch)
        conn.commit()
    return inserted
