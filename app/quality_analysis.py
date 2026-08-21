"""Tam olcekli (10.000 malzemenin TAMAMI) kural tabanli kalite analizi.

"Ollama uretti (mock veri), Claude denetledi (kalite kurallari)" mimarisinin
son parcasi: bu script hicbir LLM/AI API cagrisi YAPMAZ. Asagidaki kalite
kurallari (completeness, translation, duplicate risk, unit consistency)
tamamen deterministik Python/SQL mantigiyla hesaplanir - maliyetsiz,
tekrarlanabilir ve her calistirmada ayni girdi icin ayni sonucu verir.

GUVENLIK / MIMARI NOTU: Bu script artik Oracle'a HICBIR SEY YAZMAZ. Gercek
sirket veritabanina karsi calisirken bagli kullanicinin cogu zaman sadece
SELECT yetkisi olur (READ_ONLY=true) - bu yuzden IASMATBASIC/IASMATX/IASMATMOP/
IASMATUNITS sadece okunur, sonuclar Oracle'da yeni bir tablo olarak degil,
yerel bir SQLite dosyasinda (app/reports/mat_quality_scores.db) saklanir.
app/webapp.py da bu yerel dosyayi okur. Boylece pipeline'in bu adimi READ_ONLY
degerinden bagimsiz, sirket veritabanina karsi %100 salt-okunur calisir.

Adimlar:
  1) IASMATBASIC'teki malzemeler (varsayilan: TUM tablo; opsiyonel CLI limit
     argumaniyla sadece ilk N malzeme - gercek/buyuk bir veritabaninda hizli
     test icin) + IASMATX/IASMATMOP/IASMATUNITS'teki ilgili kayitlar okunur
     (kolon adlari USER_TAB_COLUMNS/ALL_TAB_COLUMNS uzerinden cozulur, tablo
     referanslari da gerekirse SEMA.TABLO seklinde nitelenir - bkz. app/db).
  2) Her malzeme icin COMPLETENESS, TRANSLATION (LANGUAGES sabitindeki 5 dilin
     tumunu dikkate alir - varsayilan T/E/I/S/RU; TRANSLATION burada ceviri
     KAPSAMINI olcer, dogrulugunu degil - bkz. score_translation docstring'i),
     DUPLICATE_RISK (eslesen malzeme numaralari FLAGGED_ISSUES'a eklenir),
     CLASSIFICATION (malzeme grubu/aciklama uyumu - veri-odakli, bkz.
     compute_dominant_categories), UNIT_CONSISTENCY ve bunlarin agirlikli
     ortalamasi olan OVERALL hesaplanir.
  3) Sonuclar (MATGRP ve CREATEDAT dahil, webapp.py filtreleme icin Oracle'a
     tekrar gitmesin diye) yerel SQLite dosyasina yazilir - dosya her
     calistirmada bastan olusturulur, script tekrar tekrar calistirilabilir.
  4) Terminale ve app/reports/quality_summary.json'a bir ozet yazilir.

Calistirma:
    .venv\\Scripts\\python.exe -m app.quality_analysis
    .venv\\Scripts\\python.exe -m app.quality_analysis 200   # sadece ilk 200 malzeme (hizli test)
"""

import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db import fetch_all, get_columns, resolve_table
from app.generators.industrial_terms import (
    EN_TO_TR,
    ES_TO_TR,
    IT_TO_TR,
    RU_TO_TR,
    TERM_CATEGORIES,
    TR_TO_EN,
    TR_TO_ES,
    TR_TO_IT,
    TR_TO_RU,
)

# --------------------------------------------------------------------------
# KAPSAM SABITLERI (IT/Canias uzmaniyla teyit edildi - bkz. proje sohbet
# gecmisi): IASMATBASIC ve iliskili tablolarin BUYUK COGUNLUGUNDA MATERIAL
# tek basina benzersiz DEGIL - ayni malzeme COMPANY/PLANT basina ve tarihli
# versiyon (VALIDFROM/VALIDUNTIL) basina coklanmis halde duruyor. IT'nin
# onayladigi "gecerli/guncel kayit" tanimi:
#   COMPANY = FIXED_COMPANY (sadece '01' gecerli)
#   PLANT IN (FIXED_PLANT, FIXED_PLANT_WILDCARD) (PLANT kolonu olan tablolarda)
#   VALIDFROM <= SYSDATE <= VALIDUNTIL (VALIDFROM/VALIDUNTIL kolonu varsa)
#   ISDELETE = 0 (ISDELETE kolonu varsa)
# Bu dort kisit, HER sorguda SADECE o tabloda GERCEKTEN var olan kolonlar
# icin uygulanir (_current_scope_clause / _build_where_clause) - orn.
# IASMATX'te ISDELETE yok, HAK* spec tablolarinda PLANT yok, vs.
#
# PLANT NOTU (IASMATX'te canli veriyle dogrulandi): PLANT='01' tek basina
# YETERSIZ - IASMATX'te TEXTTYPE='B' (temel/genel aciklama) satirlari SADECE
# PLANT='*' altinda duruyor (tesise ozgu degil), TEXTTYPE='P'/'S'/'M' ise
# PLANT='01' altinda. Bu yuzden PLANT icin '01' VEYA '*' (IN listesi)
# kullanilir - kullanicinin acik tercihi (diger 10 PLANT'li tabloda da ayni
# kural uygulanir, cunku her biri icin ayri ayri dogrulama yapilmadi;
# IN listesi veri KAYBETMEME garantisi verir, coklanma riski COMPANY'de
# oldugu gibi ayrica izlenir).
#
# MATSTAT NOTU (kullanici karari, canli veriyle olculdu): IASMATBASIC'te
# ISDELETE=0 + tarih araligi TEK BASINA "malzeme aktif kullanimda" anlamina
# GELMIYOR - IASMATMOP.MATSTAT alani ayri bir is/planlama durumu tasiyor
# (gozlemlenen degerler: A=Aktif, P=Planlama, O=Obsolete/eski, B=Bloke, G/X
# bilinmiyor). Su anki (MATSTAT'siz) 163.541 malzemelik kapsamin SADECE
# %65.6'si (107.231) gercekten MATSTAT='A'. Kullanici, kalite analizinin
# SADECE gercekten aktif malzemelere odaklanmasini istedi - bu yuzden
# IASMATMOP sorgusuna (fetch_all_data/compute_global_stats/
# iter_material_batches/fetch_material_sample) MATSTAT=FIXED_MATSTAT
# kisitlamasi da eklenir, ve bu join'e gore FILTRELENMEYEN malzemeler
# (P/O/B/G/X) sonuclara hic girmez.
# --------------------------------------------------------------------------
FIXED_COMPANY = "01"
FIXED_PLANT = "01"
FIXED_PLANT_WILDCARD = "*"
FIXED_MATSTAT = "A"

_column_set_cache: dict[str, set[str]] = {}


def _table_columns_upper(table_name: str) -> set[str]:
    """get_columns() sonucunu bellekte önbelleğe alır - sema bir script
    çalışması sırasında değişmez, bu yüzden aynı tablo için tekrar tekrar
    Oracle'a metadata sorgusu atmaya gerek yoktur (batch başına onlarca kez
    çağrıldığı için bu önbellek performans açısından önemlidir)."""
    if table_name not in _column_set_cache:
        _column_set_cache[table_name] = {c["COLUMN_NAME"].upper() for c in get_columns(table_name)}
    return _column_set_cache[table_name]


REPORTS_DIR = Path(__file__).resolve().parent / "reports"
SUMMARY_PATH = REPORTS_DIR / "quality_summary.json"
QUALITY_DB_PATH = REPORTS_DIR / "mat_quality_scores.db"
PORTFOLIO_INSIGHTS_PATH = REPORTS_DIR / "portfolio_insights.json"

MANUAL_REVIEW_THRESHOLD = 60

DUPLICATE_RISK_SCORE = {"Dusuk": 100.0, "Orta": 50.0, "Yuksek": 0.0}

# OVERALL agirliklari - kullaniciyla teyit edilerek esit (%20 x 5) dagilimdan
# is riskine gore farkli agirliklara gecildi: Duplicate Risk ve Unit Consistency
# dogrudan operasyonel hataya (yanlis parca secimi, yanlis miktar siparisi) yol
# acabildigi icin daha agir basiyor; Translation (sadece dil KAPSAMI olcuyor,
# dogruluk degil - bkz. score_translation docstring'i) ve Classification
# (TERM_CATEGORIES sozlugu gercek veride buyuk olcude notr kaliyor, bkz.
# compute_dominant_categories docstring'i) daha hafif agirlikta tutuldu.
OVERALL_WEIGHTS = {
    "duplicate_risk": 0.30,
    "unit_consistency": 0.25,
    "completeness": 0.20,
    "translation": 0.15,
    "classification": 0.10,
}


# --------------------------------------------------------------------------
# Sema/kolon cozumleme (extract_for_quality_check.py'deki mantigin ayni;
# burada ayrica tutuluyor ki her script kendi basina bagimsiz calisabilsin).
# --------------------------------------------------------------------------

def _resolve_column(columns: list[dict], candidates: list[str]) -> str | None:
    names = {c["COLUMN_NAME"].upper(): c["COLUMN_NAME"] for c in columns}
    for candidate in candidates:
        if candidate in names:
            return names[candidate]
    for candidate in candidates:
        for upper_name, original in names.items():
            if candidate in upper_name:
                return original
    return None


def resolve_columns() -> dict:
    schema = {
        table: get_columns(table)
        for table in ("IASMATBASIC", "IASMATX", "IASMATMOP", "IASMATUNITS")
    }
    material_col = next(c for c in schema["IASMATBASIC"] if c["COLUMN_NAME"].upper() == "MATERIAL")
    return {
        "material_len": material_col["DATA_LENGTH"],
        "matgrp": _resolve_column(schema["IASMATBASIC"], ["MATGRP", "MATERIAL_GROUP", "MAT_GROUP"]),
        "matclass": _resolve_column(schema["IASMATBASIC"], ["MATCLASS", "MATERIAL_CLASS", "MAT_CLASS", "MTART"]),
        "skunit": _resolve_column(schema["IASMATBASIC"], ["SKUNIT", "SKU_UNIT", "UNIT", "BASE_UNIT"]),
        "createdat": _resolve_column(schema["IASMATBASIC"], ["CREATEDAT", "CREATED_AT", "CREATE_DATE", "CREATEDON"]),
        "langu": _resolve_column(schema["IASMATX"], ["LANGU", "LANG_CODE", "LANG"]),
        "stext": _resolve_column(schema["IASMATX"], ["STEXT", "SHORT_TEXT", "SHORT_DESCR"]),
        "ltext": _resolve_column(schema["IASMATX"], ["LTEXT", "LONG_TEXT", "LONG_DESCR"]),
        "texttype": _resolve_column(schema["IASMATX"], ["TEXTTYPE", "TEXT_TYPE"]),
        "mrpprocess": _resolve_column(schema["IASMATMOP"], ["MRPPROCESS", "MRP_PROCESS", "DISPO"]),
        "planner": _resolve_column(schema["IASMATMOP"], ["PLANNER", "MRP_PLANNER", "DISPO_PLANNER"]),
        "matstat": _resolve_column(schema["IASMATMOP"], ["MATSTAT", "MAT_STAT", "MATERIAL_STATUS"]),
        "baseunit": _resolve_column(schema["IASMATUNITS"], ["BASEUNIT", "BASE_UNIT", "UNIT", "MEINH"]),
    }


# --------------------------------------------------------------------------
# Veri toplama. Varsayilan: TUM tablo, orneklem/IN-clause yok (10.000 satirlik
# IN listesi zaten Oracle'in ~1000 elemanlik IN-list sinirini asardi).
# Opsiyonel materials_filter verilirse (bkz. main() -> limit argumani), sadece
# o malzeme numaralarina ait kayitlar cekilir - gercek/buyuk bir sirket
# veritabaninda hizli bir deneme/test yapmak icin.
# --------------------------------------------------------------------------

def _build_where_clause(
    table_name: str, materials_filter: list[str] | None = None, material_range: tuple | None = None
) -> tuple[str, dict]:
    """Ortak filtre WHERE-clause uretici. Iki BAGIMSIZ malzeme-secimi modu:
      - materials_filter: KUCUK (--limit test) orneklemler icin IN-clause.
        Oracle'in ~1000 elemanlik IN-list sinirina takilmamak icin SADECE
        --limit test yolunda kullanilir, tam/batch calistirmada KULLANILMAZ.
      - material_range: (lo, hi) - buyuk/batch calistirmada kullanilan, IN-list
        sinirindan tamamen bagimsiz bir MATERIAL araligi filtresi (keyset
        sayfalamayla uretilir, bkz. iter_material_batches). lo=None ise ilk
        batch demektir (ust sinir haric alt sinir yok).

    Bunlara EK OLARAK, table_name'de GERCEKTEN var olan kolonlara gore IT
    onayli "gecerli/guncel kayit" kisitlarini (bkz. dosya basindaki KAPSAM
    SABITLERI notu: COMPANY='01', PLANT IN ('01','*'), VALIDFROM<=SYSDATE<=
    VALIDUNTIL, ISDELETE=0) HER ZAMAN ekler - bu yuzden table_name ARTIK ZORUNLU bir
    parametredir (eskiden yoktu, tek bir where_clause TUM tablolar icin
    yeniden kullanilabiliyordu; artik HER tablo icin AYRI cagrilmalidir,
    cunku hangi kisitlarin gecerli oldugu tablodan tabloya degisir)."""
    clauses: list[str] = []
    params: dict = {}

    if materials_filter:
        placeholders = ", ".join(f":m{i}" for i in range(len(materials_filter)))
        params.update({f"m{i}": m for i, m in enumerate(materials_filter)})
        clauses.append(f"MATERIAL IN ({placeholders})")
    elif material_range:
        lo, hi = material_range
        if lo is None:
            clauses.append("MATERIAL <= :range_hi")
            params["range_hi"] = hi
        else:
            clauses.append("MATERIAL > :range_lo AND MATERIAL <= :range_hi")
            params["range_lo"] = lo
            params["range_hi"] = hi

    col_names = _table_columns_upper(table_name)
    if "COMPANY" in col_names:
        clauses.append("COMPANY = :fixed_company")
        params["fixed_company"] = FIXED_COMPANY
    if "PLANT" in col_names:
        clauses.append("PLANT IN (:fixed_plant, :fixed_plant_wildcard)")
        params["fixed_plant"] = FIXED_PLANT
        params["fixed_plant_wildcard"] = FIXED_PLANT_WILDCARD
    if "VALIDFROM" in col_names and "VALIDUNTIL" in col_names:
        clauses.append("VALIDFROM <= SYSDATE AND VALIDUNTIL >= SYSDATE")
    if "ISDELETE" in col_names:
        clauses.append("ISDELETE = 0")

    if not clauses:
        return "", {}
    return " WHERE " + " AND ".join(clauses), params


def _fetch_active_material_set(
    cols: dict, material_range: tuple | None = None, materials_filter: list[str] | None = None
) -> set[str] | None:
    """IASMATBASIC + IASMATMOP JOIN'i uzerinden, kullanicinin onayladigi
    "gercekten aktif malzeme" tanimina uyan (temizlenmis) MATERIAL degerlerinin
    kumesini doner - bkz. dosya basindaki KAPSAM SABITLERI/MATSTAT NOTU.

    IASMATBASIC.ISDELETE=0 + tarih araligi TEK BASINA yeterli degil: IASMATMOP.
    MATSTAT alani AYRI bir is/planlama durumu tasir (A=Aktif, P=Planlama,
    O=Obsolete, B=Bloke - IT/kullanici onayli). Bu fonksiyon HER IKI tabloyu
    da (kendi COMPANY/PLANT/tarih kisitlariyla) birlikte degerlendirir.

    cols['matstat'] tabloda YOKSA (orn. mock Oracle XE - MATSTAT kolonu
    olmayabilir) None doner - cagiran taraf bunu "filtreleme UYGULANAMAZ,
    eski davranisa devam et" olarak yorumlamalidir (geriye donuk uyumluluk)."""
    if not cols.get("matstat"):
        return None

    t_basic = resolve_table("IASMATBASIC")
    t_mop = resolve_table("IASMATMOP")
    where_parts = [
        "a.COMPANY = :fixed_company", "a.ISDELETE = 0",
        "a.VALIDFROM <= SYSDATE", "a.VALIDUNTIL >= SYSDATE",
        "b.COMPANY = :fixed_company",
        "b.PLANT IN (:fixed_plant, :fixed_plant_wildcard)",
        f"b.{cols['matstat']} = :fixed_matstat",
        "b.VALIDFROM <= SYSDATE", "b.VALIDUNTIL >= SYSDATE",
    ]
    params: dict = {
        "fixed_company": FIXED_COMPANY, "fixed_matstat": FIXED_MATSTAT,
        "fixed_plant": FIXED_PLANT, "fixed_plant_wildcard": FIXED_PLANT_WILDCARD,
    }
    if materials_filter:
        placeholders = ", ".join(f":m{i}" for i in range(len(materials_filter)))
        params.update({f"m{i}": m for i, m in enumerate(materials_filter)})
        where_parts.append(f"a.MATERIAL IN ({placeholders})")
    elif material_range:
        lo, hi = material_range
        if lo is None:
            where_parts.append("a.MATERIAL <= :range_hi")
        else:
            where_parts.append("a.MATERIAL > :range_lo AND a.MATERIAL <= :range_hi")
            params["range_lo"] = lo
        params["range_hi"] = hi

    rows = fetch_all(
        f"SELECT DISTINCT a.MATERIAL FROM {t_basic} a "
        f"JOIN {t_mop} b ON (a.COMPANY = b.COMPANY AND a.MATERIAL = b.MATERIAL) "
        f"WHERE {' AND '.join(where_parts)}",
        params,
    )
    return {_clean_material(r["MATERIAL"]) for r in rows}


