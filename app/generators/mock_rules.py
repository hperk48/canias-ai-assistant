"""Yerel Ollama modeline her tablo icin gercekci mock veri KURAL/ORUNTU seti tasarlatir.

Onemli: Ollama'dan 10.000 satirlik veri istenmez (yavas). Bunun yerine her
tablo icin kucuk bir JSON kural seti istenir (deger araliklari, ornek kelime
listeleri, kasitli veri kalitesi sorunlarinin tanimlari). Asil 10.000 satirlik
uretim bu kurallara gore Faker ile app/generators/mock_data.py icinde yapilir.

Ollama'ya ulasilamazsa veya cagri basarisiz olursa, DEFAULT_RULES icindeki
sabit kural setine dusulur (fallback) - script Ollama olmadan da calisir.

NOT: Bu proje daha once bulut tabanli Gemini API kullaniyordu; artik hem mock
veri uretimi (bu dosya) hem de canli/gercek veri analizleri (bkz.
app/generators/live_ai.py) TAMAMEN yerel Ollama uzerinden calisiyor - hicbir
asamada veri disariya/internete gonderilmiyor.
"""

import json
import random
import time
from pathlib import Path

from app.generators.local_ai import call_ollama_raw

DEBUG_DUMP_PATH = Path(__file__).resolve().parent.parent / "reports" / "mock_rules_debug.json"

# Mock kural uretimi icin basit retry ayarlari. Ilk deneme beklemesiz, sonrakiler
# basit backoff ile - Ollama sunucusu henuz ayaga kalkiyor/mesgulse.
RETRY_DELAYS = [0, 2, 4]

# Ozel is kurali gerektiren tablolar icin modele ek baglam veriyoruz.
BUSINESS_CONTEXT = {
    "IASMATBASIC": (
        "Bu tablo Canias ERP malzeme ana kayitlarini tutar (malzeme numarasi, "
        "malzeme grubu, kisa aciklama vb). Gercekci endustriyel malzeme "
        "(civata, somun, saç, boru, elektrik/elektronik parca, hammadde vb.) "
        "ornekleri ve malzeme grubu kodlari/aciklamalari uret. Ayrica "
        "'near_duplicate_description_patterns' alaninda, ayni urunu farkli "
        "kelime sirasiyla/eş anlamliyla ifade eden 5-8 ornek aciklama cifti ver "
        "(mukerrer kayit simulasyonu icin)."
    ),
    "IASMATX": (
        "Bu tablo malzemelerin dil bazli aciklamalarini tutar (TR/EN gibi dil "
        "kodlari, kisa/uzun metin). 'translation_pairs' alaninda 10-15 adet "
        "gercekci TR aciklama + DOGRU EN cevirisi uret (orn. 'PASLANMAZ CELIK "
        "CIVATA M8X30' -> 'STAINLESS STEEL BOLT M8X30'). Ayrica "
        "'wrong_translation_pairs' alaninda ayni TR aciklamalar icin YANLIS/"
        "TUTARSIZ EN cevirisi uret (orn. TR 'CIVATA' icin EN 'NUT' gibi - "
        "kasitli olarak baska bir urunu ifade eden ceviri, veri kalitesi "
        "sorunu simulasyonu icin)."
    ),
    "IASMATMOP": (
        "Bu tablo malzemelerin satin alma/olcu birimi bilgilerini tutar (temel "
        "birim, satin alma birimi vb). 'consistent_unit_pairs' alaninda "
        "malzeme tipine gore tutarli temel_birim/satin_alma_birimi ciftleri "
        "uret (orn. ADET/ADET, KG/KG). 'inconsistent_unit_pairs' alaninda ise "
        "mantiksiz/tutarsiz ciftler uret (orn. temel birim ADET iken satin "
        "alma birimi KG gibi) - birim tutarsizligi simulasyonu icin."
    ),
}

