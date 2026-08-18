"""Yerel Ollama modelinin urettigi kurallara ve Faker'a dayali mock IASMAT* veri ureticisi.

Tasarim prensibi: gercek tablo yapisi calisma zamaninda USER_TAB_COLUMNS'tan
okunur (bkz. schema_info.py), bu yuzden kolon adlari burada hardcode edilmez.
Ozel is mantigi (kasitli veri kalitesi sorunlari) sadece PoC'nin odaklandigi
uc tabloda uygulanir: IASMATBASIC (mukerrer kayit), IASMATX (TR/EN tutarsizligi
ve eksik ceviri), IASMATMOP (birim tutarsizligi). Diger tablolar (IASMATFMS,
IASMATSTOCK, IASMATUNITS, IASMATVENDORS) icin kolon tipine gore genel/generic
deger uretimi yapilir; MATERIAL kolonlari her zaman IASMATBASIC icin uretilen
malzeme havuzundan secilir (FK tutarliligi).
"""

import random

from faker import Faker

from app.generators.mock_rules import DEFAULT_RULES

CLIENT = "01"
COMPANY = "001"

ROWS_PER_TABLE = 10_000
MATERIAL_COUNT = ROWS_PER_TABLE
MATERIAL_START = 10_000_000

DUPLICATE_RATE = 0.05
MISSING_EN_RATE = 0.08
MISMATCH_RATE = 0.07
UNIT_MISMATCH_RATE = 0.08

_NOT_SET = object()


def generate_material_pool(count: int = MATERIAL_COUNT) -> list[str]:
    return [str(MATERIAL_START + i) for i in range(count)]


def _find_column(columns: list[dict], keywords: list[str]) -> str | None:
    for col in columns:
        name = col["COLUMN_NAME"].upper()
        if any(k in name for k in keywords):
            return col["COLUMN_NAME"]
    return None


def _find_all_columns(columns: list[dict], keywords: list[str]) -> list[str]:
    return [col["COLUMN_NAME"] for col in columns if any(k in col["COLUMN_NAME"].upper() for k in keywords)]


DEFAULT_NUMBER_MAX = 9999
MAX_INTEGER_DIGITS = 5
MAX_FRACTION_DIGITS = 2


def _random_number(column: dict):
    """DATA_PRECISION/DATA_SCALE'e gore, kolona sigacak (ORA-01438 vermeyecek) bir NUMBER degeri uretir."""
    precision = column.get("DATA_PRECISION")
    if precision is None:
        return random.randint(0, DEFAULT_NUMBER_MAX)

    scale = column.get("DATA_SCALE") or 0
    if scale < 0:
        scale = 0

    integer_digits = max(precision - scale, 0)
    max_int_part = min(10 ** integer_digits - 1, 10 ** MAX_INTEGER_DIGITS - 1)
    int_part = random.randint(0, max_int_part)

    if scale <= 0:
        return int_part

    frac_digits = min(scale, MAX_FRACTION_DIGITS)
    max_frac_part = 10 ** frac_digits - 1
    frac_part = random.randint(0, max_frac_part)
    return round(int_part + frac_part / (10 ** frac_digits), scale)


def _fill_generic_value(column: dict, faker: Faker):
    dtype = (column.get("DATA_TYPE") or "").upper()
    length = column.get("DATA_LENGTH") or 10
    if dtype == "NUMBER":
        return _random_number(column)
    if dtype == "DATE":
        return faker.date_between(start_date="-3y", end_date="today")
    if dtype in ("VARCHAR2", "CHAR", "NVARCHAR2", "NCHAR", "VARCHAR"):
        text = faker.word().upper()
        return text[:length] if length else text
    return None


def _fixed_or_material_value(column: dict, material: str | None):
    name = column["COLUMN_NAME"].upper()
    if name == "CLIENT":
        return CLIENT
    if name in ("COMPANY", "COMP_CODE", "COMPANY_CODE", "COMPANYCODE"):
        return COMPANY
    dtype = (column.get("DATA_TYPE") or "").upper()
    if material is not None and "MATERIAL" in name and dtype in ("VARCHAR2", "CHAR", "NVARCHAR2", "NCHAR"):
        return material
    return _NOT_SET


def build_row(columns: list[dict], faker: Faker, material: str | None = None, overrides: dict | None = None) -> dict:
    overrides = overrides or {}
    row = {}
    for col in columns:
        cname = col["COLUMN_NAME"]
        if cname in overrides:
            row[cname] = overrides[cname]
            continue
        fixed = _fixed_or_material_value(col, material)
        row[cname] = fixed if fixed is not _NOT_SET else _fill_generic_value(col, faker)
    return row


