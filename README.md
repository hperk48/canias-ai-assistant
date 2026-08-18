# Canias AI Malzeme Kartı Kalite Asistanı

## Kurulum

```bash
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Yapılandırma

1. `.env.example` dosyasını `.env` olarak kopyalayın.
2. Oracle/Canias bağlantı bilgilerini (`ORACLE_HOST`, `ORACLE_PORT`, `ORACLE_SERVICE_NAME`, `ORACLE_USER`, `ORACLE_PASSWORD`) doldurun.
3. `ORACLE_USER` için Oracle tarafında yalnızca `SELECT` yetkisi olan bir kullanıcı kullanılması önerilir.
4. `.env` dosyanızı daha önce oluşturduysanız ve `GEMINI_MODEL` alanı hâlâ eski bir değere (örn. `gemini-3.6-flash`) işaret ediyorsa, sürekli "AI şu an yoğun" / 503 hatası alıyorsanız bunu `gemini-2.5-flash` olarak güncellemeniz gerekebilir — daha az talep gören, kararlı bir modeldir. Yeni `.env` dosyaları zaten bu varsayılanla oluşturulur.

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

## Kalite analizi için veri çıkarma (extractor)

Oracle'daki (mock) malzeme verisinden rastgele 200 malzemelik bir örnek seçip
`IASMATBASIC`, `IASMATX`, `IASMATMOP`, `IASMATUNITS`, `IASMATFMS` tablolarından
malzeme bazında birleştirilmiş, okunaklı bir JSON raporu üretir. **Bu script
hiçbir AI/LLM API çağrısı yapmaz** — sadece veri toplar ve SQL ile kesin
hesaplanabilen istatistikleri (eksik EN çevirisi, boş STEXT, MOP'ta karşılığı
olmayan malzeme sayısı vb.) çıkarır. AI ile kalite analizi ayrı, manuel bir adımdır.

```bash
.venv\Scripts\python.exe -m app.extract_for_quality_check
```

Çıktılar `app/reports/` altına yazılır (büyük/tekrar üretilebilir olduğu için
`.gitignore`'da hariç tutulur):
- `quality_check_input.json` — malzeme bazında birleştirilmiş veri (AI analizi için girdi).
- `quality_stats.json` — SQL ile hesaplanan basit istatistikler.

## Kural tabanlı kalite analizi (tam ölçekli)

`app/quality_analysis.py`, 10.000 malzemenin **tamamı** için Completeness, Translation
(TR/EN/RU), Duplicate Risk, Classification (malzeme grubu/açıklama uyumu) ve Unit
Consistency skorlarını hesaplayıp ağırlıklı bir Overall skora indirger. **Hiçbir
AI/LLM API çağrısı yapmaz** — kurallar tamamen deterministik Python/SQL mantığıdır.

**Güvenlik:** Bu script Oracle'a **hiçbir şey yazmaz** — `IASMATBASIC`/`IASMATX`/
`IASMATMOP`/`IASMATUNITS` sadece okunur (`READ_ONLY=true` iken de çalışır). Sonuçlar
Oracle'da bir tabloya değil, yerel bir SQLite dosyasına (`app/reports/mat_quality_scores.db`)
yazılır — her çalıştırmada dosya baştan oluşturulur, tekrar tekrar çalıştırılabilir.

```bash
.venv\Scripts\python.exe -m app.quality_analysis
```

Çıktı: terminaldeki özet + `app/reports/quality_summary.json`. Ayrıntılı mimari için
[CLAUDE.md](CLAUDE.md) → "Aşama 1" bölümüne bakın.

## Sorgulama arayüzü (web)

`app/webapp.py`: kullanıcı bir malzeme numarası girer, "AI Analiz" butonuna basar,
yerel `mat_quality_scores.db` dosyasından **önceden hesaplanmış** skorları gösterir
(sayfa kendisi hiçbir skor hesaplamaz, Oracle'a bu veri için hiç bağlanmaz — önce
`app.quality_analysis` çalıştırılmış olmalı). Malzeme detay sayfasındaki "Açıklamalar"
bölümü için TR/EN/RU metnini canlı ve salt-okunur olarak `IASMATX`'ten okur.

**"AI ile Açıkla" ve "Doğal dilde ara"** özellikleri gerçek malzeme verisini/arama
sorgunuzu Google Gemini API'sine gönderir; bu yüzden `.env` → `ALLOW_LIVE_AI`
varsayılan olarak `false`'tur ve bu iki özellik arayüzde gizlenir. Gerçek şirket
verisiyle bu özellikleri kullanmadan önce kurumunuzun veri yönetişimi onayını alıp
`ALLOW_LIVE_AI=true` yapın.

```bash
.venv\Scripts\python.exe -m app.webapp
```

Tarayıcıda `http://localhost:5000` açılır.

## Sonraki adımlar

Çıkarılan `quality_check_input.json` üzerinde AI (LLM) analiz katmanı (Claude tarafı,
manuel tetiklenen) eklenecek — mevcut `quality_analysis.py` tamamen kural tabanlı,
LLM'in yorumlama/karşılaştırma katkısı henüz yok.
