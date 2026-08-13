"""Gemini'ye her tablo icin gercekci veri ureten KURAL/ORUNTU seti tasarlatir.

Onemli: Gemini'den 10.000 satirlik veri istenmez (yavas + pahali). Bunun yerine
her tablo icin kucuk bir JSON kural seti istenir (deger araliklari, ornek kelime
listeleri, kasitli veri kalitesi sorunlarinin tanimlari). Asil 10.000 satirlik
uretim bu kurallara gore Faker ile app/generators/mock_data.py icinde yapilir.

GEMINI_API_KEY tanimli degilse veya cagri basarisiz olursa, DEFAULT_RULES
icindeki sabit kural setine dusulur (fallback) - script Gemini olmadan da calisir.
"""

import json

from app.config import settings

# Ozel is kurali gerektiren tablolar icin Gemini'ye ek baglam veriyoruz.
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
        "translation_pairs": [
            {"tr": "PASLANMAZ CELIK CIVATA M8X30", "en": "STAINLESS STEEL BOLT M8X30"},
            {"tr": "INOX SOMUN M10", "en": "STAINLESS STEEL NUT M10"},
            {"tr": "GALVANIZLI SAC 2MM", "en": "GALVANIZED SHEET 2MM"},
            {"tr": "BAKIR KABLO 2.5MM2", "en": "COPPER CABLE 2.5MM2"},
            {"tr": "HIDROLIK HORTUM 1 INC", "en": "HYDRAULIC HOSE 1 INCH"},
        ],
        "wrong_translation_pairs": [
            {"tr": "PASLANMAZ CELIK CIVATA M8X30", "en": "STAINLESS STEEL NUT M8X30"},
            {"tr": "INOX SOMUN M10", "en": "STAINLESS STEEL BOLT M10"},
            {"tr": "BAKIR KABLO 2.5MM2", "en": "ALUMINUM CABLE 2.5MM2"},
        ],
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


def _describe_column(c: dict) -> str:
    dtype = c["DATA_TYPE"]
    if dtype == "NUMBER" and c.get("DATA_PRECISION") is not None:
        scale = c.get("DATA_SCALE") or 0
        dtype = f"NUMBER({c['DATA_PRECISION']},{scale})"
    return f"- {c['COLUMN_NAME']} ({dtype}, uzunluk={c['DATA_LENGTH']}, nullable={c['NULLABLE']})"


def _build_prompt(table_name: str, columns: list[dict]) -> str:
    column_desc = "\n".join(_describe_column(c) for c in columns)
    context = BUSINESS_CONTEXT.get(
        table_name,
        "Bu tablo Canias ERP malzeme master data ekosistemindeki bir yardimci "
        "tablodur. Kolonlarina uygun gercekci deger ornekleri/araliklari uret.",
    )
    return (
        f"Canias/Oracle ERP {table_name} tablosu icin mock (yapay test) veri "
        "uretecegim. Sen sadece kurallar/orn tasarla, ben Python + Faker ile "
        f"gercek 10.000 satiri uretecegim.\n\n"
        f"Tablo kolonlari:\n{column_desc}\n\n"
        f"Baglam: {context}\n\n"
        "SADECE gecerli JSON dondur (aciklama, markdown, kod bloğu YOK). JSON "
        "disinda hicbir karakter yazma."
    )


def _call_gemini(prompt: str) -> dict | None:
    if not settings.gemini_api_key:
        return None
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=settings.gemini_api_key)
        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        return json.loads(response.text)
    except Exception as exc:  # Gemini kullanilamiyorsa fallback kurallara gec
        print(f"  [uyari] Gemini cagrisi basarisiz oldu, varsayilan kurallar kullanilacak: {exc}")
        return None


def generate_table_rules(table_name: str, columns: list[dict]) -> dict:
    """Verilen tablo icin Gemini'den kural JSON'u ister; basarisiz olursa DEFAULT_RULES'a duser."""
    prompt = _build_prompt(table_name, columns)
    rules = _call_gemini(prompt)
    if rules is not None:
        return rules
    return DEFAULT_RULES.get(table_name, {})


def generate_all_rules(schema: dict[str, list[dict]]) -> dict[str, dict]:
    return {table: generate_table_rules(table, columns) for table, columns in schema.items()}
