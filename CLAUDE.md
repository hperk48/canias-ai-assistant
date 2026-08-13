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