"""Malzeme kalite asistani AI ozelliklerinin PROMPT URETME fonksiyonlari.

Bu modul SAF fonksiyonlardir - Flask'a, Oracle'a, SQLite'a bagli degildir,
sadece prompt metni uretir/doner. Veri okuma + route mantigi app/webapp.py'de,
gercek AI cagrisi app/generators/live_ai.py'dedir (ALLOW_LIVE_AI kapisi de
orada). Boylece her yeni "AI ile X" ozelligi icin prompt tasarimi, veri erisimi
ve guvenlik kontrolu birbirinden ayri, test edilebilir katmanlarda kalir.

TASARIM SINIRI: Bu prompt'lar kalite skorlarini (Completeness/Translation/
Duplicate Risk/Classification/Unit Consistency) DEGISTIRMEZ - hepsi detay
sayfasinda/dashboard'da TALEP UZERINE calisan, ek bilgi/gorus sunan ozelliklerdir.
quality_analysis.py hala hicbir AI cagrisi yapmaz (bkz. o dosyanin docstring'i).

COKLU DIL (kullanici talebiyle eklendi): her prompt olusturucu artik bir
`lang` parametresi alir (varsayilan "tr"). Modele verilen SAHNE/GOREV
aciklamalari Turkce kalir (llama3.1 gibi modeller talimati hangi dilde
olursa olsun anliyor) - sadece MODELIN URETECEGI CEVABIN format etiketleri
(DURUM/GEREKCE/vb.) ve acik bir "cevabini X dilinde yaz" talimati dile
gore degisir. Boylece kullaniciya gosterilen NIHAI metin (etiketler +
modelin yazdigi gerekce/aciklama) hedef dilde cikar, ama prompt'un
kendisini 5 kez bastan yazmaya gerek kalmaz."""

LANGUAGE_LABELS = {"T": "Türkçe", "E": "İngilizce", "I": "İtalyanca", "S": "İspanyolca", "RU": "Rusça"}

SUPPORTED_UI_LANGS = ("tr", "en", "ru", "it", "es")

