Canias ortamında yapay zekayı aktif kullanmak için küçük ama gerçekten işe yarayan bir başlangıç projesi olarak şunu öneririm:
Proje: Canias AI Malzeme Kartı Kalite Asistanı
Amaç, Canias'taki malzeme ana verilerini yapay zekâ ile kontrol edip hatalı, eksik veya şüpheli kayıtları kullanıcıya açıklayan küçük bir AI servis geliştirmek.
Örneğin kullanıcı bir malzeme numarası girer:
Material: 10004567
Sistem Canias/Oracle'dan ilgili bilgileri toplar:
IASMATBASIC
IASMATMOP
IASMATX
Ardından klasik SQL kontrolleri + AI değerlendirmesi birlikte çalışır.
Örnek sonuç
Malzeme: 10004567
Durum: İncelenmeli

Tespitler:

1. İngilizce kısa açıklama bulunmuyor.
2. Rusça ürün açıklaması bulunmuyor.
3. Malzeme grubu ile açıklama arasında uyumsuzluk olabilir.
4. Satın alma birimi KG olmasına rağmen temel birim ADET.
5. Benzer malzemeler içerisinde olası mükerrer kayıt bulundu:
   10003872

AI Önerisi:

Malzeme kartının IASMATX dil kayıtları tamamlanmalı.
Ölçü birimi bilgisi satın alma ekibi tarafından kontrol edilmeli.
10003872 numaralı malzeme ile mükerrerlik kontrolü yapılmalı.
Buradaki önemli nokta şu olur:
AI doğrudan ERP verisini değiştirmez.
İlk versiyonda sadece:
Canias → SQL/API → AI → Öneri
akışı kullanılır. Böylece proje hem küçük kalır hem de üretim ERP'sine AI'ın kontrolsüz müdahalesi engellenir.
AI burada gerçekten ne yapacak?
SQL zaten "İngilizce açıklaması eksik" gibi kesin kontrolleri yapabilir. AI'ı SQL'in yapamadığı alanlarda kullanmak daha değerli olur.
Örneğin:
Material: 10004567

TR:
PASLANMAZ ÇELİK CIVATA M8X30

EN:
STAINLESS STEEL NUT M8X30
SQL açısından iki açıklama da mevcut.
Ama AI şunu yakalayabilir:
Türkçe açıklamada "CIVATA (BOLT)",
İngilizce açıklamada "NUT (SOMUN)" kullanılmış.

Dil açıklamalarının aynı ürünü ifade etmediği düşünülmektedir.
İşte burada gerçek bir AI kullanım senaryosu oluşuyor.
Daha da değerli hale getirebiliriz
AI'a aynı zamanda benzer malzemeleri verebiliriz.
Örneğin Oracle tarafında önce aday kayıtları buluruz:
10004567  PASLANMAZ CIVATA M8X30
10007821  CIVATA INOX M8 X 30
10009211  M8X30 PASLANMAZ ÇELİK CIVATA
AI bunları değerlendirip:
Muhtemel mükerrer malzeme

10004567
10007821
10009211

Benzerlik: Yüksek

Gerekçe:
- Ürün tipi aynı
- Ölçü M8x30
- Malzeme paslanmaz/inox
- Açıklamalardaki kelime sıralaması farklı

Manuel kontrol önerilir.
diyebilir.
Bu, özellikle ERP'deki yıllar içinde oluşmuş master data kirliliğinin temizlenmesinde ciddi fayda sağlayabilir.
Basit mimari
İlk PoC'yi oldukça küçük tutabiliriz:
CANIAS ERP
     |
     v
Oracle DB
     |
     v
Read-Only SQL
     |
     v
Python / FastAPI
     |
     +----------------+
     |                |
     v                v
Rule Engine        LLM API
(SQL kontrolleri)  (AI analiz)
     |                |
     +-------+--------+
             |
             v
        AI Assistant
             |
             v
       Web Arayüzü