# IASMATX fallback'i icin TR/EN endustriyel malzeme terimleri sozlugu. Ollama
# cagrisi basarisiz oldugunda devreye girer; boylece fallback veri Faker'in
# anlamsiz lorem-ipsum kelimeleri (POSSIMUS, RATIONE vb.) yerine gercekci
# sanayi malzemesi isimleri kullanir.
INDUSTRIAL_TERMS = [
    {"tr": "CIVATA", "en": "BOLT"},
    {"tr": "SOMUN", "en": "NUT"},
    {"tr": "RULMAN", "en": "BEARING"},
    {"tr": "CONTA", "en": "GASKET"},
    {"tr": "VANA", "en": "VALVE"},
    {"tr": "FLANS", "en": "FLANGE"},
    {"tr": "KAYNAK ELEKTRODU", "en": "WELDING ELECTRODE"},
    {"tr": "HORTUM", "en": "HOSE"},
    {"tr": "KABLO", "en": "CABLE"},
    {"tr": "SENSOR", "en": "SENSOR"},
    {"tr": "MOTOR", "en": "MOTOR"},
    {"tr": "POMPA", "en": "PUMP"},
    {"tr": "FILTRE", "en": "FILTER"},
    {"tr": "YATAK", "en": "BEARING"},
    {"tr": "KASNAK", "en": "PULLEY"},
    {"tr": "KAYIS", "en": "BELT"},
    {"tr": "DISLI", "en": "GEAR"},
    {"tr": "PISTON", "en": "PISTON"},
    {"tr": "SILINDIR", "en": "CYLINDER"},
    {"tr": "VIDA", "en": "SCREW"},
    {"tr": "PUL", "en": "WASHER"},
    {"tr": "ZINCIR", "en": "CHAIN"},
    {"tr": "BORU", "en": "PIPE"},
    {"tr": "VALF", "en": "VALVE"},
    {"tr": "TERMOSTAT", "en": "THERMOSTAT"},
    {"tr": "ROLE", "en": "RELAY"},
    {"tr": "SIGORTA", "en": "FUSE"},
    {"tr": "ANAHTAR", "en": "SWITCH"},
    {"tr": "PANEL", "en": "PANEL"},
    {"tr": "RADYATOR", "en": "RADIATOR"},
]

# Ceviri ciftlerine eklenen olcu/boyut/model eki ornekleri (bkz. IASMATBASIC
# description_templates'teki {size} kullanimi ile ayni fikir).
_SIZE_SUFFIXES = [
    "M6X20", "M8X30", "M10X40", "M12X50", "6205", "6304",
    "1/2 INC", "3/4 INC", "220V", "24V", "10MM", "2.5MM2", "3 BAR", "",
]


def _industrial_pair(term: dict) -> dict:
    suffix = random.choice(_SIZE_SUFFIXES)
    return {
        "tr": f"{term['tr']} {suffix}".strip(),
        "en": f"{term['en']} {suffix}".strip(),
    }


def _build_industrial_translation_pairs() -> list[dict]:
    """Her terim icin dogru TR/EN cevirisini kullanan gercekci bir ciftler listesi uretir."""
    return [_industrial_pair(term) for term in INDUSTRIAL_TERMS]


def _build_industrial_wrong_pairs(count: int = 20) -> list[dict]:
    """Kasitli TR/EN tutarsizligi icin, TR terimi ile FARKLI bir terimin EN cevirisini eslestirir
    (orn. TR 'CIVATA' - EN 'NUT'). Bu satirlar normal veri gibi kalir, ayrica isaretlenmez -
    kalite kontrolunun bunu SQL/AI ile bulmasi beklenir."""
    pairs = []
    for _ in range(count):
        tr_term, en_term = random.sample(INDUSTRIAL_TERMS, 2)
        suffix = random.choice(_SIZE_SUFFIXES)
        pairs.append({
            "tr": f"{tr_term['tr']} {suffix}".strip(),
            "en": f"{en_term['en']} {suffix}".strip(),
        })
    return pairs