# Modelin cevabinda kullanacagi format etiketleri/degerleri, dile gore.
_L = {
    "tr": dict(
        status="DURUM", reason="GEREKÇE", consistent="TUTARLI", inconsistent="TUTARSIZ",
        undetermined="DEĞERLENDİRİLEMEDİ", readable="OKUNAKLI", hard_to_read="OKUNMASI ZOR",
        conflicting="ÇELİŞKİLİ", dup_candidates="MÜKERRER ADAYLARI", none_word="yok",
        product_type="ÜRÜN TİPİ", consistent_with_group="GRUP İLE TUTARLI MI", yes="EVET", no="HAYIR",
        suggested_alt="ÖNERİLEN ALTERNATİF(LER)",
        lang_names={"T": "Türkçe", "E": "İngilizce", "I": "İtalyanca", "S": "İspanyolca", "RU": "Rusça"},
        write_in=None,
        self_name="Türkçe",
    ),
    "en": dict(
        status="STATUS", reason="REASON", consistent="CONSISTENT", inconsistent="INCONSISTENT",
        undetermined="UNDETERMINED", readable="READABLE", hard_to_read="HARD TO READ",
        conflicting="CONFLICTING", dup_candidates="DUPLICATE CANDIDATES", none_word="none",
        product_type="PRODUCT TYPE", consistent_with_group="CONSISTENT WITH GROUP", yes="YES", no="NO",
        suggested_alt="SUGGESTED ALTERNATIVE(S)",
        lang_names={"T": "Turkish", "E": "English", "I": "Italian", "S": "Spanish", "RU": "Russian"},
        write_in=(
            "ÖNEMLİ: Aşağıdaki açıklama/gerekçe metnini SADECE İngilizce yaz, Türkçe yazma. "
            "IMPORTANT: Write the reason/explanation text ONLY in English, not Turkish."
        ),
        self_name="English",
    ),
    "ru": dict(
        status="СТАТУС", reason="ОБОСНОВАНИЕ", consistent="СОГЛАСОВАНО", inconsistent="НЕСОГЛАСОВАНО",
        undetermined="НЕ ОПРЕДЕЛЕНО", readable="ЧИТАЕМО", hard_to_read="ТРУДНО ЧИТАТЬ",
        conflicting="ПРОТИВОРЕЧИВО", dup_candidates="КАНДИДАТЫ НА ДУБЛИКАТ", none_word="нет",
        product_type="ТИП ПРОДУКТА", consistent_with_group="СОГЛАСУЕТСЯ С ГРУППОЙ", yes="ДА", no="НЕТ",
        suggested_alt="ПРЕДЛАГАЕМАЯ АЛЬТЕРНАТИВА(Ы)",
        lang_names={"T": "турецкий", "E": "английский", "I": "итальянский", "S": "испанский", "RU": "русский"},
        write_in=(
            "ÖNEMLİ: Aşağıdaki açıklama/gerekçe metnini SADECE Rusça yaz, Türkçe yazma. "
            "ВАЖНО: Напиши текст обоснования ТОЛЬКО на русском языке, не на турецком."
        ),
        self_name="русский",
    ),
    "it": dict(
        status="STATO", reason="MOTIVAZIONE", consistent="COERENTE", inconsistent="INCOERENTE",
        undetermined="NON VALUTABILE", readable="LEGGIBILE", hard_to_read="DIFFICILE DA LEGGERE",
        conflicting="IN CONTRASTO", dup_candidates="CANDIDATI DUPLICATI", none_word="nessuno",
        product_type="TIPO DI PRODOTTO", consistent_with_group="COERENTE CON IL GRUPPO", yes="SÌ", no="NO",
        suggested_alt="ALTERNATIVA/E SUGGERITA/E",
        lang_names={"T": "turco", "E": "inglese", "I": "italiano", "S": "spagnolo", "RU": "russo"},
        write_in=(
            "ÖNEMLİ: Aşağıdaki açıklama/gerekçe metnini SADECE İtalyanca yaz, Türkçe yazma. "
            "IMPORTANTE: Scrivi il testo della motivazione SOLO in italiano, non in turco."
        ),
        self_name="italiano",
    ),
    "es": dict(
        status="ESTADO", reason="MOTIVO", consistent="COHERENTE", inconsistent="INCOHERENTE",
        undetermined="NO EVALUABLE", readable="LEGIBLE", hard_to_read="DIFÍCIL DE LEER",
        conflicting="CONTRADICTORIO", dup_candidates="CANDIDATOS A DUPLICADO", none_word="ninguno",
        product_type="TIPO DE PRODUCTO", consistent_with_group="COHERENTE CON EL GRUPO", yes="SÍ", no="NO",
        suggested_alt="ALTERNATIVA(S) SUGERIDA(S)",
        lang_names={"T": "turco", "E": "inglés", "I": "italiano", "S": "español", "RU": "ruso"},
        write_in=(
            "ÖNEMLİ: Aşağıdaki açıklama/gerekçe metnini SADECE İspanyolca yaz, Türkçe yazma. "
            "IMPORTANTE: Escribe el texto del motivo SOLO en español, no en turco."
        ),
        self_name="español",
    ),
}


def _l(lang: str) -> dict:
    return _L.get(lang, _L["tr"])


def _write_in_line(lang: str) -> str:
    wi = _l(lang)["write_in"]
    return f"{wi}\n" if wi else ""