def _mutate_description(desc: str) -> str:
    words = desc.split()
    if len(words) > 1:
        i = random.randrange(len(words) - 1)
        words[i], words[i + 1] = words[i + 1], words[i]
    return " ".join(words)


def _clip(text: str, columns: list[dict], col_name: str | None) -> str:
    if not col_name:
        return text
    length = next((c["DATA_LENGTH"] for c in columns if c["COLUMN_NAME"] == col_name), None)
    return text[:length] if length else text


def _pair_value(pair, key: str) -> str | None:
    """rules icindeki (yerel model veya DEFAULT_RULES kaynakli) bir cift/obje icinden guvenli deger okur.
    mock_rules.normalize_rules zaten anahtarlari sabitledigi icin bu normalde her zaman basarili
    olur; yine de beklenmedik bir sekil gelirse KeyError yerine None doner (satir atlanir)."""
    if not isinstance(pair, dict):
        return None
    value = pair.get(key)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _pair_value_or_default(pair, key: str, default_pairs: list[dict]) -> str | None:
    """_pair_value basarisiz olursa (deger yok/beklenmedik sekil), DEFAULT_RULES icinden
    rastgele bir cift secip oradan deger dondurur - boylece satir sessizce atlanmak/generic
    Faker kelimesine dusmek yerine hep gercekci bir deger alir."""
    value = _pair_value(pair, key)
    if value:
        return value
    if not default_pairs:
        return None
    return _pair_value(random.choice(default_pairs), key)


def generate_iasmatbasic(materials: list[str], columns: list[dict], rules: dict, faker: Faker) -> list[dict]:
    defaults = DEFAULT_RULES["IASMATBASIC"]
    material_groups = rules.get("material_groups") or defaults["material_groups"]
    templates = rules.get("description_templates") or defaults["description_templates"]

    group_col = _find_column(columns, ["MATGRP", "MATERIAL_GROUP", "MAT_GROUP", "GROUP"])
    desc_col = _find_column(columns, ["DESC", "TEXT", "SHORT", "NAME"])

    descriptions = []
    for _ in materials:
        template = random.choice(templates)
        if not isinstance(template, str):
            template = random.choice(defaults["description_templates"])
        if "{" in template:
            size = f"M{random.choice([4, 5, 6, 8, 10, 12, 16, 20])}X{random.choice([10, 16, 20, 25, 30, 40, 50])}"
            thickness = random.choice([1, 1.5, 2, 3, 4])
            template = template.format(size=size, thickness=thickness)
        descriptions.append(template)

    dup_count = int(len(materials) * DUPLICATE_RATE)
    if len(materials) > 1 and dup_count:
        dup_indices = random.sample(range(1, len(materials)), min(dup_count, len(materials) - 1))
        for idx in dup_indices:
            source_idx = random.randrange(0, idx)
            descriptions[idx] = _mutate_description(descriptions[source_idx])

    rows = []
    for material, desc in zip(materials, descriptions):
        overrides = {}
        if desc_col:
            overrides[desc_col] = _clip(desc, columns, desc_col)
        if group_col:
            group = random.choice(material_groups)
            code = _pair_value_or_default(group, "code", defaults["material_groups"])
            if code:
                overrides[group_col] = _clip(code, columns, group_col)
        rows.append(build_row(columns, faker, material=material, overrides=overrides))
    return rows


