"""Kalite analizi icin Oracle'daki mock malzeme verisinden okunakli bir ornek cikartir.

Bu script SADECE veri toplar ve JSON'a yazar - hicbir AI/LLM API cagrisi YAPMAZ.
Uretilen app/reports/quality_check_input.json dosyasi, daha sonra ayrica (manuel
olarak) Claude Code'a kalite analizi yaptirmak icin girdi olarak kullanilacak.

Adimlar:
  1) IASMATBASIC'ten rastgele SAMPLE_SIZE malzeme numarasi secilir (tum tablo degil).
  2) Bu malzemelere ait IASMATBASIC/IASMATX/IASMATMOP/IASMATUNITS/IASMATFMS
     kayitlari cekilip malzeme bazinda tek bir JSON objesinde birlestirilir
     -> app/reports/quality_check_input.json
  3) SQL ile kesin olarak hesaplanabilen basit istatistikler (eksik EN cevirisi,
     bos/null STEXT, MOP'ta karsiligi olmayan malzeme sayisi vb.) ayrica
     app/reports/quality_stats.json'a yazilir.

Gercek kolon adlari (MATGRP, MATCLASS, LANGU, STEXT, LTEXT, MRPPROCESS, PLANNER, ...)
tablonun gercek yapisina gore USER_TAB_COLUMNS uzerinden dogrulanir/eslenir; bir
kolon bulunamazsa ilgili alan JSON'da null birakilir, script hata vermez.

Calistirma:
    .venv\\Scripts\\python.exe -m app.extract_for_quality_check
"""

import json
from datetime import datetime, timezone
from pathlib import Path

from app.db import fetch_all, get_columns

SAMPLE_SIZE = 200

REPORTS_DIR = Path(__file__).resolve().parent / "reports"
INPUT_PATH = REPORTS_DIR / "quality_check_input.json"
STATS_PATH = REPORTS_DIR / "quality_stats.json"

# JSON'a generic olarak dokulmesi istenmeyen yapisal/sabit kolonlar (IASMATFMS icin).
STRUCTURAL_COLUMNS = {"CLIENT", "COMPANY", "COMP_CODE", "COMPANY_CODE", "MATERIAL"}


def _resolve_column(columns: list[dict], candidates: list[str]) -> str | None:
    """Verilen aday isimlerden tabloda gercekten var olani bulur (once tam esleme, sonra icerir)."""
    names = {c["COLUMN_NAME"].upper(): c["COLUMN_NAME"] for c in columns}
    for candidate in candidates:
        if candidate in names:
            return names[candidate]
    for candidate in candidates:
        for upper_name, original in names.items():
            if candidate in upper_name:
                return original
    return None


def _in_clause(values: list[str], prefix: str) -> tuple[str, dict]:
    placeholders = ", ".join(f":{prefix}{i}" for i in range(len(values)))
    params = {f"{prefix}{i}": v for i, v in enumerate(values)}
    return placeholders, params


def pick_sample_materials(size: int = SAMPLE_SIZE) -> list[str]:
    rows = fetch_all(
        """
        SELECT MATERIAL FROM (
            SELECT MATERIAL FROM IASMATBASIC ORDER BY DBMS_RANDOM.VALUE
        ) WHERE ROWNUM <= :sample_size
        """,
        {"sample_size": size},
    )
    return [r["MATERIAL"] for r in rows]