def build_language_consistency_prompt(material_no: str, descriptions: dict, lang: str = "tr") -> str:
    """Farkli dillerdeki KISA aciklamalarin AYNI URUNU anlatip anlatmadigini
    degerlendirir - projenin cikis senaryosu (TR 'CIVATA' / EN 'NUT' ornegi)."""
    t = _l(lang)
    lines = []
    for l, label in LANGUAGE_LABELS.items():
        entry = descriptions.get(l) or {}
        stext = entry.get("stext")
        if stext:
            lines.append(f"{label}: {stext}")
    desc_block = "\n".join(lines) if lines else "(hiçbir dilde açıklama yok)"
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıda aynı malzemenin farklı "
        "dillerdeki KISA açıklamaları var. Bunların gerçekten AYNI ÜRÜNÜ anlatıp "
        "anlatmadığını değerlendir - kelime kelime çeviri değil, ANLAMSAL tutarlılık "
        "arıyoruz (örn. Türkçe 'CIVATA' ile İngilizce 'NUT' FARKLI ürünlerdir, bu bir "
        "tutarsızlıktır).\n\n"
        f"Malzeme: {material_no}\n{desc_block}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['status']}: {t['consistent']} veya {t['inconsistent']} veya {t['undetermined']} (tek dil varsa)\n"
        f"{t['reason']}: <1-2 cümlelik açıklama>"
    )


def build_translation_suggestion_prompt(
    material_no: str, reference_text: str, missing_langs: list[str], lang: str = "tr"
) -> str:
    """T (referans) aciklamadan, eksik olan diger diller icin TASLAK ceviri uretir.
    Oracle'a asla yazilmaz - sadece veri giris ekibine oneri olarak gosterilir.

    NOT: Buradaki `missing_langs` (T/E/I/S/RU) IASMATX'in kendi sabit dil kodlaridir
    ve `lang` (arayuz/AI cevap dili) ile KARISTIRILMAMALI - biri malzeme aciklamasinin
    hangi dilde eksik oldugunu, digeri AI'in yorum/etiket dilini belirler."""
    t = _l(lang)
    target_names = t["lang_names"]
    labels = ", ".join(target_names[l] for l in missing_langs)
    format_lines = "\n".join(f"{target_names[l].upper()}: <taslak çeviri>" for l in missing_langs)
    return (
        "Sen bir ERP master data çeviri asistanısın. Aşağıdaki Türkçe KISA malzeme "
        f"açıklaması için {labels} DİLLERİNDE, teknik/endüstriyel terminolojiye uygun "
        "TASLAK çeviriler öner. Bu taslaklar doğrudan sisteme yazılmayacak, sadece "
        "veri giriş ekibine öneri olarak gösterilecek - bu yüzden emin olmadığın "
        "terimlerde de en makul tahminini ver.\n\n"
        "ÖNEMLİ: Büyük harfli kısaltma/kod gibi görünen ifadeleri (örn. kablo/malzeme "
        "standart kodları - 'LIYCY', 'H05VV-F' gibi, model numaraları, ölçü birimi "
        "kısaltmaları) KELİME OLARAK ÇEVİRMEYE ÇALIŞMA, olduğu gibi bırak - bunlar "
        "gerçek dil kelimeleri DEĞİLDİR, tesadüfen bir kelimeye benzeseler bile "
        "(örn. 'LIYCY' bir kablo standardıdır, kumaşla/'LYCRA' ile hiçbir ilgisi yoktur).\n\n"
        f"Malzeme: {material_no}\n"
        f"Türkçe açıklama: {reference_text}\n\n"
        f"Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n{format_lines}"
    )