DEFAULT_RULES = {
    "IASMATBASIC": {
        "material_groups": [
            {"code": "UR01", "description": "BAGLANTI ELEMANLARI"},
            {"code": "UR02", "description": "HAMMADDE - SAC/PROFIL"},
            {"code": "UR03", "description": "ELEKTRIK/ELEKTRONIK MALZEME"},
            {"code": "UR04", "description": "HIDROLIK/PNOMATIK MALZEME"},
            {"code": "UR05", "description": "AMBALAJ MALZEMESI"},
        ],
        "description_templates": [
            "PASLANMAZ CELIK CIVATA {size}",
            "INOX SOMUN {size}",
            "SICAK DALDIRMA GALVANIZLI SAC {thickness}MM",
            "BAKIR KABLO {size}MM2",
            "HIDROLIK HORTUM {size} INC",
            "PLASTIK AMBALAJ KUTUSU {size}L",
        ],
        "near_duplicate_description_patterns": [
            ["PASLANMAZ CELIK CIVATA M8X30", "CIVATA INOX M8 X 30"],
            ["INOX SOMUN M10", "SOMUN PASLANMAZ M10"],
            ["BAKIR KABLO 2.5MM2", "KABLO BAKIR 2.5 MM2"],
        ],
    },
    "IASMATX": {
        "language_codes": ["TR", "EN"],
        "translation_pairs": _build_industrial_translation_pairs(),
        "wrong_translation_pairs": _build_industrial_wrong_pairs(),
    },
    "IASMATMOP": {
        "consistent_unit_pairs": [
            {"base_unit": "ADET", "purchase_unit": "ADET"},
            {"base_unit": "KG", "purchase_unit": "KG"},
            {"base_unit": "MT", "purchase_unit": "MT"},
            {"base_unit": "LT", "purchase_unit": "LT"},
        ],
        "inconsistent_unit_pairs": [
            {"base_unit": "ADET", "purchase_unit": "KG"},
            {"base_unit": "MT", "purchase_unit": "ADET"},
            {"base_unit": "LT", "purchase_unit": "KG"},
        ],
    },
}


# Modelin her alan icin dondurmesi beklenen anahtar isimleri ve makul alternatifleri.
# Deger bir dict olursa ("code": [...]) -> list-of-dict alan, her ogenin bu anahtarlardan
# birini icermesi gerekir. "list_of_str" -> duz string listesi. None -> dogrulanmadan gecirilir.
EXPECTED_FIELD_SHAPES: dict[str, dict[str, dict[str, list[str]] | str | None]] = {
    "IASMATBASIC": {
        "material_groups": {
            "code": ["code", "group_code", "grp_code", "id", "key", "value"],
            "description": ["description", "desc", "name", "label", "text", "aciklama"],
        },
        "description_templates": "list_of_str",
        "near_duplicate_description_patterns": None,
    },
    "IASMATX": {
        "translation_pairs": {
            "tr": ["tr", "turkish", "tr_text", "source", "source_text"],
            "en": ["en", "english", "en_text", "target", "target_text"],
        },
        "wrong_translation_pairs": {
            "tr": ["tr", "turkish", "tr_text", "source", "source_text"],
            "en": ["en", "english", "en_text", "target", "target_text"],
        },
        "language_codes": "list_of_str",
    },
    "IASMATMOP": {
        "consistent_unit_pairs": {
            "base_unit": ["base_unit", "baseUnit", "base", "temel_birim", "unit"],
            "purchase_unit": ["purchase_unit", "purchaseUnit", "purchase", "satin_alma_birimi", "po_unit"],
        },
        "inconsistent_unit_pairs": {
            "base_unit": ["base_unit", "baseUnit", "base", "temel_birim", "unit"],
            "purchase_unit": ["purchase_unit", "purchaseUnit", "purchase", "satin_alma_birimi", "po_unit"],
        },
    },
}


def _extract_value(item: dict, candidates: list[str]):
    for key in candidates:
        if key in item:
            return item[key]
    lower_map = {str(k).lower(): v for k, v in item.items()}
    for key in candidates:
        if key.lower() in lower_map:
            return lower_map[key.lower()]
    return None


def _normalize_list_of_dicts(raw_value, field_specs: dict[str, list[str]]) -> list[dict] | None:
    """raw_value'nun her ogesi field_specs'teki tum hedef anahtarlari (alternatif isimlerle de
    olsa) iceriyorsa normalize edilmis (sabit anahtarli) bir liste doner. Aksi halde None doner -
    bu durumda caller DEFAULT_RULES'daki karsiligina duser."""
    if not isinstance(raw_value, list) or not raw_value:
        return None
    normalized_items = []
    for item in raw_value:
        if not isinstance(item, dict):
            return None
        row = {}
        for target_key, candidates in field_specs.items():
            value = _extract_value(item, candidates)
            if value is None:
                return None
            row[target_key] = value
        normalized_items.append(row)
    return normalized_items


