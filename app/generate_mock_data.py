"""Ana script: Canias/Oracle IASMAT* tablolarina mock (yapay) test verisi uretip yazar.

Adimlar:
  1) Tablo semasini Oracle'dan okur (USER_TAB_COLUMNS - read-only metadata).
  2) Her tablo icin yerel Ollama modelinden veri uretim KURALLARI ister (10.000
     satir degil, kucuk bir kural/orn JSON'u - bkz. app/generators/mock_rules.py).
  3) Faker + bu kurallarla her tablo icin ~10.000 satirlik mock veri uretir
     (kasitli veri kalitesi sorunlari dahil - bkz. app/generators/mock_data.py).
  4) Uretilen veriyi Oracle'a toplu (bulk insert) olarak yazar.

Sadece READ_ONLY=false iken calisir (.env). Gercek Canias ERP'ye DEGIL, yerel
Oracle XE test ortamina yazmak icindir.

Calistirma:
    .venv\\Scripts\\python.exe -m app.generate_mock_data
"""

import sys
import time

from app.config import settings
from app.db import ReadOnlyViolation, bulk_insert
from app.generators.mock_rules import generate_all_rules
from app.generators.mock_data import build_all_mock_data
from app.generators.schema_info import TABLES, fetch_schema

# IASMATBASIC once yazilmali (digerleri MATERIAL FK'i buna referans verir).
INSERT_ORDER = [
    "IASMATBASIC",
    "IASMATX",
    "IASMATMOP",
    "IASMATFMS",
    "IASMATSTOCK",
    "IASMATUNITS",
    "IASMATVENDORS",
]


def main() -> None:
    if settings.read_only:
        print("HATA: READ_ONLY=true. Mock veri yazmak icin .env dosyasinda READ_ONLY=false olmali.")
        sys.exit(1)
    print(f"Hedef: {settings.oracle_dsn} (user={settings.oracle_user})\n")
    print(f"Not: kural uretimi icin yerel Ollama ({settings.ollama_host}, model={settings.ollama_model}) "
          "kullanilacak; ulasilamazsa varsayilan (fallback) kurallara dusulur.\n")

    print("1/4 Tablo semasi okunuyor (USER_TAB_COLUMNS)...")
    t0 = time.time()
    schema = fetch_schema(TABLES)
    for table, columns in schema.items():
        print(f"  - {table}: {len(columns)} kolon")
    print(f"   tamam ({time.time() - t0:.1f}s)\n")

    print("2/4 Yerel Ollama modelinden veri uretim kurallari isteniyor...")
    t0 = time.time()
    rules = generate_all_rules(schema)
    print(f"   tamam ({time.time() - t0:.1f}s)\n")

    print("3/4 Mock veri uretiliyor (Faker + kurallar)...")
    t0 = time.time()
    mock_data = build_all_mock_data(schema, rules)
    for table, data in mock_data.items():
        print(f"  - {table}: {len(data['rows'])} satir uretildi")
    print(f"   tamam ({time.time() - t0:.1f}s)\n")

    print("4/4 Oracle'a yaziliyor (bulk insert)...")
    for table in INSERT_ORDER:
        if table not in mock_data:
            continue
        data = mock_data[table]
        t0 = time.time()
        try:
            inserted = bulk_insert(table, data["columns"], data["rows"])
        except ReadOnlyViolation as exc:
            print(f"HATA: {exc}")
            sys.exit(1)
        print(f"  - {table}: {inserted} satir yazildi ({time.time() - t0:.1f}s)")

    print("\nBitti.")


if __name__ == "__main__":
    main()