# --------------------------------------------------------------------------
# DELTA/ARTIMLI ISLEME (kullaniciyla tasarim netlestirildikten sonra eklendi):
# Tam calistirma (~5 dk, 107K malzeme) her seferinde HER malzemeyi yeniden
# okur/hesaplar - malzemelerin buyuk cogunlugu iki calistirma arasinda hic
# degismedigi icin bu gereksiz. Asagidaki fonksiyonlar, ~12 ilgili tabloda
# (hepsinde ayni adla, dogrulanmis) bulunan CHANGEDAT kolonunu kullanarak
# "bu malzemeyle ilgili bir kayit en son NE ZAMAN degisti" sorusunu TEK bir
# UNION ALL sorgusuyla cevaplar, sonucu her malzemenin yerel depoda saklanan
# analyzed_at degeriyle karsilastirir. Sadece "yeni" veya "degismis" malzemeler
# PASS 2'de yeniden islenir (bkz. main() --delta dali). PASS 1 (mukerrer/
# siniflandirma icin global istatistikler) delta modunda da HER ZAMAN TAM
# kapsamda calisir - kullaniciyla karar #4'te netlestirildigi gibi, "grup
# komsusu" etkisini (degismeyen bir malzemenin mukerrer-risk durumunun,
# degisen bir komsusu yuzunden bayatlamasi) BASIT tutmayi tercih ettik: PASS 1
# istatistikleri her calistirmada guncellenir ama degismeyen malzemenin KENDI
# skor satiri islenmedigi surece guncellenmez - kucuk bir gecikme riski kabul
# edilmis oldu (nedeni: zincirleme/komsu-guncelleme karmasikligi, kazanilan
# dogruluga gore orantisiz).
# --------------------------------------------------------------------------
_CHANGE_TRACKED_TABLES = [
    "IASMATBASIC", "IASMATX", "IASMATMOP", "IASMATVENDORS", "IASMATSTOCK",
    "IASMATCODES", "IASMATFMS", "IASMATACCSTDPRICE", "IASMATVARPRICE",
    "HAKMATALTER", "IASMATMRPSTO", "HAKSUPPSTOCK",
]


def _fetch_changed_at_map(materials_filter: list[str] | None = None) -> dict[str, datetime]:
    """Her malzeme icin, _CHANGE_TRACKED_TABLES'taki tablolarin HEPSINDE
    gozlemlenen EN SON CHANGEDAT degerini doner. Bir tablo mock/kucuk ortamda
    yoksa (resolve_table ValueError) veya CHANGEDAT kolonu yoksa o tablo
    SESSIZCE atlanir (fetch_extra_signals ile ayni temkinli desen)."""
    union_parts: list[str] = []
    combined_params: dict = {}
    for idx, table_name in enumerate(_CHANGE_TRACKED_TABLES):
        try:
            resolved_table = resolve_table(table_name)
        except ValueError:
            continue
        if "CHANGEDAT" not in _table_columns_upper(table_name):
            continue
        where_clause, params = _build_where_clause(table_name, materials_filter)
        suffixed_where = where_clause
        suffixed_params = {}
        for key, value in params.items():
            new_key = f"{key}_{idx}"
            suffixed_params[new_key] = value
            suffixed_where = re.sub(rf":{re.escape(key)}\b", f":{new_key}", suffixed_where)
        combined_params.update(suffixed_params)
        union_parts.append(
            f"SELECT MATERIAL, MAX(CHANGEDAT) AS CHANGEDAT FROM {resolved_table}{suffixed_where} GROUP BY MATERIAL"
        )
    if not union_parts:
        return {}
    rows = fetch_all(" UNION ALL ".join(union_parts), combined_params)
    changed_at: dict[str, datetime] = {}
    for r in rows:
        at = r.get("CHANGEDAT")
        if at is None:
            continue
        material = _clean_material(r["MATERIAL"])
        existing = changed_at.get(material)
        if existing is None or at > existing:
            changed_at[material] = at
    return changed_at


def iter_material_batches(batch_size: int):
    """IASMATBASIC'i MATERIAL sirasina gore keyset/seek yontemiyle batch batch
    dolasir (OFFSET DEGIL). Her batch icin (lo, hi, count) doner - lo/hi diger
    tablolarda (IASMATX, HAK* vb.) AYNI araligi filtrelemek icin kullanilir
    (bkz. _build_where_clause material_range), boylece Oracle'in IN-list
    sinirina hic takilmadan 5M+ satirlik bir tabloyu parca parca islemek
    mumkun olur.

    NEDEN OFFSET DEGIL: 'OFFSET n ROWS FETCH NEXT m ROWS ONLY' n buyudukce
    Oracle'in atlanacak n satiri yine de taramasi/saymasi gerektigi icin
    yavaslar - batch sayisi arttikca toplam is neredeyse O(batch_sayisi^2)'ye
    yaklasir. Keyset/seek yontemi ise her seferinde sadece 'MATERIAL > son_deger'
    ile devam eder, batch basina maliyet (MATERIAL siralanabilir/indexli
    oldugu surece) sabit kalir.

    DIKKAT (dogrulanmamis varsayim - ilk tam calistirmada gozlemlenmeli): lo/hi
    sinirlarinin diger tablolarda da AYNI anlama gelmesi, MATERIAL degerinin
    TUM tablolarda ayni bosluk doldurma/genislikte saklandigini varsayar.
    Farkli ise batch sinirinda az sayida malzeme yanlis parcaya dusebilir -
    main() sonunda IASMATBASIC COUNT(*) ile islenen malzeme sayisi
    karsilastirilarak bu risk otomatik/sessiz olmayacak sekilde yakalanir.

    IT onayli kapsam kisitlari (COMPANY='01', ISDELETE=0, VALIDFROM<=SYSDATE
    <=VALIDUNTIL - bkz. dosya basindaki KAPSAM SABITLERI notu) her batch icin
    AYNI, degismeyen bir ek WHERE kosulu olarak uygulanir."""
    table = resolve_table("IASMATBASIC")
    scope_where, scope_params = _build_where_clause("IASMATBASIC")
    last_material = None
    while True:
        joiner = " AND" if scope_where else " WHERE"
        where = scope_where if last_material is None else f"{scope_where}{joiner} MATERIAL > :last"
        params = dict(scope_params)
        params["n"] = batch_size
        if last_material is not None:
            params["last"] = last_material
        rows = fetch_all(
            f"SELECT MATERIAL FROM {table}{where} ORDER BY MATERIAL FETCH FIRST :n ROWS ONLY",
            params,
        )
        if not rows:
            return
        hi = rows[-1]["MATERIAL"]
        yield last_material, hi, len(rows)
        last_material = hi
        if len(rows) < batch_size:
            return


def fetch_material_sample(limit: int, cols: dict | None = None) -> list[str]:
    """Hizli test icin IASMATBASIC'ten ilk `limit` malzeme numarasini ceker
    (rastgele/siralama garantisi yok - sadece pipeline'i hizlica denemek icin).
    IT onayli kapsam kisitlari (COMPANY='01' vb.) burada da uygulanir.

    cols verilirse VE cols['matstat'] tabloda mevcutsa, MATSTAT='A' (gercekten
    aktif malzeme - bkz. dosya basindaki MATSTAT NOTU) filtresi de uygulanir -
    boylece --limit test yolu, tam/batch calistirmayla AYNI kapsami kullanir."""
    if cols is not None and cols.get("matstat"):
        active = _fetch_active_material_set(cols)
        return sorted(active)[:limit] if active else []

    scope_where, scope_params = _build_where_clause("IASMATBASIC")
    params = dict(scope_params)
    params["limit"] = limit
    rows = fetch_all(
        f"SELECT MATERIAL FROM {resolve_table('IASMATBASIC')}{scope_where} FETCH FIRST :limit ROWS ONLY",
        params,
    )
    return [r["MATERIAL"] for r in rows]


def _clean_material(value) -> str | None:
    """Gercek IASMATBASIC/IASMATX/vb. MATERIAL kolonlari sabit genislikte (CHAR)
    olabilir ve deger bastan bosluklarla doldurulmus gelebilir (orn. '  9230.1.000367').
    Bu, hem malzeme numaralarini dict anahtari olarak kullanirken hem de webapp.py'de
    URL/link uretirken tutarsizliga yol acar - bu yuzden Oracle'dan okunan HER MATERIAL
    degeri burada strip() ile temizlenir (IN-clause sorgularinda kullanilan HAM/dolgulu
    deger farkli - bkz. fetch_material_sample, o sorgu Oracle'a gonderilecegi icin
    olculu birakilir)."""
    return str(value).strip() if value is not None else value