def resolve_columns() -> dict:
    schema = {
        table: get_columns(table)
        for table in ("IASMATBASIC", "IASMATX", "IASMATMOP", "IASMATUNITS", "IASMATFMS")
    }
    resolved = {
        "matgrp": _resolve_column(schema["IASMATBASIC"], ["MATGRP", "MATERIAL_GROUP", "MAT_GROUP"]),
        "matclass": _resolve_column(schema["IASMATBASIC"], ["MATCLASS", "MATERIAL_CLASS", "MAT_CLASS", "MTART"]),
        "langu": _resolve_column(schema["IASMATX"], ["LANGU", "LANG_CODE", "LANG"]),
        "stext": _resolve_column(schema["IASMATX"], ["STEXT", "SHORT_TEXT", "SHORT_DESCR"]),
        "ltext": _resolve_column(schema["IASMATX"], ["LTEXT", "LONG_TEXT", "LONG_DESCR"]),
        "mrpprocess": _resolve_column(schema["IASMATMOP"], ["MRPPROCESS", "MRP_PROCESS", "DISPO"]),
        "planner": _resolve_column(schema["IASMATMOP"], ["PLANNER", "MRP_PLANNER", "DISPO_PLANNER"]),
        "unit": _resolve_column(schema["IASMATUNITS"], ["UNIT", "BIRIM", "MEINH"]),
        "fms_extra_columns": [
            c["COLUMN_NAME"] for c in schema["IASMATFMS"] if c["COLUMN_NAME"].upper() not in STRUCTURAL_COLUMNS
        ],
    }
    return resolved