def generate_iasmatx(materials: list[str], columns: list[dict], rules: dict, faker: Faker) -> list[dict]:
    defaults = DEFAULT_RULES["IASMATX"]
    translation_pairs = rules.get("translation_pairs") or defaults["translation_pairs"]
    wrong_pairs = rules.get("wrong_translation_pairs") or defaults["wrong_translation_pairs"]

    lang_col = _find_column(columns, ["LANG"])
    text_col = _find_column(columns, ["TEXT", "DESC", "SHORT"])

    if not lang_col or not text_col:
        print("  [uyari] IASMATX icin dil/aciklama kolonu bulunamadi, generic satirlar uretilecek.")
        return [build_row(columns, faker, material=m) for m in materials]

    avg_rows_per_covered = (1 - MISSING_EN_RATE - MISMATCH_RATE) * 2 + MISSING_EN_RATE * 1 + MISMATCH_RATE * 2
    covered_count = min(len(materials), max(1, round(ROWS_PER_TABLE / avg_rows_per_covered)))
    covered = random.sample(materials, covered_count)

    def _add_row(material: str, lang: str, text: str | None) -> None:
        if not text:
            return
        rows.append(build_row(columns, faker, material=material,
                               overrides={lang_col: lang, text_col: _clip(text, columns, text_col)}))

    rows: list[dict] = []
    for material in covered:
        roll = random.random()
        if roll < MISMATCH_RATE:
            pair = random.choice(wrong_pairs)
            _add_row(material, "TR", _pair_value_or_default(pair, "tr", defaults["translation_pairs"]))
            _add_row(material, "EN", _pair_value_or_default(pair, "en", defaults["translation_pairs"]))
        elif roll < MISMATCH_RATE + MISSING_EN_RATE:
            pair = random.choice(translation_pairs)
            _add_row(material, "TR", _pair_value_or_default(pair, "tr", defaults["translation_pairs"]))
        else:
            pair = random.choice(translation_pairs)
            _add_row(material, "TR", _pair_value_or_default(pair, "tr", defaults["translation_pairs"]))
            _add_row(material, "EN", _pair_value_or_default(pair, "en", defaults["translation_pairs"]))

    return rows[:ROWS_PER_TABLE]


def generate_iasmatmop(materials: list[str], columns: list[dict], rules: dict, faker: Faker) -> list[dict]:
    defaults = DEFAULT_RULES["IASMATMOP"]
    consistent = rules.get("consistent_unit_pairs") or defaults["consistent_unit_pairs"]
    inconsistent = rules.get("inconsistent_unit_pairs") or defaults["inconsistent_unit_pairs"]

    unit_cols = _find_all_columns(columns, ["UNIT", "BIRIM"])
    base_col = unit_cols[0] if len(unit_cols) >= 1 else None
    purchase_col = unit_cols[1] if len(unit_cols) >= 2 else None
    if not (base_col and purchase_col):
        print("  [uyari] IASMATMOP icin temel/satin alma birim kolonlari bulunamadi, birim tutarsizligi uretilmeyecek.")

    rows = []
    for material in materials:
        overrides = {}
        if base_col and purchase_col:
            pair = random.choice(inconsistent) if random.random() < UNIT_MISMATCH_RATE else random.choice(consistent)
            base_unit = _pair_value_or_default(pair, "base_unit", defaults["consistent_unit_pairs"])
            purchase_unit = _pair_value_or_default(pair, "purchase_unit", defaults["consistent_unit_pairs"])
            if base_unit and purchase_unit:
                overrides[base_col] = _clip(base_unit, columns, base_col)
                overrides[purchase_col] = _clip(purchase_unit, columns, purchase_col)
        rows.append(build_row(columns, faker, material=material, overrides=overrides))
    return rows


def generate_generic(materials: list[str], columns: list[dict], faker: Faker) -> list[dict]:
    return [build_row(columns, faker, material=m) for m in materials]


def _finalize(columns: list[dict], dict_rows: list[dict]) -> dict:
    order = [c["COLUMN_NAME"] for c in columns]
    return {"columns": order, "rows": [tuple(row.get(c) for c in order) for row in dict_rows]}


def build_all_mock_data(schema: dict[str, list[dict]], rules: dict[str, dict]) -> dict[str, dict]:
    """schema: fetch_schema() ciktisi. rules: mock_rules.generate_all_rules() ciktisi.
    Doner: {table_name: {"columns": [...], "rows": [tuple, ...]}}
    """
    faker = Faker("tr_TR")
    materials = generate_material_pool(MATERIAL_COUNT)
    result: dict[str, dict] = {}

    if "IASMATBASIC" in schema:
        rows = generate_iasmatbasic(materials, schema["IASMATBASIC"], rules.get("IASMATBASIC", {}), faker)
        result["IASMATBASIC"] = _finalize(schema["IASMATBASIC"], rows)

    if "IASMATX" in schema:
        rows = generate_iasmatx(materials, schema["IASMATX"], rules.get("IASMATX", {}), faker)
        result["IASMATX"] = _finalize(schema["IASMATX"], rows)

    if "IASMATMOP" in schema:
        rows = generate_iasmatmop(materials, schema["IASMATMOP"], rules.get("IASMATMOP", {}), faker)
        result["IASMATMOP"] = _finalize(schema["IASMATMOP"], rows)

    for table in ("IASMATFMS", "IASMATSTOCK", "IASMATUNITS", "IASMATVENDORS"):
        if table in schema:
            rows = generate_generic(materials, schema[table], faker)
            result[table] = _finalize(schema[table], rows)

    return result