def build_single_translation_draft_prompt(material_no: str, reference_text: str, target_lang_label: str) -> str:
    """build_translation_suggestion_prompt ile ayni is (TR referanstan taslak
    ceviri), ama TEK bir dil icin ve etiket/format on eki OLMADAN duz metin
    doner - maker-checker yazma akisinda (bkz. app/translation_writeback.py)
    dogrudan duzenlenebilir bir metin kutusuna konulacagi icin, ayristirma
    gerektirmeyen SADE bir cikti gerekiyor."""
    return (
        "Sen bir ERP master data çeviri asistanısın. Aşağıdaki Türkçe KISA malzeme "
        f"açıklaması için {target_lang_label} dilinde, teknik/endüstriyel "
        "terminolojiye uygun TASLAK bir çeviri öner. SADECE çeviriyi yaz, başka "
        "hiçbir şey ekleme - tırnak işareti yok, açıklama yok, başlık/etiket yok "
        "('Malzeme:', 'Material:' veya benzeri hiçbir önek KULLANMA). Yanıtın "
        "TAMAMI, doğrudan IASMATX.STEXT alanına yazılacak tek satırlık metnin "
        "kendisi olmalı.\n\n"
        "ÖNEMLİ: Büyük harfli kısaltma/kod gibi görünen ifadeleri (örn. kablo/malzeme "
        "standart kodları - 'LIYCY', 'H05VV-F' gibi, model numaraları, ölçü birimi "
        "kısaltmaları) KELİME OLARAK ÇEVİRMEYE ÇALIŞMA, olduğu gibi bırak - bunlar "
        "gerçek dil kelimeleri DEĞİLDİR, tesadüfen bir kelimeye benzeseler bile "
        "(örn. 'LIYCY' bir kablo standardıdır, kumaşla/'LYCRA' ile hiçbir ilgisi yoktur). "
        "Bu taslak, insan onayından sonra doğrudan Oracle'a yazılacağı için bu kural "
        "özellikle önemli.\n\n"
        f"Malzeme: {material_no}\n"
        f"Türkçe açıklama: {reference_text}"
    )


def build_semantic_duplicate_prompt(
    material_no: str, own_text: str, peers: list[tuple[str, str]], lang: str = "tr"
) -> str:
    """Ayni MATGRP'deki diger malzemelerle karsilastirip, farkli kelimelerle yazilmis
    ama ayni fiziksel urunu tarif eden (muhtemel mukerrer) olanlari belirler - saf
    kelime eslesmesine dayanan algoritmik kontrolun yakalayamadigi durumlar icin."""
    t = _l(lang)
    peer_lines = "\n".join(f"- {m}: {desc}" for m, desc in peers)
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıdaki malzeme ile aynı "
        "malzeme grubundaki diğer malzemelerin KISA açıklamalarını karşılaştır. "
        "Farklı kelimelerle yazılmış olsalar bile AYNI FİZİKSEL ÜRÜNÜ tarif eden "
        "(muhtemel mükerrer kayıt) olanları belirle.\n\n"
        f"İncelenen malzeme ({material_no}): {own_text}\n\n"
        f"Aynı gruptaki diğer malzemeler:\n{peer_lines}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['dup_candidates']}: <malzeme numaralarını virgülle ayırarak yaz, yoksa '{t['none_word']}' yaz>\n"
        f"{t['reason']}: <1-2 cümlelik açıklama>"
    )


def build_readability_prompt(material_no: str, text: str, lang: str = "tr") -> str:
    """Aciklamanin 'dolu ama okunmasi zor kisaltma yigini' mi yoksa duzgun yazilmis
    bir metin mi oldugunu degerlendirir - Completeness skorunun kor noktasi."""
    t = _l(lang)
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıdaki malzeme kısa "
        "açıklamasının, bir satın alma/kalite uzmanının rahatça okuyup anlayabileceği "
        "DÜZGÜN YAZILMIŞ bir metin mi, yoksa anlaşılması zor bir kısaltma/harf yığını "
        "mı olduğunu değerlendir.\n\n"
        f"Malzeme: {material_no}\n"
        f"Açıklama: {text}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['status']}: {t['readable']} veya {t['hard_to_read']}\n"
        f"{t['reason']}: <1 cümlelik açıklama>"
    )