def fetch_extra_signals(
    materials_filter: list[str] | None = None, material_range: tuple | None = None
) -> dict:
    """Gercek sirket semasinda (HAUSTEMP) bulunan ama mock Oracle XE ortaminda
    OLMAYAN ek tablolardan (HAKMATALTER, IASMATPICTURE, IASMATVENDORS,
    IASMATSTOCK, IASMATMRPSTO, IASMATCODES, HAKBAST03REVISIONS,
    IASFORECASTPROPOSAL) tamamlayici sinyaller okur.

    Her tablo BAGIMSIZ bir try/except ile sarilidir: bu tablolar mock ortamda
    yoktur (resolve_table() ValueError firlatir), bu durumda ilgili anahtar
    None olarak kalir ve script hicbir hataya dusmeden calismaya devam eder.
    compute_scores() bir anahtarin None olup olmadigina bakarak ilgili
    kontrolu hic yapmaz - yani "tablo okunamadi" ile "malzemede kayit yok"
    birbirine karismaz (None ile bos kume/sozluk arasindaki fark onemli).

    PERFORMANS NOTU: bu ~12 tablo (+ teknik spec tablolari) birbirinden
    BAGIMSIZDIR (hicbiri digerinin sonucuna ihtiyac duymaz) - eskiden
    SIRAYLA (biri bitince digeri baslar) okunuyordu, gercek 5M+ ortamda
    her biri ayri bir Oracle round-trip oldugu icin bu batch basina onemli
    bir gecikme birikimine yol aciyordu. Artik ThreadPoolExecutor ile
    PARALEL calisiyorlar (app/db/oracle_client.py'deki connection pool
    max=8 ile eslesecek sekilde max_workers=8) - agdaki bekleme suresi
    Python'un GIL'i tarafindan engellenmez (I/O bound), bu yuzden threading
    burada gercek bir kazanc saglar. Iki teknik-spec dongusu (completeness
    + presence-only) BIRBIRINE bagimlidir (ikincisi birincinin doldurdugu
    spec_table_by_material/tech_spec_identity'yi TAMAMLAR) - bu yuzden
    TEK bir görev (_task_tech_spec) icinde SIRAYLA calisirlar, ama bu gorev
    kendisi digerleriyle PARALEL calisir."""
    signals: dict = {
        "alternates": None, "has_picture": None, "vendor_count": None,
        "has_warehouse": None, "has_mrp_params": None, "has_barcode": None,
        "last_revision": None, "forecast": None, "has_fms": None, "has_price": None,
        "supplier_min_stock": None, "tech_spec_completeness": None, "has_tech_spec_record": None,
        "tech_spec_identity": None, "spec_table_by_material": None,
    }

    # NOT: her tablo icin _build_where_clause AYRI cagrilir - bkz. fetch_all_data'daki ayni notu.

    def _task_alternates() -> dict:
        where_clause, filter_params = _build_where_clause("HAKMATALTER", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, ALTMATERIAL, ALTMATERIALSTEXT, ALTMATCAUSE, PRIORITY, ISDELETE "
            f"FROM {resolve_table('HAKMATALTER')}{where_clause}",
            filter_params,
        )
        alternates: dict[str, list] = defaultdict(list)
        for r in rows:
            if r.get("ISDELETE"):  # 0/None = silinmemis, gercek ortamda gozlemlenen deger 0
                continue
            material = _clean_material(r["MATERIAL"])
            alternates[material].append({
                "alt_material": _clean_material(r.get("ALTMATERIAL")),
                "text": r.get("ALTMATERIALSTEXT"),
                "cause": r.get("ALTMATCAUSE"),
                "priority": r.get("PRIORITY"),
            })
        print(f"   HAKMATALTER: {len(rows)} kayit okundu.")
        return {"alternates": dict(alternates)}

    # IASMATPICTURE/IASMATCODES/IASMATFMS/IASMATSTOCK/IASMATACCSTDPRICE/
    # IASMATVARPRICE'in HEPSI ayni sekle sahip ("bu malzeme icin bu tabloda
    # kayit var mi" - SELECT DISTINCT MATERIAL, ek mantik yok). Eskiden 6
    # AYRI sorgu/round-trip idi; artik TEK bir UNION ALL sorgusunda
    # birlestirilip SRC kolonuyla ayristiriliyor - _build_where_clause HER
    # tablo icin AYRI cagrilir (kolonlar tablodan tabloya degisebilir) ama
    # ureteceği sabit deger/parametreler (FIXED_COMPANY vb.) HER ZAMAN AYNI
    # oldugu icin bind parametre isimleri birlesirken CAKISMAZ.
    #
    # DIKKAT (bilinen sinirlama): eskiden her tablo BAGIMSIZ try/except
    # icindeydi (biri mock ortamda yoksa digerleri yine calisirdi). Simdi
    # TEK sorgu oldugu icin bu 6 tablodan HERHANGI biri eksikse (orn. mock
    # Oracle XE) sorgunun TAMAMI basarisiz olur, 6 sinyal de birden None
    # kalir. Gercek (HAUSTEMP) ortamda hepsi var oldugu icin bu bir sorun
    # degil - sadece mock/test ortaminda daha az "kismi basari" saglar.
    def _task_presence_signals() -> dict:
        specs = [
            ("IASMATPICTURE", "has_picture"),
            ("IASMATCODES", "has_barcode"),
            ("IASMATFMS", "has_fms"),
            ("IASMATSTOCK", "has_warehouse"),
            ("IASMATACCSTDPRICE", "has_price"),
            ("IASMATVARPRICE", "has_price"),
        ]
        union_parts = []
        combined_params: dict = {}
        for idx, (table_name, _) in enumerate(specs):
            where_clause, params = _build_where_clause(table_name, materials_filter, material_range)
            # Bind adlari (orn. :fixed_company) tum tablolarda AYNI DEGERE
            # sahip oldugu icin normalde cakismadan birlesebilirdi, ama
            # material_range kullanildiginda ayni ":range_lo"/":range_hi"
            # ismi TEKRAR TEKRAR execute() parametrelerinde GEREKSIZ yer
            # kaplamaz - yine de acik/garantili olmasi icin her alt-sorguya
            # OZEL bir suffix ekleyip params'i ona gore yeniden adlandiriyoruz.
            # DIKKAT: duz str.replace(":m1", ":m1_0") KULLANILAMAZ - materials_filter
            # cok sayida (>=10) malzeme icerdiginde ":m1" ADI ":m10", ":m11" gibi
            # baska bir bind adinin ICINDE de gecer (alt-string), yanlislikla onu
            # da bozardi. \b (kelime siniri) ile SADECE TAM eslesen bind adi degisir.
            suffixed_where = where_clause
            suffixed_params = {}
            for key, value in params.items():
                new_key = f"{key}_{idx}"
                suffixed_params[new_key] = value
                suffixed_where = re.sub(rf":{re.escape(key)}\b", f":{new_key}", suffixed_where)
            combined_params.update(suffixed_params)
            union_parts.append(
                f"SELECT '{table_name}' AS SRC, MATERIAL FROM {resolve_table(table_name)}{suffixed_where}"
            )
        query = " UNION ALL ".join(union_parts)
        rows = fetch_all(query, combined_params)
        by_source: dict[str, set] = defaultdict(set)
        for r in rows:
            by_source[r["SRC"]].add(_clean_material(r["MATERIAL"]))
        result = {
            "has_picture": by_source["IASMATPICTURE"],
            "has_barcode": by_source["IASMATCODES"],
            "has_fms": by_source["IASMATFMS"],
            "has_warehouse": by_source["IASMATSTOCK"],
            "has_price": by_source["IASMATACCSTDPRICE"] | by_source["IASMATVARPRICE"],
        }
        print(f"   IASMATPICTURE: {len(result['has_picture'])} malzeme icin gorsel bulundu.")
        print(f"   IASMATCODES: {len(result['has_barcode'])} malzeme icin barkod bulundu.")
        print(f"   IASMATFMS: {len(result['has_fms'])} malzeme icin genisletilmis kayit bulundu.")
        print(f"   IASMATSTOCK: {len(result['has_warehouse'])} malzeme icin depo kaydi bulundu.")
        print(f"   IASMATACCSTDPRICE/IASMATVARPRICE: {len(result['has_price'])} malzeme icin fiyat kaydi bulundu (sadece var/yok, deger okunmadi).")
        return result

    def _task_vendors() -> dict:
        where_clause, filter_params = _build_where_clause("IASMATVENDORS", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, VENDOR FROM {resolve_table('IASMATVENDORS')}{where_clause}", filter_params
        )
        vendor_sets: dict[str, set] = defaultdict(set)
        for r in rows:
            vendor_sets[_clean_material(r["MATERIAL"])].add(r.get("VENDOR"))
        print(f"   IASMATVENDORS: {len(vendor_sets)} malzeme icin tedarikci kaydi bulundu.")
        return {"vendor_count": {m: len(v) for m, v in vendor_sets.items()}}

    def _task_mrp_params() -> dict:
        where_clause, filter_params = _build_where_clause("IASMATMRPSTO", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, MEANLEAD, NORLOT, MINLOT FROM {resolve_table('IASMATMRPSTO')}{where_clause}",
            filter_params,
        )
        has_mrp_params: set = set()
        for r in rows:
            if (r.get("MEANLEAD") or 0) > 0 or (r.get("NORLOT") or 0) > 0 or (r.get("MINLOT") or 0) > 0:
                has_mrp_params.add(_clean_material(r["MATERIAL"]))
        print(f"   IASMATMRPSTO: {len(has_mrp_params)} malzeme icin lead time/lot degeri > 0.")
        return {"has_mrp_params": has_mrp_params}

    def _task_revision() -> dict:
        where_clause, filter_params = _build_where_clause("HAKBAST03REVISIONS", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, CREATEDBY, CREATEDAT, CHANGEDBY, CHANGEDAT, HAKREVTEXT "
            f"FROM {resolve_table('HAKBAST03REVISIONS')}{where_clause}",
            filter_params,
        )
        last_revision: dict[str, dict] = {}
        for r in rows:
            material = _clean_material(r["MATERIAL"])
            at = r.get("CHANGEDAT") or r.get("CREATEDAT")
            existing = last_revision.get(material)
            if existing is None or (at is not None and (existing["at"] is None or at > existing["at"])):
                last_revision[material] = {
                    "by": r.get("CHANGEDBY") or r.get("CREATEDBY"),
                    "at": at,
                    "text": r.get("HAKREVTEXT"),
                }
        print(f"   HAKBAST03REVISIONS: {len(rows)} revizyon kaydi okundu.")
        return {"last_revision": last_revision}

    def _task_forecast() -> dict:
        where_clause, filter_params = _build_where_clause("IASFORECASTPROPOSAL", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, FORECAST, SCORE, PROPOSALMETHOD "
            f"FROM {resolve_table('IASFORECASTPROPOSAL')}{where_clause}",
            filter_params,
        )
        forecast = {
            _clean_material(r["MATERIAL"]): {
                "forecast": r.get("FORECAST"), "score": r.get("SCORE"), "method": r.get("PROPOSALMETHOD"),
            }
            for r in rows
        }
        print(f"   IASFORECASTPROPOSAL: {len(forecast)} malzeme icin talep tahmini okundu.")
        return {"forecast": forecast}

    # HAKSUPPSTOCK: tedarikci bazli minimum stok seviyesi - kac tedarikci bu
    # malzeme icin minimum stok taahhudu vermis, bilgi amacli.
    def _task_supplier_min_stock() -> dict:
        where_clause, filter_params = _build_where_clause("HAKSUPPSTOCK", materials_filter, material_range)
        rows = fetch_all(
            f"SELECT MATERIAL, VENDOR, MINSTOCK, CURRMINSTOCK, ISACTIVE "
            f"FROM {resolve_table('HAKSUPPSTOCK')}{where_clause}",
            filter_params,
        )
        supplier_min_stock: dict[str, list] = defaultdict(list)
        for r in rows:
            if r.get("ISACTIVE") is False or r.get("ISACTIVE") == 0:
                continue
            material = _clean_material(r["MATERIAL"])
            supplier_min_stock[material].append({
                "vendor": r.get("VENDOR"),
                "min_stock": r.get("MINSTOCK"),
                "curr_min_stock": r.get("CURRMINSTOCK"),
            })
        print(f"   HAKSUPPSTOCK: {len(supplier_min_stock)} malzeme icin tedarikci minimum stok kaydi bulundu.")
        return {"supplier_min_stock": dict(supplier_min_stock)}

    # Teknik spesifikasyon tamligi: HAKPRODUCTIONSALES ve HAKSEPARATORSALES
    # tablolarinda her spesifikasyon alaninin (orn. MAXSPEED) yaninda o alanin
    # bu malzeme icin GECERLI/ISARETLI olup olmadigini gosteren bir IS<ALAN>
    # bayragi var (orn. ISMAXSPEED). Bu, Canias'in kendi veri modelinde zaten
    # "bu alan doldurulmali mi" bilgisini tasidigi anlamina gelir - bu yuzden
    # (IASMATFMS'in aksine) burada GERCEK bir doluluk YUZDESI hesaplanabilir,
    # yanlis pozitif riski dusuktur (hangi alanin zorunlu oldugunu TAHMIN ETMIYORUZ,
    # dogrudan IS<ALAN> bayragindan okuyoruz).
    # "Dijital kimlik karti": her spec tablosu icin, o makine tipini en iyi
    # tanimlayan birkac "baslik" alan (kapasite, guc, model vb.) - malzeme
    # detay sayfasinda sadece doluluk YUZDESI degil, GERCEK degerleri de
    # gostermek icin. Elle secilmis (introspection'da gorulen gercek kolon
    # adlarindan), cunku her tablo farkli terminoloji kullaniyor.
    _TECH_SPEC_HEADLINE_FIELDS: dict[str, list[tuple[str, str]]] = {
        "HAKSEPARATOR": [("MODEL", "Model"), ("NCAPACITY", "Kapasite"), ("GENERALPOWER", "Güç")],
        "HAKSEPARATORSALES": [("MODEL", "Model"), ("NCAPACITY", "Kapasite"), ("GENERALPOWER", "Güç")],
        "HAKSCREWPRESS": [("CAPACITY", "Kapasite"), ("SCREWPRESSMOTORPOWER", "Motor Gücü"), ("TOTALWEIGHT", "Ağırlık")],
        "HAKPRODUCTIONGENERAL": [("KAPASITE", "Kapasite"), ("GUC", "Güç"), ("AGIRLIK", "Ağırlık")],
        "HAKPRODUCTIONOLIVE": [("HAKMALCAPACITY", "Kapasite"), ("HAKMALMOTORPOWER", "Motor Gücü"), ("HAKMALWEIGHT", "Ağırlık")],
        "HAKPRODBLOWER": [("HAKBLOWERMODEL", "Model"), ("HAKBLOWERSYSTEMPOWER", "Sistem Gücü"), ("HAKBLOWERWEIGHT", "Ağırlık")],
        "HAKPRODUCTION": [("PPRODUCT", "Ürün"), ("CAPACITY", "Kapasite"), ("MAXSPEED", "Maks. Hız")],
        "HAKPRODUCTIONSALES": [("PPRODUCT", "Ürün"), ("CAPACITY", "Kapasite"), ("MAXSPEED", "Maks. Hız")],
    }
    # SALES varyantlari, taban makine tipiyle ayni sinif sayilir (orn.
    # HAKSEPARATORSALES da bir "separator" makinesidir) - MATGRP dogrulamasi
    # (Gorev 23) bu normalize edilmis tablo adina gore yapilir.
    _SPEC_TABLE_NORMALIZE = {"HAKPRODUCTIONSALES": "HAKPRODUCTION", "HAKSEPARATORSALES": "HAKSEPARATOR"}
    _SPEC_COMPLETENESS_TABLES = ["HAKPRODUCTIONSALES", "HAKSEPARATORSALES"]
    # Diger teknik ozellik tablolari (IS<ALAN> bayragi yok, sadece kayit var/yok
    # seviyesinde degerlendirilebilir - IASMATFMS ile ayni temkinli yaklasim).
    _SPEC_PRESENCE_ONLY_TABLES = [
        "HAKPRODUCTION", "HAKPRODUCTIONGENERAL", "HAKPRODUCTIONOLIVE",
        "HAKPRODBLOWER", "HAKSCREWPRESS", "HAKSEPARATOR",
    ]

    def _task_tech_spec() -> dict:
        # Iki dongu de AYNI (tech_spec_identity/spec_table_by_material) paylasilan
        # sozluklere yazar VE ikincisi birincinin sonucuna bagimlidir (setdefault
        # ile TAMAMLAR) - bu yuzden bu iki dongu BIRBIRINE gore SIRALI kalmali,
        # ama bu _task_tech_spec() gorevinin KENDISI digerleriyle PARALEL calisir.
        tech_spec_identity: dict[str, dict] = {}
        spec_table_by_material: dict[str, str] = {}
        tech_spec_completeness: dict[str, dict] = {}
        for table_name in _SPEC_COMPLETENESS_TABLES:
            col_names = _table_columns_upper(table_name)
            pairs = [
                (n, n[2:]) for n in col_names
                if n.startswith("IS") and len(n) > 2 and n[2:] in col_names
            ]
            if not pairs:
                continue
            headline_fields = [
                (col, label) for col, label in _TECH_SPEC_HEADLINE_FIELDS.get(table_name, [])
                if col in col_names
            ]
            select_cols = list(dict.fromkeys(
                ["MATERIAL"] + [c for pair in pairs for c in pair] + [f for f, _ in headline_fields]
            ))
            spec_where, spec_params = _build_where_clause(table_name, materials_filter, material_range)
            rows = fetch_all(
                f"SELECT {', '.join(select_cols)} FROM {resolve_table(table_name)}{spec_where}",
                spec_params,
            )
            for r in rows:
                material = _clean_material(r["MATERIAL"])
                total = 0
                filled = 0
                for is_col, val_col in pairs:
                    if r.get(is_col):
                        total += 1
                        if r.get(val_col) not in (None, ""):
                            filled += 1
                if not total:
                    continue
                pct = round(100 * filled / total, 1)
                existing = tech_spec_completeness.get(material)
                if existing is None or pct > existing["completeness_pct"]:
                    tech_spec_completeness[material] = {
                        "table": table_name, "completeness_pct": pct, "filled": filled, "total": total,
                    }
                    spec_table_by_material[material] = _SPEC_TABLE_NORMALIZE.get(table_name, table_name)
                    identity_fields = [
                        (label, r.get(col)) for col, label in headline_fields if r.get(col) not in (None, "")
                    ]
                    if identity_fields:
                        tech_spec_identity[material] = {"table": table_name, "fields": identity_fields}
        print(f"   HAKPRODUCTIONSALES/HAKSEPARATORSALES: {len(tech_spec_completeness)} malzeme icin teknik spesifikasyon tamligi hesaplandi.")

        has_tech_spec_record: set = set()
        for table_name in _SPEC_PRESENCE_ONLY_TABLES:
            col_names = _table_columns_upper(table_name)
            headline_fields = [
                (col, label) for col, label in _TECH_SPEC_HEADLINE_FIELDS.get(table_name, [])
                if col in col_names
            ]
            select_cols = list(dict.fromkeys(["MATERIAL"] + [f for f, _ in headline_fields]))
            spec_where, spec_params = _build_where_clause(table_name, materials_filter, material_range)
            rows = fetch_all(
                f"SELECT DISTINCT {', '.join(select_cols)} FROM {resolve_table(table_name)}{spec_where}",
                spec_params,
            )
            for r in rows:
                material = _clean_material(r["MATERIAL"])
                has_tech_spec_record.add(material)
                spec_table_by_material.setdefault(material, _SPEC_TABLE_NORMALIZE.get(table_name, table_name))
                if material in tech_spec_identity:
                    continue
                identity_fields = [
                    (label, r.get(col)) for col, label in headline_fields if r.get(col) not in (None, "")
                ]
                if identity_fields:
                    tech_spec_identity[material] = {"table": table_name, "fields": identity_fields}
        print(f"   HAKPRODUCTION/HAKSCREWPRESS/HAKSEPARATOR/vb.: {len(has_tech_spec_record)} malzeme icin teknik ozellik kaydi bulundu, {len(tech_spec_identity)} icin baslik alanlari (model/kapasite/guc) cikarildi.")

        return {
            "tech_spec_completeness": tech_spec_completeness,
            "has_tech_spec_record": has_tech_spec_record,
            "tech_spec_identity": tech_spec_identity,
            "spec_table_by_material": spec_table_by_material,
        }

    tasks = {
        "HAKMATALTER": _task_alternates,
        "IASMATPICTURE/IASMATCODES/IASMATFMS/IASMATSTOCK/fiyat (UNION ALL)": _task_presence_signals,
        "IASMATVENDORS": _task_vendors,
        "IASMATMRPSTO": _task_mrp_params,
        "HAKBAST03REVISIONS": _task_revision,
        "IASFORECASTPROPOSAL": _task_forecast,
        "HAKSUPPSTOCK": _task_supplier_min_stock,
        "teknik spesifikasyon tablolari": _task_tech_spec,
    }
    with ThreadPoolExecutor(max_workers=8) as executor:
        future_to_label = {executor.submit(fn): label for label, fn in tasks.items()}
        for future in as_completed(future_to_label):
            label = future_to_label[future]
            try:
                signals.update(future.result())
            except Exception as exc:
                print(f"   [atlandi] {label} okunamadi (mock ortamda beklenen durum olabilir): {exc}")

    return signals


_PORTFOLIO_INSIGHT_TABLES = [
    "HAKPRODUCTIONSALES", "HAKSEPARATORSALES", "HAKPRODUCTION", "HAKPRODUCTIONGENERAL",
    "HAKPRODUCTIONOLIVE", "HAKPRODBLOWER", "HAKSCREWPRESS", "HAKSEPARATOR",
]