def safe_get_rule_value(rules: dict, field_name: str, field_specs, fallback, table_name: str):
    """Modelin dondurdugu rules[field_name] degerini guvenli sekilde okur.

    field_specs None ise deger oldugu gibi (varsa) kullanilir; "list_of_str" ise dolu bir
    string listesi olmasi beklenir; bir dict ise (orn. {"code": [...], "description": [...]})
    list-of-dict olarak normalize edilir. Beklenen sekle uymuyorsa - orn. model "code" yerine
    "group_code" kullandiysa ve bu da alternatif listede yoksa - KeyError firlatmak yerine
    sessizce fallback'e (DEFAULT_RULES) duser ve terminale kisa bir bilgi mesaji basar.
    """
    raw_value = rules.get(field_name)

    if field_specs is None:
        if raw_value is not None:
            return raw_value
        return fallback

    if field_specs == "list_of_str":
        if isinstance(raw_value, list) and raw_value and all(isinstance(v, str) and v.strip() for v in raw_value):
            return raw_value
        if raw_value is not None:
            print(f"  [bilgi] Modelin {table_name}.{field_name} formati beklenenden farkli, varsayilana dusuldu.")
        return fallback

    normalized = _normalize_list_of_dicts(raw_value, field_specs)
    if normalized is None:
        if raw_value is not None:
            print(f"  [bilgi] Modelin {table_name}.{field_name} formati beklenenden farkli, varsayilana dusuldu.")
        return fallback
    return normalized


def normalize_rules(table_name: str, raw_rules: dict) -> dict:
    """Modelden donen ham kural JSON'unu, mock_data.py'nin bekledigi sabit anahtar
    isimlerine (code/description, tr/en, base_unit/purchase_unit vb.) normalize eder.
    Bilinmeyen/ekstra alanlar oldugu gibi tasinir; taninan bir alan beklenen sekle
    uymuyorsa o alan icin (tum tablo icin degil) DEFAULT_RULES'a duser."""
    if not isinstance(raw_rules, dict):
        print(f"  [bilgi] Modelin {table_name} yaniti gecerli bir JSON objesi degil, varsayilana dusuldu.")
        return dict(DEFAULT_RULES.get(table_name, {}))

    field_shapes = EXPECTED_FIELD_SHAPES.get(table_name, {})
    defaults = DEFAULT_RULES.get(table_name, {})
    normalized = dict(raw_rules)
    for field_name, field_specs in field_shapes.items():
        normalized[field_name] = safe_get_rule_value(
            raw_rules, field_name, field_specs, defaults.get(field_name), table_name
        )
    return normalized


def _write_debug_dump(raw_responses: dict) -> None:
    """Modelden donen HAM (normalize edilmemis) JSON'lari debug amacli yazar."""
    try:
        DEBUG_DUMP_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(DEBUG_DUMP_PATH, "w", encoding="utf-8") as f:
            json.dump(raw_responses, f, ensure_ascii=False, indent=2, default=str)
    except OSError as exc:
        print(f"  [uyari] Kural debug dump yazilamadi: {exc}")


def _describe_column(c: dict) -> str:
    dtype = c["DATA_TYPE"]
    if dtype == "NUMBER" and c.get("DATA_PRECISION") is not None:
        scale = c.get("DATA_SCALE") or 0
        dtype = f"NUMBER({c['DATA_PRECISION']},{scale})"
    return f"- {c['COLUMN_NAME']} ({dtype}, uzunluk={c['DATA_LENGTH']}, nullable={c['NULLABLE']})"


# Kucuk yerel modeller (orn. llama3.1 8B), buyuk bulut modellerinin aksine, sadece
# "gecerli JSON dondur" talimatiyla dogru ANAHTAR ISIMLERINI tutarli uretmiyor -
# gozlemlenen hata: "material_groups" yerine "material"/"matgrp" gibi uydurma
# anahtarlar donuyor (bu durumda normalize_rules sessizce DEFAULT_RULES'a duser,
# hata vermez ama AI'in cesitliligi kaybolur). Cozum: her tablo icin KUCUK, somut
# bir ornek JSON iskeleti gostermek (few-shot) - bu, generate_filter()'daki
# ornek-tabanli prompt desenini mock kural uretimine de tasir.
_EXAMPLE_SHAPES: dict[str, dict] = {
    "IASMATBASIC": {
        "material_groups": [
            {"code": "UR01", "description": "BAGLANTI ELEMANLARI"},
            {"code": "UR02", "description": "HAMMADDE - SAC/PROFIL"},
        ],
        "description_templates": [
            "PASLANMAZ CELIK CIVATA {size}",
            "BAKIR KABLO {size}MM2",
        ],
        "near_duplicate_description_patterns": [
            ["PASLANMAZ CELIK CIVATA M8X30", "CIVATA INOX M8 X 30"],
        ],
    },
    "IASMATX": {
        "language_codes": ["TR", "EN"],
        "translation_pairs": [
            {"tr": "PASLANMAZ CELIK CIVATA M8X30", "en": "STAINLESS STEEL BOLT M8X30"},
        ],
        "wrong_translation_pairs": [
            {"tr": "CIVATA M8X30", "en": "NUT M8X30"},
        ],
    },
    "IASMATMOP": {
        "consistent_unit_pairs": [{"base_unit": "ADET", "purchase_unit": "ADET"}],
        "inconsistent_unit_pairs": [{"base_unit": "ADET", "purchase_unit": "KG"}],
    },
}


