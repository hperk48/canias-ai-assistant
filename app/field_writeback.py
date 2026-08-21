"""Kullanicinin DOGRUDAN girdigi (AI URETMEDIGI) degerleri Oracle'a yazan modul -
barkod, tedarikci, MRP parametreleri, fiyat gibi "kaynagi olmayan" alanlar icin.

Bu, app/translation_writeback.py'deki maker-checker (AI-oner + insan-onay)
deseninden BILINCLI olarak FARKLIDIR: burada AI hic devrede degildir. Bu
alanlarda (tedarikci kodu, barkod, lead time/lot buyuklugu, fiyat) sistemde
AI'in ureteceginden kopyalayabilecegi bir KAYNAK deger YOKTUR - kullanici
zaten bildigi gercek degeri (orn. gercek bir tedarikci sozlesme kodu) kendi
yazar, sistem sadece onu yazar. AI'in "mantikli bir tahmin" uretmesi burada
KASITLI OLARAK yapilmaz (bkz. proje sohbet gecmisi - "icat veri" riski).

Fiyat alani ozel not: bu proje boyunca fiyat DEGERLERI hicbir ozellikte
gosterilmez/okunmaz (sadece var/yok sinyali) - bu moduldeki add_price()
kullanicinin ACIKCA istedigi bir istisnadir: var OLMAYAN bir fiyati YAZMAK,
zaten var olan bir fiyati OKUYUP GOSTERMEKTEN farklidir.

Ayni iki bagimsiz guvenlik kapisi (READ_ONLY=false + ALLOW_WRITE_BACK=true)
ve ayni audit log (app/reports/field_writeback_audit.jsonl) burada da gecerlidir."""

import json
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.db import execute_write, fetch_all, resolve_table
from app.quality_analysis import FIXED_COMPANY, FIXED_PLANT

AUDIT_LOG_PATH = Path(__file__).resolve().parent / "reports" / "field_writeback_audit.jsonl"


def _log_audit(entry: dict) -> None:
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def add_record(table_name: str, values: dict, fallback_default_tables: list[str] | None = None) -> dict:
    """Verilen degerleri (values - kullanicinin formda girdigi, orn.
    {"MATERIAL": "123", "BARCODE": "8690...", "BUNIT": "AD"}) belirtilen
    tabloya INSERT eder.

    CLIENT/COMPANY/PLANT gibi tabloda muhtemelen SABIT (tum satirlarda ayni)
    yapisal/sistem kolonlari icin kullanicidan deger ISTENMEZ - bunun yerine
    tablodaki HERHANGI bir mevcut satirdan (ROWNUM=1) bu kolonlar kopyalanir,
    values'ta ACIKCA verilen kolonlar bu varsayilanlarin USTUNE yazar.

    Hedef tabloda HIC satir yoksa (orn. HAKMATALTER bu ortamda bos - hic
    resmi alternatif kaydi girilmemis), fallback_default_tables sirayla
    denenir: ayni CLIENT/COMPANY/PLANT gibi sistem-genelinde SABIT kodlari
    tasidigi bilinen, DOLU baska bir tablodan (orn. IASMATSTOCK) bu ortak
    kolonlar kopyalanir. Hicbiri de bulunamazsa sadece values'taki kolonlarla
    INSERT denenir (NOT NULL ihlali riski vardir, Oracle hatasi firlatir).

    Iki bagimsiz guvenlik kapisi (READ_ONLY=false + ALLOW_WRITE_BACK=true)
    gerekir - herhangi biri kapaliysa PermissionError/ReadOnlyViolation
    firlatir, hicbir sey yazilmaz."""
    if not settings.allow_write_back:
        raise PermissionError(
            "ALLOW_WRITE_BACK=false - bu yazma akisi kapali. .env dosyasinda "
            "bilerek/onayla ALLOW_WRITE_BACK=true yapilmalidir."
        )

    table = resolve_table(table_name)
    # DIKKAT (canli testte yakalanan gercek bug): ROWNUM=1 ile "HERHANGI" bir
    # satirdan CLIENT/COMPANY/PLANT kopyalamak, o tablonun ILK satiri kalite
    # analizinin sabit kapsamiyla (FIXED_COMPANY='01') EslesMEZSE yeni yazilan
    # kayit sessizce analiz kapsaminin DISINDA kalir - orn. IASMATCODES'ta
    # TUM mevcut satirlar COMPANY='06' tasiyordu (FIXED_COMPANY='01' degil),
    # bu yuzden eklenen barkod Oracle'a basariyla yazilsa da "Barkod atanmamış"
    # tespiti yanlislikla devam ediyordu. Once FIXED_COMPANY='01' TASIYAN bir
    # ornek satir aranir; yoksa (mock/test ortaminda oldugu gibi) ROWNUM=1'e
    # geri donulur.
    sample = fetch_all(f"SELECT * FROM {table} WHERE COMPANY = :company AND ROWNUM = 1", {"company": FIXED_COMPANY})
    if not sample:
        sample = fetch_all(f"SELECT * FROM {table} WHERE ROWNUM = 1", {})
    row = dict(sample[0]) if sample else {}

    if not row and fallback_default_tables:
        from app.db import get_columns
        target_cols = {c["COLUMN_NAME"].upper() for c in get_columns(table_name)}
        for fallback_table in fallback_default_tables:
            fb_table = resolve_table(fallback_table)
            fb_sample = fetch_all(
                f"SELECT * FROM {fb_table} WHERE COMPANY = :company AND ROWNUM = 1", {"company": FIXED_COMPANY}
            )
            if not fb_sample:
                fb_sample = fetch_all(f"SELECT * FROM {fb_table} WHERE ROWNUM = 1", {})
            if fb_sample:
                row = {k: v for k, v in dict(fb_sample[0]).items() if k.upper() in target_cols}
                break

    # SON GUVENCE: sample'da COMPANY yoksa/farkli bir sirket koduysa bile,
    # yeni satir HER ZAMAN dogru kapsamda (FIXED_COMPANY/FIXED_PLANT) yazilsin
    # - kullanicinin values'ta ACIKCA farkli bir deger vermesi hala mumkun
    # (asagidaki row.update(values) bunun ustune yazar).
    if "COMPANY" in row:
        row["COMPANY"] = FIXED_COMPANY
    if "PLANT" in row:
        row["PLANT"] = FIXED_PLANT

    row.update(values)

    col_names = list(row.keys())
    params = {f"c{i}": row[name] for i, name in enumerate(col_names)}
    placeholders = ", ".join(f":c{i}" for i in range(len(col_names)))
    rowcount = execute_write(
        f"INSERT INTO {table} ({', '.join(col_names)}) VALUES ({placeholders})", params
    )

    result = {"action": "insert", "table": table_name, "rowcount": rowcount, "values": values}
    _log_audit({"timestamp": datetime.now(timezone.utc).isoformat(), **result})
    return result


