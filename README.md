# Canias AI Malzeme Kartı Kalite Asistanı

## Kurulum

```bash
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Yapılandırma

1. `.env.example` dosyasını `.env` olarak kopyalayın.
2. Oracle/Canias bağlantı bilgilerini (`ORACLE_HOST`, `ORACLE_PORT`, `ORACLE_SERVICE_NAME`, `ORACLE_USER`, `ORACLE_PASSWORD`) doldurun.
3. `ORACLE_USER` için Oracle tarafında yalnızca `SELECT` yetkisi olan bir kullanıcı kullanılması önerilir.

## Yapı

- `app/config.py` — `.env` dosyasından okunan bağlantı ayarları (`Settings`).
- `app/db/oracle_client.py` — Oracle bağlantısı, `fetch_all` (read-only), `get_columns` (şema okuma), `bulk_insert` (toplu yazma; `READ_ONLY=false` gerektirir).
- `app/generators/` — mock veri üretimi: `schema_info.py` (şema okuma), `gemini_rules.py` (Gemini'den kural üretimi), `mock_data.py` (Faker + kurallarla satır üretimi).
- `app/generate_mock_data.py` — mock veri üretim script'i (bkz. aşağıda).

## Mock veri üretimi (yerel Oracle XE)

Gerçek Canias ERP'ye değil, yerel test Oracle instance'ına ~10.000 satırlık gerçekçi
(ve kasıtlı hatalı) mock malzeme verisi üretip yazar. Ayrıntılı mimari ve
"neden iki farklı AI kullanılıyor" açıklaması için [CLAUDE.md](CLAUDE.md) dosyasına bakın.

```bash
.venv\Scripts\python.exe -m app.generate_mock_data
```

Çalıştırmadan önce `.env` dosyasında:
- `ORACLE_HOST/PORT/SERVICE_NAME/USER/PASSWORD` doğru olmalı (yerel Oracle XE),
- `READ_ONLY=false` olmalı (yazma işlemi için gerekli),
- `GEMINI_API_KEY` tanımlı olmalı (tanımlı değilse script yine çalışır, varsayılan/fallback kurallarla üretim yapar).

## Sonraki adımlar

Mock veri üretildikten sonra `IASMATBASIC`, `IASMATMOP`, `IASMATX` tablolarını okuyan
sorgular, kural motoru (rule engine) ve AI analiz katmanı (Claude tarafı) eklenecek.
