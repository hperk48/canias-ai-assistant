"""IASMATX tablosundaki TR/EN/RU malzeme aciklamalarini (STEXT/LTEXT) gercekci
endustriyel terimlerle UPDATE/INSERT eder.

BAGIMSIZ SCRIPT: generate_mock_data.py / mock_rules.py / mock_data.py'deki
Ollama + normalize + fallback zincirine hic dokunmaz, onlari cagirmaz/import
etmez. Sadece app/db (Oracle baglantisi icin) ve app/generators/industrial_terms.py
(sabit TR/EN/RU sozlugu - app/quality_analysis.py ve app/webapp.py ile ortak)
kullanir.

RU icin yeni satir INSERT etmesi gerektiginden (TR/EN'in aksine mock veride hic
RU satiri yoktu), CLIENT/COMPANY/PLANT/TEXTTYPE/VALIDFROM/VALIDUNTIL gibi NOT
NULL/anahtar kolonlarda rastgele/varsayilan deger URETMEZ (bu ORA-01400'e yol
acar) - bunun yerine o malzemenin MEVCUT TR satirini (SELECT *) okuyup, LANGU
ve STEXT/LTEXT disindaki TUM kolonlari oradan BIREBIR kopyalar.

Ne yapar:
  - IASMATX'teki mevcut DISTINCT MATERIAL degerlerini okur.
  - Her malzeme icin: LANGU='TR' satirinin STEXT/LTEXT'ini sozlukten secilen
    bir TR terim + rastgele olcu/model ekiyle gunceller (TR satiri yoksa
    dokunmaz).
  - LANGU='EN' satiri varsa: %90 ihtimalle dogru EN karsiligini, %10
    ihtimalle KASITLI OLARAK sozlukteki BASKA bir terimin EN karsiligini
    yazar (TR/EN tutarsizligi senaryosu - ayrica isaretlenmez).
  - LANGU='EN' satiri hic yoksa hicbir sey eklemez (mevcut "eksik ceviri"
    senaryosu boylece korunur, dokunulmaz).
  - Malzemelerin ~%60'ina (RU_COVERAGE_RATE) LANGU='RU' satiri eklenir/guncellenir
    (secilen terimin DOGRU RU karsiligiyla - RU icin ayrica kasitli tutarsizlik
    uretilmez). Yeni satir INSERT edilirken diger tum kolonlar TR satirindan
    kopyalanir. Bir malzemenin TR satiri yoksa (nadiren), o malzeme icin RU
    eklenmeden sessizce atlanir ve sonda sayaci gosterilir. Geri kalan ~%40'inda
    RU satiri hic eklenmez - bu da "eksik RU cevirisi" senaryosunu temsil eder.

Calistirma:
    .venv\\Scripts\\python.exe -m app.fix_iasmatx_text
"""

import random

from app.config import settings
from app.db import get_connection
from app.generators.industrial_terms import INDUSTRIAL_TERMS

# Terimlere eklenen rastgele olcu/model eki (bazen eksiz - "" secenegi).
SIZE_SUFFIXES = [
    "M6X20", "M8X30", "M10X40", "M12X50", "6205", "6304",
    "1/2 INC", "3/4 INC", "220V", "24V", "10MM", "2.5MM2", "3 BAR", "",
]

MISMATCH_RATE = 0.10
RU_COVERAGE_RATE = 0.60
# STEXT/LTEXT icin guvenli (konservatif) uzunluk sinirlari - ORA-12899'i
# (value too large for column) onlemek icin.
STEXT_MAX_LEN = 40
LTEXT_MAX_LEN = 100
PROGRESS_EVERY = 500


def _term_text(term: str, suffix: str) -> str:
    return f"{term} {suffix}".strip()


def fetch_materials(cursor) -> list[str]:
    cursor.execute("SELECT DISTINCT MATERIAL FROM IASMATX ORDER BY MATERIAL")
    return [row[0] for row in cursor.fetchall()]


def fetch_existing_languages(cursor) -> dict[str, set[str]]:
    """Her malzeme icin hangi dil kodlarinin (TR/EN/RU) zaten bir satiri oldugunu doner."""
    cursor.execute("SELECT MATERIAL, LANGU FROM IASMATX WHERE LANGU IN ('TR', 'EN', 'RU')")
    existing: dict[str, set[str]] = {}
    for material, langu in cursor.fetchall():
        existing.setdefault(material, set()).add(langu)
    return existing


def fetch_tr_rows(cursor) -> dict[str, dict]:
    """Her malzemenin mevcut TR satirini TUM kolonlariyla okur. RU INSERT'i icin
    CLIENT/COMPANY/PLANT/TEXTTYPE/VALIDFROM/VALIDUNTIL gibi NOT NULL/anahtar
    kolonlar bu satirdan BIREBIR kopyalanacak - rastgele/varsayilan deger
    URETILMEYECEK (bu, ORA-01400 hatasina yol acmisti)."""
    cursor.execute("SELECT * FROM IASMATX WHERE LANGU = 'TR'")
    columns = [d[0] for d in cursor.description]
    rows: dict[str, dict] = {}
    for values in cursor.fetchall():
        record = dict(zip(columns, values))
        rows[record["MATERIAL"]] = record
    return rows