Burada kritik tasarım prensibi:
Rule Engine = Kesin kontroller
AI = Yorumlama, karşılaştırma, sınıflandırma ve açıklama
Örneğin IASMATX içinde 20 dil/text-type kombinasyonunun bulunup bulunmadığını AI'a sormaya gerek yok. Bunu Oracle çok daha güvenilir şekilde kontrol eder.
AI ise eksikliklerin anlamını ve diğer verilerle tutarlılığını analiz eder.
1 haftalık PoC kapsamı
İlk versiyona sadece 5 kontrol koyardım:
Kontrol
Yöntem
Eksik IASMATX kayıtları
SQL
TR/EN açıklama tutarlılığı
AI
Muhtemel duplicate material
SQL + AI
Material Group / açıklama uyumu
AI
Birim / ürün açıklaması tutarlılığı
Rule + AI
Kullanıcı sadece material numarası girer ve "AI Analiz" butonuna basar.
Sonuç:
MASTER DATA AI SCORE

Material: 10004567

Completeness       85/100
Translation        60/100
Duplicate Risk     HIGH
Classification     95/100
Unit Consistency   70/100

Overall Quality
74/100

Recommended Action:
MANUAL REVIEW
Bu küçük proje başarılı olursa aynı altyapı daha sonra satın alma siparişleri, satış siparişleri, stok anomalileri, üretim emirleri, BOM, MRP sonuçları ve muhasebe kayıtları için genişletilebilir.
Hatta ikinci aşamada kullanıcı doğal dille:
"Son 30 günde açılan ve İngilizce açıklaması olmayan UR01 malzemeleri göster."
veya
"Bu malzemenin neden problemli olduğunu açıkla."
diyebilir.
Bence Canias + AI için ilk PoC açısından Master Data AI Assistant, kapsam/risk/fayda dengesi oldukça iyi bir proje olur.

## Aşama 0: Mock Veri Üretimi (yerel Oracle XE üzerinde)

Gerçek Canias ERP verisine dokunmadan, yerel Oracle XE test ortamında çalışmak için
IASMATBASIC, IASMATFMS, IASMATMOP, IASMATSTOCK, IASMATUNITS, IASMATVENDORS, IASMATX
tablolarına yapay (mock) test verisi üreten bir modül var: `app/generate_mock_data.py`.

Akış:
1. `app/generators/schema_info.py` — tabloların gerçek kolon yapısını Oracle'dan
   (`USER_TAB_COLUMNS`) çalışma zamanında okur; kolon adları kodda hardcode edilmez.
2. `app/generators/gemini_rules.py` — her tablo için Gemini'den küçük bir JSON
   **kural/örüntü seti** ister (gerçekçi değer aralıkları, kasıtlı veri kalitesi
   sorunu tanımları). 10.000 satırın tamamı Gemini'ye yazdırılmaz — bu hem yavaş
   hem pahalı olurdu.
3. `app/generators/mock_data.py` — Faker + Gemini'nin verdiği kurallarla her tablo
   için ~10.000 satır üretir; IASMATBASIC'te mükerrer/benzer kayıtlar, IASMATX'te
   eksik İngilizce çeviri ve TR/EN tutarsızlığı, IASMATMOP'ta birim tutarsızlığı gibi
   kasıtlı hataları %5-10 oranında rastgele dağıtır. MATERIAL alanları her zaman
   IASMATBASIC'te üretilen malzeme havuzuna referans verir (FK tutarlılığı).
4. `app/db/oracle_client.py` (`bulk_insert`) — üretilen veriyi toplu şekilde Oracle'a
   yazar. Script yalnızca `.env` içinde `READ_ONLY=false` iken çalışır.

### Mimari prensip: farklı AI'ları farklı roller için kullanmak

Bu projede bilinçli olarak iki farklı AI kullanılıyor, birbirinin işini yapmıyor:

