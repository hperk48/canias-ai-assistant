import time
from contextlib import contextmanager

import oracledb

from app.config import settings


class ReadOnlyViolation(Exception):
    pass


# Baglanti/ag kaynakli hatalarda (bkz. _is_connection_error) fetch_all/execute_write
# KAC KEZ yeniden denenecegi - gercek 5M+ calistirmada gozlemlendi: uzun sureli
# (pooled, yeniden kullanilan) bir baglanti, kurumsal ag/firewall tarafindan
# ELDEN CIKARILABILIYOR (WinError 10054/10053, DPY-4011) - sorgunun kendisiyle
# ilgisi yok, sadece o AN elde tutulan baglanti "bayatlamis". Yeniden deneme,
# YENI bir baglanti (havuzdan) alip AYNI sorguyu tekrar calistirir.
_MAX_RETRIES = 2


def _is_connection_error(exc: Exception) -> bool:
    """Baglanti/ag kaynakli mi (yeniden denenebilir) yoksa sorgunun kendisiyle
    ilgili bir hata mi (orn. ORA-00942 tablo yok, ORA-01795 IN-list limiti) -
    ikincisini yeniden denemek anlamsiz/tehlikeli olur (ayni hatayi tekrar
    verir), o yuzden SADECE bilinen baglanti/ag hata kodlarinda yeniden denenir."""
    if isinstance(exc, (ConnectionError, ConnectionResetError, ConnectionAbortedError, OSError)):
        return True
    text = str(exc)
    return any(code in text for code in (
        "DPY-4011", "DPY-4001", "DPY-1001", "DPY-6005",
        "ORA-03113", "ORA-03114", "ORA-03135", "ORA-12571", "ORA-12537", "ORA-25408",
    ))


def _with_connection_retry(fn):
    """fn(conn) seklinde bir cagriyi calistirir; baglanti/ag hatasi alirsa
    (bkz. _is_connection_error) elindeki baglantiyi HAVUZA GERI KOYMADAN
    (drop=True - bozuk baglanti tekrar kullanilmasin) atar, YENI bir
    baglanti alip fn'i EN FAZLA _MAX_RETRIES kez tekrar dener."""
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES + 1):
        pool = _get_pool()
        connection = pool.acquire()
        connection.outputtypehandler = _output_type_handler
        try:
            result = fn(connection)
        except Exception as exc:
            last_exc = exc
            drop = _is_connection_error(exc)
            try:
                connection.close(drop=drop) if drop else connection.close()
            except Exception:
                pass
            if not drop or attempt == _MAX_RETRIES:
                raise
            print(f"  [uyari] Oracle baglantisi kesildi ({exc.__class__.__name__}), yeniden deneniyor ({attempt + 1}/{_MAX_RETRIES})...")
            time.sleep(0.5 * (attempt + 1))
            continue
        else:
            connection.close()
            return result
    raise last_exc  # pragma: no cover - yukaridaki dongu her zaman return/raise eder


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


_pool: oracledb.ConnectionPool | None = None


def _get_pool() -> oracledb.ConnectionPool:
    """Tekil (module-level) bir connection pool - once olusturulur, sonraki
    tum fetch_all/execute_write cagrilari BURADAN bir baglanti odunc alir.

    NEDEN: her fetch_all() cagrisi, oncesinde HER SEFERINDE sifirdan
    oracledb.connect() yapiyordu - yani TEK bir SELECT icin bile TCP + Oracle
    oturum kurulumu (uzak sunucuya, orn. 10.10.50.50) bastan yapiliyordu. Bu,
    quality_analysis.py'nin tam calistirmasinda (9 batch x ~24 sorgu = ~216
    baglanti kurulumu) sorgunun kendisinden COK daha pahaliydi - gercek
    darboguz PAGING/batch mantigi degil, buydu. Pool ile baglanti bir kere
    kurulur, sonraki her .acquire() zaten acik bir baglanti dondurur (veya
    havuz limitine kadar yenisini acar), .close() ise baglantiyi GERCEKTEN
    kapatmaz, havuza GERI birakir (oracledb pool'un standart davranisi)."""
    global _pool
    if _pool is None:
        _pool = oracledb.create_pool(
            user=settings.oracle_user,
            password=settings.oracle_password,
            dsn=settings.oracle_dsn,
            min=1, max=16, increment=2,
            # ping_interval: havuzda >=N saniyedir bos duran bir baglanti
            # odunc verilmeden ONCE hafifce "ping'lenir" - olu/kopmus ise
            # sessizce YENISIYLE degistirilir. max_lifetime_session: bir
            # baglanti (aktif kullanimda olsa BILE) N saniyeyi gecince bir
            # sonraki .close()'da havuzdan atilir - kurumsal ag/firewall'un
            # "TCP baglantisini N dakikadan uzun tutma" politikasina COK
            # uzun omurlu bir pooled baglantiyla yakalanmamak icin proaktif
            # tazeleme (bkz. _with_connection_retry - bu ikisi TAMAMLAYICI:
            # biri onceden onler, digeri onlenemeyeni yakalar).
            ping_interval=30, max_lifetime_session=300,
        )
    return _pool