def build_ru_insert(tr_row: dict, stext: str, ltext: str) -> tuple[str, dict]:
    """tr_row (o malzemenin mevcut TR satiri, TUM kolonlariyla) temel alinir;
    sadece LANGU='RU' ve STEXT/LTEXT yeni Rusca icerikle degistirilir. CLIENT,
    COMPANY, PLANT, TEXTTYPE, VALIDFROM, VALIDUNTIL gibi diger tum kolonlar
    TR satirindan aynen kopyalanir."""
    row = dict(tr_row)
    row["LANGU"] = "RU"
    row["STEXT"] = stext
    row["LTEXT"] = ltext

    col_names = list(row.keys())
    params = {f"c{i}": row[name] for i, name in enumerate(col_names)}
    placeholders = ", ".join(f":c{i}" for i in range(len(col_names)))
    sql = f"INSERT INTO IASMATX ({', '.join(col_names)}) VALUES ({placeholders})"
    return sql, params


def main() -> None:
    if settings.read_only:
        print("HATA: READ_ONLY=true. Bu script UPDATE/INSERT yaptigi icin .env dosyasinda READ_ONLY=false olmali.")
        return

    tr_updated = 0
    en_updated = 0
    mismatched = 0
    ru_updated = 0
    ru_inserted = 0
    ru_skipped_no_tr = 0

    with get_connection() as conn:
        cursor = conn.cursor()

        print("IASMATX'teki malzemeler ve mevcut TR satirlari okunuyor...")
        materials = fetch_materials(cursor)
        existing = fetch_existing_languages(cursor)
        tr_rows = fetch_tr_rows(cursor)
        total = len(materials)
        print(f"{total} malzeme bulundu.\n")

        for i, material in enumerate(materials, start=1):
            term_tr, term_en, term_ru = random.choice(INDUSTRIAL_TERMS)
            suffix = random.choice(SIZE_SUFFIXES)

            stext_tr = _term_text(term_tr, suffix)[:STEXT_MAX_LEN]
            ltext_tr = f"{stext_tr} - STANDART ENDUSTRIYEL PARCA"[:LTEXT_MAX_LEN]

            cursor.execute(
                "UPDATE IASMATX SET STEXT = :stext, LTEXT = :ltext WHERE MATERIAL = :material AND LANGU = 'TR'",
                {"stext": stext_tr, "ltext": ltext_tr, "material": material},
            )
            tr_updated += cursor.rowcount

            if "EN" in existing.get(material, set()):
                if random.random() < MISMATCH_RATE:
                    other_tr, other_en, other_ru = random.choice(
                        [t for t in INDUSTRIAL_TERMS if t != (term_tr, term_en, term_ru)]
                    )
                    stext_en = _term_text(other_en, suffix)[:STEXT_MAX_LEN]
                    mismatched += 1
                else:
                    stext_en = _term_text(term_en, suffix)[:STEXT_MAX_LEN]
                ltext_en = f"{stext_en} - STANDARD INDUSTRIAL PART"[:LTEXT_MAX_LEN]

                cursor.execute(
                    "UPDATE IASMATX SET STEXT = :stext, LTEXT = :ltext WHERE MATERIAL = :material AND LANGU = 'EN'",
                    {"stext": stext_en, "ltext": ltext_en, "material": material},
                )
                en_updated += cursor.rowcount

            if random.random() < RU_COVERAGE_RATE:
                stext_ru = _term_text(term_ru, suffix)[:STEXT_MAX_LEN]
                ltext_ru = f"{stext_ru} - СТАНДАРТНАЯ ПРОМЫШЛЕННАЯ ДЕТАЛЬ"[:LTEXT_MAX_LEN]

                if "RU" in existing.get(material, set()):
                    cursor.execute(
                        "UPDATE IASMATX SET STEXT = :stext, LTEXT = :ltext WHERE MATERIAL = :material AND LANGU = 'RU'",
                        {"stext": stext_ru, "ltext": ltext_ru, "material": material},
                    )
                    ru_updated += cursor.rowcount
                else:
                    tr_row = tr_rows.get(material)
                    if tr_row is None:
                        ru_skipped_no_tr += 1
                    else:
                        sql, params = build_ru_insert(tr_row, stext_ru, ltext_ru)
                        cursor.execute(sql, params)
                        ru_inserted += 1

            if i % PROGRESS_EVERY == 0:
                print(f"  {i}/{total} malzeme islendi...")

        conn.commit()

    print("\nBitti.")
    print(f"  TR satiri guncellenen: {tr_updated}")
    print(f"  EN satiri guncellenen: {en_updated}")
    print(f"  Kasitli yanlis ceviri (EN): {mismatched}")
    print(f"  RU satiri guncellenen: {ru_updated}")
    print(f"  RU satiri eklenen (yeni): {ru_inserted}")
    print(f"  TR satiri olmadigi icin RU eklenemeyen: {ru_skipped_no_tr}")


if __name__ == "__main__":
    main()
