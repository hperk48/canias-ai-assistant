"""Dogrulanmis bir QueryIntent'i gercek sorguya cevirip calistirir.

AI bu adima HIC dahil degil - intent zaten translator.py + validator.py'den
gecmis (registry whitelist'ine uygun) olarak buraya gelir. source="local_sqlite"
ise app/reports/mat_quality_scores.db'ye, source="oracle" ise resolve_table()
ile nitelenmis, parametreli bir Oracle sorgusuna cevrilir.

GUVENLIK: kolon/tablo adlari (intent.columns, table.name) whitelist'ten geldigi
icin string birlestirmeyle SQL'e yazilir (yalniz bu isimler serbest kullanici
girdisi degil, registry.py'de elle tanimli sabitlerdir) - ama FILTRE DEGERLERI
(intent.filters.values()) HER ZAMAN parametreli baglanir, hicbir zaman string
birlestirmeyle SQL'e karisamaz.
"""

import sqlite3
from pathlib import Path

from app.db import fetch_all, resolve_table
from app.nl_query.registry import REGISTRY, TableSpec
from app.nl_query.validator import QueryIntent

QUALITY_DB_PATH = Path(__file__).resolve().parent.parent / "reports" / "mat_quality_scores.db"


def _table_spec(intent: QueryIntent) -> TableSpec:
    module = REGISTRY[intent.module]
    return next(t for t in module.tables if t.name == intent.table)


def _execute_local_sqlite(table: TableSpec, intent: QueryIntent, columns: tuple[str, ...]) -> list[dict]:
    where_parts = [f"{col} = ?" for col in intent.filters]
    where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    params: list = list(intent.filters.values())
    sql = f"SELECT {', '.join(columns)} FROM {table.name}{where_clause} LIMIT ?"
    params.append(intent.limit)

    conn = sqlite3.connect(QUALITY_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _execute_oracle(table: TableSpec, intent: QueryIntent, columns: tuple[str, ...]) -> list[dict]:
    where_parts = [f"{col} = :{col}" for col in intent.filters]
    where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    sql = (
        f"SELECT {', '.join(columns)} FROM {resolve_table(table.name)}"
        f"{where_clause} FETCH FIRST :row_limit ROWS ONLY"
    )
    params = dict(intent.filters)
    params["row_limit"] = intent.limit
    return fetch_all(sql, params)


def execute(intent: QueryIntent) -> list[dict]:
    """intent, cagirmadan once app.nl_query.validator.validate() ile dogrulanmis
    olmalidir - bu fonksiyon tekrar whitelist kontrolu YAPMAZ, sadece calistirir."""
    table = _table_spec(intent)
    columns = intent.columns or tuple(c.name for c in table.columns)

    if table.source == "local_sqlite":
        return _execute_local_sqlite(table, intent, columns)
    return _execute_oracle(table, intent, columns)