- **Gemini = üretici (generator).** Mock/test verisi için gerçekçi örüntüler,
  değer aralıkları ve kasıtlı veri kalitesi senaryoları tasarlar. Ucuz, hızlı,
  yüksek hacimli/yaratıcı üretim işi için uygun.
- **Claude Code = kalite denetleyici / geliştirici asistanı.** Kod yazma,
  mimari kararlar, mock veri üretim script'inin kendisinin geliştirilmesi ve
  ileride Aşama 1'deki (bkz. yukarıdaki bölümler) malzeme kartı kalite analizinin
  yapılması bu tarafta kalıyor.

Bu ayrım kasıtlı: üretici AI ile denetleyici/analiz eden AI aynı model olursa,
üretilen veri ile onu değerlendiren mantık aynı "kör noktalara" sahip olabilir.
Farklı modeller kullanmak, PoC'nin ikinci aşamasında (AI Master Data Kalite
Asistanı) üretilen mock veri üzerindeki analizin, veriyi üreten mantıktan
bağımsız ve daha güvenilir olmasını sağlar.

## Aşama 1: Kural Tabanlı Kalite Analizi (`app/quality_analysis.py`)

Mock veri üretildikten (Aşama 0) ve `app/fix_iasmatx_text.py` ile IASMATX
açıklamaları gerçekçi terimlerle güncellendikten sonra, `app/quality_analysis.py`
10.000 malzemenin **tamamı** için kalite skorları hesaplar (`extract_for_quality_check.py`
gibi 200'lük bir örneklem değil).

Bu script, "Gemini üretti, Claude denetledi" mimarisinin son parçasıdır ve önceki
aşamalardan farklı bir prensiple çalışır: **kalite kuralları (completeness,
translation, duplicate risk, unit consistency, ağırlıklı overall skor) Claude
tarafından tasarlanmış sabit Python/SQL mantığıdır — bu script çalışırken hiçbir
LLM/AI API çağrısı yapılmaz.** Deterministiktir: aynı veri için her çalıştırmada
aynı sonucu üretir, maliyetsizdir ve tekrar tekrar çalıştırılabilir.

**Güvenlik notu (gerçek şirket veritabanına bağlanıldığında eklendi):** Script
Oracle'a **hiçbir şey yazmaz** — `IASMATBASIC`/`IASMATX`/`IASMATMOP`/`IASMATUNITS`
sadece `SELECT` ile okunur, bu yüzden bağlı kullanıcı salt-okunur (`READ_ONLY=true`)
olsa bile çalışır. Sonuçlar Oracle'da bir tabloya değil, yerel bir SQLite dosyasına
(`app/reports/mat_quality_scores.db`, her çalıştırmada baştan oluşturulur) ve
`app/reports/quality_summary.json`'a yazılır. `app/webapp.py` da skorlar için bu
yerel dosyayı okur, Oracle'a sadece malzeme detay sayfasındaki TR/EN/RU
açıklamaları göstermek için salt-okunur bağlanır.

Ayrıca `app/webapp.py`'deki "AI ile Açıkla" ve "Doğal dilde ara" özellikleri
(gerçek malzeme verisini/arama sorgusunu Gemini API'sine gönderirler) `.env` →
`ALLOW_LIVE_AI` ile kapatılabilir; varsayılan **kapalı**dır — gerçek şirket
verisiyle çalışırken kurum onayı olmadan açılmamalıdır.

Böylece PoC'nin üç katmanı netleşmiş olur:
- **Rule Engine (SQL/Python, kesin kontroller)** → `app/quality_analysis.py`
- **AI (LLM, yorumlama/karşılaştırma)** → `app/webapp.py`'deki "AI ile Açıkla"/"Doğal dilde ara" (varsayılan kapalı, `ALLOW_LIVE_AI`)
- **Üretici AI (Gemini)** → Aşama 0'daki mock veri kural üretiminde kullanılıyor, kalite analizine hiç karışmıyor