"""TR/EN/RU endustriyel malzeme terimleri sozlugu - tek kaynak.

app/fix_iasmatx_text.py (IASMATX UPDATE/INSERT script'i), app/quality_analysis.py
(kural tabanli kalite kontrolu) ve app/webapp.py (detay sayfasi) bu listeyi ortak
kullanir; boylece TR/EN/RU eslesmesi tek bir yerden yonetilir ve scriptler
birbirinden bagimsiz calismaya devam eder (biri digerini import etmez, hepsi
sadece bu modulu import eder).

Kiril (RU) karakterlerinin bu projenin Oracle instance'ina (NLS_CHARACTERSET=
AL32UTF8) sorunsuz yazilip okunabildigi bir INSERT+SELECT round-trip testiyle
dogrulanmistir.
"""

INDUSTRIAL_TERMS: list[tuple[str, str, str]] = [
    ("CIVATA", "BOLT", "БОЛТ"),
    ("SOMUN", "NUT", "ГАЙКА"),
    ("RULMAN", "BEARING", "ПОДШИПНИК"),
    ("CONTA", "GASKET", "ПРОКЛАДКА"),
    ("VANA", "VALVE", "КЛАПАН"),
    ("VALFI", "VALVE", "КЛАПАН"),  # VANA'nin es anlamlisi (gercek yazim "VALFİ" - digerleriyle
    # tutarli olsun diye ASCII "VALFI" olarak tutuluyor, aramada zaten _TR_DEASCII_MAP ile
    # normalize ediliyor) - canli testte yakalandi (bkz. commit)
    ("FLANS", "FLANGE", "ФЛАНЕЦ"),
    ("KAYNAK ELEKTRODU", "WELDING ELECTRODE", "СВАРОЧНЫЙ ЭЛЕКТРОД"),
    ("HORTUM", "HOSE", "ШЛАНГ"),
    ("KABLO", "CABLE", "КАБЕЛЬ"),
    ("SENSOR", "SENSOR", "ДАТЧИК"),
    ("MOTOR", "MOTOR", "ДВИГАТЕЛЬ"),
    ("POMPA", "PUMP", "НАСОС"),
    ("FILTRE", "FILTER", "ФИЛЬТР"),
    ("YATAK", "BEARING", "ПОДШИПНИК"),
    ("KASNAK", "PULLEY", "ШКИВ"),
    ("KAYIS", "BELT", "РЕМЕНЬ"),
    ("DISLI", "GEAR", "ШЕСТЕРНЯ"),
    ("PISTON", "PISTON", "ПОРШЕНЬ"),
    ("SILINDIR", "CYLINDER", "ЦИЛИНДР"),
    ("VIDA", "SCREW", "ВИНТ"),
    ("PUL", "WASHER", "ШАЙБА"),
    ("ZINCIR", "CHAIN", "ЦЕПЬ"),
    ("BORU", "PIPE", "ТРУБА"),
    ("TERMOSTAT", "THERMOSTAT", "ТЕРМОСТАТ"),
    ("ROLE", "RELAY", "РЕЛЕ"),
    ("SIGORTA", "FUSE", "ПРЕДОХРАНИТЕЛЬ"),
    ("ANAHTAR", "SWITCH", "ПЕРЕКЛЮЧАТЕЛЬ"),
    ("PANEL", "PANEL", "ПАНЕЛЬ"),
    ("PANO", "PANEL", "ЩИТ"),  # PANEL'in es anlamlisi (elektrik panosu)
    ("RADYATOR", "RADIATOR", "РАДИАТОР"),
    ("KAPAK", "COVER", "КРЫШКА"),
    # Asagidaki 8 terim, gercek 107K malzemelik veride en sik gecen ama
    # sozlukte HIC olmayan terimler taranarak eklendi (bkz. commit mesaji -
    # kullanici istegi: "sadece VALFI icin degil genel olarak duzeltme
    # olmali, milyonlarca veri var"). Sirket dekantor santrifuj ureticisi
    # oldugu icin bu terimler (DEKANTOR, TAMBUR, HELEZON vb.) ozellikle
    # yuksek etki alanindaki gercek urun bilesenleri.
    ("DEKANTOR", "DECANTER", "ДЕКАНТЕР"),
    ("TAMBUR", "DRUM", "БАРАБАН"),
    ("HELEZON", "SCREW CONVEYOR", "ШНЕК"),
    ("HAZNE", "TANK", "БАК"),
    ("SAC", "SHEET METAL", "ЛИСТ"),
    ("MIL", "SHAFT", "ВАЛ"),
    ("GOVDE", "BODY", "КОРПУС"),
    ("SASE", "CHASSIS", "ШАССИ"),
]

# Hizli lookup icin: TR terim -> dogru EN/RU karsiligi ve tersleri.
TR_TO_EN: dict[str, str] = {tr: en for tr, en, ru in INDUSTRIAL_TERMS}
EN_TO_TR: dict[str, str] = {en: tr for tr, en, ru in INDUSTRIAL_TERMS}
TR_TO_RU: dict[str, str] = {tr: ru for tr, en, ru in INDUSTRIAL_TERMS}
RU_TO_TR: dict[str, str] = {ru: tr for tr, en, ru in INDUSTRIAL_TERMS}

