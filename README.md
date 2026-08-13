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
- `app/db/oracle_client.py` — Read-only Oracle bağlantısı ve sorgu yardımcıları. `read_only=true` iken `SELECT` dışındaki sorgular reddedilir.

## Sonraki adımlar

Gerçek bağlantı bilgileri eklendikten sonra `IASMATBASIC`, `IASMATMOP`, `IASMATX` tablolarını okuyan sorgular, kural motoru (rule engine) ve AI analiz katmanı eklenecek.