def _build_prompt(table_name: str, columns: list[dict]) -> str:
    column_desc = "\n".join(_describe_column(c) for c in columns)
    context = BUSINESS_CONTEXT.get(
        table_name,
        "Bu tablo Canias ERP malzeme master data ekosistemindeki bir yardimci "
        "tablodur. Kolonlarina uygun gercekci deger ornekleri/araliklari uret.",
    )
    example = _EXAMPLE_SHAPES.get(table_name)
    example_block = ""
    if example:
        example_json = json.dumps(example, ensure_ascii=False, indent=2)
        example_block = (
            "\nBeklenen JSON sekli (asagidaki ORNEK sadece 1-2 oge iceriyor - "
            "anahtar isimlerini (orn. 'material_groups', 'code', 'tr') BIREBIR "
            "AYNEN kullan, degistirme/uydurma; her listede 5-15 arasi GERCEKCI "
            "oge uret, sadece ornekteki 1-2 tanesini kopyalama):\n"
            f"{example_json}\n"
        )
    return (
        f"Canias/Oracle ERP {table_name} tablosu icin mock (yapay test) veri "
        "uretecegim. Sen sadece kurallar/orn tasarla, ben Python + Faker ile "
        f"gercek 10.000 satiri uretecegim.\n\n"
        f"Tablo kolonlari:\n{column_desc}\n\n"
        f"Baglam: {context}\n"
        f"{example_block}\n"
        "SADECE gecerli JSON dondur (aciklama, markdown, kod bloğu YOK). JSON "
        "disinda hicbir karakter yazma."
    )


def _call_ollama_for_rules(prompt: str) -> dict | None:
    """Basarisiz olursa (Ollama calismiyor, bos/gecersiz JSON vb.) RETRY_DELAYS
    kadar dener, hepsi basarisiz olursa sessizce None doner - caller bu durumda
    DEFAULT_RULES fallback'ine duser (mock veri uretimi Ollama olmadan da
    calismali, tipki eskiden Gemini olmadan calisabildigi gibi)."""
    last_exc: Exception | None = None
    for attempt, delay in enumerate(RETRY_DELAYS, start=1):
        if delay:
            time.sleep(delay)
        try:
            text = call_ollama_raw(prompt, json_mode=True)
            return json.loads(text)
        except Exception as exc:
            last_exc = exc
            print(f"  [uyari] Ollama {attempt}. deneme basarisiz: {exc}")
    print(f"  [uyari] Ollama tum denemelerde basarisiz oldu, varsayilan kurallar kullanilacak: {last_exc}")
    return None


def generate_table_rules(table_name: str, columns: list[dict]) -> tuple[dict, dict | None]:
    """Verilen tablo icin yerel modelden kural JSON'u ister ve normalize eder.

    Doner: (kullanilacak normalize edilmis kurallar, modelin HAM yaniti ya da
    basarisiz/tanimsizsa None). Ham yanit sadece debug amaciyla saklanir.
    """
    prompt = _build_prompt(table_name, columns)
    raw_rules = _call_ollama_for_rules(prompt)
    if raw_rules is None:
        return DEFAULT_RULES.get(table_name, {}), None
    return normalize_rules(table_name, raw_rules), raw_rules


def generate_all_rules(schema: dict[str, list[dict]]) -> dict[str, dict]:
    result: dict[str, dict] = {}
    raw_responses: dict[str, dict | None] = {}
    for table, columns in schema.items():
        normalized, raw = generate_table_rules(table, columns)
        result[table] = normalized
        raw_responses[table] = raw
    _write_debug_dump(raw_responses)
    return result