def fetch_basic(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    select_cols = ["MATERIAL"] + [c for c in (cols["matgrp"], cols["matclass"]) if c]
    rows = fetch_all(
        f"SELECT {', '.join(select_cols)} FROM IASMATBASIC WHERE MATERIAL IN ({in_clause})",
        in_params,
    )
    return {r["MATERIAL"]: r for r in rows}


def fetch_descriptions(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    langu_col, stext_col, ltext_col = cols["langu"], cols["stext"], cols["ltext"]
    result: dict[str, dict] = {}
    if not langu_col or not (stext_col or ltext_col):
        return result

    select_cols = ["MATERIAL", langu_col] + [c for c in (stext_col, ltext_col) if c]
    rows = fetch_all(
        f"SELECT {', '.join(select_cols)} FROM IASMATX WHERE MATERIAL IN ({in_clause})",
        in_params,
    )
    for row in rows:
        result.setdefault(row["MATERIAL"], {})[row[langu_col]] = {
            "short_text": row.get(stext_col) if stext_col else None,
            "long_text": row.get(ltext_col) if ltext_col else None,
        }
    return result


def fetch_mrp(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    mrpprocess_col, planner_col = cols["mrpprocess"], cols["planner"]
    result: dict[str, dict] = {}
    if not (mrpprocess_col or planner_col):
        return result

    select_cols = ["MATERIAL"] + [c for c in (mrpprocess_col, planner_col) if c]
    rows = fetch_all(
        f"SELECT {', '.join(select_cols)} FROM IASMATMOP WHERE MATERIAL IN ({in_clause})",
        in_params,
    )
    for row in rows:
        result[row["MATERIAL"]] = {
            "mrp_process": row.get(mrpprocess_col) if mrpprocess_col else None,
            "planner": row.get(planner_col) if planner_col else None,
        }
    return result


def fetch_units(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    unit_col = cols["unit"]
    if not unit_col:
        return {}
    rows = fetch_all(
        f"SELECT MATERIAL, {unit_col} FROM IASMATUNITS WHERE MATERIAL IN ({in_clause})",
        in_params,
    )
    return {r["MATERIAL"]: r[unit_col] for r in rows}


def fetch_fms(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    extra_cols = cols["fms_extra_columns"]
    if not extra_cols:
        return {}
    select_cols = ["MATERIAL"] + extra_cols
    rows = fetch_all(
        f"SELECT {', '.join(select_cols)} FROM IASMATFMS WHERE MATERIAL IN ({in_clause})",
        in_params,
    )
    return {r["MATERIAL"]: {k: v for k, v in r.items() if k != "MATERIAL"} for r in rows}


def compute_stats(materials: list[str], in_clause: str, in_params: dict, cols: dict) -> dict:
    """SQL ile kesin hesaplanabilen basit kalite istatistikleri (AI gerektirmez)."""
    stats: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sample_size": len(materials),
    }
    langu_col, stext_col, matgrp_col = cols["langu"], cols["stext"], cols["matgrp"]

    if langu_col:
        rows = fetch_all(
            f"""
            SELECT COUNT(*) AS CNT FROM IASMATBASIC b
            WHERE b.MATERIAL IN ({in_clause})
              AND NOT EXISTS (
                  SELECT 1 FROM IASMATX x WHERE x.MATERIAL = b.MATERIAL AND x.{langu_col} = 'EN'
              )
            """,
            in_params,
        )
        stats["missing_en_translation_count"] = rows[0]["CNT"]

    if langu_col and stext_col:
        rows = fetch_all(
            f"""
            SELECT COUNT(*) AS CNT FROM IASMATBASIC b
            WHERE b.MATERIAL IN ({in_clause})
              AND NOT EXISTS (
                  SELECT 1 FROM IASMATX x
                  WHERE x.MATERIAL = b.MATERIAL AND x.{langu_col} = 'TR'
                    AND x.{stext_col} IS NOT NULL AND TRIM(x.{stext_col}) IS NOT NULL
              )
            """,
            in_params,
        )
        stats["missing_or_empty_tr_short_text_count"] = rows[0]["CNT"]

    if matgrp_col:
        rows = fetch_all(
            f"""
            SELECT COUNT(*) AS CNT FROM IASMATBASIC b
            WHERE b.MATERIAL IN ({in_clause})
              AND b.{matgrp_col} IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM IASMATMOP m WHERE m.MATERIAL = b.MATERIAL
              )
            """,
            in_params,
        )
        stats["matgrp_set_but_missing_in_mop_count"] = rows[0]["CNT"]

    return stats


def main() -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    print(f"1/4 IASMATBASIC'ten rastgele {SAMPLE_SIZE} malzeme seciliyor...")
    materials = pick_sample_materials(SAMPLE_SIZE)
    print(f"   {len(materials)} malzeme secildi.\n")
    in_clause, in_params = _in_clause(materials, "m")

    print("2/4 Tablo semasi okunuyor ve kolon eslemesi cozuluyor...")
    cols = resolve_columns()
    print(f"   IASMATBASIC: MATGRP={cols['matgrp']}, MATCLASS={cols['matclass']}")
    print(f"   IASMATX: LANGU={cols['langu']}, STEXT={cols['stext']}, LTEXT={cols['ltext']}")
    print(f"   IASMATMOP: MRPPROCESS={cols['mrpprocess']}, PLANNER={cols['planner']}")
    print(f"   IASMATUNITS: UNIT={cols['unit']}\n")

    print("3/4 Malzeme bazinda veriler cekiliyor ve birlestiriliyor...")
    basic_by_material = fetch_basic(materials, in_clause, in_params, cols)
    descriptions_by_material = fetch_descriptions(materials, in_clause, in_params, cols)
    mrp_by_material = fetch_mrp(materials, in_clause, in_params, cols)
    unit_by_material = fetch_units(materials, in_clause, in_params, cols)
    fms_by_material = fetch_fms(materials, in_clause, in_params, cols)

    materials_out = []
    for material in materials:
        basic = basic_by_material.get(material, {})
        materials_out.append({
            "material": material,
            "material_group": basic.get(cols["matgrp"]) if cols["matgrp"] else None,
            "material_class": basic.get(cols["matclass"]) if cols["matclass"] else None,
            "descriptions": descriptions_by_material.get(material, {}),
            "mrp": mrp_by_material.get(material),
            "unit": unit_by_material.get(material),
            "fms": fms_by_material.get(material),
        })

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sample_size": len(materials_out),
        "materials": materials_out,
    }
    with open(INPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2, default=str)
    print(f"   yazildi: {INPUT_PATH}\n")

    print("4/4 Istatistiksel kontroller hesaplaniyor (SQL, AI gerektirmez)...")
    stats = compute_stats(materials, in_clause, in_params, cols)
    with open(STATS_PATH, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2, default=str)
    for key, value in stats.items():
        print(f"   {key}: {value}")
    print(f"   yazildi: {STATS_PATH}\n")

    print("Bitti.")


if __name__ == "__main__":
    main()