def build_classification_prompt(
    material_no: str, text: str, matgrp: str | None, peer_texts: list[str], lang: str = "tr"
) -> str:
    """TERM_CATEGORIES sabit sozlugu yerine, aciklamadan dogrudan urun tipini
    cikarir - sozlukte olmayan gercek terimlerde de calisabilir (bilgi amaclidir,
    CLASSIFICATION skorunu degistirmez)."""
    t = _l(lang)
    peer_block = "\n".join(f"- {p}" for p in peer_texts) if peer_texts else "(örnek yok)"
    return (
        "Sen bir ERP master data sınıflandırma uzmanısın. Aşağıdaki malzeme "
        "açıklamasından, bu malzemenin GENEL ÜRÜN TİPİNİ (örn. bağlantı elemanı, "
        "elektrik/elektronik parça, hammadde, hidrolik/pnömatik parça, ambalaj vb.) "
        "tek bir ifadeyle tahmin et. Ayrıca bu malzemenin aynı grup (MATGRP) içindeki "
        "diğer malzemelerle TUTARLI bir ürün tipinde olup olmadığını değerlendir.\n\n"
        f"Malzeme: {material_no} (MATGRP={matgrp or 'bilinmiyor'})\n"
        f"Açıklama: {text}\n\n"
        f"Aynı gruptaki diğer malzeme açıklamaları (örnek):\n{peer_block}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['product_type']}: <kısa ifade>\n"
        f"{t['consistent_with_group']}: {t['yes']} veya {t['no']}\n"
        f"{t['reason']}: <1 cümlelik açıklama>"
    )


def build_alternative_suggestion_prompt(
    material_no: str, own_text: str, peers: list[tuple[str, str]], lang: str = "tr"
) -> str:
    """HAKMATALTER'de resmi bir alternatif kaydi YOKKEN, algoritmik mukerrer riski
    var olan bir malzeme icin gerekceli bir alternatif/muadil onerisi uretir -
    kural motorunun sadece kelime/grup eslesmesine bakip 'neden' diyemedigi yer."""
    t = _l(lang)
    peer_lines = "\n".join(f"- {m}: {desc}" for m, desc in peers)
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıdaki malzemenin, resmi "
        "kayıtlarda (HAKMATALTER) tanımlı bir alternatif/muadili YOK ama algoritmik "
        "kontrol bunun aynı gruptaki bazı malzemelerle mükerrer olabileceğini "
        "işaretledi. Aşağıdaki aday malzemeleri incele ve GERÇEKTEN muhtemel bir "
        "alternatif/muadil olup olmadıklarını, sebebiyle birlikte değerlendir.\n\n"
        f"İncelenen malzeme ({material_no}): {own_text}\n\n"
        f"Aday malzemeler:\n{peer_lines}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['suggested_alt']}: <malzeme numaralarını virgülle ayırarak yaz, yoksa '{t['none_word']}' yaz>\n"
        f"{t['reason']}: <1-2 cümlelik açıklama>"
    )


def build_spec_consistency_prompt(
    material_no: str, text: str, spec_table: str, spec_fields: list[tuple[str, object]], lang: str = "tr"
) -> str:
    """Turkce KISA aciklamadaki sayisal/teknik iddialarin (kapasite, guc, model
    vb.), HAK* teknik spesifikasyon tablosundaki GERCEK degerlerle tutarli olup
    olmadigini degerlendirir - completeness/translation skorlarinin gormedigi
    bir tutarlilik turu (aciklama YAZILI ama YANLIS olabilir)."""
    t = _l(lang)
    spec_lines = "\n".join(f"- {label}: {value}" for label, value in spec_fields)
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıda bir malzemenin Türkçe "
        "kısa açıklaması ile, aynı malzeme için Canias'ın teknik spesifikasyon "
        f"tablosundan ({spec_table}) okunan GERÇEK değerler var. Açıklamada geçen "
        "sayısal/teknik iddiaların (kapasite, güç, model, ağırlık vb. varsa) bu "
        "gerçek değerlerle ÇELİŞİP ÇELİŞMEDİĞİNİ değerlendir. Açıklamada o bilgi "
        "hiç geçmiyorsa bu bir çelişki DEĞİLDİR, sadece değerlendirilemez.\n\n"
        f"Malzeme: {material_no}\n"
        f"Açıklama: {text}\n\n"
        f"Teknik spesifikasyon ({spec_table}):\n{spec_lines}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['status']}: {t['consistent']} veya {t['conflicting']} veya {t['undetermined']}\n"
        f"{t['reason']}: <1-2 cümlelik açıklama>"
    )