def compute_portfolio_insights(materials_filter: list[str] | None = None, top_n: int = 20) -> list[dict]:
    """Malzeme-bazli degil, PORTFOY genelinde bir gorunum (Gorev 27): teknik
    spesifikasyon tablolarindaki (HAK*) IS<ALAN> bayraklarinin, TUM malzemeler
    genelinde ne siklikta 'secili/uygulanabilir' isaretlendigini hesaplar. Dusuk
    yuzdeli alanlar, urun portfoyunde NADIREN kullanilan konfigurasyon
    secenekleridir - satis/muhendislik ekibi icin "bu opsiyonu kac urunumuz
    kullaniyor" sorusuna dogrudan veri-odakli bir cevap.

    Tek bir malzemeye ozgu degildir, bu yuzden compute_scores()/results
    icine degil, ayri bir dosyaya (PORTFOLIO_INSIGHTS_PATH) yazilir.

    OLCEK NOTU (cozuldu - genel saglik taramasinda olculdu): eskiden bu
    fonksiyon her HAK* tablosunun TUM satirlarini (sadece IS<ALAN>
    kolonlariyla olsa da) Oracle'dan Python'a cekip SAYMAYI Python'da
    yapiyordu - gercek Oracle'da olculdu: 13.7s. Artik sayim SQL'in
    SUM(CASE WHEN ...) ile dogrudan Oracle tarafinda yapiliyor, tablo basina
    SADECE 1 satir (COUNT + her IS<ALAN> icin secili sayisi) donuyor - Python'a
    hicbir zaman tum satirlar tasinmiyor.

    IS<ALAN> kolonlari tablodan tabloya (hatta ayni tabloda kolondan kolona)
    NUMBER veya VARCHAR2 olabiliyor (gercek ortamda dogrulandi) - TO_CHAR() bu
    ikisini AYNI sekilde ele alir ve NUMBER=0/VARCHAR2='0' ikisini de 'secili
    degil' sayar, ayrica dolayli tur donusumu hatasindan (ORA-01722) kacinir."""
    insights: list[dict] = []
    for table_name in _PORTFOLIO_INSIGHT_TABLES:
        try:
            col_names = _table_columns_upper(table_name)
            is_cols = sorted(n for n in col_names if n.startswith("IS") and len(n) > 2 and n[2:] in col_names)
            if not is_cols:
                continue
            where_clause, filter_params = _build_where_clause(table_name, materials_filter)
            # Genel/kisa takma adlar (S0, S1, ...) kullanilir - gercek kolon
            # adi + "_SEL" birlesimi Oracle'in tanimlayici uzunluk sinirini
            # (30 karakter, eski Oracle surumlerinde) asabilirdi.
            aliases = [f"S{i}" for i in range(len(is_cols))]
            sum_exprs = ", ".join(
                f"SUM(CASE WHEN {c} IS NOT NULL AND TO_CHAR({c}) NOT IN ('0', '0.0') THEN 1 ELSE 0 END) AS {a}"
                for c, a in zip(is_cols, aliases)
            )
            rows = fetch_all(
                f"SELECT COUNT(*) AS TOTAL, {sum_exprs} FROM {resolve_table(table_name)}{where_clause}",
                filter_params,
            )
            if not rows:
                continue
            row = rows[0]
            total = row.get("TOTAL") or 0
            if not total:
                continue
            for is_col, alias in zip(is_cols, aliases):
                selected = row.get(alias) or 0
                if selected == 0:
                    continue  # hic kullanilmayan alan - "nadir opsiyon" degil, muhtemelen kullanim disi/eski alan
                insights.append({
                    "table": table_name,
                    "field": is_col[2:],
                    "selected_count": selected,
                    "total_count": total,
                    "selected_pct": round(100 * selected / total, 3),
                })
        except Exception as exc:
            print(f"   [atlandi] {table_name} portfoy istatistigi hesaplanamadi: {exc}")

    insights.sort(key=lambda x: x["selected_pct"])
    return insights[:top_n]


def check_hakmatxlang_languages() -> None:
    """Tek seferlik, salt-okunur bir tanilama: HAKMATXLANG tablosunda tanimli
    LANGUAGE kodlarini yazdirir. Bu, LANGUAGES sabitini (T/E/I/S/RU - IASMATX'te
    fiilen KULLANILAN kodlar, kullaniciyla birlikte teyit edildi) OTOMATIK
    DEGISTIRMEZ - HAKMATXLANG bir konfigurasyon/tanim tablosu gibi gorunuyor ve
    IASMATX'te fiilen dolu olan kodlarla ayni olmayabilir. Sadece bilgi amaclidir."""
    try:
        rows = fetch_all(f"SELECT DISTINCT LANGUAGE FROM {resolve_table('HAKMATXLANG')}")
        found = sorted({r["LANGUAGE"] for r in rows if r.get("LANGUAGE")})
        print(f"   HAKMATXLANG'de tanimli dil kodlari: {found}")
        if set(found) - set(LANGUAGES):
            print(f"   Not: HAKMATXLANG'de LANGUAGES sabitinde ({LANGUAGES}) olmayan kodlar var: "
                  f"{sorted(set(found) - set(LANGUAGES))}. Bu bir konfigurasyon tablosu oldugu icin "
                  "otomatik olarak LANGUAGES'e eklenmedi - IASMATX'te fiilen kullanilan diller onceki "
                  "turde kullaniciyla teyit edilmisti.")
    except Exception as exc:
        print(f"   [atlandi] HAKMATXLANG okunamadi: {exc}")


def fetch_all_data(
    cols: dict, materials_filter: list[str] | None = None, material_range: tuple | None = None
) -> tuple[dict, dict, dict, dict, dict]:
    # NOT: her tablo icin _build_where_clause AYRI cagrilir - COMPANY/PLANT/
    # gecerlilik kisitlari tablodan tabloya degisir (bkz. dosya basindaki
    # KAPSAM SABITLERI notu ve _build_where_clause docstring'i), bu yuzden
    # TEK bir where_clause TUM tablolar icin yeniden kullanilamaz.
    basic_where, basic_params = _build_where_clause("IASMATBASIC", materials_filter, material_range)
    basic_select = ["MATERIAL"] + [c for c in (cols["matgrp"], cols["matclass"], cols["skunit"], cols["createdat"]) if c]
    basic_rows = fetch_all(
        f"SELECT {', '.join(basic_select)} FROM {resolve_table('IASMATBASIC')}{basic_where}", basic_params
    )
    basic_by_material = {}
    for r in basic_rows:
        r["MATERIAL"] = _clean_material(r["MATERIAL"])
        basic_by_material[r["MATERIAL"]] = r

    # MATSTAT filtresi (kullanici karari - bkz. dosya basindaki MATSTAT NOTU):
    # IASMATMOP.MATSTAT='A' olmayan (Planlama/Obsolete/Bloke) malzemeler
    # kapsamdan cikarilir. active_materials None ise (orn. mock ortamda
    # MATSTAT kolonu yok) HICBIR SEY FILTRELENMEZ - eski davranis korunur.
    active_materials = _fetch_active_material_set(cols, material_range, materials_filter)
    if active_materials is not None:
        for material in list(basic_by_material.keys()):
            if material not in active_materials:
                del basic_by_material[material]

    # IASMATX'te malzeme+dil basina TEK satir YOK - TEXTTYPE'a gore (IT
    # onayli: P=Satinalma, S=Satis, M=MRP, B=Temel aciklama) BIRDEN FAZLA
    # aciklama satiri var, HEPSI kullanilacak (kullanici karari). Bu yuzden
    # TEXTTYPE filtresi UYGULANMAZ - TUM texttype satirlari okunur ve IKI
    # AYRI yapida tutulur:
    #   descriptions_by_material: DUZ (texttype yok), SADECE 'B' - webapp.py'nin
    #     bugunku tek-dil-bazli UI'si ve translation_writeback.py'nin B'ye
    #     sabitlenmis yazma akisiyla GERIYE DONUK UYUMLULUK icin degistirilmedi.
    #   descriptions_by_texttype_material: YENI, {material: {texttype: {langu: {...}}}}
    #     - SADECE skorlama (score_completeness_all_texttypes/
    #     score_translation_all_texttypes) tarafindan kullanilir.
    ALL_TEXTTYPES = ["B", "P", "S", "M"]
    x_where, x_params = _build_where_clause("IASMATX", materials_filter, material_range)
    has_texttype_col = bool(cols.get("texttype"))

    descriptions_by_material: dict[str, dict] = defaultdict(dict)
    descriptions_by_texttype_material: dict[str, dict] = defaultdict(lambda: defaultdict(dict))
    if cols["langu"] and (cols["stext"] or cols["ltext"]):
        x_select = ["MATERIAL", cols["langu"]] + [c for c in (cols["stext"], cols["ltext"]) if c]
        if has_texttype_col:
            x_select.append(cols["texttype"])
        x_rows = fetch_all(
            f"SELECT {', '.join(x_select)} FROM {resolve_table('IASMATX')}{x_where}", x_params
        )
        for row in x_rows:
            material = _clean_material(row["MATERIAL"])
            texttype = row.get(cols["texttype"]) if has_texttype_col else "B"
            entry = {
                "stext": row.get(cols["stext"]) if cols["stext"] else None,
                "ltext": row.get(cols["ltext"]) if cols["ltext"] else None,
            }
            descriptions_by_texttype_material[material][texttype][row[cols["langu"]]] = entry
            if texttype == "B":
                descriptions_by_material[material][row[cols["langu"]]] = entry

    mrp_by_material: dict[str, dict] = {}
    if cols["mrpprocess"] or cols["planner"]:
        mop_where, mop_params = _build_where_clause("IASMATMOP", materials_filter, material_range)
        mop_select = ["MATERIAL"] + [c for c in (cols["mrpprocess"], cols["planner"]) if c]
        mop_rows = fetch_all(
            f"SELECT {', '.join(mop_select)} FROM {resolve_table('IASMATMOP')}{mop_where}", mop_params
        )
        for row in mop_rows:
            material = _clean_material(row["MATERIAL"])
            mrp_by_material[material] = {
                "mrp_process": row.get(cols["mrpprocess"]) if cols["mrpprocess"] else None,
                "planner": row.get(cols["planner"]) if cols["planner"] else None,
            }

    unit_by_material: dict[str, str] = {}
    if cols["baseunit"]:
        unit_where, unit_params = _build_where_clause("IASMATUNITS", materials_filter, material_range)
        unit_rows = fetch_all(
            f"SELECT MATERIAL, {cols['baseunit']} FROM {resolve_table('IASMATUNITS')}{unit_where}", unit_params
        )
        unit_by_material = {_clean_material(r["MATERIAL"]): r[cols["baseunit"]] for r in unit_rows}

    return basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material, descriptions_by_texttype_material


# --------------------------------------------------------------------------
# Kalite kurallari (deterministik, AI cagrisi yok)
# --------------------------------------------------------------------------

# Gercek IASMATX ortaminda gozlemlenen LANGU kodlari (mock TR/EN/RU kodlarindan
# FARKLI - bkz. app/quality_analysis.py kullanim notlari). T = Turkce (referans
# dil), E = Ingilizce, I = Italyanca, S = Ispanyolca, RU = Rusca.
LANGUAGES = ["T", "E", "I", "S", "RU"]
REFERENCE_LANGUAGE = "T"
LANGUAGE_LABELS = {"T": "Türkçe", "E": "İngilizce", "I": "İtalyanca", "S": "İspanyolca", "RU": "Rusça"}

STEXT_WEIGHT = 16.0  # dil basina (5 dil x 16 = 80)
LTEXT_WEIGHT = 4.0  # dil basina (5 dil x 4 = 20)
TRANSLATION_PER_LANG_WEIGHT = 20.0  # dil basina (5 dil x 20 = 100)


def _first_word(text) -> str | None:
    """NOT: donus degeri TERM_CATEGORIES.get() ile aranir (bkz. asagidaki
    kullanim yerleri) - bu yuzden Turkce ozel karakterler de _TR_DEASCII_MAP
    ile normalize edilir (ayni sebep/duzeltme: check_term_consistency()'deki
    _find_known_terms() ile PAYLASILAN gercek bir bug - sozlukte "KAYIS",
    "DISLI", "SILINDIR" gibi ASCII anahtarlar var ama gercek veride "KAYIŞ",
    "DİŞLİ", "SİLİNDİR" yaziliyor, normalize edilmeden hicbiri eslesmiyordu)."""
    if not text:
        return None
    text = str(text).strip()
    return text.split()[0].upper().translate(_TR_DEASCII_MAP) if text else None


# Mukerrer risk grubu + spec-tablo normalizasyonu icin ortak sabitler
# (compute_global_stats, compute_group_stats_from_memory VE fetch_extra_signals
# icindeki spec-tablo bolumu ayni normalizasyonu kullanir).
_SPEC_TABLE_NORMALIZE = {"HAKPRODUCTIONSALES": "HAKPRODUCTION", "HAKSEPARATORSALES": "HAKSEPARATOR"}
_ALL_SPEC_TABLES = [
    "HAKPRODUCTIONSALES", "HAKSEPARATORSALES", "HAKPRODUCTION", "HAKPRODUCTIONGENERAL",
    "HAKPRODUCTIONOLIVE", "HAKPRODBLOWER", "HAKSCREWPRESS", "HAKSEPARATOR",
]


def compute_global_stats(cols: dict, batch_size: int) -> tuple[dict, dict, dict, dict, list]:
    """PASS 1 (hafif/global, Gorev #37 - tam olcek sayfalama): mukerrer risk
    grubu istatistiklerini (grup basina sayac + ornek malzeme numaralari) ve
    MATGRP bazli baskin kategori/teknik-tablo bilgisini, TUM malzemeleri batch
    batch ama SADECE gerekli KUCUK kolonlari (MATGRP/MATCLASS, referans dilin
    (T) STEXT'inin ilk kelimesi, hangi teknik spec tablosunda kayitli oldugu)
    okuyarak hesaplar.

    compute_scores() (PASS 2) bu fonksiyonun sonuclarina ihtiyac duyar cunku
    "bu malzemenin kac benzeri var" / "bu MATGRP'nin baskin kategorisi ne"
    sorularinin cevabi TUM veri kumesine bakmayi gerektirir - sadece o an
    islenen batch'e degil. Bu fonksiyon bellekte SADECE grup/MATGRP sayisi
    kadar kucuk sayac/orneklem verisi tutar (tam aciklama metinlerini veya ek
    sinyal tablolarini DEGIL), bu yuzden PASS 2'nin aksine TUM 5M+ malzeme
    icin tek seferde bellekte tutulabilir buyuklukte kalir.

    Doner: (dominant_category_by_matgrp, dominant_spec_table_by_matgrp,
            group_counts, group_samples, batch_ranges)

    batch_ranges: PASS 1 zaten TUM batch sinirlarini (lo, hi, count) sirayla
    kesfetmek ZORUNDA (keyset sayfalama dogasi geregi SIRALI - bkz.
    iter_material_batches DIKKAT notu). Bu listeyi PASS 2'ye de vererek,
    PASS 2'nin AYNI kesif isini TEKRAR sirali yapmasina gerek kalmaz - onceden
    bilinen (ve BIRBIRINDEN BAGIMSIZ) araliklari PARALEL islenebilir hale getirir."""
    group_counts: Counter = Counter()
    group_samples: dict[tuple, list[str]] = defaultdict(list)
    category_counts_by_matgrp: dict[str, Counter] = defaultdict(Counter)
    spec_table_counts_by_matgrp: dict[str, Counter] = defaultdict(Counter)
    batch_ranges: list[tuple] = []

    spec_tables_available = []
    for table_name in _ALL_SPEC_TABLES:
        try:
            resolve_table(table_name)
            spec_tables_available.append(table_name)
        except ValueError:
            pass  # mock/kucuk ortamda bu tablolar hic olmayabilir - beklenen durum

    batch_no = 0
    for lo, hi, count in iter_material_batches(batch_size):
        batch_no += 1
        material_range = (lo, hi)

        basic_where, basic_params = _build_where_clause("IASMATBASIC", material_range=material_range)
        basic_select = ["MATERIAL"] + [c for c in (cols["matgrp"], cols["matclass"]) if c]
        basic_rows = fetch_all(
            f"SELECT {', '.join(basic_select)} FROM {resolve_table('IASMATBASIC')}{basic_where}", basic_params
        )
        matgrp_by_material: dict[str, str | None] = {}
        matclass_by_material: dict[str, str | None] = {}
        for r in basic_rows:
            m = _clean_material(r["MATERIAL"])
            matgrp_by_material[m] = r.get(cols["matgrp"]) if cols["matgrp"] else None
            matclass_by_material[m] = r.get(cols["matclass"]) if cols["matclass"] else None

        # MATSTAT filtresi - bkz. fetch_all_data'daki ayni not.
        active_materials = _fetch_active_material_set(cols, material_range=material_range)
        if active_materials is not None:
            for material in list(matgrp_by_material.keys()):
                if material not in active_materials:
                    del matgrp_by_material[material]
                    matclass_by_material.pop(material, None)

        ref_word_by_material: dict[str, str | None] = {}
        if cols["langu"] and cols["stext"]:
            x_where, x_params = _build_where_clause("IASMATX", material_range=material_range)
            joiner = " AND" if x_where else " WHERE"
            x_where = f"{x_where}{joiner} {cols['langu']} = :ref_langu"
            x_params["ref_langu"] = REFERENCE_LANGUAGE
            if cols.get("texttype"):
                x_where = f"{x_where} AND {cols['texttype']} = :texttype"
                x_params["texttype"] = "B"  # bkz. fetch_all_data'daki DEFAULT_TEXTTYPE notu
            x_rows = fetch_all(
                f"SELECT MATERIAL, {cols['stext']} FROM {resolve_table('IASMATX')}{x_where}", x_params
            )
            for r in x_rows:
                m = _clean_material(r["MATERIAL"])
                ref_word_by_material[m] = _first_word(r.get(cols["stext"]))

        spec_table_by_material_batch: dict[str, str] = {}
        for table_name in spec_tables_available:
            spec_where, spec_params = _build_where_clause(table_name, material_range=material_range)
            rows = fetch_all(
                f"SELECT DISTINCT MATERIAL FROM {resolve_table(table_name)}{spec_where}", spec_params
            )
            normalized = _SPEC_TABLE_NORMALIZE.get(table_name, table_name)
            for r in rows:
                m = _clean_material(r["MATERIAL"])
                spec_table_by_material_batch.setdefault(m, normalized)

        for m, matgrp in matgrp_by_material.items():
            ref_word = ref_word_by_material.get(m)
            if ref_word:
                key = (matgrp, matclass_by_material.get(m), ref_word)
                group_counts[key] += 1
                if len(group_samples[key]) < 4:
                    group_samples[key].append(m)
                term_category = TERM_CATEGORIES.get(ref_word)
                if term_category and matgrp:
                    category_counts_by_matgrp[matgrp][term_category] += 1
            spec_table = spec_table_by_material_batch.get(m)
            if spec_table and matgrp:
                spec_table_counts_by_matgrp[matgrp][spec_table] += 1

        batch_ranges.append((lo, hi, count))
        print(f"   [pass 1/2] batch {batch_no}: {count} malzeme tarandi (son MATERIAL: {hi!r})")

    dominant_category_by_matgrp = {
        matgrp: counter.most_common(1)[0][0] for matgrp, counter in category_counts_by_matgrp.items() if counter
    }
    dominant_spec_table_by_matgrp = {
        matgrp: counter.most_common(1)[0][0] for matgrp, counter in spec_table_counts_by_matgrp.items() if counter
    }
    return dominant_category_by_matgrp, dominant_spec_table_by_matgrp, dict(group_counts), dict(group_samples), batch_ranges


