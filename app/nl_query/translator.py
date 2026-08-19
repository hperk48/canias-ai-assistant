"""Kullanicinin dogal dil sorgusunu bir QueryIntent'e cevirir.

AI'a SADECE enabled_modules()'daki tablo/kolon isimleri ve Turkce aciklamalari
gosterilir - registry disinda bir tablo/kolon AI'a hic gorunmez. Yine de AI
"uydurma" bir sey uretirse (halusinasyon riski her zaman var), buradaki kod
buna guvenmez: uretilen QueryIntent, calistirilmadan once validate() ile
tekrar whitelist'e karsi dogrulanir (bkz. validator.py).
"""

from app.generators.live_ai import generate_json
from app.nl_query.registry import enabled_modules
from app.nl_query.validator import QueryIntent, QueryRejected, validate

DEFAULT_LIMIT = 50


def _build_schema_description() -> str:
    lines = []
    for module_key, module in enabled_modules().items():
        for table in module.tables:
            cols = ", ".join(f"{c.name} ({c.label})" for c in table.columns)
            scope_note = (
                f" — HER sorguda '{table.required_scope}' filtresi ZORUNLU"
                if table.required_scope else ""
            )
            lines.append(
                f'- module="{module_key}", table="{table.name}": {table.label}{scope_note}\n'
                f"  Kolonlar: {cols}"
            )
    return "\n".join(lines)


def _build_prompt(query: str) -> str:
    schema = _build_schema_description()
    return (
        "Kullanicinin dogal dilde yazdigi bir rapor sorgusunu, ASAGIDA listelenen "
        "tablo/kolonlarin DISINA CIKMADAN bir JSON sorgu niyetine cevir. Sadece "
        "gecerli JSON dondur, aciklama/markdown YOK.\n\n"
        f"Kullanilabilir tablolar:\n{schema}\n\n"
        "JSON sekli (cevaplanabilir sorgu):\n"
        '{"module": "...", "table": "...", "filters": {"KOLON": "deger"}, '
        '"columns": ["KOLON1", "KOLON2"], "limit": N}\n\n'
        "JSON sekli (cevaplanamaz sorgu - asagidaki KURALLAR'a bak):\n"
        '{"unsupported": true, "reason": "<neden bu sorularin listelenen kolonlarla '
        'cevaplanamadigini 1 cumleyle Turkce acikla>"}\n\n'
        "Kurallar:\n"
        "- SADECE yukarida listelenen module/table/kolon isimlerini kullan, uydurma bir isim uretme.\n"
        "- 'filters' sadece esitlik (=) degeri tasir - operator, aralik (buyuk/kucuk) veya kismi "
        "metin eslesme (icerir/LIKE) ifade EDEMEZSIN.\n"
        "- Soru, listelenen kolonlarin HICBIRIYLE (ne dogrudan ne esitlik filtresiyle) tam "
        "karsilanamiyorsa (orn. 'X dilinde aciklamasi eksik olanlar' - boyle bir kolon YOK, "
        "sadece agrege 'translation' SAYISI var, dil bazinda ayri degil) TAHMIN ETME/EN YAKINI "
        "SECME - bunun yerine 'unsupported' formatini kullan. Yanlis/anlamsiz bir filtre uretip "
        "sessizce bos sonuc donmek, acikca 'cevaplayamiyorum' demekten COK DAHA KOTUDUR.\n"
        "- 'HER sorguda zorunlu' notu olan bir tabloda, o kolon icin mutlaka bir deger ver "
        "(kullanici belirtmediyse bu tabloyu secme, baska bir tabloya veya 'unsupported'a don).\n"
        "- Kullanici hangi kolonlari istedigini belirtmediyse, o tablonun tum kolonlarini 'columns'a yaz.\n"
        f"- limit belirtilmediyse {DEFAULT_LIMIT} kullan.\n\n"
        f'Sorgu: "{query}"\nJSON:'
    )


def generate_query_intent(query: str) -> QueryIntent:
    """Doner: registry whitelist'inden gecmis, calistirilmaya hazir bir QueryIntent.

    AI gecersiz/uydurma bir tablo, kolon veya eksik zorunlu filtre uretirse
    QueryRejected firlatir (validate() icinde) - cagiran taraf (webapp route'u)
    bunu yakalayip kullaniciya "bu sorgu su sebeple calistirilamadi" gibi acik
    bir mesaj gostermelidir; sessizce en yakin bir seye duzeltilmez.
    """
    raw = generate_json(_build_prompt(query))
    if raw.get("unsupported"):
        # AI, sorunun mevcut kolonlarla (esitlik filtresiyle) ifade edilemedigini
        # kendisi bildiriyor - bkz. _build_prompt'taki KURALLAR notu: bunu
        # sessizce en yakin/yanlis bir filtreye (orn. rastgele bir esitlik
        # kosulu) DONUSTURMEK yerine, acikca reddedip nedenini kullaniciya
        # gostermek tercih edilir (yanlis bos sonuc, hatadan daha kotudur).
        reason = raw.get("reason") or "Bu soru mevcut sütunlarla ifade edilemiyor."
        raise QueryRejected(str(reason))
    try:
        intent = QueryIntent(
            module=str(raw["module"]),
            table=str(raw["table"]),
            filters=dict(raw.get("filters") or {}),
            columns=tuple(raw.get("columns") or ()),
            limit=int(raw.get("limit") or DEFAULT_LIMIT),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise QueryRejected(f"AI'in urettigi sorgu niyeti beklenen formatta degil: {exc}") from exc
    return validate(intent)
