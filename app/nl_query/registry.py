"""Modul bazli, elle bakimi yapilan whitelist semasi.

Doğal dilde rapor asistaninin AI katmani, burada ACIKCA tanimlanmamis hicbir
tablo veya kolonu goremez/uretemez. Bu bilincli bir tasarim karari: semayi
Oracle'dan otomatik introspect edip AI'a oldugu gibi vermek yerine (ki bu,
fiyat/maas gibi hassas kolonlarin da yanlislikla acilmasina yol acabilirdi),
her modul/tablo/kolon TEK TEK, biz veya IT onayiyla buraya eklenir.

Yeni bir modul eklemek icin (orn. VPN erisimi saglaninca satinalma/satis/stok):
  1) O modulun tablolarini salt-okunur introspection ile (get_columns/resolve_table)
     kesfet.
  2) Sadece AI'a acmak istedigimiz kolonlari ModuleSpec olarak buraya ekle.
  3) enabled=True yap.
Bu dosyanin disinda hicbir yerde AI'a yeni bir tablo/kolon acilmamalidir -
app/nl_query/validator.py butun sorgu niyetlerini bu registry'ye karsi dogrular.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ColumnSpec:
    name: str  # gercek Oracle/SQLite kolon adi
    label: str  # AI'in dogru eslesme yapmasi icin Turkce aciklama
    filterable: bool = True  # bu kolonda esitlik filtresi (=) uretilebilir mi


@dataclass(frozen=True)
class TableSpec:
    name: str  # gercek tablo adi (Oracle tablolari icin resolve_table() ile nitelenir)
    label: str  # Turkce aciklama
    columns: tuple[ColumnSpec, ...]
    # "local_sqlite" -> app/reports/mat_quality_scores.db (onceden hesaplanmis,
    # ucretsiz, sinirsiz sorgulanabilir). "oracle" -> canli Oracle sorgusu,
    # bu yuzden required_scope genelde ZORUNLU olmali (asagiya bkz.).
    source: str = "oracle"
    # Bu kolon HER sorguda filtre olarak verilmek ZORUNDA - buyuk tablolarda
    # tam tarama yapilmasini engellemek icin (bkz. IASMATX ~26.8M satir dersi).
    # source="oracle" olan her tabloda pratikte zorunlu tutulmali; source=
    # "local_sqlite" tablolarda (zaten kucuk/onceden ozetlenmis) None birakilabilir.
    required_scope: str | None = None
    max_limit: int = 200  # AI'in bu tablo icin isteyebilecegi azami satir sayisi


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    label: str
    tables: tuple[TableSpec, ...] = field(default_factory=tuple)
    # Registry'de tanimli olmak, AI'a acik olmak anlamina gelmez - modul ayrica
    # enabled=True olmali. Boylece yeni bir modulu "hazirlayip" onay bekletmek
    # (kod yazilir, ama AI o modulu henuz goremez) mumkun olur.
    enabled: bool = False


REGISTRY: dict[str, ModuleSpec] = {
    "malzeme": ModuleSpec(
        key="malzeme",
        label="Malzeme Kartı Kalitesi",
        enabled=True,
        tables=(
            TableSpec(
                name="mat_quality_scores",
                label="Malzeme kalite skorları (yerel, önceden hesaplanmış - app/quality_analysis.py)",
                source="local_sqlite",
                columns=(
                    ColumnSpec("material", "Malzeme numarası"),
                    ColumnSpec("matgrp", "Malzeme grubu kodu"),
                    ColumnSpec("overall", "Genel kalite skoru (0-100)"),
                    ColumnSpec("completeness", "Doluluk skoru (0-100)"),
                    ColumnSpec("translation", "Dil kapsamı skoru (0-100)"),
                    ColumnSpec("classification", "Malzeme grubu/açıklama uyum skoru (0-100)"),
                    ColumnSpec("unit_consistency", "Birim tutarlılığı skoru (0-100)"),
                    ColumnSpec("duplicate_risk", "Mükerrer risk seviyesi (Dusuk/Orta/Yuksek)"),
                    ColumnSpec("flagged_issues", "Tespit edilen sorunlar (serbest metin)", filterable=False),
                    ColumnSpec("created_at", "Malzemenin ERP'de oluşturulma tarihi"),
                    ColumnSpec("analyzed_at", "Bu skorun hesaplandığı tarih/saat"),
                ),
                max_limit=50,
            ),
            # Canli Oracle sorgusu ornegi: required_scope=MATERIAL zorunlu, yani AI
            # "tum tedarikcileri goster" gibi tarama sorgusu URETEMEZ - her sorguda
            # belirli bir MATERIAL filtresi olmak zorunda (IASMATVENDORS kucuk bir
            # tablo olsa da, bu desen ileride buyuk tablolar icin de aynen gecerli).
            TableSpec(
                name="IASMATVENDORS",
                label="Malzeme başına tanımlı tedarikçiler (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("VENDOR", "Tedarikçi kodu"),
                    ColumnSpec("NAME1", "Tedarikçi adı", filterable=False),
                    ColumnSpec("PRIORITY", "Tedarikçi önceliği"),
                    ColumnSpec("QUOTA", "Tedarikçi kotası"),
                ),
            ),
            TableSpec(
                name="IASMATSTOCK",
                label="Malzeme başına depo/stok kaydı (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("WAREHOUSE", "Depo kodu"),
                    ColumnSpec("STOCKPLACE", "Stok yeri", filterable=False),
                    ColumnSpec("CRITICALAMNT", "Kritik stok miktarı"),
                    ColumnSpec("MAINWH", "Ana depo mu (0/1)"),
                ),
            ),
            TableSpec(
                name="HAKMATALTER",
                label="Malzeme başına resmi alternatif/muadil kayıtları (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("ALTMATERIAL", "Alternatif malzeme numarası"),
                    ColumnSpec("ALTMATERIALSTEXT", "Alternatif malzeme açıklaması", filterable=False),
                    ColumnSpec("ALTMATCAUSE", "Alternatif olma sebebi kodu"),
                    ColumnSpec("PRIORITY", "Öncelik"),
                    ColumnSpec("ISDELETE", "Silinmiş mi (0/1)"),
                ),
            ),
            TableSpec(
                name="IASMATMRPSTO",
                label="Malzeme başına MRP/lead time/lot parametreleri (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("WAREHOUSE", "Depo kodu"),
                    ColumnSpec("MEANLEAD", "Ortalama tedarik süresi (lead time)"),
                    ColumnSpec("NORLOT", "Normal lot büyüklüğü"),
                    ColumnSpec("MINLOT", "Minimum lot büyüklüğü"),
                ),
            ),
            TableSpec(
                name="IASMATCODES",
                label="Malzeme başına barkod kaydı (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("BARCODE", "Barkod"),
                    ColumnSpec("BUNIT", "Barkod birimi"),
                ),
            ),
            # NOT: IASMATFMS'in finansal/fiyat kolonlari (STDPRICE, INVENPRICE,
            # AVERAGEPRICE vb.) ve IASMATACCSTDPRICE/IASMATVARPRICE tablolarinin
            # TAMAMI kasitli olarak buraya EKLENMEDI - kullanicinin acik talimatiyla
            # fiyat DEGERLERI hicbir sekilde AI'a/nl_query'ye acilmiyor (bkz.
            # quality_analysis.py'deki "sadece var/yok" karari, ayni sinir burada
            # da gecerli). Sadece IASMATFMS'in finansal olmayan, tanimlayici
            # alanlari acik.
            TableSpec(
                name="IASMATFMS",
                label="Malzeme başına genişletilmiş tanımlayıcı bilgiler (canlı Oracle, finansal alanlar HARİÇ)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("PRODUCER", "Üretici"),
                    ColumnSpec("COUNTRY", "Menşe ülke"),
                    ColumnSpec("MODELNUM", "Model numarası"),
                    ColumnSpec("SERIALNUM", "Seri numarası"),
                    ColumnSpec("MATSALACGRP", "Satış muhasebe grubu"),
                    ColumnSpec("MATPURACGRP", "Satınalma muhasebe grubu"),
                ),
            ),
            TableSpec(
                name="HAKSUPPSTOCK",
                label="Malzeme başına tedarikçi minimum stok taahhüdü (canlı Oracle)",
                source="oracle",
                required_scope="MATERIAL",
                max_limit=50,
                columns=(
                    ColumnSpec("MATERIAL", "Malzeme numarası"),
                    ColumnSpec("VENDOR", "Tedarikçi kodu"),
                    ColumnSpec("VENDORNAME", "Tedarikçi adı", filterable=False),
                    ColumnSpec("MINSTOCK", "Minimum stok taahhüdü"),
                    ColumnSpec("CURRMINSTOCK", "Güncel minimum stok"),
                    ColumnSpec("ISACTIVE", "Aktif mi (0/1)"),
                ),
            ),
        ),
    ),
    # DIKKAT (VPN erisimiyle dogrulandi - eskiden "VPN/erisim onayi
    # saglaninca doldurulacak" deniyordu, bu yanlisti): mevcut Oracle
    # baglantisinin gordugu HAUSTEMP semasinda TOPLAM 30 tablo var, HEPSI
    # malzeme ana verisiyle ilgili (IASMAT*/HAKMAT*/HAK<makine tipi>* spec
    # tablolari) - satinalma siparisi, satis siparisi veya stok HAREKETI
    # (giris/cikis islem gecmisi) tablosu bu baglantida HIC YOK. ALL_TABLES
    # sadece bu Oracle kullanicisinin SELECT yetkisi oldugu tablolari listeler,
    # yani bu VPN/ag erisimi meselesi degil, Oracle YETKI (grant) meselesi -
    # bu tablolar ayni/farkli bir Oracle semasinda gercekten varsa bile, bu
    # kullaniciya ACIKCA yetki verilmeden gorunmezler. Doldurmak icin: (1) IT
    # bu Oracle kullanicisina (veya yeni bir kullaniciya) ilgili tablolarda
    # SELECT yetkisi vermeli, (2) o zaman gercek kolon adlari get_columns() ile
    # kesfedilip (tahmin edilmeden) buraya TEK TEK eklenir.
    "satinalma": ModuleSpec(key="satinalma", label="Satınalma Siparişleri"),
    "satis": ModuleSpec(key="satis", label="Satış Siparişleri"),
    "stok": ModuleSpec(key="stok", label="Stok Hareketleri"),
}


def enabled_modules() -> dict[str, ModuleSpec]:
    """AI'a fiilen acik olan (enabled=True VE en az bir tablosu tanimli) moduller."""
    return {key: mod for key, mod in REGISTRY.items() if mod.enabled and mod.tables}
