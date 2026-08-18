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
    ("RADYATOR", "RADIATOR", "РАДИАТОР"),
    ("KAPAK", "COVER", "КРЫШКА"),
]

# Hizli lookup icin: TR terim -> dogru EN/RU karsiligi ve tersleri.
TR_TO_EN: dict[str, str] = {tr: en for tr, en, ru in INDUSTRIAL_TERMS}
EN_TO_TR: dict[str, str] = {en: tr for tr, en, ru in INDUSTRIAL_TERMS}
TR_TO_RU: dict[str, str] = {tr: ru for tr, en, ru in INDUSTRIAL_TERMS}
RU_TO_TR: dict[str, str] = {ru: tr for tr, en, ru in INDUSTRIAL_TERMS}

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
    "FLANS": "akiskan",
    "POMPA": "akiskan",
    "FILTRE": "akiskan",
    "CONTA": "akiskan",
    "TERMOSTAT": "isi",
    "RADYATOR": "isi",
    "KAYNAK ELEKTRODU": "isi",
    "KAPAK": "isi",
    "MOTOR": "isi",
}