def score_completeness(descs: dict) -> tuple[float, dict]:
    """5 dilin (T/E/I/S/RU) her biri icin STEXT +16, LTEXT +4 (dil basina 20,
    5 dil x 20 = 100). Tam doluluk = 100. Doner: (skor, {dil_kodu: stext_var_mi})."""
    flags: dict[str, bool] = {}
    score = 0.0
    for lang in LANGUAGES:
        entry = descs.get(lang)
        has_stext = bool(entry and entry.get("stext"))
        has_ltext = bool(entry and entry.get("ltext"))
        flags[lang] = has_stext
        score += (STEXT_WEIGHT if has_stext else 0.0) + (LTEXT_WEIGHT if has_ltext else 0.0)
    return float(score), flags


def score_translation(descs: dict) -> tuple[float, dict]:
    """ONEMLI SINIRLAMA: gercek malzeme terimleri icin T->E/I/S/RU dogru ceviri
    sozlugu YOK (industrial_terms.py'deki sozluk sadece mock/test verisi icindi) -
    bu yuzden burada CEVIRININ DOGRULUGU degil, CEVIRI KAPSAMI (coverage) olculur:
    5 dilden her biri icin STEXT var mi (+20/dil, toplam 100). Yani bu skor "kac
    dilde aciklama girilmis" sorusuna cevap verir, "cevirilerin birbiriyle tutarli
    olup olmadigina" degil.

    Doner: (skor, {dil_kodu: stext_var_mi})."""
    presence: dict[str, bool] = {}
    score = 0.0
    for lang in LANGUAGES:
        entry = descs.get(lang)
        present = bool(entry and entry.get("stext"))
        presence[lang] = present
        if present:
            score += TRANSLATION_PER_LANG_WEIGHT
    return float(score), presence


ALL_TEXTTYPES = ["B", "P", "S", "M"]
TEXTTYPE_LABELS = {"B": "Temel açıklama", "P": "Satınalma metni", "S": "Satış metni", "M": "MRP metni"}


def score_completeness_all_texttypes(descs_by_texttype: dict) -> tuple[float, dict[str, dict]]:
    """Kullanici karari (bkz. proje notlari): TEXTTYPE P/S/M/B'nin HEPSI
    kullanilacak, HER BIRI icin AYRI 5-dil tamlik kontrolu yapilacak. Bir
    malzemede GERCEKTEN var olan (en az 1 satiri olan) her TEXTTYPE icin
    score_completeness() calistirilir, sonuclarin ORTALAMASI tek bir
    completeness skoru olarak donulur (kullanicinin secimi - "4 texttype'in
    ortalamasi"). Malzemede hic IASMATX satiri yoksa (0 texttype) 0.0 doner.

    Doner: (ortalama_skor, {texttype: {dil_kodu: stext_var_mi}})."""
    present = {tt: descs_by_texttype[tt] for tt in ALL_TEXTTYPES if descs_by_texttype.get(tt)}
    if not present:
        return 0.0, {}
    per_texttype_flags: dict[str, dict] = {}
    total = 0.0
    for tt, descs in present.items():
        score, flags = score_completeness(descs)
        per_texttype_flags[tt] = flags
        total += score
    return total / len(present), per_texttype_flags


def score_translation_all_texttypes(descs_by_texttype: dict) -> tuple[float, dict[str, dict]]:
    """score_completeness_all_texttypes ile ayni desen, score_translation()
    icin - bkz. o fonksiyonun ONEMLI SINIRLAMA notu (kapsam olculur, dogruluk
    degil). Doner: (ortalama_skor, {texttype: {dil_kodu: stext_var_mi}})."""
    present = {tt: descs_by_texttype[tt] for tt in ALL_TEXTTYPES if descs_by_texttype.get(tt)}
    if not present:
        return 0.0, {}
    per_texttype_presence: dict[str, dict] = {}
    total = 0.0
    for tt, descs in present.items():
        score, presence = score_translation(descs)
        per_texttype_presence[tt] = presence
        total += score
    return total / len(present), per_texttype_presence


_TERM_WORD_RE_CACHE: dict[str, "re.Pattern"] = {}

# industrial_terms.py'deki sozluk anahtarlari sade ASCII (orn. "FLANS", "CIVATA")
# - ama gercek IASMATX metinlerinde Turkce ozel karakterler ("FLANŞ", "İNCE" vb.)
# GECERLI ve BEKLENEN yazim. Bu ceviri tablosu olmadan "FLANŞ" hicbir zaman
# "FLANS" anahtarina eslesmiyordu (canli veride yakalandi - bkz. 9501.2.01.0015
# ornegi: TR metinde HEM "YATAK" HEM "FLANŞ" var ama "FLANŞ" taninmadigi icin
# TR terimleri sadece {YATAK} olarak okunuyor, EN'deki dogru "FLANGE" karsiligi
# gormezden gelinip yanlis pozitif uretiliyordu).
_TR_DEASCII_MAP = str.maketrans({"Ç": "C", "Ğ": "G", "İ": "I", "Ö": "O", "Ş": "S", "Ü": "U"})


def _find_known_terms(text: str | None, term_dict: dict[str, str]) -> set[str]:
    """Verilen metinde term_dict anahtarlarindan (TR_TO_EN/EN_TO_TR/TR_TO_RU/
    RU_TO_TR) tam kelime olarak gecenleri bulur. Buyuk/kucuk harf duyarsiz
    (.upper()) VE Turkce ozel karakterler ASCII'ye indirgenerek (bkz.
    _TR_DEASCII_MAP) aranir - boylece "FLANŞ" gibi gercek yazimlar da sozlukteki
    "FLANS" anahtarina eslesir. Rusca (Kiril) metinler bu donusumden etkilenmez
    (Kiril harfleri _TR_DEASCII_MAP'te yok, oldugu gibi kalir)."""
    if not text:
        return set()
    upper = text.upper().translate(_TR_DEASCII_MAP)
    found = set()
    for term in term_dict:
        pattern = _TERM_WORD_RE_CACHE.get(term)
        if pattern is None:
            pattern = re.compile(rf"\b{re.escape(term)}\b")
            _TERM_WORD_RE_CACHE[term] = pattern
        if pattern.search(upper):
            found.add(term)
    return found


# (dil_kodu, dil_etiketi, TR->dil sozlugu, dil->TR sozlugu) - check_term_consistency()
# bu ucuzun her biri icin ayni kontrolu calistirir (bkz. o fonksiyonun docstring'i).
_TERM_LANG_DICTS: list[tuple[str, str, dict[str, str], dict[str, str]]] = [
    ("EN", "İngilizce", TR_TO_EN, EN_TO_TR),
    ("RU", "Rusça", TR_TO_RU, RU_TO_TR),
    ("ES", "İspanyolca", TR_TO_ES, ES_TO_TR),
    ("IT", "İtalyanca", TR_TO_IT, IT_TO_TR),
]


def check_term_consistency(tr_text: str | None, other_text: str | None, other_lang: str) -> str | None:
    """AI'nin (bkz. proje notlari - Ollama modelleriyle canli test edildi,
    hem kucuk hem daha buyuk bir model TR 'CIVATA' / EN 'NUT' gibi bariz bir
    terim ters-eslesmesini KACIRDI) yakalayamadigi bir hata sinifini kural
    tabanli, deterministik olarak yakalar: industrial_terms.py'deki bilinen
    TR<->EN/RU terim ciftlerinden TR metinde gecen bir terimin DOGRU karsiligi
    diger dildeki metinde YOKKEN, o metinde BASKA bir terimin (farkli bir TR
    kelimesine ait) karsiligi varsa, bu somut bir ters-eslesme sinyalidir
    (orn. TR='CIVATA', EN='NUT' -> NUT'un TR karsiligi SOMUN, ama TR metninde
    SOMUN degil CIVATA yaziyor). other_lang: "EN" veya "RU".

    ONEMLI SINIRLAMA (TERM_CATEGORIES ile ayni sinirlama): sozluk kucuk ve
    sadece bilinen 30 terim ciftini kapsiyor - kapsam disi terimler icin
    hicbir sey donmez (yanlis negatif olabilir), ama pozitif bir eslesme
    bulundugunda gercek bir sinyaldir (yanlis pozitif riski dusuk, cunku
    hem TR hem diger dilde ayni sozlukten FARKLI, birbirini KARSILAMAYAN
    terimler gecmesi rastlantiyla olmasi zor)."""
    _, lang_label, tr_to_other, other_to_tr = next(d for d in _TERM_LANG_DICTS if d[0] == other_lang)
    tr_terms = _find_known_terms(tr_text, tr_to_other)
    other_terms = _find_known_terms(other_text, other_to_tr)
    if not tr_terms or not other_terms:
        return None
    expected_other = {tr_to_other[t] for t in tr_terms}
    if expected_other & other_terms:
        return None
    for other_term in sorted(other_terms):
        mismatched_tr = other_to_tr[other_term]
        if mismatched_tr not in tr_terms:
            tr_display = ", ".join(sorted(tr_terms))
            return (
                f"TR/{other_lang} terim tutarsızlığı: TR açıklamada '{tr_display}' geçiyor, "
                f"{lang_label} açıklamada '{other_term}' var (TR karşılığı '{mismatched_tr}' olmalıydı) — "
                "olası çeviri hatası"
            )
    return None


# AI ceviri taslaklarinin (bkz. quality_prompts.build_single_translation_draft_prompt)
# kelime olarak CEVIRMEMESI istenen, ama gene de bazen ceviriye calisip yanlis bir
# sonuc uretebilecegi (bkz. canli testte yakalanan "LIYCY" -> "LYCRA" hatasi) urun
# kodu/standart adaylarini tespit etmek icin - bu YAYGIN TURKCE kelimeleri (kod
# SANILMASIN diye) elemek icin kucuk bir stopword listesi. Tam/dilbilimsel bir Turkce
# cozumleyici DEGILDIR - amac kesin dogruluk degil, onay oncesi kullaniciya "bunu
# kontrol et" diye UYARMAK (bkz. check_draft_preserves_codes docstring'i).
_CODE_CANDIDATE_STOPWORDS: set[str] = {
    "VE", "İLE", "ÇOK", "İÇİN", "OLAN", "GİBİ", "DAHA", "AZ", "BİR", "İKİ", "ÜÇ",
    "İNCE", "KALIN", "UZUN", "KISA", "KÜÇÜK", "BÜYÜK", "YENİ", "ESKİ",
    "DAMARLI", "TELLİ", "KABLO", "BRENDAJLI", "KAPLAMALI", "MONTAJI", "MONTAJ",
    "PASLANMAZ", "ÇELİK", "SETİ", "TAKIMI", "GRUBU", "TİPİ", "MODELİ",
}


def _find_possible_code_terms(text: str | None) -> list[str]:
    """TR referans metninde, muhtemelen bir olcu/model kodu olan (rakam+harf
    karisik) token'lari bulur.

    ONEMLI TASARIM KARARI (canli testte yakalanan yanlis pozitif sorunu
    sonrasi DARALTILDI): ilk surumde "sozlukte olmayan HERHANGI bir Turkce
    sozcuk" de aday sayiliyordu - bu, DOGRU cevrilmis sıradan kelimeleri
    (orn. "SONSUZ", "MOTORLU", "REDÜKTÖR" - hepsi gecerli Turkce sozcukler,
    sozlugumuzde sadece 30 endustriyel terim var) SUREKLI "kayip kod" diye
    isaretleyip pratikte kullanilamaz hale getiriyordu (hemen her taslakta
    uyari cikiyordu, kullanici bunu gormezden gelmeye baslardi). Rakam+harf
    karisik token'lar (orn. "20X0.50", "M8X30", "H05VV-F") ise sıradan bir
    kelime OLAMAZ - yanlis pozitif riski neredeyse sifir, bu yuzden kontrol
    SADECE bu ture daraltildi. Saf harfli kod adlari (orn. "LIYCY") artik bu
    fonksiyonla YAKALANMIYOR - onlarin guvencesi build_single_translation_
    draft_prompt()/build_translation_suggestion_prompt()'daki acik talimat
    (bkz. quality_prompts.py)."""
    if not text:
        return []
    tokens = re.findall(r"[A-ZÇĞİÖŞÜ0-9][A-ZÇĞİÖŞÜ0-9./-]{1,}", text.upper())
    candidates = []
    for tok in tokens:
        if len(tok) < 2 or tok in _CODE_CANDIDATE_STOPWORDS:
            continue
        has_digit = any(c.isdigit() for c in tok)
        has_alpha = any(c.isalpha() for c in tok)
        if has_digit and has_alpha:
            candidates.append(tok)  # olcu/model kodu (orn. "20X0.50", "M8X30")
    return candidates


def check_draft_preserves_codes(tr_text: str | None, draft_text: str | None) -> list[str]:
    """Bir ceviri taslaginin, TR referans metnindeki olasi urun kodu/teknik
    standart adaylarini (bkz. _find_possible_code_terms) KORUYUP KORUMADIGINI
    kontrol eder. AI'in bunlari kelime sanip yanlis cevirmesi riski (canli
    testte yakalandi: "LIYCY" -> "LYCRA") icin SON bir guvenlik agi - prompt
    talimati (bkz. quality_prompts.py) yeterli olmazsa burada yakalanir.

    SERT ENGELLEME DEGIL, UYARIDIR: sadece rakam+harf karisik (olcu/model
    kodu benzeri) token'lara bakildigi icin yanlis pozitif riski dusuktur,
    ama %100 degildir - bu yuzden kullaniciya "bunlari kontrol et" diye
    gosterilir, onay engellenmez.

    Doner: taslakta (harfe/buyuk-kucuk duyarsiz) BULUNAMAYAN kod adaylari."""
    candidates = _find_possible_code_terms(tr_text)
    if not candidates or not draft_text:
        return []
    draft_upper = draft_text.upper()
    return [c for c in candidates if c not in draft_upper]


def duplicate_risk_label(match_count: int) -> str:
    if match_count >= 4:
        return "Yuksek"
    if match_count >= 2:
        return "Orta"
    return "Dusuk"


def compute_dominant_categories(
    materials: list[str],
    basic_by_material: dict,
    material_ref_word: dict[str, str | None],
    matgrp_col: str | None,
) -> dict[str, str]:
    """Her MATGRP degeri icin, o gruptaki malzemelerin referans dil (T) terim
    kategorilerinden en sik gorulenini ("baskin kategori") hesaplar. Onceden
    tanimli bir MATGRP->kategori eslesmesi yok - tamamen veri-odakli.

    NOT: TERM_CATEGORIES sozlugu (app/generators/industrial_terms.py) mock/test
    verisi icin tasarlanan bir kelime dagarcigidir. Gercek malzeme terimleri bu
    sozlukte yoksa (beklenen durum budur), kategori bulunamaz ve bu malzeme
    hesaba katilmaz - yani gercek veride CLASSIFICATION skoru buyuk olcude
    notr (50) cikacaktir, bu bir hata degil, bilinen bir sinirlamadir."""
    if not matgrp_col:
        return {}
    category_counts: dict[str, Counter] = defaultdict(Counter)
    for material in materials:
        ref_word = material_ref_word.get(material)
        category = TERM_CATEGORIES.get(ref_word) if ref_word else None
        if not category:
            continue
        matgrp = basic_by_material.get(material, {}).get(matgrp_col)
        if matgrp:
            category_counts[matgrp][category] += 1
    return {matgrp: counter.most_common(1)[0][0] for matgrp, counter in category_counts.items() if counter}