def build_spec_duplicate_prompt(
    material_no: str, spec_table: str, own_fields: list[tuple[str, object]],
    peers: list[tuple[str, list]], lang: str = "tr",
) -> str:
    """Aciklama METNINDEN BAGIMSIZ bir mukerrer tespiti: ayni teknik spesifikasyon
    tablosundaki (orn. HAKSEPARATOR) malzemeleri, dijital kimlik karti alanlarindaki
    (MODEL/KAPASITE/GUC vb.) SAYISAL/teknik benzerlige gore karsilastirir. Farkli
    yazilmis aciklamalar ayni fiziksel makineyi gizleyebilir - bu kontrol o kor
    noktayi, aciklamaya hic bakmadan, dogrudan olcum degerleriyle yakalar."""
    t = _l(lang)
    own_lines = "\n".join(f"- {label}: {value}" for label, value in own_fields)
    peer_lines = "\n".join(
        f"- {m}: " + ", ".join(f"{label}={value}" for label, value in fields)
        for m, fields in peers
    )
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıda bir malzemenin teknik "
        f"spesifikasyon tablosundan ({spec_table}) okunan SAYISAL/teknik alan "
        "değerleri var. Aynı tablodaki diğer malzemelerin aynı alanlarıyla "
        "karşılaştır ve değerleri BİRBİRİNE ÇOK YAKIN/AYNI olanları (muhtemel "
        "mükerrer/aynı makine tipi) belirle - açıklama metnine değil, SADECE "
        "sayısal değerlere bak.\n\n"
        f"İncelenen malzeme ({material_no}):\n{own_lines}\n\n"
        f"Aynı tablodaki diğer malzemeler:\n{peer_lines}\n\n"
        f"{_write_in_line(lang)}"
        "Cevabını TAM OLARAK şu formatta ver (başka hiçbir şey yazma):\n"
        f"{t['dup_candidates']}: <malzeme numaralarını virgülle ayırarak yaz, yoksa '{t['none_word']}' yaz>\n"
        f"{t['reason']}: <1-2 cümlelik açıklama>"
    )


def build_explain_prompt_language_note(lang: str) -> str:
    """webapp.py'deki build_explain_prompt (genel 'AI ile Açıkla' ozelligi) serbest
    metin urettigi (sabit format etiketi olmadigi) icin, bu fonksiyon sadece
    ekstra bir 'su dilde yaz' talimat cumlesi doner - webapp.py bunu kendi
    prompt'unun sonuna ekler."""
    wi = _l(lang)["write_in"]
    if not wi:
        return ""
    return f"\n\n{wi}"


# Rusca/Ispanyolca'da gozlemlenen bir model siniri: llama3.1'e "DOGRUDAN bu
# dilde akil yurut" dendiginde format etiketlerini cevirse bile gerekce
# metnini sessizce Turkce yazmaya devam edebiliyor (test edildi). Ayni model
# icin "once serbestce uret, sonra SADECE cevir" gorevi cok daha guvenilir -
# ceviri, akil yurutmeden ayri, kucuk modellerin de iyi yaptigi bir is. Bu
# yuzden RU/ES icin webapp.py IKINCI bir cagriyla asagidaki prompt'u kullanir
# (EN/IT'de ilk gecis zaten guvenilir cikti, gereksiz ikinci cagriya gerek yok).
TRANSLATE_FALLBACK_LANGS = ("ru", "es")


