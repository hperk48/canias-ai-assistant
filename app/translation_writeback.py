"""Maker-checker (insan-in-the-loop) AI ceviri onay/yazma akisinin YAZMA adimi.

AI (maker) hicbir zaman IASMATX'e otonom yazmaz - sadece bir taslak uretir
(app/generators/quality_prompts.py -> build_translation_suggestion_prompt,
app/webapp.py -> /material/<no>/generate-single-translation route'u). Kullanici
(checker) bu taslagi ekranda gorup/duzenleyip ACIKCA onayladiktan SONRA bu
modul devreye girer ve gercekten INSERT/UPDATE yapar - AI'in urettigi metin
hicbir zaman dogrudan/otomatik olarak Oracle'a yazilmaz.

IKI BAGIMSIZ guvenlik kapisi gerekir (app/config.py):
  - READ_ONLY=false      (genel: uygulama herhangi bir yazma yapabilir mi)
  - ALLOW_WRITE_BACK=true (ozel: bu maker-checker yazma akisi acik mi)
Ikisi de acik degilse hicbir sey yazilmaz.

Her basarili yazma islemi app/reports/translation_writeback_audit.jsonl
dosyasina (app/reports/ .gitignore'da - gercek sirket verisi disari cikmaz)
bir JSON satiri olarak eklenir: ne zaman, hangi malzeme, hangi dil, hangi
metin, INSERT mi UPDATE mi - AI kaynakli bir ERP degisikliginin izlenebilir
olmasi icin.

OLCEK NOTU (cozuldu): apply_translation() ONCE duz MATERIAL = :material (index'li,
hizli) dener; hicbir satir donmezse (orn. MATERIAL sabit genislikte/bosluk
doldurmali kaydedilmisse) TRIM(MATERIAL) = :material ile YAVAS ama garantili
fallback'e duser. Gercek 27M satirlik IASMATX'te olculmus fark: duz esitlik
~0.49s, TRIM ~5.37s (~11x) - bu yuzden TRIM sadece gerekince (fallback olarak)
calisir, her cagrida degil.

TEXTTYPE NOTU (IT onayli): IASMATX'te ayni MATERIAL+LANGU icin BIRDEN FAZLA
satir var - TEXTTYPE kolonuyla ayrisiyor (P=Satinalma, S=Satis, M=MRP,
B=Temel aciklama). Kullanici karari: hepsi kullanilacak, bu yuzden
apply_translation() artik hangi TEXTTYPE'a yazildigini PARAMETRE olarak alir
(varsayilan 'B' - geriye donuk uyumluluk icin).

PLANT NOTU (canli veriyle dogrulandi): PLANT degeri TEXTTYPE'a BAGLI -
TEXTTYPE='B' satirlari SADECE PLANT='*' altinda duruyor (tesise ozgu degil),
TEXTTYPE='P'/'S'/'M' ise PLANT='01' altinda (bkz. TEXTTYPE_PLANT sabiti,
app/quality_analysis.py'deki ayni bulgu). Bu yuzden hem var olan satiri
bulurken hem INSERT/UPDATE ederken PLANT de TEXTTYPE'a gore filtrelenir/
sabitlenir - aksi halde INSERT icin referans satir kopyalanirken YANLIS
PLANT'taki bir satir kopyalanabilir (orn. P texttype'i icin insert yaparken
B'nin PLANT='*' satirini kopyalamak gibi bir hataya yol acabilirdi)."""

import json
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings
from app.db import execute_write, fetch_all, get_columns, resolve_table

AUDIT_LOG_PATH = Path(__file__).resolve().parent / "reports" / "translation_writeback_audit.jsonl"

# app/quality_analysis.py'deki ALL_TEXTTYPES/TEXTTYPE_LABELS ile AYNI olmali.
ALL_TEXTTYPES = ["B", "P", "S", "M"]
TEXTTYPE_PLANT = {"B": "*", "P": "01", "S": "01", "M": "01"}

