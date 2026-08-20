"""Gercek/canli veri isleyen AI ozelliklerinin (AI ile Acikla, Dogal dilde ara,
AI Rapor Ozeti, nl_query ceviricisi) TEK giris noktasi.

Bu proje TAMAMEN yerel/self-hosted Ollama uzerinden calisir - hicbir bulut AI
saglayicisi (Gemini vb.) kullanilmaz, veri hicbir zaman internete/ucuncu taraf
bir sunucuya CIKMAZ. ALLOW_LIVE_AI kapisi ve prompt/JSON ayristirma mantigi
burada tutulur; raw HTTP cagrisi app/generators/local_ai.py'dedir.

webapp.py ve app/nl_query/translator.py bu modulu import etmelidir.
"""

import json

from app.config import settings
from app.generators.local_ai import call_ollama_raw


def _raw_call(prompt: str, json_mode: bool) -> str:
    return call_ollama_raw(prompt, json_mode)


def _require_live_ai() -> None:
    if not settings.allow_live_ai:
        raise RuntimeError(
            "ALLOW_LIVE_AI=false: canli AI çağrılarına izin verilmiyor "
            "(gerçek veri dışarıya gönderilmesin diye güvenlik önlemi)."
        )


def generate_explanation(prompt: str) -> str:
    """Serbest metin bir AI yaniti ister - canli/tek seferlik aciklamalar icin
    (orn. "AI ile Acikla" butonu, AI Rapor Ozeti). Basarisiz olursa exception
    firlatir; caller (webapp.py) yakalayip kullaniciya dostane bir mesaj
    gostermelidir - "canli AI yaniti" beklenen bir ozellik icin sessiz fallback
    anlamsiz olurdu."""
    _require_live_ai()
    return _raw_call(prompt, json_mode=False)


def generate_json(prompt: str) -> dict:
    """Serbest bicimli, JSON-cikti zorunlu bir AI cagrisi - generate_filter() ve
    app/nl_query/translator.py bunun uzerine kurulur. Ayni ALLOW_LIVE_AI kapisini
    paylasir."""
    _require_live_ai()
    text = _raw_call(prompt, json_mode=True)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("AI beklenmeyen (dict olmayan) bir format döndürdü.")
    return parsed


def generate_filter(query: str) -> dict:
    """Kullanicinin dogal dilde yazdigi bir arama sorgusunu (orn. 'EN aciklamasi
    olmayan UR01 malzemeleri goster') sabit anahtarli bir filtre JSON'una cevirir -
    app/webapp.py'deki dogal dil arama ozelligi (POST /nl-search) icin.

    NOT (sertlestirme - bkz. app/nl_query/translator.py'deki ayni desen): bu
    filtre semasi SADECE EN/TR eksikligini destekler (IT/RU/ES icin kolon yok),
    ve sadece matgrp/skor/mukerrer-risk/tarih alanlarini bilir. Kullanici bu
    semanin DISINDA bir sey isterse (orn. "İtalyanca açıklaması eksik olanlar"),
    AI'in bunu sessizce yok sayip BOS/YANLIS bir filtreyle devam etmesi yerine
    acikca "unsupported" donmesi istenir - cagiran taraf (webapp.py nl_search())
    bunu yakalayip nedenini kullaniciya gosterir."""
    prompt = (
        "Kullanicinin dogal dilde yazdigi bir malzeme kalite sorgusunu, asagidaki "
        "SABIT anahtarlara sahip bir JSON filtresine cevir. Sadece gecerli JSON "
        "dondur, aciklama/markdown YOK.\n\n"
        "Anahtarlar:\n"
        '- "matgrp": malzeme grubu kodu (orn. "UR01") veya null\n'
        '- "missing_en": kullanici EN aciklamasi eksik olanlari mi istiyor (true/false)\n'
        '- "missing_tr": kullanici TR aciklamasi eksik olanlari mi istiyor (true/false)\n'
        '- "min_overall": istenen en dusuk Overall skor esigi (0-100 sayi) veya null\n'
        '- "max_overall": istenen en yuksek Overall skor esigi (0-100 sayi) veya null\n'
        '- "duplicate_risk": sadece "Orta" veya "Yuksek" istenirse bu degerlerden biri, aksi halde null\n'
        '- "created_within_days": kullanici "son N gunde acilan/olusturulan" gibi bir '
        "zaman araligi belirtiyorsa N (tam sayi, bugunden geriye kac gun), aksi halde null\n\n"
        "Cevaplanamayan sorgu icin (yukaridaki anahtarlarin HICBIRIYLE tam "
        "karsilanamiyorsa - orn. Italyanca/Rusca/Ispanyolca eksikligi, texttype-"
        "bazli (Satinalma/Satis/MRP metni) eksiklik, veya listelenmeyen baska bir "
        "alan istenirse) TAHMIN ETME/EN YAKINI SECME - bunun yerine SADECE su "
        "JSON'u dondur:\n"
        '{"unsupported": true, "reason": "<neden bu sorgunun mevcut filtrelerle '
        'karsilanamadigini 1 cumleyle Turkce acikla>"}\n\n'
        "Ornekler:\n"
        'Sorgu: "EN açıklaması olmayan UR01 malzemeleri göster"\n'
        'JSON: {"matgrp": "UR01", "missing_en": true, "missing_tr": false, "min_overall": null, "max_overall": null, "duplicate_risk": null, "created_within_days": null}\n\n'
        'Sorgu: "skoru 60 altında olan malzemeler"\n'
        'JSON: {"matgrp": null, "missing_en": false, "missing_tr": false, "min_overall": null, "max_overall": 60, "duplicate_risk": null, "created_within_days": null}\n\n'
        'Sorgu: "mükerrer riski yüksek malzemeler"\n'
        'JSON: {"matgrp": null, "missing_en": false, "missing_tr": false, "min_overall": null, "max_overall": null, "duplicate_risk": "Yuksek", "created_within_days": null}\n\n'
        'Sorgu: "son 30 günde açılan malzemeler"\n'
        'JSON: {"matgrp": null, "missing_en": false, "missing_tr": false, "min_overall": null, "max_overall": null, "duplicate_risk": null, "created_within_days": 30}\n\n'
        'Sorgu: "İtalyanca açıklaması olmayan malzemeler"\n'
        'JSON: {"unsupported": true, "reason": "Sadece İngilizce/Türkçe açıklama eksikliği filtrelenebiliyor, İtalyanca desteklenmiyor."}\n\n'
        f'Şimdi bu sorguyu çevir:\nSorgu: "{query}"\nJSON:'
    )
    return generate_json(prompt)
