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
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from app.db import fetch_all, get_columns, resolve_table
from app.generators.industrial_terms import TERM_CATEGORIES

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
        "mrpprocess": _resolve_column(schema["IASMATMOP"], ["MRPPROCESS", "MRP_PROCESS", "DISPO"]),
        "planner": _resolve_column(schema["IASMATMOP"], ["PLANNER", "MRP_PLANNER", "DISPO_PLANNER"]),
        "baseunit": _resolve_column(schema["IASMATUNITS"], ["BASEUNIT", "BASE_UNIT", "UNIT", "MEINH"]),
    }


# --------------------------------------------------------------------------
# Veri toplama. Varsayilan: TUM tablo, orneklem/IN-clause yok (10.000 satirlik
# IN listesi zaten Oracle'in ~1000 elemanlik IN-list sinirini asardi).
# Opsiyonel materials_filter verilirse (bkz. main() -> limit argumani), sadece
# o malzeme numaralarina ait kayitlar cekilir - gercek/buyuk bir sirket
# veritabaninda hizli bir deneme/test yapmak icin.
# --------------------------------------------------------------------------

def fetch_material_sample(limit: int) -> list[str]:
    """Hizli test icin IASMATBASIC'ten ilk `limit` malzeme numarasini ceker
    (rastgele/siralama garantisi yok - sadece pipeline'i hizlica denemek icin)."""
    rows = fetch_all(
        f"SELECT MATERIAL FROM {resolve_table('IASMATBASIC')} FETCH FIRST :limit ROWS ONLY",
        {"limit": limit},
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


def fetch_extra_signals(materials_filter: list[str] | None = None) -> dict:
    """Gercek sirket semasinda (HAUSTEMP) bulunan ama mock Oracle XE ortaminda
    OLMAYAN ek tablolardan (HAKMATALTER, IASMATPICTURE, IASMATVENDORS,
    IASMATSTOCK, IASMATMRPSTO, IASMATCODES, HAKBAST03REVISIONS,
    IASFORECASTPROPOSAL) tamamlayici sinyaller okur.

    Her tablo BAGIMSIZ bir try/except ile sarilidir: bu tablolar mock ortamda
    yoktur (resolve_table() ValueError firlatir), bu durumda ilgili anahtar
    None olarak kalir ve script hicbir hataya dusmeden calismaya devam eder.
    compute_scores() bir anahtarin None olup olmadigina bakarak ilgili
    kontrolu hic yapmaz - yani "tablo okunamadi" ile "malzemede kayit yok"
    birbirine karismaz (None ile bos kume/sozluk arasindaki fark onemli)."""
    signals: dict = {
        "alternates": None, "has_picture": None, "vendor_count": None,
        "has_warehouse": None, "has_mrp_params": None, "has_barcode": None,
        "last_revision": None, "forecast": None, "has_fms": None, "has_price": None,
        "supplier_min_stock": None, "tech_spec_completeness": None, "has_tech_spec_record": None,
        "tech_spec_identity": None, "spec_table_by_material": None,
    }

    where_clause = ""
    filter_params: dict = {}
    if materials_filter:
        placeholders = ", ".join(f":m{i}" for i in range(len(materials_filter)))
        filter_params = {f"m{i}": m for i, m in enumerate(materials_filter)}
        where_clause = f" WHERE MATERIAL IN ({placeholders})"

    try:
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
        signals["alternates"] = dict(alternates)
        print(f"   HAKMATALTER: {len(rows)} kayit okundu.")
    except Exception as exc:
        print(f"   [atlandi] HAKMATALTER okunamadi (mock ortamda beklenen durum): {exc}")

    try:
        rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATPICTURE')}{where_clause}", filter_params
        )
        signals["has_picture"] = {_clean_material(r["MATERIAL"]) for r in rows}
        print(f"   IASMATPICTURE: {len(rows)} malzeme icin gorsel bulundu.")
    except Exception as exc:
        print(f"   [atlandi] IASMATPICTURE okunamadi (mock ortamda beklenen durum): {exc}")

    try:
        rows = fetch_all(
            f"SELECT MATERIAL, VENDOR FROM {resolve_table('IASMATVENDORS')}{where_clause}", filter_params
        )
        vendor_sets: dict[str, set] = defaultdict(set)
        for r in rows:
            vendor_sets[_clean_material(r["MATERIAL"])].add(r.get("VENDOR"))
        signals["vendor_count"] = {m: len(v) for m, v in vendor_sets.items()}
        print(f"   IASMATVENDORS: {len(vendor_sets)} malzeme icin tedarikci kaydi bulundu.")
    except Exception as exc:
        print(f"   [atlandi] IASMATVENDORS okunamadi: {exc}")

    try:
        rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATSTOCK')}{where_clause}", filter_params
        )
        signals["has_warehouse"] = {_clean_material(r["MATERIAL"]) for r in rows}
        print(f"   IASMATSTOCK: {len(rows)} malzeme icin depo kaydi bulundu.")
    except Exception as exc:
        print(f"   [atlandi] IASMATSTOCK okunamadi: {exc}")

    try:
        rows = fetch_all(
            f"SELECT MATERIAL, MEANLEAD, NORLOT, MINLOT FROM {resolve_table('IASMATMRPSTO')}{where_clause}",
            filter_params,
        )
        has_mrp_params: set = set()
        for r in rows:
            if (r.get("MEANLEAD") or 0) > 0 or (r.get("NORLOT") or 0) > 0 or (r.get("MINLOT") or 0) > 0:
                has_mrp_params.add(_clean_material(r["MATERIAL"]))
        signals["has_mrp_params"] = has_mrp_params
        print(f"   IASMATMRPSTO: {len(has_mrp_params)} malzeme icin lead time/lot degeri > 0.")
    except Exception as exc:
        print(f"   [atlandi] IASMATMRPSTO okunamadi: {exc}")

    try:
        rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATCODES')}{where_clause}", filter_params
        )
        signals["has_barcode"] = {_clean_material(r["MATERIAL"]) for r in rows}
        print(f"   IASMATCODES: {len(rows)} malzeme icin barkod bulundu.")
    except Exception as exc:
        print(f"   [atlandi] IASMATCODES okunamadi: {exc}")

    try:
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
        signals["last_revision"] = last_revision
        print(f"   HAKBAST03REVISIONS: {len(rows)} revizyon kaydi okundu.")
    except Exception as exc:
        print(f"   [atlandi] HAKBAST03REVISIONS okunamadi: {exc}")

    try:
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
        signals["forecast"] = forecast
        print(f"   IASFORECASTPROPOSAL: {len(forecast)} malzeme icin talep tahmini okundu.")
    except Exception as exc:
        print(f"   [atlandi] IASFORECASTPROPOSAL okunamadi: {exc}")

    # IASMATFMS: malzemenin genisletilmis finans/satis/satinalma/bakim verisi
    # (PRODUCER, COUNTRY, MODELNUM, MATSALACGRP, MATPURACGRP vb. 120+ alan).
    # Hangi alanin hangi malzeme tipinde zorunlu oldugunu bilmedigimiz icin
    # (yanlis pozitif riski yuksek), SADECE kayit var/yok seviyesinde dusuk
    # riskli bir tamlik sinyali olarak kullaniliyor - tek tek alan kontrolu YOK.
    try:
        rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATFMS')}{where_clause}", filter_params
        )
        signals["has_fms"] = {_clean_material(r["MATERIAL"]) for r in rows}
        print(f"   IASMATFMS: {len(rows)} malzeme icin genisletilmis kayit bulundu.")
    except Exception as exc:
        print(f"   [atlandi] IASMATFMS okunamadi: {exc}")

    # Fiyat tablolari (IASMATACCSTDPRICE=standart, IASMATVARPRICE=degisken):
    # kullanicinin acik talimatiyla SADECE kayit var/yok seviyesinde - fiyat
    # DEGERLERI hicbir zaman okunmuyor/saklanmiyor, ticari veri hassasiyeti icin.
    try:
        std_rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATACCSTDPRICE')}{where_clause}", filter_params
        )
        var_rows = fetch_all(
            f"SELECT DISTINCT MATERIAL FROM {resolve_table('IASMATVARPRICE')}{where_clause}", filter_params
        )
        signals["has_price"] = {_clean_material(r["MATERIAL"]) for r in std_rows} | {
            _clean_material(r["MATERIAL"]) for r in var_rows
        }
        print(f"   IASMATACCSTDPRICE/IASMATVARPRICE: {len(signals['has_price'])} malzeme icin fiyat kaydi bulundu (sadece var/yok, deger okunmadi).")
    except Exception as exc:
        print(f"   [atlandi] IASMATACCSTDPRICE/IASMATVARPRICE okunamadi: {exc}")

    # HAKSUPPSTOCK: tedarikci bazli minimum stok seviyesi - kac tedarikci bu
    # malzeme icin minimum stok taahhudu vermis, bilgi amacli.
    try:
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
        signals["supplier_min_stock"] = dict(supplier_min_stock)
        print(f"   HAKSUPPSTOCK: {len(supplier_min_stock)} malzeme icin tedarikci minimum stok kaydi bulundu.")
    except Exception as exc:
        print(f"   [atlandi] HAKSUPPSTOCK okunamadi: {exc}")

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
    tech_spec_identity: dict[str, dict] = {}
    # SALES varyantlari, taban makine tipiyle ayni sinif sayilir (orn.
    # HAKSEPARATORSALES da bir "separator" makinesidir) - MATGRP dogrulamasi
    # (Gorev 23) bu normalize edilmis tablo adina gore yapilir.
    _SPEC_TABLE_NORMALIZE = {"HAKPRODUCTIONSALES": "HAKPRODUCTION", "HAKSEPARATORSALES": "HAKSEPARATOR"}
    spec_table_by_material: dict[str, str] = {}

    _SPEC_COMPLETENESS_TABLES = ["HAKPRODUCTIONSALES", "HAKSEPARATORSALES"]
    try:
        tech_spec_completeness: dict[str, dict] = {}
        for table_name in _SPEC_COMPLETENESS_TABLES:
            table_cols = get_columns(table_name)
            col_names = {c["COLUMN_NAME"] for c in table_cols}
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
            rows = fetch_all(
                f"SELECT {', '.join(select_cols)} FROM {resolve_table(table_name)}{where_clause}",
                filter_params,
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
        signals["tech_spec_completeness"] = tech_spec_completeness
        print(f"   HAKPRODUCTIONSALES/HAKSEPARATORSALES: {len(tech_spec_completeness)} malzeme icin teknik spesifikasyon tamligi hesaplandi.")
    except Exception as exc:
        print(f"   [atlandi] Teknik spesifikasyon tamligi hesaplanamadi: {exc}")

    # Diger teknik ozellik tablolari (IS<ALAN> bayragi yok, sadece kayit var/yok
    # seviyesinde degerlendirilebilir - IASMATFMS ile ayni temkinli yaklasim).
    _SPEC_PRESENCE_ONLY_TABLES = [
        "HAKPRODUCTION", "HAKPRODUCTIONGENERAL", "HAKPRODUCTIONOLIVE",
        "HAKPRODBLOWER", "HAKSCREWPRESS", "HAKSEPARATOR",
    ]
    try:
        has_tech_spec_record: set = set()
        for table_name in _SPEC_PRESENCE_ONLY_TABLES:
            table_cols = get_columns(table_name)
            col_names = {c["COLUMN_NAME"] for c in table_cols}
            headline_fields = [
                (col, label) for col, label in _TECH_SPEC_HEADLINE_FIELDS.get(table_name, [])
                if col in col_names
            ]
            select_cols = list(dict.fromkeys(["MATERIAL"] + [f for f, _ in headline_fields]))
            rows = fetch_all(
                f"SELECT DISTINCT {', '.join(select_cols)} FROM {resolve_table(table_name)}{where_clause}",
                filter_params,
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
        signals["has_tech_spec_record"] = has_tech_spec_record
        signals["tech_spec_identity"] = tech_spec_identity
        signals["spec_table_by_material"] = spec_table_by_material
        print(f"   HAKPRODUCTION/HAKSCREWPRESS/HAKSEPARATOR/vb.: {len(has_tech_spec_record)} malzeme icin teknik ozellik kaydi bulundu, {len(tech_spec_identity)} icin baslik alanlari (model/kapasite/guc) cikarildi.")
    except Exception as exc:
        print(f"   [atlandi] Teknik ozellik kayitlari okunamadi: {exc}")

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
    icine degil, ayri bir dosyaya (PORTFOLIO_INSIGHTS_PATH) yazilir."""
    where_clause = ""
    filter_params: dict = {}
    if materials_filter:
        placeholders = ", ".join(f":m{i}" for i in range(len(materials_filter)))
        where_clause = f" WHERE MATERIAL IN ({placeholders})"
        filter_params = {f"m{i}": m for i, m in enumerate(materials_filter)}

    insights: list[dict] = []
    for table_name in _PORTFOLIO_INSIGHT_TABLES:
        try:
            table_cols = get_columns(table_name)
            col_names = {c["COLUMN_NAME"] for c in table_cols}
            is_cols = sorted(n for n in col_names if n.startswith("IS") and len(n) > 2 and n[2:] in col_names)
            if not is_cols:
                continue
            rows = fetch_all(
                f"SELECT {', '.join(is_cols)} FROM {resolve_table(table_name)}{where_clause}", filter_params
            )
            total = len(rows)
            if not total:
                continue
            for is_col in is_cols:
                selected = sum(1 for r in rows if r.get(is_col))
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


def fetch_all_data(cols: dict, materials_filter: list[str] | None = None) -> tuple[dict, dict, dict, dict]:
    where_clause = ""
    filter_params: dict = {}
    if materials_filter:
        placeholders = ", ".join(f":m{i}" for i in range(len(materials_filter)))
        filter_params = {f"m{i}": m for i, m in enumerate(materials_filter)}
        where_clause = f" WHERE MATERIAL IN ({placeholders})"

    basic_select = ["MATERIAL"] + [c for c in (cols["matgrp"], cols["matclass"], cols["skunit"], cols["createdat"]) if c]
    basic_rows = fetch_all(
        f"SELECT {', '.join(basic_select)} FROM {resolve_table('IASMATBASIC')}{where_clause}", filter_params
    )
    basic_by_material = {}
    for r in basic_rows:
        r["MATERIAL"] = _clean_material(r["MATERIAL"])
        basic_by_material[r["MATERIAL"]] = r

    descriptions_by_material: dict[str, dict] = defaultdict(dict)
    if cols["langu"] and (cols["stext"] or cols["ltext"]):
        x_select = ["MATERIAL", cols["langu"]] + [c for c in (cols["stext"], cols["ltext"]) if c]
        x_rows = fetch_all(
            f"SELECT {', '.join(x_select)} FROM {resolve_table('IASMATX')}{where_clause}", filter_params
        )
        for row in x_rows:
            material = _clean_material(row["MATERIAL"])
            descriptions_by_material[material][row[cols["langu"]]] = {
                "stext": row.get(cols["stext"]) if cols["stext"] else None,
                "ltext": row.get(cols["ltext"]) if cols["ltext"] else None,
            }

    mrp_by_material: dict[str, dict] = {}
    if cols["mrpprocess"] or cols["planner"]:
        mop_select = ["MATERIAL"] + [c for c in (cols["mrpprocess"], cols["planner"]) if c]
        mop_rows = fetch_all(
            f"SELECT {', '.join(mop_select)} FROM {resolve_table('IASMATMOP')}{where_clause}", filter_params
        )
        for row in mop_rows:
            material = _clean_material(row["MATERIAL"])
            mrp_by_material[material] = {
                "mrp_process": row.get(cols["mrpprocess"]) if cols["mrpprocess"] else None,
                "planner": row.get(cols["planner"]) if cols["planner"] else None,
            }

    unit_by_material: dict[str, str] = {}
    if cols["baseunit"]:
        unit_rows = fetch_all(
            f"SELECT MATERIAL, {cols['baseunit']} FROM {resolve_table('IASMATUNITS')}{where_clause}", filter_params
        )
        unit_by_material = {_clean_material(r["MATERIAL"]): r[cols["baseunit"]] for r in unit_rows}

    return basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material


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
    if not text:
        return None
    text = str(text).strip()
    return text.split()[0].upper() if text else None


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
    extra_signals: dict | None = None,
) -> tuple[list[dict], Counter]:
    extra_signals = extra_signals or {}
    # Mukerrer risk gruplamasi: (MATGRP, MATCLASS, referans dil ilk kelimesi) ayni olan malzemeler.
    group_members: dict[tuple, list[str]] = defaultdict(list)
    material_ref_word: dict[str, str | None] = {}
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
            group_members[key].append(material)

    dominant_category_by_matgrp = compute_dominant_categories(
        materials, basic_by_material, material_ref_word, cols["matgrp"]
    )

    spec_table_by_material = extra_signals.get("spec_table_by_material") or {}
    dominant_spec_table_by_matgrp = compute_dominant_spec_tables(
        materials, basic_by_material, spec_table_by_material, cols["matgrp"]
    )

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    results = []
    issue_type_counter: Counter = Counter()

    for material in materials:
        basic_row = basic_by_material.get(material, {})
        descs = descriptions_by_material.get(material, {})

        completeness, comp_flags = score_completeness(descs)
        translation, translation_presence = score_translation(descs)

        ref_word_for_group = material_ref_word[material]
        similar_materials: list[str] = []
        if ref_word_for_group:
            key = (
                basic_row.get(cols["matgrp"]) if cols["matgrp"] else None,
                basic_row.get(cols["matclass"]) if cols["matclass"] else None,
                ref_word_for_group,
            )
            match_count = len(group_members[key]) - 1
            similar_materials = [m for m in group_members[key] if m != material][:3]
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
        for lang in LANGUAGES:
            if not comp_flags[lang]:
                label = LANGUAGE_LABELS[lang]
                issue_text = f"{label} açıklaması eksik"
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
            "flagged_issues": "; ".join(issues) if issues else None,
            "analyzed_at": now,
            # STEXT/LTEXT (5 dil) burada yerel dosyaya kaydedilir ki webapp.py
            # malzeme detay sayfasinda Oracle'a (IASMATX - milyonlarca satir
            # olabilir) canli sorgu atmasin, hep zaten islenmis bu veriyi okusun.
            "descriptions": descs,
            # Ek sinyaller de ayni sebeple yerel dosyaya kaydedilir (bkz. extras_json).
            "extras": {
                "has_picture": has_picture,
                "vendor_count": vendor_count,
                "has_warehouse": has_warehouse,
                "has_mrp_params": has_mrp_params,
                "has_barcode": has_barcode,
                "official_alternates": official_alternates,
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
    """Yerel SQLite dosyasini bastan olusturur (varsa uzerine yazar) - bu dosya
    sadece bu script tarafindan tekrar tekrar hesaplanan bir rapor cikisidir,
    kaynak veri degildir. Gercek Oracle veritabanina hicbir sey yazilmaz."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute("DROP TABLE IF EXISTS mat_quality_scores")
        cursor.execute("""
            CREATE TABLE mat_quality_scores (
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
                extras_json TEXT
            )
        """)
        conn.commit()
    finally:
        conn.close()


def write_local_results(results: list[dict]) -> int:
    conn = sqlite3.connect(QUALITY_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.executemany(
            """
            INSERT INTO mat_quality_scores
                (material, matgrp, completeness, translation, duplicate_risk,
                 classification, unit_consistency, overall, flagged_issues, created_at,
                 analyzed_at, descriptions_json, extras_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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


def main() -> None:
    # Not: Bu script Oracle'a HICBIR SEY YAZMAZ - IASMATBASIC/IASMATX/IASMATMOP/
    # IASMATUNITS sadece SELECT ile okunur, bu yuzden READ_ONLY=true iken de calisir.
    # Sonuclar yerel bir SQLite dosyasina (QUALITY_DB_PATH) yazilir.
    limit: int | None = None
    if len(sys.argv) > 1:
        try:
            limit = int(sys.argv[1])
        except ValueError:
            print(f"HATA: gecersiz limit degeri: {sys.argv[1]!r} (sayi olmali, orn: python -m app.quality_analysis 200)")
            return

    print("Not: sonuclar Oracle'a degil, yerel bir dosyaya yazilacak (app/reports/mat_quality_scores.db).\n")
    if limit:
        print(f"Not: --limit sadece ilk {limit} malzeme ile SINIRLI calisiliyor (hizli test amacli, tam analiz icin argumansiz calistirin).\n")

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    print("1/4 Tablo semasi okunuyor ve kolon eslemesi cozuluyor...")
    cols = resolve_columns()
    print(f"   IASMATBASIC: MATGRP={cols['matgrp']}, MATCLASS={cols['matclass']}, SKUNIT={cols['skunit']}")
    print(f"   IASMATX: LANGU={cols['langu']}, STEXT={cols['stext']}, LTEXT={cols['ltext']}")
    print(f"   IASMATMOP: MRPPROCESS={cols['mrpprocess']}, PLANNER={cols['planner']}")
    print(f"   IASMATUNITS: BASEUNIT={cols['baseunit']}\n")

    materials_sample = fetch_material_sample(limit) if limit else None

    print("2/5 Malzeme verisi okunuyor (IASMATBASIC, IASMATX, IASMATMOP, IASMATUNITS)...")
    basic_by_material, descriptions_by_material, mrp_by_material, unit_by_material = fetch_all_data(cols, materials_sample)
    materials = list(basic_by_material.keys())
    print(f"   {len(materials)} malzeme okundu.\n")

    print("3/5 Ek sinyaller okunuyor (HAKMATALTER, IASMATPICTURE, IASMATVENDORS, IASMATSTOCK, IASMATMRPSTO, IASMATCODES, HAKBAST03REVISIONS, IASFORECASTPROPOSAL, IASMATFMS, IASMATACCSTDPRICE/IASMATVARPRICE)...")
    print("   Not: bu tablolar mock Oracle XE ortaminda yoktur - orada bu adim tamami atlanarak devam eder.")
    extra_signals = fetch_extra_signals(materials_sample)
    check_hakmatxlang_languages()
    print()

    print("4/5 Kalite skorlari hesaplaniyor (deterministik, AI cagrisi yok)...")
    results, issue_type_counter = compute_scores(
        materials, basic_by_material, descriptions_by_material, unit_by_material, cols, extra_signals
    )
    print(f"   {len(results)} malzeme icin skor hesaplandi.\n")

    print(f"5/5 Yerel dosyaya yaziliyor ({QUALITY_DB_PATH})...")
    ensure_local_store()
    inserted = write_local_results(results)
    print(f"   {inserted} satir yazildi.\n")

    summary = build_summary(results, issue_type_counter)
    with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2, default=str)

    print("\nPortfoy genelinde nadir konfigurasyon secenekleri hesaplaniyor (Gorev 27)...")
    portfolio_insights = compute_portfolio_insights(materials_sample)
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
