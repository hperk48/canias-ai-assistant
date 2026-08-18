from contextlib import contextmanager

import oracledb

from app.config import settings


class ReadOnlyViolation(Exception):
    pass


def _output_type_handler(cursor, metadata):
    """CLOB/NCLOB/BLOB kolonlarini fetch aninda (baglanti hala acikken) duz
    str/bytes olarak dondurur. Boylece cursor.fetchall() sonrasi elde edilen
    satirlarda hicbir zaman "canli" bir LOB nesnesi kalmaz; connection/cursor
    kapandiktan sonra ona erismeye calisip DPY-1001 (not connected) almak
    mumkun olmaz - LOB icerigi zaten fetch sirasinda okunmus olur."""
    if metadata.type_code is oracledb.DB_TYPE_CLOB:
        return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
    if metadata.type_code is oracledb.DB_TYPE_NCLOB:
        return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
    if metadata.type_code is oracledb.DB_TYPE_BLOB:
        return cursor.var(oracledb.DB_TYPE_LONG_RAW, arraysize=cursor.arraysize)
    return None


@contextmanager
def get_connection():
    """Read-only Oracle/Canias baglantisi acar. Baglanti bilgileri app/config.py -> Settings uzerinden .env'den okunur."""
    connection = oracledb.connect(
        user=settings.oracle_user,
        password=settings.oracle_password,
        dsn=settings.oracle_dsn,
    )
    connection.outputtypehandler = _output_type_handler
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
    """Verilen tablonun kolon adi/tipi/uzunluk/nullable bilgisini okur (read-only, metadata sorgusu).

    Once USER_TAB_COLUMNS'ta aranir (baglanti kullanicisinin SAHIP OLDUGU tablolar -
    yerel Docker/XE test ortaminda tablolar genelde bu kullaniciya aittir). Sonuc bos
    donerse ALL_TAB_COLUMNS'a dusulur: bu, kullanicinin SELECT yetkisi oldugu TUM
    semalardaki tablolari gosterir, sahiplik sartlamaz - gercek sirket ortaminda
    tablolar baska bir uygulama semasina ait olup bize sadece SELECT/SYNONYM erisimi
    verilmis olabilir. Ayni isimde tablo birden fazla semada bulunursa (nadir), hangi
    semanin kullanildigi terminale uyari olarak yazilir, ilk bulunan sema kullanilir.
    """
    table_name_upper = table_name.upper()

    rows = fetch_all(
        """
        SELECT column_name, data_type, data_length, data_precision, data_scale, nullable
        FROM user_tab_columns
        WHERE table_name = :table_name
        ORDER BY column_id
        """,
        {"table_name": table_name_upper},
    )
    if rows:
        return rows

    all_rows = fetch_all(
        """
        SELECT owner, column_name, data_type, data_length, data_precision, data_scale, nullable
        FROM all_tab_columns
        WHERE table_name = :table_name
        ORDER BY owner, column_id
        """,
        {"table_name": table_name_upper},
    )
    if not all_rows:
        raise ValueError(f"Tablo bulunamadi veya kolon bilgisi okunamadi: {table_name}")

    owners = list(dict.fromkeys(row["OWNER"] for row in all_rows))
    if len(owners) > 1:
        print(
            f"  [uyari] {table_name_upper} birden fazla semada bulundu ({', '.join(owners)}); "
            f"ilk bulunan sema kullaniliyor: {owners[0]}"
        )
    else:
        print(f"  [bilgi] {table_name_upper} USER_TAB_COLUMNS'ta bulunamadi, ALL_TAB_COLUMNS uzerinden okundu (OWNER={owners[0]}).")

    chosen_owner = owners[0]
    return [
        {key: value for key, value in row.items() if key != "OWNER"}
        for row in all_rows
        if row["OWNER"] == chosen_owner
    ]


def resolve_table(table_name: str) -> str:
    """Verilen tablonun SQL sorgularinda kullanilacak referansini dondurur.

    get_columns()'daki ile ayni sebep: gercek sirket ortaminda tablolar baska bir
    uygulama semasina (orn. HAUSTEMP) ait olabilir ve bize bir SYNONYM verilmemis
    olabilir - bu durumda niteliksiz "SELECT ... FROM IASMATBASIC" ORA-00942 verir.

    Once USER_TABLES'ta aranir (bagli kullanicinin kendi semasi VEYA calisan bir
    SYNONYM'i varsa - niteliksiz ad yeterlidir). Bulunamazsa ALL_TABLES'a dusulur
    ve "SEMA.TABLO" seklinde nitelenmis bir referans uretilir. Ayni isimde tablo
    birden fazla semada bulunursa (nadir), ilk bulunan sema kullanilir ve bir
    uyari basilir (get_columns() ile ayni yakinsama)."""
    table_name_upper = table_name.upper()

    rows = fetch_all(
        "SELECT table_name FROM user_tables WHERE table_name = :table_name",
        {"table_name": table_name_upper},
    )
    if rows:
        return table_name_upper

    all_rows = fetch_all(
        "SELECT owner FROM all_tables WHERE table_name = :table_name ORDER BY owner",
        {"table_name": table_name_upper},
    )
    if not all_rows:
        raise ValueError(f"Tablo bulunamadi: {table_name}")

    owners = list(dict.fromkeys(row["OWNER"] for row in all_rows))
    if len(owners) > 1:
        print(
            f"  [uyari] {table_name_upper} birden fazla semada bulundu ({', '.join(owners)}); "
            f"ilk bulunan sema kullaniliyor: {owners[0]}"
        )

    return f"{owners[0]}.{table_name_upper}"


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