def compute_dominant_spec_tables(
    materials: list[str],
    basic_by_material: dict,
    spec_table_by_material: dict[str, str],
    matgrp_col: str | None,
) -> dict[str, str]:
    """compute_dominant_categories ile ayni desen, ama sozluk-tabanli terim
    kategorisi yerine Canias'in KENDI veri modelini kullanir: her MATGRP icin,
    o gruptaki malzemelerin fiilen hangi teknik spesifikasyon tablosunda
    (HAKSEPARATOR/HAKSCREWPRESS/vb.) kayitli oldugunu sayar ve en sik gorulenini
    "baskin tablo" olarak isaretler. Boylece MATGRP<->makine tipi eslesmesi
    tahmin/kural yazmadan, dogrudan gozlemlenen veriden cikarilir."""
    if not matgrp_col:
        return {}
    table_counts: dict[str, Counter] = defaultdict(Counter)
    for material in materials:
        table = spec_table_by_material.get(material)
        if not table:
            continue
        matgrp = basic_by_material.get(material, {}).get(matgrp_col)
        if matgrp:
            table_counts[matgrp][table] += 1
    return {matgrp: counter.most_common(1)[0][0] for matgrp, counter in table_counts.items() if counter}


def compute_group_stats_from_memory(
    materials: list[str],
    basic_by_material: dict,
    descriptions_by_material: dict,
    spec_table_by_material: dict,
    cols: dict,
) -> tuple[dict, dict, dict, dict]:
    """--limit ile KUCUK bir orneklem test edilirken (tum veri zaten tek seferde
    bellekte) compute_global_stats() (PASS 1, tam olcek/batch yolu) ile AYNI
    ciktiyi (dominant_category_by_matgrp, dominant_spec_table_by_matgrp,
    group_counts, group_samples) uretir - ama Oracle'a AYRICA gitmeden,
    halihazirda fetch_all_data/fetch_extra_signals ile okunmus veriden
    hesaplar. compute_scores() (PASS 2) her iki yoldan da AYNI sekilde
    beslenir - --limit testinin gercek/batch calistirmayla ayni mantigi
    dogruladigindan emin olmak icin."""
    material_ref_word: dict[str, str | None] = {}
    group_counts: Counter = Counter()
    group_samples: dict[tuple, list[str]] = defaultdict(list)
    for material in materials:
        ref = descriptions_by_material.get(material, {}).get(REFERENCE_LANGUAGE)
        ref_word = _first_word(ref.get("stext")) if ref else None
        material_ref_word[material] = ref_word
        if ref_word:
            basic_row = basic_by_material.get(material, {})
            key = (
                basic_row.get(cols["matgrp"]) if cols["matgrp"] else None,
                basic_row.get(cols["matclass"]) if cols["matclass"] else None,
                ref_word,
            )
            group_counts[key] += 1
            if len(group_samples[key]) < 4:
                group_samples[key].append(material)

    dominant_category_by_matgrp = compute_dominant_categories(
        materials, basic_by_material, material_ref_word, cols["matgrp"]
    )
    dominant_spec_table_by_matgrp = compute_dominant_spec_tables(
        materials, basic_by_material, spec_table_by_material, cols["matgrp"]
    )
    return dominant_category_by_matgrp, dominant_spec_table_by_matgrp, dict(group_counts), dict(group_samples)


def score_classification(term_category: str | None, dominant_category: str | None) -> tuple[float, bool]:
    """Malzemenin kendi terim kategorisi, MATGRP'sinin baskin kategorisiyle uyusuyor mu?
    Uyusuyorsa 100, uyusmuyorsa 30 (kasitli uyumsuzluk sinyali). Ikisinden biri
    belirlenemiyorsa (referans dil terimi sozlukte yok veya MATGRP'nin baskin
    kategorisi yoksa) degerlendirme yapilamaz -> notr 50 puan doner."""
    if not term_category or not dominant_category:
        return 50.0, False
    if term_category == dominant_category:
        return 100.0, False
    return 30.0, True


def score_unit_consistency(basic_row: dict, unit_value, skunit_col: str | None) -> tuple[float, bool]:
    """IASMATUNITS'te kayit var mi (+50) + SKUNIT/BASEUNIT tutarli mi (+50).
    SKUNIT kolonu gercekte yoksa (introspection bulamadiysa), karsilastirma
    yapilamadigi icin sadece kayit varligi degerlendirilir (mantikli yakinsama)."""
    has_unit_record = unit_value is not None
    if not has_unit_record:
        return 0.0, False

    score = 50.0
    mismatch = False
    sku_value = basic_row.get(skunit_col) if skunit_col else None
    if skunit_col and sku_value is not None:
        if str(sku_value).strip().upper() == str(unit_value).strip().upper():
            score += 50.0
        else:
            mismatch = True
    else:
        score += 50.0  # karsilastirilacak SKUNIT degeri yok - cezalandirma
    return score, mismatch


def compute_scores(
    materials: list[str],
    basic_by_material: dict,
    descriptions_by_material: dict,
    unit_by_material: dict,
    cols: dict,
    dominant_category_by_matgrp: dict,
    dominant_spec_table_by_matgrp: dict,
    group_counts: dict,
    group_samples: dict,
    extra_signals: dict | None = None,
    descriptions_by_texttype_material: dict | None = None,
) -> tuple[list[dict], Counter]:
    """dominant_category_by_matgrp/dominant_spec_table_by_matgrp/group_counts/
    group_samples ARTIK burada DEGIL, disaridan gelir (Gorev #37 - tam olcek
    sayfalama): mukerrer risk / siniflandirma TUM veri kumesine bakmayi
    gerektiren GLOBAL bir hesap oldugu icin, 5M+ malzemeyi batch batch
    islerken her batch'in SADECE kendi malzemelerine bakarak bu sorulari
    doğru cevaplamasi mumkun degildir. Cagiran taraf ya compute_global_stats()
    (tam/batch calistirma) ya da compute_group_stats_from_memory() (--limit
    test calistirmasi) ile bu dort degeri ONCEDEN hesaplayip buraya verir -
    bkz. main()."""
    extra_signals = extra_signals or {}
    descriptions_by_texttype_material = descriptions_by_texttype_material or {}
    spec_table_by_material = extra_signals.get("spec_table_by_material") or {}

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    results = []
    issue_type_counter: Counter = Counter()

    for material in materials:
        basic_row = basic_by_material.get(material, {})
        descs = descriptions_by_material.get(material, {})
        descs_by_texttype = descriptions_by_texttype_material.get(material, {})

        completeness, comp_flags_by_texttype = score_completeness_all_texttypes(descs_by_texttype)
        translation, translation_presence_by_texttype = score_translation_all_texttypes(descs_by_texttype)

        ref = descs.get(REFERENCE_LANGUAGE)
        ref_word_for_group = _first_word(ref.get("stext")) if ref else None
        similar_materials: list[str] = []
        if ref_word_for_group:
            key = (
                basic_row.get(cols["matgrp"]) if cols["matgrp"] else None,
                basic_row.get(cols["matclass"]) if cols["matclass"] else None,
                ref_word_for_group,
            )
            match_count = group_counts.get(key, 1) - 1
            similar_materials = [m for m in group_samples.get(key, []) if m != material][:3]
        else:
            match_count = 0
        dup_label = duplicate_risk_label(match_count)

        term_category = TERM_CATEGORIES.get(ref_word_for_group) if ref_word_for_group else None
        matgrp = basic_row.get(cols["matgrp"]) if cols["matgrp"] else None
        dominant_category = dominant_category_by_matgrp.get(matgrp) if matgrp else None
        classification, classification_mismatch = score_classification(term_category, dominant_category)

        unit_value = unit_by_material.get(material)
        unit_score, unit_mismatch = score_unit_consistency(basic_row, unit_value, cols["skunit"])

        overall = round(
            completeness * OVERALL_WEIGHTS["completeness"]
            + translation * OVERALL_WEIGHTS["translation"]
            + DUPLICATE_RISK_SCORE[dup_label] * OVERALL_WEIGHTS["duplicate_risk"]
            + classification * OVERALL_WEIGHTS["classification"]
            + unit_score * OVERALL_WEIGHTS["unit_consistency"],
            2,
        )

        issues: list[str] = []
        for tt, flags in comp_flags_by_texttype.items():
            tt_label = TEXTTYPE_LABELS.get(tt, tt)
            for lang in LANGUAGES:
                if not flags[lang]:
                    label = LANGUAGE_LABELS[lang]
                    issue_text = f"{tt_label} - {label} açıklaması eksik"
                    issues.append(issue_text)
                    issue_type_counter[issue_text] += 1
        if dup_label != "Dusuk":
            issues.append(f"Olası mükerrer kayıt riski: {dup_label} ({match_count} benzer malzeme)")
            issue_type_counter["Olası mükerrer kayıt riski"] += 1
        if similar_materials:
            issues.append(f"Olası mükerrer kayıt: {', '.join(similar_materials)} ile benzer görünüyor.")
            issue_type_counter["Olası mükerrer kayıt (numara)"] += 1
        if classification_mismatch:
            issues.append("Malzeme grubu ile açıklama arasında olası uyumsuzluk")
            issue_type_counter["Malzeme grubu ile açıklama uyumsuzluğu"] += 1
        if unit_value is None:
            issues.append("IASMATUNITS kaydı yok")
            issue_type_counter["IASMATUNITS kaydı yok"] += 1
        elif unit_mismatch:
            issues.append("Birim tutarsızlığı: SKUNIT/BASEUNIT uyuşmuyor")
            issue_type_counter["Birim tutarsızlığı"] += 1

        # TR/EN, TR/RU, TR/ES, TR/IT terim tutarsizligi - Temel aciklama (B)
        # TEK BASINA degil, malzemede fiilen var olan HER metin turu (B/P/S/M)
        # icin AYRI kontrol edilir (kullanici istegi - kapsam genisletildi,
        # bkz. commit mesaji): Satinalma/Satis/MRP aciklamalari da kendi
        # ceviri hatalarini tasiyabilir, sadece Temel aciklamaya bakmak
        # bunlari kacirir.
        for tt, tt_descs in descs_by_texttype.items():
            tt_label = TEXTTYPE_LABELS.get(tt, tt)
            tr_entry = tt_descs.get("T")
            tr_stext = tr_entry.get("stext") if tr_entry else None
            for lang_code, _lang_label, _tr_to_other, _other_to_tr in _TERM_LANG_DICTS:
                # DIKKAT: mesaj metninde kullanilan dil kodu (EN/IT/ES) ile
                # descs_by_texttype sozlugunun GERCEK anahtari (LANGUAGES =
                # ["T","E","I","S","RU"] - Ingilizce "E", Italyanca "I",
                # Ispanyolca "S") FARKLI - bu ayrimi atlayip dogrudan lang_code
                # ile tt_descs.get() yapmak o dili hep None/bulunamadi olarak
                # okuturdu (Rusca'da "RU"=="RU" oldugu icin tesadufen calisiyordu,
                # ilk canli testte Ingilizce'nin bu yuzden hic yakalanmadigi
                # gorulup duzeltildi).
                descs_key = {"EN": "E", "IT": "I", "ES": "S"}.get(lang_code, lang_code)
                other_entry = tt_descs.get(descs_key)
                other_stext = other_entry.get("stext") if other_entry else None
                term_mismatch = check_term_consistency(tr_stext, other_stext, lang_code)
                if term_mismatch:
                    issues.append(f"{tt_label} - {term_mismatch}")
                    issue_type_counter[f"{tt_label} - TR/{lang_code} terim tutarsızlığı (olası çeviri hatası)"] += 1

        # Ek sinyaller (HAKMATALTER/IASMATPICTURE/vb.) - sadece ilgili tablo
        # basariyla okunabildiyse (None degilse) degerlendirilir, bkz.
        # fetch_extra_signals() docstring'i.
        has_picture_set = extra_signals.get("has_picture")
        has_picture = (material in has_picture_set) if has_picture_set is not None else None
        if has_picture is False:
            issues.append("Görsel (resim) tanımlı değil")
            issue_type_counter["Görsel tanımlı değil"] += 1

        vendor_count_map = extra_signals.get("vendor_count")
        vendor_count = vendor_count_map.get(material, 0) if vendor_count_map is not None else None
        if vendor_count is not None:
            if vendor_count == 0:
                issues.append("Tedarikçi (vendor) atanmamış")
                issue_type_counter["Tedarikçi atanmamış"] += 1
            elif vendor_count == 1:
                issues.append("Tek tedarikçiye bağımlı (kaynak riski)")
                issue_type_counter["Tek tedarikçi riski"] += 1

        has_warehouse_set = extra_signals.get("has_warehouse")
        has_warehouse = (material in has_warehouse_set) if has_warehouse_set is not None else None
        if has_warehouse is False:
            issues.append("Depo/stok yeri (IASMATSTOCK) kaydı yok")
            issue_type_counter["Depo kaydı yok"] += 1

        has_mrp_params_set = extra_signals.get("has_mrp_params")
        has_mrp_params = (material in has_mrp_params_set) if has_mrp_params_set is not None else None
        if has_mrp_params is False:
            issues.append("MRP parametreleri (lead time/lot büyüklüğü) tanımlı değil")
            issue_type_counter["MRP parametresi eksik"] += 1

        has_barcode_set = extra_signals.get("has_barcode")
        has_barcode = (material in has_barcode_set) if has_barcode_set is not None else None
        if has_barcode is False:
            issues.append("Barkod atanmamış")
            issue_type_counter["Barkod atanmamış"] += 1

        alternates_map = extra_signals.get("alternates")
        official_alternates = alternates_map.get(material, []) if alternates_map is not None else []
        if dup_label != "Dusuk" and official_alternates:
            alt_material_set = {a["alt_material"] for a in official_alternates if a.get("alt_material")}
            if not (alt_material_set & set(similar_materials)):
                issues.append(
                    "Olası mükerrer kayıt resmi HAKMATALTER kaydında doğrulanamadı - manuel kontrol gerekir"
                )
                issue_type_counter["Mükerrer - resmi kayıtla doğrulanamadı"] += 1

        last_revision_map = extra_signals.get("last_revision")
        last_revision = last_revision_map.get(material) if last_revision_map is not None else None

        forecast_map = extra_signals.get("forecast")
        forecast = forecast_map.get(material) if forecast_map is not None else None

        has_fms_set = extra_signals.get("has_fms")
        has_fms = (material in has_fms_set) if has_fms_set is not None else None
        if has_fms is False:
            issues.append("IASMATFMS (genişletilmiş finans/satış/satınalma) kaydı yok")
            issue_type_counter["IASMATFMS kaydı yok"] += 1

        has_price_set = extra_signals.get("has_price")
        has_price = (material in has_price_set) if has_price_set is not None else None
        if has_price is False:
            issues.append("Standart/değişken fiyat tanımlı değil")
            issue_type_counter["Fiyat tanımlı değil"] += 1

        supplier_min_stock_map = extra_signals.get("supplier_min_stock")
        supplier_min_stock = (
            supplier_min_stock_map.get(material, []) if supplier_min_stock_map is not None else []
        )
        # Tedarik riski (Gorev 24): IASMATVENDORS (vendor_count) ile HAKSUPPSTOCK
        # (supplier_min_stock) birlikte degerlendirilir. Tedarikci sayisi tek
        # basina yeterli degil - kayitli hicbir tedarikcinin minimum stok
        # taahhudu yoksa, tedarik sureklilik garantisi de yok demektir.
        if vendor_count is not None and vendor_count > 0 and supplier_min_stock_map is not None and not supplier_min_stock:
            issues.append(
                f"{vendor_count} tedarikçi tanımlı ama hiçbiri minimum stok taahhüdü vermemiş (HAKSUPPSTOCK)"
            )
            issue_type_counter["Tedarikçi minimum stok taahhüdü yok"] += 1

        tech_spec_completeness_map = extra_signals.get("tech_spec_completeness")
        tech_spec_completeness = (
            tech_spec_completeness_map.get(material) if tech_spec_completeness_map is not None else None
        )
        if tech_spec_completeness and tech_spec_completeness["completeness_pct"] < 70:
            issues.append(
                f"Teknik spesifikasyon sayfası %{tech_spec_completeness['completeness_pct']} dolu "
                f"({tech_spec_completeness['table']})"
            )
            issue_type_counter["Teknik spesifikasyon eksik"] += 1

        has_tech_spec_set = extra_signals.get("has_tech_spec_record")
        has_tech_spec_record = (material in has_tech_spec_set) if has_tech_spec_set is not None else None

        tech_spec_identity_map = extra_signals.get("tech_spec_identity")
        tech_spec_identity = (
            tech_spec_identity_map.get(material) if tech_spec_identity_map is not None else None
        )

        spec_table_validation = None
        own_spec_table = spec_table_by_material.get(material)
        dominant_spec_table = dominant_spec_table_by_matgrp.get(matgrp) if matgrp else None
        if own_spec_table and dominant_spec_table:
            mismatch = own_spec_table != dominant_spec_table
            spec_table_validation = {
                "own_table": own_spec_table, "dominant_table": dominant_spec_table, "mismatch": mismatch,
            }
            if mismatch:
                issues.append(
                    f"Malzeme grubu için beklenen teknik tablo {dominant_spec_table} iken, bu malzeme "
                    f"{own_spec_table} tablosunda kayıtlı"
                )
                issue_type_counter["MATGRP ile teknik tablo uyumsuz"] += 1

        results.append({
            "material": material,
            "matgrp": basic_row.get(cols["matgrp"]) if cols["matgrp"] else None,
            "created_at": basic_row.get(cols["createdat"]) if cols["createdat"] else None,
            "completeness": completeness,
            "translation": translation,
            "duplicate_risk": dup_label,
            "classification": classification,
            "unit_consistency": unit_score,
            "overall": overall,
            # DIKKAT (gercek veride gozlemlendi): flagged_issues birden fazla
            # tespiti "; " ile BIRLESTIRIP, webapp.py bunu geri ";" ile
            # AYIRIYOR. Malzeme numaralarindan biri (orn. benzer malzeme
            # onerisi icin similar_materials'tan gelen) tesadufen bir ";"
            # ICERIYORSA (Canias'ta gozlemlenen nadir ama gercek bir durum),
            # bu ayirma islemini SESSIZCE BOZAR - tek bir tespit yanlislikla
            # ikiye bolunur. Her tek tespit metnindeki ";" karakteri, saklama
            # ayracıyla CAKISMAMASI icin "," ile degistirilir.
            "flagged_issues": "; ".join(issue.replace(";", ",") for issue in issues) if issues else None,
            "analyzed_at": now,
            # STEXT/LTEXT (5 dil) burada yerel dosyaya kaydedilir ki webapp.py
            # malzeme detay sayfasinda Oracle'a (IASMATX - milyonlarca satir
            # olabilir) canli sorgu atmasin, hep zaten islenmis bu veriyi okusun.
            "descriptions": descs,
            # YENI: TEXTTYPE'a gore ayrilmis TAM veri (P/S/M/B hepsi) -
            # webapp.py'nin malzeme detay sayfasinda her TEXTTYPE icin ayri
            # "Tamamla" formu gosterebilmesi icin (kullanici karari - bkz.
            # proje notlari). "descriptions" (yukarida, B-only) GERIYE DONUK
            # UYUMLULUK icin AYRICA tutulmaya devam ediyor.
            "descriptions_by_texttype": descs_by_texttype,
            # Ek sinyaller de ayni sebeple yerel dosyaya kaydedilir (bkz. extras_json).
            "extras": {
                "has_picture": has_picture,
                "vendor_count": vendor_count,
                "has_warehouse": has_warehouse,
                "has_mrp_params": has_mrp_params,
                "has_barcode": has_barcode,
                "official_alternates": official_alternates,
                # Algoritmik mukerrer adaylari (group_members eslesmesi) -
                # onceden sadece 'issues' icindeki serbest metne gomuluydu,
                # webapp'in bir "resmi alternatif olarak kaydet" butonu
                # gosterebilmesi icin YAPILANDIRILMIS liste olarak da eklendi
                # (bkz. app/field_writeback.py add_alternate_material).
                "similar_materials": similar_materials,
                "last_revision": last_revision,
                "forecast": forecast,
                "has_fms": has_fms,
                "has_price": has_price,
                "supplier_min_stock": supplier_min_stock,
                "tech_spec_completeness": tech_spec_completeness,
                "has_tech_spec_record": has_tech_spec_record,
                "tech_spec_identity": tech_spec_identity,
                "spec_table_validation": spec_table_validation,
            },
        })

    return results, issue_type_counter