def add_barcode(material: str, barcode: str, bunit: str) -> dict:
    return add_record("IASMATCODES", {"MATERIAL": material, "BARCODE": barcode, "BUNIT": bunit})


def add_vendor(material: str, vendor: str, priority: str | None = None, quota: str | None = None) -> dict:
    values = {"MATERIAL": material, "VENDOR": vendor}
    if priority:
        values["PRIORITY"] = priority
    if quota:
        values["QUOTA"] = quota
    return add_record("IASMATVENDORS", values)


def add_alternate_material(
    material: str, alt_material: str, alt_stext: str | None = None,
    altmatcause: str | None = None, priority: str | None = None,
) -> dict:
    """Mukerrer risk icin 'eksik alan' YOKTUR (bkz. proje sohbet gecmisi) -
    burada AI/algoritma bir ADAY onerir (bkz. quality_analysis.py
    similar_materials, ya da AI'in Semantik Mukerrer/Alternatif araclari),
    ama ADAY zaten SISTEMDE GERCEKTEN VAR OLAN bir malzeme numarasidir - icat
    edilmis bir deger degildir. Kullanici bu adaylardan birini 'evet, bu
    gercekten ayni urun' diye ONAYLADIKTAN SONRA HAKMATALTER'e resmi bir
    alternatif/muadil kaydi olarak yazilir.

    HAKMATALTER bu ortamda BOS olabilir (hic resmi kayit girilmemis) - bu
    durumda CLIENT/COMPANY/PLANT icin IASMATSTOCK/IASMATMRPSTO'dan (ayni
    sistem-genelinde sabit kodlari tasidigi bilinen, dolu tablolar) varsayilan
    deger kopyalanir (bkz. add_record fallback_default_tables)."""
    values = {"MATERIAL": material, "ALTMATERIAL": alt_material, "ISDELETE": 0}
    if alt_stext:
        values["ALTMATERIALSTEXT"] = alt_stext
    if altmatcause:
        values["ALTMATCAUSE"] = altmatcause
    if priority:
        values["PRIORITY"] = priority
    return add_record("HAKMATALTER", values, fallback_default_tables=["IASMATSTOCK", "IASMATMRPSTO"])


def add_mrp_params(material: str, warehouse: str, meanlead: str, norlot: str, minlot: str) -> dict:
    return add_record("IASMATMRPSTO", {
        "MATERIAL": material, "WAREHOUSE": warehouse,
        "MEANLEAD": meanlead, "NORLOT": norlot, "MINLOT": minlot,
    })


# Fiyat kolon adlari onceden hic okunmadigi icin (bkz. modul docstring'i -
# proje boyunca fiyat DEGERLERI hicbir yerde okunmadi/gosterilmedi) burada
# kesin bilinmiyor; yazma aninda aday isimlerden ilk uyani kullanilir.
_PRICE_COLUMN_CANDIDATES = [
    "STANDARDPRICE", "STDPRICE", "VARPRICE", "PRICE", "STD_PRICE", "VAR_PRICE", "UNITPRICE",
]


def add_price(material: str, price_type: str, value: str) -> dict:
    """price_type: 'std' (IASMATACCSTDPRICE) veya 'var' (IASMATVARPRICE).
    Fiyat kolonunun gercek adi onceden bilinmedigi icin (bkz. modul
    docstring'i) tablo aninda introspect edilir, aday isimlerden tabloda
    GERCEKTEN var olan ilki kullanilir."""
    from app.db import get_columns

    table_name = "IASMATACCSTDPRICE" if price_type == "std" else "IASMATVARPRICE"
    cols = {c["COLUMN_NAME"].upper() for c in get_columns(table_name)}
    price_col = next((c for c in _PRICE_COLUMN_CANDIDATES if c in cols), None)
    if not price_col:
        raise ValueError(
            f"{table_name} tablosunda beklenen bir fiyat kolonu bulunamadi "
            f"(denenen adlar: {', '.join(_PRICE_COLUMN_CANDIDATES)})."
        )
    return add_record(table_name, {"MATERIAL": material, price_col: value})
