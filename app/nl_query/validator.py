"""AI'dan donen sorgu niyetini (QueryIntent) registry whitelist'ine karsi dogrular.

Tasarim ilkesi: AI'in urettigi HICBIR sey validate() ETMEDEN calistirilmaz. Bu
fonksiyon AI'a guvenmez - registry'de olmayan bir tablo/kolon istenirse, zorunlu
bir scope filtresi eksikse ya da limit asilmissa QueryRejected firlatir; sessizce
"en yakin" bir seye duzeltip calistirmaz. Cagiran taraf (webapp route'u) bu
hatayi yakalayip kullaniciya acikca "bu sorgu su sebeple calistirilamadi"
mesaji gostermelidir - tipki generate_filter()/generate_explanation()'daki
ALLOW_LIVE_AI/basarisizlik desenlerinde oldugu gibi.
"""

from dataclasses import dataclass, replace

from app.nl_query.registry import REGISTRY, ModuleSpec, TableSpec


class QueryRejected(Exception):
    """Sorgu niyeti registry whitelist'ine uymadigi icin calistirilmadan reddedildi."""


@dataclass(frozen=True)
class QueryIntent:
    """AI'in dogal dil sorgusundan urettigi, HENUZ dogrulanmamis sorgu niyeti.
    'filters' sadece esitlik (=) kontrolu tasir - genisletilecekse (>, < vb.)
    hem burada hem validator'da ayri ayri ele alinmali, AI'in serbest metin
    operator uretmesine asla izin verilmemeli."""

    module: str
    table: str
    filters: dict[str, object]
    columns: tuple[str, ...]
    limit: int


def _find_table(module_key: str, table_name: str) -> tuple[ModuleSpec, TableSpec]:
    module = REGISTRY.get(module_key)
    if not module or not module.enabled:
        raise QueryRejected(f"'{module_key}' modülü şu an açık değil.")
    for table in module.tables:
        if table.name == table_name:
            return module, table
    raise QueryRejected(f"'{table_name}' tablosu '{module_key}' modülünde tanımlı değil.")


def validate(intent: QueryIntent) -> QueryIntent:
    """Dogrulanmis (gerekirse limit'i tabloya gore kirpilmis) bir QueryIntent doner,
    ya da QueryRejected firlatir. Basarili donus, cagiranin bu niyeti guvenle
    SQL'e (parametreli, resolve_table() ile nitelenmis) cevirebilecegi anlamina gelir."""
    _module, table = _find_table(intent.module, intent.table)

    known_columns = {c.name for c in table.columns}
    unknown_columns = set(intent.columns) - known_columns
    if unknown_columns:
        raise QueryRejected(f"Bilinmeyen kolon(lar): {', '.join(sorted(unknown_columns))}")

    filterable_columns = {c.name for c in table.columns if c.filterable}
    bad_filters = set(intent.filters) - filterable_columns
    if bad_filters:
        raise QueryRejected(f"Bu kolon(lar)da filtre kurulamaz: {', '.join(sorted(bad_filters))}")

    # DIKKAT (canli testte gozlemlendi): prompt AI'a "filters SADECE esitlik
    # degeri tasir, operator/aralik/kismi eslesme YOK" diye acikca soylese de,
    # kucuk/yerel model bazen yine de deger METNININ ICINE bir operator
    # sokusturuyor (orn. filters={"translation": "<1"} - bu, validate()'in
    # kolon-adi kontrolunden gecer ama SQL'de METIN esitligi olarak calisir,
    # hicbir zaman eslesmez ve SESSIZCE bos sonuc doner). Bu, prompt seviyesinde
    # cozulemeyecek bir guvenilirlik sorunu oldugu icin burada, KOD seviyesinde
    # engellenir - AI'in talimata uymasina bagli kalinmaz.
    _OPERATOR_CHARS = set("<>!%*")
    suspicious = {
        col: val for col, val in intent.filters.items()
        if isinstance(val, str) and (_OPERATOR_CHARS & set(val))
    }
    if suspicious:
        raise QueryRejected(
            "Bu soru sadece TAM eşitlik (=) ile ifade edilebilen bir filtreye çevrilemedi "
            f"(operatör/aralık/kısmi eşleşme içeren değer üretildi: {suspicious})."
        )

    if table.required_scope and table.required_scope not in intent.filters:
        raise QueryRejected(
            f"Bu tablo için '{table.required_scope}' filtresi zorunlu "
            "(büyük tabloda tam tarama yapılmasını engellemek için)."
        )

    if intent.limit > table.max_limit:
        intent = replace(intent, limit=table.max_limit)

    return intent