# --------------------------------------------------------------------------
# Sonuclarin yerel saklanmasi (Oracle'a YAZILMAZ - bkz. dosya basindaki guvenlik notu)
# --------------------------------------------------------------------------

def ensure_local_store() -> None:
    """Yerel SQLite tablosunu, YOKSA olusturur - bu dosya sadece bu script
    tarafindan tekrar tekrar hesaplanan bir rapor cikisidir, kaynak veri
    degildir. Gercek Oracle veritabanina hicbir sey yazilmaz.

    ONEMLI (delta/artimli isleme icin degisti - eskiden HER cagrildiginda
    DROP+CREATE yapardi, yani tabloyu her calistirmada bastan siliyordu):
    artik CREATE TABLE IF NOT EXISTS kullanir, mevcut veriyi KORUR - cunku
    delta modu, degismeyen malzemelerin BIR ONCEKI calistirmadan kalan
    satirlarinin YERINDE durmasina dayanir. TAM (delta olmayan) calistirmalar
    hala her seferinde sifirdan yazmak ISTER - bu istek artik _clear_local_store()
    ile AYRI/ACIK bir adim olarak yapilir (bkz. main())."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS mat_quality_scores (
                material TEXT PRIMARY KEY,
                matgrp TEXT,
                completeness REAL,
                translation REAL,
                duplicate_risk TEXT,
                classification REAL,
                unit_consistency REAL,
                overall REAL,
                flagged_issues TEXT,
                created_at TEXT,
                analyzed_at TEXT,
                descriptions_json TEXT,
                extras_json TEXT,
                descriptions_by_texttype_json TEXT
            )
        """)
        # DIKKAT (canli testte gozlemlendi - dashboard "Panele Dön" sonrasi
        # ~2.4s'ye kadar cikiyordu): SQLite satirlari SUTUN BAZLI degil TEK
        # PARCA halinde sakladigi icin, tabloda 3 buyuk JSON metin kolonu
        # (descriptions_json/extras_json/descriptions_by_texttype_json)
        # oldugu surece "SELECT overall"/"AVG(overall)" gibi TEK bir kucuk
        # kolonu okumak bile o satirin TAMAMINI (buyuk JSON'lar dahil)
        # diskten okumayi gerektiriyordu - olculdu: AVG(overall) tek basina
        # 0.3s+. idx_light_cols, bu 3 buyuk kolon HARIC her seyi iceren bir
        # "kapsayici indeks" (covering index) - dashboard sorgularinin
        # cogu artik bu KUCUK indeksten cevaplanabiliyor, ana tabloya (ve
        # onun buyuk JSON kolonlarina) hic dokunmadan.
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_cols ON mat_quality_scores "
            "(overall, matgrp, duplicate_risk, analyzed_at, flagged_issues, "
            "material, completeness, translation, classification, unit_consistency, created_at)"
        )
        conn.commit()
    finally:
        conn.close()


def _clear_local_store() -> None:
    """TAM (delta olmayan) calistirmalarin, eski DROP+CREATE davranisiyla
    AYNI sonucu vermesi icin: tablodaki TUM satirlari siler (tablonun kendisi
    kalir - ensure_local_store() zaten cagrilmis olmali)."""
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        conn.execute("DELETE FROM mat_quality_scores")
        conn.commit()
    finally:
        conn.close()


def _read_stored_materials() -> dict[str, str]:
    """Yerel depoda su an kayitli {material: analyzed_at} eslemesini doner
    (delta modunun 'bu malzeme daha once ne zaman islenmisti' karsilastirmasi
    icin). Tablo yoksa/bossa bos sozluk doner - cagiran taraf bunu 'ilk
    calistirma, delta uygulanamaz' olarak yorumlamalidir (bkz. main())."""
    if not QUALITY_DB_PATH.exists():
        return {}
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT material, analyzed_at FROM mat_quality_scores")
        except sqlite3.OperationalError:
            return {}
        return {row[0]: row[1] for row in cursor.fetchall()}
    finally:
        conn.close()


def _delete_local_materials(materials: set[str]) -> None:
    """Kapsam disi kalan (orn. MATSTAT artik 'A' degil) malzemelerin
    satirlarini yerel depodan siler - delta modunda cagrilir."""
    if not materials:
        return
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        conn.executemany("DELETE FROM mat_quality_scores WHERE material = ?", [(m,) for m in materials])
        conn.commit()
    finally:
        conn.close()