@contextmanager
def get_connection():
    """Read-only Oracle/Canias baglantisi acar (havuzdan - bkz. _get_pool).
    Baglanti bilgileri app/config.py -> Settings uzerinden .env'den okunur."""
    pool = _get_pool()
    connection = pool.acquire()
    connection.outputtypehandler = _output_type_handler
    try:
        yield connection
    finally:
        connection.close()


def fetch_all(query: str, params: dict | None = None) -> list[dict]:
    """Sadece SELECT sorgularina izin veren read-only fetch fonksiyonu."""
    if settings.read_only and not query.strip().upper().startswith("SELECT"):
        raise ReadOnlyViolation("Bu uygulama read-only modda calisiyor, sadece SELECT sorgularina izin verilir.")

    def _run(conn):
        cursor = conn.cursor()
        # python-oracledb varsayilan arraysize=100 - buyuk sonuc donen
        # sorgularda (orn. 20.000 satirlik bir batch) SADECE SATIRLARI
        # CEKMEK icin bile yuzlerce ekstra round-trip gerekiyordu (20000/100
        # = 200). 2000'e cikarmak bunu ~10x azaltir - ufak sonuclu sorgularda
        # (orn. get_columns) zarari yok, sadece fazladan bellek ayirir.
        cursor.arraysize = 2000
        cursor.execute(query, params or {})
        columns = [col[0] for col in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]

    return _with_connection_retry(_run)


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


def execute_write(sql: str, params: dict) -> int:
    """Tek bir INSERT/UPDATE calistirir, etkilenen satir sayisini doner.

    DIKKAT (kucuk, bilinen risk): fetch_all() ile ayni baglanti-hatasi
    yeniden deneme mekanizmasini kullanir (_with_connection_retry). Eger
    baglanti TAM OLARAK cursor.execute() basarili olduktan SONRA ama
    conn.commit() tamamlanmadan ONCE koparsa, yeniden deneme AYNI INSERT/
    UPDATE'i tekrar calistirabilir - teorik olarak coklu yazma riski.
    Pratikte bu cok dar bir zaman penceresi (execute+commit milisaniyeler
    surer) ve gozlemlenen gercek kopmalar UZUN SURELI batch OKUMA
    islemlerinde oldu (quality_analysis.py), tekil/hizli yazma cagrilarinda
    (bu fonksiyonun tek kullanicisi) degil - yine de bilinen bir sinirlama
    olarak not edilir.

    bulk_insert() ile ayni READ_ONLY kapisina tabidir - bu fonksiyon TEK BASINA
    yeterli guvenlik degildir, cagiran taraf (app/translation_writeback.py)
    AYRICA settings.allow_write_back'i de kontrol etmelidir (maker-checker
    akisinin iki bagimsiz guvenlik kapisi)."""
    if settings.read_only:
        raise ReadOnlyViolation(
            "Bu uygulama read-only modda calisiyor (.env -> READ_ONLY=true). Yazma islemi icin READ_ONLY=false yapin."
        )

    def _run(conn):
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rowcount = cursor.rowcount
        conn.commit()
        return rowcount

    return _with_connection_retry(_run)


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