def build_translate_prompt(text: str, lang: str) -> str:
    """Zaten uretilmis bir AI cevabini (etiketler + gerekce metni) hedef dile
    cevirir - YENI bir degerlendirme YAPMAZ, sadece verilen metni cevirir.
    Format etiketlerini/satir yapisini AYNEN korur, sadece icerigi cevirir."""
    target = _l(lang)["self_name"]
    return (
        f"Aşağıdaki metni {target} diline çevir. SADECE çeviriyi yaz, başka hiçbir "
        "şey ekleme (açıklama, giriş cümlesi, tırnak işareti vb. yok). Satır "
        "yapısını ve '<ETİKET>: <değer>' formatını AYNEN koru, sadece değerleri "
        f"ve gerekçe/açıklama cümlelerini {target} diline çevir.\n\n"
        f"{text}"
    )


def build_filtered_summary_prompt(
    filter_description: str, avg_overall: float | None, top_issues: str, count: int, lang: str = "tr"
) -> str:
    """Dashboard'daki filtre/sorgu sonuclarina (orn. belirli bir MATGRP) ozel,
    o alt-kumenin ortak sorun oruntusunu ozetleyen bir yorum uretir - AI Rapor
    Ozeti'nin (butun veri seti icin) filtrelenmis/odaklanmis versiyonu."""
    return (
        "Sen bir ERP master data kalite raporunu yorumlayan bir uzmansın. Aşağıda "
        "belirli bir filtreye uyan malzeme alt kümesinin özet istatistikleri var "
        "(bu sayılar deterministik/AI kullanılmadan hesaplandı). Bu alt kümeye özgü, "
        "3-4 cümlelik SADE bir yorum yaz - 'bu grupta özellikle neye dikkat "
        "edilmeli' tarzında. Sadece verilen sayıları yorumla, uydurma detay ekleme. "
        "Başlık/madde işareti/JSON kullanma, sadece düz metin yaz.\n\n"
        f"Filtre: {filter_description}\n"
        f"Eşleşen malzeme sayısı: {count}\n"
        f"Ortalama Overall skor: {avg_overall if avg_overall is not None else 'bilinmiyor'}\n"
        f"En sık görülen sorun türleri: {top_issues}\n"
        f"{build_explain_prompt_language_note(lang)}"
    )


def build_priority_reasons_prompt(materials: list[dict], lang: str = "tr") -> str:
    """En dusuk skorlu malzemeler icin, sadece sayisal siralama yerine, HER biri
    icin neden diger malzemelere kiyasla daha oncelikli oldugunu tek cumleyle
    aciklayan bir JSON uretir - tek AI cagrisinda toplu (N ayri cagri degil)."""
    # NOT: `lang` burada BILEREK JSON uretim promptuna karistirilmiyor - canli
    # testte gozlemlendi ki lang_note eklemek (dogrudan "X dilinde yaz" talimati)
    # kucuk modelin JSON semasini (anahtar/deger yapisini) bozabiliyor (orn.
    # RU'da anahtar olarak malzeme numarasi yerine 'MALZEME_NO' literal metnini
    # yazip tek bir kayit uretti). Bunun yerine JSON HER ZAMAN Turkce/guvenilir
    # sekilde uretilir; hedef dile cevirisi (gerekliyse) webapp.py'de AYRI bir
    # build_translate_json_prompt() cagrisiyla, JSON semasi zaten sabitlendikten
    # SONRA yapilir - bkz. build_translate_prompt docstring'indeki ayni prensip.
    lines = [f'- {m["material"]} (overall={m["overall"]}): {m["issues"]}' for m in materials]
    return (
        "Sen bir ERP master data kalite uzmanısın. Aşağıda en düşük kalite skoruna "
        "sahip malzemeler ve tespit edilen sorunları var. HER MALZEME için, neden "
        "diğer malzemelere kıyasla daha ACİL incelenmesi gerektiğini TEK CÜMLEYLE "
        "açıklayan bir JSON üret.\n\n"
        "Malzemeler:\n" + "\n".join(lines) + "\n\n"
        'SADECE şu formatta geçerli JSON döndür: {"MALZEME_NO": "gerekçe cümlesi", ...}\n'
        "Başka hiçbir metin/açıklama/markdown yazma."
    )