def write_local_results(results: list[dict]) -> int:
    """NOT: duz INSERT yerine INSERT OR REPLACE kullanilir - gercek 5M+
    ortaminda canli gozlemlenen bir durum: ayni "temiz" MATERIAL degeri
    (bkz. _clean_material), IASMATBASIC'te FARKLI ham/bosluk-doldurmali
    temsillerle (orn. '9100.1.234' vs '  9100.1.234') birden fazla satirda
    bulunabiliyor - bu satirlar FARKLI batch'lere dusebiliyor (keyset
    sayfalama ham MATERIAL degerine gore siraladigi icin), ikisi de ayri
    ayri skorlanip yaziliyor ve duz INSERT ile ikincisi PRIMARY KEY
    ihlaliyle CRASH ediyordu. INSERT OR REPLACE ile ikinci yazim, ayni
    malzemenin skorunu GUNCELLER (veri kaybi degil, hangi temsilin
    "kazandigi" belirsiz ama ayni malzeme oldugu icin skor pratikte ayni/
    cok yakin olmali) - butunluk kontrolu (main() sonunda) yine de bu
    coklanmayi (total_materials > gercek SQLite satir sayisi) yakalayabilir,
    tam sessiz gecmez."""
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.executemany(
            """
            INSERT OR REPLACE INTO mat_quality_scores
                (material, matgrp, completeness, translation, duplicate_risk,
                 classification, unit_consistency, overall, flagged_issues, created_at,
                 analyzed_at, descriptions_json, extras_json, descriptions_by_texttype_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r["material"],
                    r.get("matgrp"),
                    r["completeness"],
                    r["translation"],
                    r["duplicate_risk"],
                    r["classification"],
                    r["unit_consistency"],
                    r["overall"],
                    r["flagged_issues"],
                    str(r["created_at"]) if r.get("created_at") is not None else None,
                    str(r["analyzed_at"]),
                    json.dumps(r.get("descriptions") or {}, ensure_ascii=False, default=str),
                    json.dumps(r.get("extras") or {}, ensure_ascii=False, default=str),
                    json.dumps(r.get("descriptions_by_texttype") or {}, ensure_ascii=False, default=str),
                )
                for r in results
            ],
        )
        conn.commit()
        return len(results)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Ozet
# --------------------------------------------------------------------------

def build_summary(results: list[dict], issue_type_counter: Counter) -> dict:
    def avg(key: str) -> float:
        values = [r[key] for r in results]
        return round(sum(values) / len(values), 2) if values else 0.0

    manual_review = [r for r in results if r["overall"] < MANUAL_REVIEW_THRESHOLD]
    dup_risk_counts = Counter(r["duplicate_risk"] for r in results)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_materials": len(results),
        "average_scores": {
            "completeness": avg("completeness"),
            "translation": avg("translation"),
            "classification": avg("classification"),
            "unit_consistency": avg("unit_consistency"),
            "overall": avg("overall"),
        },
        "manual_review_threshold": MANUAL_REVIEW_THRESHOLD,
        "manual_review_required_count": len(manual_review),
        "duplicate_risk_distribution": dict(dup_risk_counts),
        "top_5_issue_types": [
            {"issue": issue, "count": count} for issue, count in issue_type_counter.most_common(5)
        ],
    }


class SummaryAccumulator:
    """build_summary()'nin BATCH'li karsiligi (Gorev #37): tam/buyuk olcek
    calistirmada TUM sonuclari (5M+ satir) bellekte tutup en sonda ozetlemek
    yerine, her batch yerel dosyaya yazildiktan hemen sonra sadece TOPLAM
    (sum/count/Counter) bilgisini gunceller - boylece ozet raporu icin de
    ayrica tum sonuclarin bellekte durmasi gerekmez."""

    def __init__(self) -> None:
        self.count = 0
        self.sums = {"completeness": 0.0, "translation": 0.0, "classification": 0.0, "unit_consistency": 0.0, "overall": 0.0}
        self.manual_review_count = 0
        self.dup_risk_counts: Counter = Counter()
        self.issue_type_counter: Counter = Counter()

    def add_batch(self, results: list[dict], issue_type_counter: Counter) -> None:
        for r in results:
            self.count += 1
            for key in self.sums:
                self.sums[key] += r[key]
            if r["overall"] < MANUAL_REVIEW_THRESHOLD:
                self.manual_review_count += 1
            self.dup_risk_counts[r["duplicate_risk"]] += 1
        self.issue_type_counter.update(issue_type_counter)

    def build_summary(self) -> dict:
        def avg(key: str) -> float:
            return round(self.sums[key] / self.count, 2) if self.count else 0.0

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_materials": self.count,
            "average_scores": {key: avg(key) for key in self.sums},
            "manual_review_threshold": MANUAL_REVIEW_THRESHOLD,
            "manual_review_required_count": self.manual_review_count,
            "duplicate_risk_distribution": dict(self.dup_risk_counts),
            "top_5_issue_types": [
                {"issue": issue, "count": count} for issue, count in self.issue_type_counter.most_common(5)
            ],
        }


# webapp.py'deki _DYNAMIC_ISSUE_PATTERNS/_normalize_issue_detail ile AYNI
# desen (bkz. o dosyadaki "Diğer Tespitler" olcek sorunu notu) - burada
# BAGIMSIZ/kucuk bir kopyasi tutuluyor (webapp.py'yi import etmek Flask
# uygulamasini/Oracle baglantisini da beraberinde getirir, gereksiz bir
# baglilik olurdu). Delta modunda summary, TUM yerel depodan (bkz.
# _build_summary_from_store) yeniden hesaplandigi icin bu normalizasyon
# olmadan top_5_issue_types listesi malzeme-bazli dinamik metinlerle
# (orn. "... 10004567 ile benzer görünüyor.") dolup tasardi.
_SUMMARY_DYNAMIC_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^Olası mükerrer kayıt riski: "), "Olası mükerrer kayıt riski"),
    (re.compile(r"^Olası mükerrer kayıt: .+ ile benzer görünüyor\.$"), "Olası mükerrer kayıt (numara ile spesifik eşleşme)"),
    (re.compile(r"^\d+ tedarikçi tanımlı ama hiçbiri minimum stok taahhüdü vermemiş"), "Tedarikçi minimum stok taahhüdü yok"),
    (re.compile(r"^Teknik spesifikasyon sayfası %"), "Teknik spesifikasyon eksik"),
    (re.compile(r"^Malzeme grubu için beklenen teknik tablo "), "MATGRP ile teknik tablo uyumsuz"),
] + [
    (
        re.compile(rf"^{re.escape(tt_label)} - TR/{lang_code} terim tutarsızlığı: "),
        f"{tt_label} - TR/{lang_code} terim tutarsızlığı (olası çeviri hatası)",
    )
    for tt_label in TEXTTYPE_LABELS.values()
    for lang_code, *_ in _TERM_LANG_DICTS
]


def _normalize_issue_for_summary(issue: str) -> str:
    for pattern, label in _SUMMARY_DYNAMIC_PATTERNS:
        if pattern.search(issue):
            return label
    return issue


def _build_summary_from_store() -> dict:
    """DELTA modunda build_summary()/SummaryAccumulator'in YERINE gecer:
    o ikisi SADECE o calistirmada islenen satirlari gorur, ama delta modunda
    islenen satirlar TUM yerel deponun kucuk bir alt kumesidir - ozet
    (ortalama skorlar, mukerrer dagilimi, en sik sorunlar) yine de DEPONUN
    TAMAMINI yansitmalidir. Bu yuzden ozet burada, yazma islemi bittikten
    sonra, yerel SQLite'in GUNCEL/TAM durumu okunarak yeniden hesaplanir."""
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT completeness, translation, classification, unit_consistency, overall, "
            "duplicate_risk, flagged_issues FROM mat_quality_scores"
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    count = len(rows)
    sums = {"completeness": 0.0, "translation": 0.0, "classification": 0.0, "unit_consistency": 0.0, "overall": 0.0}
    manual_review = 0
    dup_risk_counts: Counter = Counter()
    issue_type_counter: Counter = Counter()
    for completeness, translation, classification, unit_consistency, overall, duplicate_risk, flagged_issues in rows:
        sums["completeness"] += completeness or 0.0
        sums["translation"] += translation or 0.0
        sums["classification"] += classification or 0.0
        sums["unit_consistency"] += unit_consistency or 0.0
        sums["overall"] += overall or 0.0
        if overall is not None and overall < MANUAL_REVIEW_THRESHOLD:
            manual_review += 1
        if duplicate_risk:
            dup_risk_counts[duplicate_risk] += 1
        if flagged_issues:
            for issue in flagged_issues.split("; "):
                issue_type_counter[_normalize_issue_for_summary(issue)] += 1

    def avg(key: str) -> float:
        return round(sums[key] / count, 2) if count else 0.0

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_materials": count,
        "average_scores": {key: avg(key) for key in sums},
        "manual_review_threshold": MANUAL_REVIEW_THRESHOLD,
        "manual_review_required_count": manual_review,
        "duplicate_risk_distribution": dict(dup_risk_counts),
        "top_5_issue_types": [
            {"issue": issue, "count": count} for issue, count in issue_type_counter.most_common(5)
        ],
    }


def main() -> None:
    # Not: Bu script Oracle'a HICBIR SEY YAZMAZ - IASMATBASIC/IASMATX/IASMATMOP/
    # IASMATUNITS sadece SELECT ile okunur, bu yuzden READ_ONLY=true iken de calisir.
    # Sonuclar yerel bir SQLite dosyasina (QUALITY_DB_PATH) yazilir.
    #
    # --delta: DELTA/ARTIMLI calistirma (bkz. dosya basindaki DELTA/ARTIMLI
    # ISLEME notu) - sadece yeni/degisen malzemeler yeniden hesaplanir, geri
    # kalan yerel depoda OLDUGU GIBI kalir. Limit (--limit test yolu) ile
    # BIRLIKTE kullanilamaz - test yolu her zaman TAM/delta-disi davranir
    # (kullaniciyla netlestirilen tasarim karari).
    args = [a for a in sys.argv[1:] if a != "--delta"]
    delta_mode = "--delta" in sys.argv[1:]
    limit: int | None = None
    if args:
        try:
            limit = int(args[0])
        except ValueError:
            print(f"HATA: gecersiz limit degeri: {args[0]!r} (sayi olmali, orn: python -m app.quality_analysis 200)")
            return
    if delta_mode and limit:
        print("HATA: --delta ve limit (--limit test yolu) birlikte kullanilamaz.")
        return

    print("Not: sonuclar Oracle'a degil, yerel bir dosyaya yazilacak (app/reports/mat_quality_scores.db).\n")
    if limit:
        print(f"Not: --limit sadece ilk {limit} malzeme ile SINIRLI calisiliyor (hizli test amacli, tam analiz icin argumansiz calistirin).\n")

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    print("1/4 Tablo semasi okunuyor ve kolon eslemesi cozuluyor...")
    cols = resolve_columns()
    print(f"   IASMATBASIC: MATGRP={cols['matgrp']}, MATCLASS={cols['matclass']}, SKUNIT={cols['skunit']}")
    print(
        f"   IASMATX: LANGU={cols['langu']}, STEXT={cols['stext']}, LTEXT={cols['ltext']}"
        + (f", TEXTTYPE={cols['texttype']} (P/S/M/B hepsi okunuyor, IT onayli)" if cols.get("texttype") else "")
    )
    print(f"   IASMATMOP: MRPPROCESS={cols['mrpprocess']}, PLANNER={cols['planner']}")
    print(f"   IASMATUNITS: BASEUNIT={cols['baseunit']}\n")

    # Gorev #37: --limit verilirse (hizli test) ESKI/tek-seferlik yol degismeden
    # kullanilir - kucuk orneklemde zaten bellek/performans sorunu yok. --limit
    # verilmezse (GERCEK/tam calistirma - ARGE'nin kullanacagi senaryo) BATCH_SIZE
    # buyuklugunde parcalar halinde, iki gecisli (once hafif global istatistik,
    # sonra tam skor) bir hatta islenir - bkz. compute_global_stats/
    # iter_material_batches docstring'leri.
    BATCH_SIZE = 30000

    if limit:
        materials_sample = fetch_material_sample(limit, cols)

        print("2/5 Malzeme verisi okunuyor (IASMATBASIC, IASMATX, IASMATMOP, IASMATUNITS)...")
        basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material, descriptions_by_texttype_material = fetch_all_data(cols, materials_sample)
        materials = list(basic_by_material.keys())
        print(f"   {len(materials)} malzeme okundu.\n")

        print("3/5 Ek sinyaller okunuyor (HAKMATALTER, IASMATPICTURE, IASMATVENDORS, IASMATSTOCK, IASMATMRPSTO, IASMATCODES, HAKBAST03REVISIONS, IASFORECASTPROPOSAL, IASMATFMS, IASMATACCSTDPRICE/IASMATVARPRICE)...")
        print("   Not: bu tablolar mock Oracle XE ortaminda yoktur - orada bu adim tamami atlanarak devam eder.")
        extra_signals = fetch_extra_signals(materials_sample)
        check_hakmatxlang_languages()
        print()

        print("4/5 Kalite skorlari hesaplaniyor (deterministik, AI cagrisi yok)...")
        spec_table_by_material = extra_signals.get("spec_table_by_material") or {}
        dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples = (
            compute_group_stats_from_memory(materials, basic_by_material, descriptions_by_material, spec_table_by_material, cols)
        )
        results, issue_type_counter = compute_scores(
            materials, basic_by_material, descriptions_by_material, unit_by_material, cols,
            dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples,
            extra_signals, descriptions_by_texttype_material,
        )
        print(f"   {len(results)} malzeme icin skor hesaplandi.\n")

        print(f"5/5 Yerel dosyaya yaziliyor ({QUALITY_DB_PATH})...")
        ensure_local_store()
        _clear_local_store()
        inserted = write_local_results(results)
        print(f"   {inserted} satir yazildi.\n")

        summary = build_summary(results, issue_type_counter)
        materials_sample_for_portfolio = materials_sample
    elif delta_mode and _read_stored_materials():
        print("Not: DELTA (artimli) calistirma - sadece yeni/degisen malzemeler yeniden hesaplanacak, geri kalani yerel depoda oldugu gibi kalir.\n")
        ensure_local_store()
        stored = _read_stored_materials()

        print("2/5 PASS 1: mukerrer risk / siniflandirma icin global istatistikler hesaplaniyor (delta modunda da TAM kapsam taranir - dogruluk icin, bkz. Karar #1)...")
        dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples, _batch_ranges = compute_global_stats(cols, BATCH_SIZE)
        print(f"   {len(group_counts)} grup, {len(dominant_category_by_matgrp)} MATGRP icin baskin kategori hesaplandi.\n")

        check_hakmatxlang_languages()
        print()

        print("3/5 Degisen/yeni/kapsam-disi-kalan malzemeler tespit ediliyor (CHANGEDAT karsilastirmasi)...")
        active_materials = _fetch_active_material_set(cols) or set()
        changed_at_map = _fetch_changed_at_map()
        removed_materials = set(stored.keys()) - active_materials
        # Saat farki/es zamanlama payi: Oracle CHANGEDAT ile yerel analyzed_at
        # (UTC, naive) TAM AYNI saat diliminde olmayabilir - kucuk bir tampon
        # (5 dk) ile "degisikligi kacirma" riski azaltilir, kabul edilen
        # kucuk maliyeti ise cok az sayida malzemenin GEREKSIZ yere de olsa
        # yeniden islenmesidir (yanlis negatiften cok daha az sakincali).
        CLOCK_SKEW_BUFFER = timedelta(minutes=5)
        changed_materials: list[str] = []
        for material in active_materials:
            stored_at_str = stored.get(material)
            if stored_at_str is None:
                changed_materials.append(material)  # yeni malzeme
                continue
            latest = changed_at_map.get(material)
            if latest is None:
                continue  # degisiklik sinyali yok - mevcut skor korunur (Karar #4: basit yaklasim)
            try:
                stored_at = datetime.fromisoformat(stored_at_str.replace(" ", "T", 1))
            except ValueError:
                changed_materials.append(material)  # eski/parse edilemeyen kayit - guvenli taraf: yeniden isle
                continue
            if latest > stored_at - CLOCK_SKEW_BUFFER:
                changed_materials.append(material)
        print(
            f"   Aktif kapsam: {len(active_materials)} malzeme. Yeni/degisen: {len(changed_materials)}. "
            f"Kapsam disi kalan (silinecek): {len(removed_materials)}.\n"
        )

        if removed_materials:
            _delete_local_materials(removed_materials)

        print("4/5 Degisen malzemeler icin skor yeniden hesaplaniyor (kucuk gruplar halinde - Oracle IN-list siniri)...")
        total_reprocessed = 0
        CHUNK_SIZE = 900  # Oracle'in ~1000 elemanlik IN-list sinirinin altinda
        for i in range(0, len(changed_materials), CHUNK_SIZE):
            chunk = changed_materials[i : i + CHUNK_SIZE]
            basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material, descriptions_by_texttype_material = fetch_all_data(
                cols, materials_filter=chunk
            )
            materials = list(basic_by_material.keys())
            extra_signals = fetch_extra_signals(materials_filter=chunk)
            results, _issue_type_counter = compute_scores(
                materials, basic_by_material, descriptions_by_material, unit_by_material, cols,
                dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples,
                extra_signals, descriptions_by_texttype_material,
            )
            write_local_results(results)
            total_reprocessed += len(results)
            print(f"   [delta] {total_reprocessed}/{len(changed_materials)} malzeme yeniden hesaplandi ve yazildi.")
        print(f"\n   Toplam {total_reprocessed} malzeme yeniden hesaplandi, {len(removed_materials)} malzeme kapsam disi kaldigi icin silindi.\n")

        stored_count = len(_read_stored_materials())
        if stored_count != len(active_materials):
            print(
                f"   [UYARI] Yerel depoda {stored_count} malzeme var ama aktif kapsamda {len(active_materials)} "
                "malzeme olmali - incelenmeli."
            )
        else:
            print(f"   [dogrulama] Yerel depodaki malzeme sayisi ({stored_count}) aktif kapsamla eslesiyor.")

        print("5/5 Ozet, yerel deponun GUNCEL/TAM durumundan yeniden hesaplaniyor (sadece bu calistirmada degisenlerden degil)...")
        summary = _build_summary_from_store()
        materials_sample_for_portfolio = None
    else:
        if delta_mode:
            print("Not: yerel depoda kayit yok - ilk calistirma icin DELTA atlanip TAM analiz yapiliyor.\n")
        print(f"Not: TAM calistirma - {BATCH_SIZE} malzemelik parcalar halinde, iki gecisli (once global istatistik, sonra skor) islenecek.\n")

        print("2/5 PASS 1: mukerrer risk / siniflandirma icin global istatistikler hesaplaniyor (hafif, TUM malzemeler batch batch taranir)...")
        dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples, batch_ranges = compute_global_stats(cols, BATCH_SIZE)
        print(f"   {len(group_counts)} grup, {len(dominant_category_by_matgrp)} MATGRP icin baskin kategori hesaplandi.\n")

        check_hakmatxlang_languages()
        print()

        # PASS 2_WORKERS: batch_ranges PASS 1'den ONCEDEN biliniyor ve
        # BIRBIRINDEN BAGIMSIZ (her biri kendi material_range'ine gore
        # filtreli, ayri bir Oracle sorgu seti) - bu yuzden 2 batch AYNI ANDA
        # (ayri thread'lerde) fetch+skor hesaplayabilir. SQLite'a YAZMA
        # (write_local_results) ve accumulator.add_batch() ise SADECE ANA
        # THREAD'de, sonuclar geldikce SIRAYLA yapilir (SQLite'in tek-yazarli
        # dogasina ve accumulator'un thread-safe OLMAMASINA uygun). 2 secildi
        # (daha fazla degil): connection pool max=16, her batch kendi icinde
        # zaten fetch_extra_signals ile max_workers=8 kullaniyor - 2 batch x 8
        # = 16, pool limitiyle tam eslesiyor, fazlasi kuyruklamaya/gecikmeye
        # yol acar, kazanc saglamaz.
        PASS2_WORKERS = 2

        def _process_batch(material_range: tuple) -> tuple[list[dict], Counter]:
            basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material, descriptions_by_texttype_material = fetch_all_data(
                cols, material_range=material_range
            )
            materials = list(basic_by_material.keys())
            extra_signals = fetch_extra_signals(material_range=material_range)
            return compute_scores(
                materials, basic_by_material, descriptions_by_material, unit_by_material, cols,
                dominant_category_by_matgrp, dominant_spec_table_by_matgrp, group_counts, group_samples,
                extra_signals, descriptions_by_texttype_material,
            )

        print("3/5 PASS 2: her parca icin tam veri okunuyor, skorlanip yerel dosyaya aninda yaziliyor...")
        ensure_local_store()
        _clear_local_store()
        accumulator = SummaryAccumulator()
        total_materials = 0
        with ThreadPoolExecutor(max_workers=PASS2_WORKERS) as pass2_executor:
            future_to_range = {
                pass2_executor.submit(_process_batch, (lo, hi)): (lo, hi, count)
                for lo, hi, count in batch_ranges
            }
            for batch_no, future in enumerate(as_completed(future_to_range), start=1):
                lo, hi, count = future_to_range[future]
                results, issue_type_counter = future.result()
                write_local_results(results)
                accumulator.add_batch(results, issue_type_counter)
                total_materials += len(results)
                print(f"   [pass 2/2] batch {batch_no}/{len(batch_ranges)}: {len(results)} malzeme skorlandi ve yazildi (toplam: {total_materials}, son MATERIAL: {hi!r})")

        print(f"\n   Toplam {total_materials} malzeme icin skor hesaplandi ve yazildi.\n")
        summary = accumulator.build_summary()

        # BUTUNLUK KONTROLU (Gorev #37): islenen malzeme sayisi GERCEK "aktif
        # malzeme" sayisi ile ayni mi? Degilse (orn. batch sinirlarindaki
        # MATERIAL bosluk/genislik tutarsizligi - bkz. iter_material_batches
        # DIKKAT notu - VEYA calisma sirasinda canli veride degisiklik olmasi)
        # bir uyari basilir, sessizce veri kaybi/tekrar olmaz. MATSTAT filtresi
        # aktifse (cols['matstat'] mevcutsa) karsilastirma da AYNI MATSTAT='A'
        # tanimini kullanir - aksi halde filtrelenmemis 163K ile filtrelenmis
        # ~107K karsilastirilip HER ZAMAN sahte bir uyari basardi.
        if cols.get("matstat"):
            real_count = len(_fetch_active_material_set(cols) or set())
        else:
            count_where, count_params = _build_where_clause("IASMATBASIC")
            real_count_rows = fetch_all(f"SELECT COUNT(*) AS CNT FROM {resolve_table('IASMATBASIC')}{count_where}", count_params)
            real_count = real_count_rows[0]["CNT"] if real_count_rows else None
        if real_count is not None and real_count != total_materials:
            print(
                f"   [UYARI] IASMATBASIC'te {real_count} malzeme var ama {total_materials} tanesi islendi - "
                "batch sinirlarinda malzeme atlanmis/tekrar islenmis olabilir, incelenmeli."
            )
        else:
            print(f"   [dogrulama] Islenen malzeme sayisi ({total_materials}) IASMATBASIC COUNT(*) ile eslesiyor.")

        materials_sample_for_portfolio = None  # compute_portfolio_insights icin - tam calistirmada hala filtresiz/toplu (bkz. asagidaki NOT)

    with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2, default=str)

    # NOT (Gorev #37 kapsami disi birakildi, bilinen bir sonraki adim): asagidaki
    # Portfoy Icgorusu (Gorev 27) HALA filtresiz/toplu okuyor - HAK* teknik spec
    # tablolarindan sadece IS<ALAN> bayrak kolonlarini okudugu icin (STEXT/LTEXT
    # gibi buyuk metin alanlari yok) IASMATBASIC/IASMATX kadar riskli degil, ama
    # tam olcekte hala batch'lenmemis durumda - ilk tam calistirmada bu adimin
    # suresi/bellek kullanimi gozlemlenmeli, gerekirse ayni batch mekanizmasina
    # (iter_material_batches) tasinmalidir.
    print("\nPortfoy genelinde nadir konfigurasyon secenekleri hesaplaniyor (Gorev 27)...")
    portfolio_insights = compute_portfolio_insights(materials_sample_for_portfolio)
    with open(PORTFOLIO_INSIGHTS_PATH, "w", encoding="utf-8") as f:
        json.dump(portfolio_insights, f, ensure_ascii=False, indent=2, default=str)
    print(f"   {len(portfolio_insights)} nadir opsiyon bulundu, yazildi: {PORTFOLIO_INSIGHTS_PATH}")

    print("Ozet:")
    print(f"  Toplam malzeme: {summary['total_materials']}")
    print(f"  Ortalama skorlar: {summary['average_scores']}")
    print(f"  MANUEL INCELEME gerektiren (overall < {MANUAL_REVIEW_THRESHOLD}): {summary['manual_review_required_count']}")
    print(f"  Mukerrer risk dagilimi: {summary['duplicate_risk_distribution']}")
    print("  En sik 5 sorun turu:")
    for item in summary["top_5_issue_types"]:
        print(f"    - {item['issue']}: {item['count']}")
    print(f"\n   yazildi: {SUMMARY_PATH}")
    print("\nBitti.")


if __name__ == "__main__":
    main()