# CHANGEDBY icin sabit isaretleyici (kullaniciyla netlestirildi - dry-run testi
# sirasinda INSERT'in CREATEDAT/CREATEDBY/CHANGEDAT/CHANGEDBY kolonlarini
# referans (T) satirdan OLDUGU GIBI kopyaladigi, yani yeni eklenen bir dil
# satirinin Oracle'da yillar once baska biri tarafindan olusturulmus gibi
# gorunecegi fark edildi). CREATEDAT/CREATEDBY bilerek DEGISTIRILMEZ (satirin
# ait oldugu malzeme kaydinin "koku" hala referans satir), ama CHANGEDAT/
# CHANGEDBY bu yazmayi GERCEKTEN yansitmali - aksi halde denetim/izlenebilirlik
# yanlis bir tarih/kisi gosterir.
CHANGE_MARKER = "AI_ASSISTANT"


def _log_audit(entry: dict) -> None:
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def _find_rows(
    table: str, langu_col: str, texttype_col: str | None, plant_col: str | None,
    material: str, langu: str, texttype: str,
) -> list:
    """Once duz MATERIAL=:material (index'li, hizli) dener; bulamazsa
    TRIM(MATERIAL)=:material ile (index kullanamaz, yavas) fallback eder.
    texttype_col/plant_col varsa (IASMATX'te ikisi de var) sonuc verilen
    texttype'a VE o texttype'in gecerli PLANT degerine (TEXTTYPE_PLANT)
    sabitlenir - bkz. modul docstring'indeki TEXTTYPE/PLANT notu."""
    clauses = []
    params = {"material": material, "langu": langu}
    if texttype_col:
        clauses.append(f"{texttype_col} = :texttype")
        params["texttype"] = texttype
    if plant_col:
        clauses.append(f"{plant_col} = :plant")
        params["plant"] = TEXTTYPE_PLANT.get(texttype, "01")
    extra = "".join(f" AND {c}" for c in clauses)

    rows = fetch_all(
        f"SELECT * FROM {table} WHERE MATERIAL = :material AND {langu_col} = :langu{extra}",
        params,
    )
    if rows:
        return rows
    return fetch_all(
        f"SELECT * FROM {table} WHERE TRIM(MATERIAL) = :material AND {langu_col} = :langu{extra}",
        params,
    )


