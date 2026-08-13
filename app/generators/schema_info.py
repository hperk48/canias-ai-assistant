"""Oracle'daki mevcut IASMAT* tablolarinin kolon yapisini okur (read-only metadata).

Gercek tablolar zaten olusturuldugundan kolon adlarini burada hardcode etmek yerine
USER_TAB_COLUMNS uzerinden calisma zamaninda okuyoruz. Boylece mock veri uretici,
tablolarin gercek yapisina uyum saglar.
"""

from app.db import get_columns

TABLES = [
    "IASMATBASIC",
    "IASMATFMS",
    "IASMATMOP",
    "IASMATSTOCK",
    "IASMATUNITS",
    "IASMATVENDORS",
    "IASMATX",
]


def fetch_schema(tables: list[str] = TABLES) -> dict[str, list[dict]]:
    """Her tablo icin [{column_name, data_type, data_length, data_precision, data_scale, nullable}, ...] doner."""
    return {table: get_columns(table) for table in tables}