# TR -> ES/IT karsiliklari - AYRI bir liste (INDUSTRIAL_TERMS'in 3-tuple
# yapisini BOZMAMAK icin, cunku app/fix_iasmatx_text.py bu tuple'i aynen
# unpack ediyor - mock veri uretimini etkilememek icin ayri tutuldu).
# Ayni 30 terim, ayni sira - canli testte yakalandi: "KABLO" Ispanyolca'da
# "CABINA" (kabin!) diye yanlis cevrilmisti, sozlukte ES/IT hic yoktu.
TR_ES_IT_TERMS: list[tuple[str, str, str]] = [
    ("CIVATA", "PERNO", "BULLONE"),
    ("SOMUN", "TUERCA", "DADO"),
    ("RULMAN", "RODAMIENTO", "CUSCINETTO"),
    ("CONTA", "JUNTA", "GUARNIZIONE"),
    ("VANA", "VÁLVULA", "VALVOLA"),
    ("VALFI", "VÁLVULA", "VALVOLA"),
    ("FLANS", "BRIDA", "FLANGIA"),
    ("KAYNAK ELEKTRODU", "ELECTRODO DE SOLDADURA", "ELETTRODO DI SALDATURA"),
    ("HORTUM", "MANGUERA", "TUBO FLESSIBILE"),
    ("KABLO", "CABLE", "CAVO"),
    ("SENSOR", "SENSOR", "SENSORE"),
    ("MOTOR", "MOTOR", "MOTORE"),
    ("POMPA", "BOMBA", "POMPA"),
    ("FILTRE", "FILTRO", "FILTRO"),
    ("YATAK", "RODAMIENTO", "CUSCINETTO"),
    ("KASNAK", "POLEA", "PULEGGIA"),
    ("KAYIS", "CORREA", "CINGHIA"),
    ("DISLI", "ENGRANAJE", "INGRANAGGIO"),
    ("PISTON", "PISTÓN", "PISTONE"),
    ("SILINDIR", "CILINDRO", "CILINDRO"),
    ("VIDA", "TORNILLO", "VITE"),
    ("PUL", "ARANDELA", "RONDELLA"),
    ("ZINCIR", "CADENA", "CATENA"),
    ("BORU", "TUBO", "TUBO"),
    ("TERMOSTAT", "TERMOSTATO", "TERMOSTATO"),
    ("ROLE", "RELÉ", "RELÈ"),
    ("SIGORTA", "FUSIBLE", "FUSIBILE"),
    ("ANAHTAR", "INTERRUPTOR", "INTERRUTTORE"),
    ("PANEL", "PANEL", "PANNELLO"),
    ("RADYATOR", "RADIADOR", "RADIATORE"),
    ("KAPAK", "TAPA", "COPERCHIO"),
    ("PANO", "CUADRO", "QUADRO"),
    ("DEKANTOR", "DECANTADOR", "DECANTATORE"),
    ("TAMBUR", "TAMBOR", "TAMBURO"),
    ("HELEZON", "TORNILLO SINFÍN", "COCLEA"),
    ("HAZNE", "DEPÓSITO", "SERBATOIO"),
    ("SAC", "CHAPA", "LAMIERA"),
    ("MIL", "EJE", "ALBERO"),
    ("GOVDE", "CUERPO", "CORPO"),
    ("SASE", "CHASIS", "TELAIO"),
]
TR_TO_ES: dict[str, str] = {tr: es for tr, es, it in TR_ES_IT_TERMS}
ES_TO_TR: dict[str, str] = {es: tr for tr, es, it in TR_ES_IT_TERMS}
TR_TO_IT: dict[str, str] = {tr: it for tr, es, it in TR_ES_IT_TERMS}
IT_TO_TR: dict[str, str] = {it: tr for tr, es, it in TR_ES_IT_TERMS}

# Her terimin ait oldugu urun kategorisi. app/quality_analysis.py'deki
# CLASSIFICATION kontrolu (malzeme grubu / aciklama uyumu) icin kullanilir:
# bir MATGRP'nin "baskin kategorisi" bu esleme uzerinden veri-odakli olarak
# hesaplanir (onceden tanimli MATGRP->kategori eslesmesi YOKTUR, cunku mock
# veride MATGRP kodlari rastgele atanmistir).
TERM_CATEGORIES: dict[str, str] = {
    "CIVATA": "baglanti_elemanlari",
    "SOMUN": "baglanti_elemanlari",
    "VIDA": "baglanti_elemanlari",
    "PUL": "baglanti_elemanlari",
    "KABLO": "elektrik",
    "SENSOR": "elektrik",
    "ROLE": "elektrik",
    "SIGORTA": "elektrik",
    "ANAHTAR": "elektrik",
    "PANEL": "elektrik",
    "RULMAN": "mekanik",
    "KASNAK": "mekanik",
    "KAYIS": "mekanik",
    "DISLI": "mekanik",
    "PISTON": "mekanik",
    "SILINDIR": "mekanik",
    "YATAK": "mekanik",
    "ZINCIR": "mekanik",
    "HORTUM": "akiskan",
    "BORU": "akiskan",
    "VANA": "akiskan",
    "VALFI": "akiskan",
    "FLANS": "akiskan",
    "POMPA": "akiskan",
    "FILTRE": "akiskan",
    "CONTA": "akiskan",
    "TERMOSTAT": "isi",
    "RADYATOR": "isi",
    "KAYNAK ELEKTRODU": "isi",
    "KAPAK": "isi",
    "MOTOR": "isi",
    "PANO": "elektrik",
    "DEKANTOR": "mekanik",
    "TAMBUR": "mekanik",
    "HELEZON": "mekanik",
    "MIL": "mekanik",
    "HAZNE": "akiskan",
    "SAC": "yapisal",
    "GOVDE": "yapisal",
    "SASE": "yapisal",
}