def apply_translation(
    material: str, target_langu: str, stext: str, ltext: str, reference_langu: str = "T",
    texttype: str = "B",
) -> dict:
    """Onaylanmis bir ceviriyi IASMATX'e yazar (maker-checker akisinin 'write'
    adimi - buraya gelmeden once metin ekranda gosterilmis ve kullanici
    tarafindan onaylanmis olmalidir, bkz. modul docstring'i).

    texttype: hangi TEXTTYPE'a (P/S/M/B) yazilacagi - bkz. modul docstring'i.

    Hedef dilde (target_langu) zaten bu texttype+plant icin bir satir varsa
    UPDATE edilir. Yoksa, referans dilin (varsayilan T=Turkce) AYNI texttype'a
    ait satirindaki DIGER TUM kolonlar BIREBIR kopyalanarak INSERT edilir -
    CLIENT/COMPANY/PLANT/TEXTTYPE/VALIDFROM/VALIDUNTIL gibi NOT NULL/anahtar
    kolonlarda rastgele/varsayilan deger URETILMEZ (bkz. app/fix_iasmatx_text.py'deki
    ayni desen, orada ORA-01400 hatasindan kacinmak icin gelistirilmisti).

    Doner: {"action": "insert"|"update", "material":..., "langu":..., "texttype":..., "rowcount":...}
    Hata: PermissionError (ALLOW_WRITE_BACK kapali), ReadOnlyViolation
    (READ_ONLY kapali degil), ValueError (referans satir bulunamadi)."""
    if not settings.allow_write_back:
        raise PermissionError(
            "ALLOW_WRITE_BACK=false - bu maker-checker yazma akisi kapali. "
            ".env dosyasinda bilerek/onayla ALLOW_WRITE_BACK=true yapilmalidir."
        )

    table = resolve_table("IASMATX")
    cols = get_columns("IASMATX")
    langu_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "LANGU"), "LANGU")
    stext_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "STEXT"), "STEXT")
    ltext_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "LTEXT"), "LTEXT")
    texttype_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "TEXTTYPE"), None)
    plant_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "PLANT"), None)
    changedat_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "CHANGEDAT"), None)
    changedby_col = next((c["COLUMN_NAME"] for c in cols if c["COLUMN_NAME"].upper() == "CHANGEDBY"), None)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    existing = _find_rows(table, langu_col, texttype_col, plant_col, material, target_langu, texttype)

    if existing:
        set_clauses = [f"{stext_col} = :stext", f"{ltext_col} = :ltext"]
        clauses = []
        params = {"stext": stext, "ltext": ltext, "material": material, "langu": target_langu}
        if changedat_col:
            set_clauses.append(f"{changedat_col} = :changedat")
            params["changedat"] = now
        if changedby_col:
            set_clauses.append(f"{changedby_col} = :changedby")
            params["changedby"] = CHANGE_MARKER
        if texttype_col:
            clauses.append(f"{texttype_col} = :texttype")
            params["texttype"] = texttype
        if plant_col:
            clauses.append(f"{plant_col} = :plant")
            params["plant"] = TEXTTYPE_PLANT.get(texttype, "01")
        extra = "".join(f" AND {c}" for c in clauses)
        set_sql = ", ".join(set_clauses)

        rowcount = execute_write(
            f"UPDATE {table} SET {set_sql} WHERE MATERIAL = :material AND {langu_col} = :langu{extra}",
            params,
        )
        if rowcount == 0:
            rowcount = execute_write(
                f"UPDATE {table} SET {set_sql} WHERE TRIM(MATERIAL) = :material AND {langu_col} = :langu{extra}",
                params,
            )
        action = "update"
    else:
        ref_rows = _find_rows(table, langu_col, texttype_col, plant_col, material, reference_langu, texttype)
        if not ref_rows:
            raise ValueError(
                f"Referans dil ({reference_langu}) satiri bulunamadi (texttype={texttype}), INSERT icin diger "
                "kolonlarin (CLIENT/COMPANY/PLANT/TEXTTYPE/VALIDFROM/VALIDUNTIL vb.) "
                "nereden kopyalanacagi belirlenemiyor."
            )
        row = dict(ref_rows[0])
        row[langu_col] = target_langu
        row[stext_col] = stext
        row[ltext_col] = ltext
        if texttype_col:
            row[texttype_col] = texttype
        if plant_col:
            row[plant_col] = TEXTTYPE_PLANT.get(texttype, "01")
        # CREATEDAT/CREATEDBY bilerek referanstan (T satiri) OLDUGU GIBI
        # birakilir - ama CHANGEDAT/CHANGEDBY bu yazmayi yansitmali (bkz.
        # CHANGE_MARKER docstring notu), aksi halde denetimde bu satir
        # yillar once baska biri tarafindan olusturulmus/degistirilmis gibi
        # gorunur.
        if changedat_col:
            row[changedat_col] = now
        if changedby_col:
            row[changedby_col] = CHANGE_MARKER
        col_names = list(row.keys())
        params = {f"c{i}": row[name] for i, name in enumerate(col_names)}
        placeholders = ", ".join(f":c{i}" for i in range(len(col_names)))
        rowcount = execute_write(
            f"INSERT INTO {table} ({', '.join(col_names)}) VALUES ({placeholders})",
            params,
        )
        action = "insert"

    result = {
        "action": action, "material": material, "langu": target_langu,
        "texttype": texttype, "rowcount": rowcount,
    }
    _log_audit({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reference_langu": reference_langu,
        "stext": stext,
        "ltext": ltext,
        **result,
    })
    return result
