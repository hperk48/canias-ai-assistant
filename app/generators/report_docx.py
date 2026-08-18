"""Kurumsal Word (.docx) kalite raporu ureticisi.

Webapp'in dashboard'unda gosterilen ayni veriden (yerel SQLite + quality_summary.json)
profesyonel bir Word belgesi uretir. python-docx kullanilir (Node.js/docx-js DEGIL) -
bu proje bastan sona saf Python; yeni bir dil/runtime bagimliligi eklemek yerine
mevcut pip tabanli mimariye tutarli kalindi.

Kurumsal kimlik: HAUS Centrifuge Technologies logosu ve adi kullaniciyla teyit
edilerek eklendi (bkz. app/generators/assets/haus_logo.png - resmi sitesinden
(hausworld.com) kullanici onayiyla indirildi). Rapor bir kapak sayfasi (logo,
sirket adi, hazirlayan/onaylayan alanlari), gercek bir Word Icindekiler (TOC)
alani, numarali bolumler ve sayfa numarasi iceren daha resmi bir duzene sahiptir.

Bu modul Flask'a/Oracle'a/SQLite'a BAGLI DEGIL - sadece hazir Python veri
yapilarindan (dict/list) bir docx dosyasi uretir. Veri toplama app/webapp.py'dedir.
"""

from datetime import datetime
from io import BytesIO
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

COMPANY_NAME = "HAUS Centrifuge Technologies"
LOGO_PATH = Path(__file__).resolve().parent / "assets" / "haus_logo.png"

BRAND_COLOR = RGBColor(0x3B, 0x3A, 0x8F)
MUTED_COLOR = RGBColor(0x5B, 0x61, 0x69)
ACCENT_COLOR = RGBColor(0xB9, 0x80, 0x3A)
GOOD_COLOR = RGBColor(0x2F, 0x8F, 0x5B)
WARN_COLOR = RGBColor(0xB5, 0x79, 0x0F)
BAD_COLOR = RGBColor(0xC7, 0x3A, 0x3A)


TABLE_STYLE = "Table Grid"


# --------------------------------------------------------------------------
# Coklu dil destegi (SADECE genel/filtreli kurumsal rapor icin - kullaniciyla
# teyit edildi, tekil malzeme raporu ve haftalik rapor kapsam disi birakildi).
# Tekil malzeme raporu fonksiyonlari (build_material_report ve yardimcilari)
# asagidaki REPORT_LANG helper'larini lang="tr" varsayilanla cagirir, bu
# yuzden davranislari degismez.
# --------------------------------------------------------------------------

SUPPORTED_REPORT_LANGS = ("tr", "en", "ru", "it", "es")

REPORT_STRINGS = {
    "tr": {
        "report_title": "Malzeme Kartı Kalite Raporu",
        "scope_prefix": "Kapsam: {scope}",
        "cover_note": "Bu rapor Canias AI Malzeme Kartı Kalite Asistanı tarafından otomatik olarak üretilmiştir.",
        "prepared_by": "Hazırlayan",
        "approved_by": "Onaylayan",
        "name_date": "Ad Soyad / Tarih",
        "toc_hint": 'İçindekiler tablosunu görmek için sağ tıklayıp "Alanları Güncelle" (veya F9) seçin.',
        "page_prefix": "Sayfa ",
        "toc_heading": "İçindekiler",
        "sec_exec_summary": "Yönetici Özeti",
        "ai_eval_heading": "AI Değerlendirmesi",
        "ai_eval_note": (
            "Bu değerlendirme, yerel (Ollama) yapay zekâ modeli tarafından üretilmiştir; "
            "veri hiçbir zaman dış sunucuya gönderilmemiştir."
        ),
        "ai_summary_note": (
            "Bu özet, yerel (Ollama) yapay zekâ modeli tarafından aşağıdaki tablolardaki "
            "sayısal verilerden üretilmiştir; veri hiçbir zaman dış sunucuya gönderilmemiştir."
        ),
        "sec_overview": "Genel Görünüm",
        "sec_top_issues": "En Sık Görülen Sorun Türleri",
        "sec_worst": "İncelenmesi Gereken Malzemeler",
        "no_records": "Kayıt bulunamadı.",
        "sec_matgrp": "Malzeme Grubuna Göre Dağılım",
        "sec_avg_scores": "Ortalama Alt Skorlar",
        "sec_dup_distribution": "Mükerrer Kayıt Riski Dağılımı",
        "sec_best": "En İyi Performans Gösteren Malzemeler",
        "sec_portfolio": "Portföy Genelinde Nadir Konfigürasyon Seçenekleri",
        "portfolio_intro": (
            "HAK* teknik spesifikasyon tablolarındaki IS<ALAN> bayrakları, tüm portföy genelinde "
            "ne sıklıkta \"uygulanabilir/seçili\" işaretlenmiş — malzeme bazlı değil, ürün "
            "portföyünün tamamına bakan bir istatistiktir. Düşük yüzdeli satırlar, nadiren "
            "tercih edilen konfigürasyon seçenekleridir."
        ),
        "col_score_name": "Skor",
        "col_score_value": "Ortalama Değer",
        "col_dup_level": "Risk Seviyesi",
        "col_dup_count": "Malzeme Sayısı",
        "col_table_name": "Tablo",
        "col_field_name": "Alan",
        "col_selected_total": "Seçili / Toplam",
        "col_pct": "Oran",
        "dup_risk_labels": {"Dusuk": "Düşük", "Orta": "Orta", "Yuksek": "Yüksek"},
        "footer_note": (
            "Bu rapor, önceden hesaplanmış deterministik kalite kurallarına (Completeness, "
            "Translation, Duplicate Risk, Classification, Unit Consistency) dayanmaktadır ve "
            "otomatik olarak üretilmiştir."
        ),
        "col_issue_type": "Sorun Türü",
        "col_material_count": "Malzeme Sayısı",
        "col_material": "Malzeme",
        "col_overall": "Overall",
        "col_top_issue": "Tespit Edilen Başlıca Sorun",
        "col_matgrp": "Malzeme Grubu",
        "col_avg_overall": "Ortalama Overall",
        "unknown": "bilinmiyor",
        "summary_intro": (
            "Bu rapor, Canias ERP'de kayıtlı{scope_clause} {total} malzeme kartının otomatik "
            "kalite analizini özetlemektedir. Ortalama genel kalite skoru {avg}/100'dür."
        ),
        "summary_scope_clause": " (filtre: {scope})",
        "summary_review": (
            "{review} malzeme (%{pct}) manuel inceleme eşiğinin altında kalmış ve öncelikli "
            "olarak gözden geçirilmelidir."
        ),
        "summary_dup": "{dup} malzemede orta veya yüksek mükerrer kayıt riski tespit edilmiştir.",
        "summary_top_issue": 'En sık görülen sorun türü "{issue}" olup {count} malzemede tespit edilmiştir.',
        "overview_text": (
            "Toplam {total} malzeme analiz edilmiştir. Ortalama Overall skoru {avg}/100'dür. "
            "{review} malzeme manuel incelemeye alınmalıdır; {lang_missing} malzemede en az bir "
            "dilde açıklama eksikliği, {dup} malzemede orta veya yüksek mükerrer kayıt riski "
            "tespit edilmiştir."
        ),
    },
    "en": {
        "report_title": "Material Master Data Quality Report",
        "scope_prefix": "Scope: {scope}",
        "cover_note": "This report was generated automatically by the Canias AI Material Master Data Quality Assistant.",
        "prepared_by": "Prepared by",
        "approved_by": "Approved by",
        "name_date": "Name / Date",
        "toc_hint": 'Right-click and choose "Update Field" (or press F9) to populate the table of contents.',
        "page_prefix": "Page ",
        "toc_heading": "Table of Contents",
        "sec_exec_summary": "Executive Summary",
        "ai_eval_heading": "AI Evaluation",
        "ai_eval_note": (
            "This evaluation was generated by a local (Ollama) AI model; the data was never "
            "sent to an external server."
        ),
        "ai_summary_note": (
            "This summary was generated by a local (Ollama) AI model from the aggregated figures "
            "in the tables below; the underlying data was never sent to an external server."
        ),
        "sec_overview": "Overview",
        "sec_top_issues": "Most Common Issue Types",
        "sec_worst": "Materials Requiring Review",
        "no_records": "No records found.",
        "sec_matgrp": "Breakdown by Material Group",
        "sec_avg_scores": "Average Sub-Scores",
        "sec_dup_distribution": "Duplicate-Record Risk Distribution",
        "sec_best": "Best-Performing Materials",
        "sec_portfolio": "Rarely Used Configuration Options Across the Portfolio",
        "portfolio_intro": (
            "IS<FIELD> flags in the HAK* technical specification tables, showing how often each "
            "option is marked \"applicable/selected\" across the ENTIRE portfolio — not per "
            "material. Low-percentage rows are rarely chosen configuration options."
        ),
        "col_score_name": "Score",
        "col_score_value": "Average Value",
        "col_dup_level": "Risk Level",
        "col_dup_count": "Material Count",
        "col_table_name": "Table",
        "col_field_name": "Field",
        "col_selected_total": "Selected / Total",
        "col_pct": "Share",
        "dup_risk_labels": {"Dusuk": "Low", "Orta": "Medium", "Yuksek": "High"},
        "footer_note": (
            "This report is based on pre-computed, deterministic quality rules (Completeness, "
            "Translation, Duplicate Risk, Classification, Unit Consistency) and was generated "
            "automatically."
        ),
        "col_issue_type": "Issue Type",
        "col_material_count": "Material Count",
        "col_material": "Material",
        "col_overall": "Overall",
        "col_top_issue": "Main Issue Detected",
        "col_matgrp": "Material Group",
        "col_avg_overall": "Average Overall",
        "unknown": "unknown",
        "summary_intro": (
            "This report summarizes the automated quality analysis of {total} material master "
            "records{scope_clause} in Canias ERP. The average overall quality score is {avg}/100."
        ),
        "summary_scope_clause": " (filter: {scope})",
        "summary_review": (
            "{review} materials ({pct}%) fall below the manual review threshold and should be "
            "reviewed as a priority."
        ),
        "summary_dup": "{dup} materials show a medium or high duplicate-record risk.",
        "summary_top_issue": 'The most common issue is "{issue}", found in {count} materials.',
        "overview_text": (
            "A total of {total} materials were analyzed. The average Overall score is {avg}/100. "
            "{review} materials require manual review; {lang_missing} materials are missing a "
            "description in at least one language, and {dup} materials show a medium or high "
            "duplicate-record risk."
        ),
    },
    "ru": {
        "report_title": "Отчёт о качестве данных материалов",
        "scope_prefix": "Область охвата: {scope}",
        "cover_note": "Этот отчёт был автоматически сформирован ассистентом Canias AI по контролю качества карточек материалов.",
        "prepared_by": "Составил",
        "approved_by": "Утвердил",
        "name_date": "ФИО / Дата",
        "toc_hint": 'Чтобы обновить оглавление, щёлкните правой кнопкой мыши и выберите «Обновить поле» (или нажмите F9).',
        "page_prefix": "Стр. ",
        "toc_heading": "Оглавление",
        "sec_exec_summary": "Краткое резюме",
        "ai_eval_heading": "Оценка ИИ",
        "ai_eval_note": (
            "Эта оценка была сформирована локальной моделью ИИ (Ollama); данные никогда не "
            "отправлялись на внешний сервер."
        ),
        "ai_summary_note": (
            "Это резюме было создано локальной моделью ИИ (Ollama) на основе агрегированных "
            "данных из приведённых ниже таблиц; исходные данные никогда не отправлялись на "
            "внешний сервер."
        ),
        "sec_overview": "Общий обзор",
        "sec_top_issues": "Наиболее частые типы проблем",
        "sec_worst": "Материалы, требующие проверки",
        "no_records": "Записи не найдены.",
        "sec_matgrp": "Распределение по группам материалов",
        "sec_avg_scores": "Средние промежуточные показатели",
        "sec_dup_distribution": "Распределение риска дублирования записей",
        "sec_best": "Материалы с лучшими показателями",
        "sec_portfolio": "Редко используемые опции конфигурации по всему портфелю",
        "portfolio_intro": (
            "Флаги IS<ПОЛЕ> в технических таблицах спецификаций HAK* показывают, как часто "
            "каждая опция отмечена как «применимо/выбрано» по ВСЕМУ портфелю — не по одному "
            "материалу. Строки с низким процентом — редко выбираемые опции конфигурации."
        ),
        "col_score_name": "Показатель",
        "col_score_value": "Среднее значение",
        "col_dup_level": "Уровень риска",
        "col_dup_count": "Количество материалов",
        "col_table_name": "Таблица",
        "col_field_name": "Поле",
        "col_selected_total": "Выбрано / Всего",
        "col_pct": "Доля",
        "dup_risk_labels": {"Dusuk": "Низкий", "Orta": "Средний", "Yuksek": "Высокий"},
        "footer_note": (
            "Этот отчёт основан на заранее рассчитанных детерминированных правилах качества "
            "(Completeness, Translation, Duplicate Risk, Classification, Unit Consistency) и "
            "сформирован автоматически."
        ),
        "col_issue_type": "Тип проблемы",
        "col_material_count": "Количество материалов",
        "col_material": "Материал",
        "col_overall": "Overall",
        "col_top_issue": "Основная выявленная проблема",
        "col_matgrp": "Группа материалов",
        "col_avg_overall": "Средний Overall",
        "unknown": "неизвестно",
        "summary_intro": (
            "Этот отчёт содержит сводку автоматического анализа качества {total} карточек "
            "материалов{scope_clause}, зарегистрированных в Canias ERP. Средний общий показатель "
            "качества составляет {avg}/100."
        ),
        "summary_scope_clause": " (фильтр: {scope})",
        "summary_review": (
            "{review} материалов ({pct}%) находятся ниже порога ручной проверки и должны быть "
            "рассмотрены в первую очередь."
        ),
        "summary_dup": "У {dup} материалов выявлен средний или высокий риск дублирования записи.",
        "summary_top_issue": 'Наиболее частый тип проблемы — «{issue}», обнаружен у {count} материалов.',
        "overview_text": (
            "Всего проанализировано {total} материалов. Средний показатель Overall составляет "
            "{avg}/100. {review} материалов требуют ручной проверки; у {lang_missing} материалов "
            "отсутствует описание как минимум на одном языке, у {dup} материалов выявлен средний "
            "или высокий риск дублирования записи."
        ),
    },
    "it": {
        "report_title": "Rapporto sulla qualità dei dati anagrafici materiali",
        "scope_prefix": "Ambito: {scope}",
        "cover_note": "Questo rapporto è stato generato automaticamente dall'assistente Canias AI per la qualità delle anagrafiche materiali.",
        "prepared_by": "Preparato da",
        "approved_by": "Approvato da",
        "name_date": "Nome / Data",
        "toc_hint": 'Fare clic con il pulsante destro e scegliere "Aggiorna campo" (oppure premere F9) per popolare il sommario.',
        "page_prefix": "Pagina ",
        "toc_heading": "Sommario",
        "sec_exec_summary": "Sintesi esecutiva",
        "ai_eval_heading": "Valutazione IA",
        "ai_eval_note": (
            "Questa valutazione è stata generata da un modello IA locale (Ollama); i dati non "
            "sono mai stati inviati a un server esterno."
        ),
        "ai_summary_note": (
            "Questa sintesi è stata generata da un modello AI locale (Ollama) a partire dai dati "
            "aggregati nelle tabelle seguenti; i dati non sono mai stati inviati a un server esterno."
        ),
        "sec_overview": "Quadro generale",
        "sec_top_issues": "Tipi di problema più frequenti",
        "sec_worst": "Materiali da verificare",
        "no_records": "Nessun record trovato.",
        "sec_matgrp": "Ripartizione per gruppo merce",
        "sec_avg_scores": "Punteggi medi per categoria",
        "sec_dup_distribution": "Distribuzione del rischio di duplicazione",
        "sec_best": "Materiali con le migliori prestazioni",
        "sec_portfolio": "Opzioni di configurazione raramente usate nel portafoglio",
        "portfolio_intro": (
            "I flag IS<CAMPO> nelle tabelle di specifica tecnica HAK* mostrano quanto spesso "
            "ogni opzione è contrassegnata come \"applicabile/selezionata\" sull'INTERO "
            "portafoglio, non per singolo materiale. Le righe con percentuale bassa sono opzioni "
            "di configurazione scelte raramente."
        ),
        "col_score_name": "Punteggio",
        "col_score_value": "Valore medio",
        "col_dup_level": "Livello di rischio",
        "col_dup_count": "Numero di materiali",
        "col_table_name": "Tabella",
        "col_field_name": "Campo",
        "col_selected_total": "Selezionati / Totale",
        "col_pct": "Quota",
        "dup_risk_labels": {"Dusuk": "Basso", "Orta": "Medio", "Yuksek": "Alto"},
        "footer_note": (
            "Questo rapporto si basa su regole di qualità deterministiche pre-calcolate "
            "(Completeness, Translation, Duplicate Risk, Classification, Unit Consistency) ed è "
            "stato generato automaticamente."
        ),
        "col_issue_type": "Tipo di problema",
        "col_material_count": "Numero di materiali",
        "col_material": "Materiale",
        "col_overall": "Overall",
        "col_top_issue": "Problema principale rilevato",
        "col_matgrp": "Gruppo merce",
        "col_avg_overall": "Overall medio",
        "unknown": "sconosciuto",
        "summary_intro": (
            "Questo rapporto riepiloga l'analisi automatica della qualità di {total} anagrafiche "
            "materiali{scope_clause} registrate in Canias ERP. Il punteggio medio di qualità "
            "complessiva è {avg}/100."
        ),
        "summary_scope_clause": " (filtro: {scope})",
        "summary_review": (
            "{review} materiali ({pct}%) risultano al di sotto della soglia di revisione manuale "
            "e devono essere esaminati con priorità."
        ),
        "summary_dup": "{dup} materiali presentano un rischio di duplicazione medio o alto.",
        "summary_top_issue": 'Il problema più frequente è "{issue}", rilevato in {count} materiali.',
        "overview_text": (
            "Sono stati analizzati in totale {total} materiali. Il punteggio Overall medio è "
            "{avg}/100. {review} materiali richiedono una revisione manuale; {lang_missing} "
            "materiali mancano della descrizione in almeno una lingua e {dup} materiali "
            "presentano un rischio di duplicazione medio o alto."
        ),
    },
    "es": {
        "report_title": "Informe de calidad de datos maestros de materiales",
        "scope_prefix": "Alcance: {scope}",
        "cover_note": "Este informe ha sido generado automáticamente por el asistente Canias AI de calidad de datos maestros de materiales.",
        "prepared_by": "Preparado por",
        "approved_by": "Aprobado por",
        "name_date": "Nombre / Fecha",
        "toc_hint": 'Haga clic con el botón derecho y elija "Actualizar campo" (o pulse F9) para generar el índice.',
        "page_prefix": "Página ",
        "toc_heading": "Índice",
        "sec_exec_summary": "Resumen ejecutivo",
        "ai_eval_heading": "Evaluación de la IA",
        "ai_eval_note": (
            "Esta evaluación fue generada por un modelo de IA local (Ollama); los datos nunca "
            "se enviaron a un servidor externo."
        ),
        "ai_summary_note": (
            "Este resumen fue generado por un modelo de IA local (Ollama) a partir de las cifras "
            "agregadas de las tablas siguientes; los datos nunca se enviaron a un servidor externo."
        ),
        "sec_overview": "Visión general",
        "sec_top_issues": "Tipos de problema más frecuentes",
        "sec_worst": "Materiales que requieren revisión",
        "no_records": "No se encontraron registros.",
        "sec_matgrp": "Distribución por grupo de material",
        "sec_avg_scores": "Puntuaciones medias por categoría",
        "sec_dup_distribution": "Distribución del riesgo de duplicidad",
        "sec_best": "Materiales con mejor desempeño",
        "sec_portfolio": "Opciones de configuración poco usadas en toda la cartera",
        "portfolio_intro": (
            "Los indicadores IS<CAMPO> en las tablas de especificación técnica HAK* muestran con "
            "qué frecuencia cada opción está marcada como \"aplicable/seleccionada\" en TODA la "
            "cartera, no por material. Las filas con porcentaje bajo son opciones de "
            "configuración poco elegidas."
        ),
        "col_score_name": "Puntuación",
        "col_score_value": "Valor medio",
        "col_dup_level": "Nivel de riesgo",
        "col_dup_count": "Número de materiales",
        "col_table_name": "Tabla",
        "col_field_name": "Campo",
        "col_selected_total": "Seleccionados / Total",
        "col_pct": "Proporción",
        "dup_risk_labels": {"Dusuk": "Bajo", "Orta": "Medio", "Yuksek": "Alto"},
        "footer_note": (
            "Este informe se basa en reglas de calidad deterministas precalculadas (Completeness, "
            "Translation, Duplicate Risk, Classification, Unit Consistency) y se generó de forma "
            "automática."
        ),
        "col_issue_type": "Tipo de problema",
        "col_material_count": "Número de materiales",
        "col_material": "Material",
        "col_overall": "Overall",
        "col_top_issue": "Principal problema detectado",
        "col_matgrp": "Grupo de material",
        "col_avg_overall": "Overall medio",
        "unknown": "desconocido",
        "summary_intro": (
            "Este informe resume el análisis automático de calidad de {total} fichas de "
            "material{scope_clause} registradas en Canias ERP. La puntuación media de calidad "
            "general es {avg}/100."
        ),
        "summary_scope_clause": " (filtro: {scope})",
        "summary_review": (
            "{review} materiales ({pct}%) están por debajo del umbral de revisión manual y deben "
            "revisarse con prioridad."
        ),
        "summary_dup": "{dup} materiales presentan un riesgo de duplicidad medio o alto.",
        "summary_top_issue": 'El problema más frecuente es "{issue}", detectado en {count} materiales.',
        "overview_text": (
            "Se analizaron un total de {total} materiales. La puntuación Overall media es "
            "{avg}/100. {review} materiales requieren revisión manual; {lang_missing} materiales "
            "carecen de descripción en al menos un idioma y {dup} materiales presentan un riesgo "
            "de duplicidad medio o alto."
        ),
    },
}


def _t(lang: str, key: str) -> str:
    return REPORT_STRINGS.get(lang, REPORT_STRINGS["tr"]).get(key, REPORT_STRINGS["tr"][key])


def _style_header_row(table) -> None:
    """Kurumsal dokumanlarda beklenen sade gorunum: renkli/mavi banding YOK,
    sadece kalin (bold) baslik satiri + ince siyah cizgiler (TABLE_STYLE)."""
    for cell in table.rows[0].cells:
        for paragraph in cell.paragraphs:
            for run in paragraph.runs:
                run.bold = True


def _score_color(score) -> RGBColor:
    if score is None:
        return MUTED_COLOR
    if score >= 80:
        return GOOD_COLOR
    if score >= 50:
        return WARN_COLOR
    return BAD_COLOR


# --------------------------------------------------------------------------
# Dusuk seviye Word alanlari (TOC, sayfa numarasi) - python-docx bunlari
# dogrudan desteklemez, OOXML fldChar/instrText elemanlarini elle eklemek
# gerekir. Standart, yaygin kullanilan bir teknik.
# --------------------------------------------------------------------------

def _add_field(paragraph, instruction: str, placeholder_text: str = "") -> None:
    run = paragraph.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = instruction
    run._r.append(fld_begin)
    run._r.append(instr)

    if placeholder_text:
        sep = OxmlElement("w:fldChar")
        sep.set(qn("w:fldCharType"), "separate")
        run._r.append(sep)
        text_run = paragraph.add_run(placeholder_text)
        text_run.italic = True
        text_run.font.color.rgb = MUTED_COLOR

    end_run = paragraph.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    end_run._r.append(fld_end)


def _add_toc(doc: Document, lang: str = "tr") -> None:
    """Word'de acilinca 'Alanlari Guncelle' (F9) ile doldurulan GERCEK bir
    Icindekiler alani ekler - metin olarak sahte bir liste yazmak yerine,
    Word'un kendi TOC mekanizmasi kullanilir (baslik stilleri zaten
    doc.add_heading() ile ayarlandigi icin otomatik yakalanir)."""
    paragraph = doc.add_paragraph()
    _add_field(paragraph, 'TOC \\o "1-2" \\h \\z \\u', _t(lang, "toc_hint"))


def _add_page_number_footer(doc: Document, lang: str = "tr") -> None:
    footer_paragraph = doc.sections[0].footer.paragraphs[0]
    footer_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    prefix_run = footer_paragraph.add_run(_t(lang, "page_prefix"))
    prefix_run.font.size = Pt(9)
    prefix_run.font.color.rgb = MUTED_COLOR
    _add_field(footer_paragraph, "PAGE")


# --------------------------------------------------------------------------
# Kapak sayfasi
# --------------------------------------------------------------------------

def _add_cover_page(
    doc: Document, report_title: str, scope_description: str | None, generated_at: datetime, lang: str = "tr"
) -> None:
    if LOGO_PATH.exists():
        logo_paragraph = doc.add_paragraph()
        logo_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        logo_run = logo_paragraph.add_run()
        logo_run.add_picture(str(LOGO_PATH), width=Cm(6))

    for _ in range(3):
        doc.add_paragraph()

    company = doc.add_paragraph()
    company.alignment = WD_ALIGN_PARAGRAPH.CENTER
    company_run = company.add_run(COMPANY_NAME)
    company_run.font.size = Pt(15)
    company_run.font.color.rgb = MUTED_COLOR

    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_run = title.add_run(report_title)
    title_run.bold = True
    title_run.font.size = Pt(26)
    title_run.font.color.rgb = BRAND_COLOR

    if scope_description:
        scope = doc.add_paragraph()
        scope.alignment = WD_ALIGN_PARAGRAPH.CENTER
        scope_run = scope.add_run(_t(lang, "scope_prefix").format(scope=scope_description))
        scope_run.bold = True
        scope_run.font.size = Pt(12)
        scope_run.font.color.rgb = ACCENT_COLOR

    date_p = doc.add_paragraph()
    date_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    date_run = date_p.add_run(generated_at.strftime("%d.%m.%Y %H:%M"))
    date_run.font.size = Pt(11)
    date_run.font.color.rgb = MUTED_COLOR

    for _ in range(4):
        doc.add_paragraph()

    sign_table = doc.add_table(rows=1, cols=2)
    sign_table.alignment = WD_TABLE_ALIGNMENT.CENTER
    sign_table.autofit = True
    labels = [_t(lang, "prepared_by"), _t(lang, "approved_by")]
    for cell, label in zip(sign_table.rows[0].cells, labels):
        p1 = cell.paragraphs[0]
        p1.add_run(label).font.size = Pt(10)
        p2 = cell.add_paragraph()
        line_run = p2.add_run("_______________________")
        line_run.font.color.rgb = MUTED_COLOR
        p3 = cell.add_paragraph()
        p3.add_run(_t(lang, "name_date")).font.size = Pt(8)
        p3.runs[0].font.color.rgb = MUTED_COLOR

    note = doc.add_paragraph()
    note.alignment = WD_ALIGN_PARAGRAPH.CENTER
    note_run = note.add_run(_t(lang, "cover_note"))
    note_run.italic = True
    note_run.font.size = Pt(9)
    note_run.font.color.rgb = MUTED_COLOR

    doc.add_page_break()


# --------------------------------------------------------------------------
# Yonetici ozeti metni (AI'siz, her zaman calisan varsayilan)
# --------------------------------------------------------------------------

def build_deterministic_summary(
    stats: dict, summary: dict | None, scope_description: str | None = None, lang: str = "tr"
) -> str:
    """AI kullanmadan, mevcut agrege sayilardan tam cumlelik bir yonetici ozeti
    uretir - Word raporunun HER ZAMAN (ALLOW_LIVE_AI kapali olsa bile) calisan
    guvenilir varsayilani. AI'li versiyon (bkz. webapp.py export_docx route'u)
    isteniyor ve mumkunse bunun yerine kullanilir.

    scope_description verilirse (orn. "Malzeme grubu=UR01") rapor TUM veri seti
    yerine dashboard'daki mevcut filtreye uyan bir alt kumeyi kapsadigini acikca
    belirtir - kullanicinin CSV'de zaten oldugu gibi Word raporunu da filtreye
    gore daraltabilmesi icin (bkz. export_docx route'u)."""
    total = stats.get("total") or 0
    avg = stats.get("avg_overall")
    review = stats.get("review_count") or 0
    dup = stats.get("duplicate_risk_count") or 0
    pct_review = round(100 * review / total, 1) if total else 0

    scope_clause = _t(lang, "summary_scope_clause").format(scope=scope_description) if scope_description else ""
    avg_text = avg if avg is not None else _t(lang, "unknown")
    parts = [_t(lang, "summary_intro").format(total=total, scope_clause=scope_clause, avg=avg_text)]
    if review:
        parts.append(_t(lang, "summary_review").format(review=review, pct=pct_review))
    if dup:
        parts.append(_t(lang, "summary_dup").format(dup=dup))
    if summary and summary.get("top_5_issue_types"):
        top = summary["top_5_issue_types"][0]
        parts.append(_t(lang, "summary_top_issue").format(issue=top["issue"], count=top["count"]))
    return " ".join(parts)


# --------------------------------------------------------------------------
# Tablo yardimcilari
# --------------------------------------------------------------------------

def _build_general_overview_text(stats: dict, lang: str = "tr") -> str:
    """'Genel Görünüm' bolumunu Gosterge/Deger TABLOSU yerine DUZ METIN olarak
    yazar - Yonetici Ozeti'yle ayni turden tek-degerli sayilari tekrar tekrar
    kucuk tablolara bolmek yerine, gercek bir raporun yazacagi gibi cumle
    haline getirir. Tablolar bu dosyada SADECE gercekten cok satirli/karsilastirmali
    veri (sorun turu listesi, malzeme listesi, grup listesi) icin kullanilir."""
    total = stats.get("total") or 0
    avg = stats.get("avg_overall")
    review = stats.get("review_count") or 0
    lang_missing = stats.get("translation_mismatch_count") or 0
    dup = stats.get("duplicate_risk_count") or 0
    avg_text = avg if avg is not None else _t(lang, "unknown")
    return _t(lang, "overview_text").format(
        total=total, avg=avg_text, review=review, lang_missing=lang_missing, dup=dup
    )


def _add_issue_table(doc: Document, summary: dict, lang: str = "tr") -> None:
    table = doc.add_table(rows=1, cols=2)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_issue_type")
    hdr[1].text = _t(lang, "col_material_count")
    _style_header_row(table)
    for item in summary["top_5_issue_types"]:
        cells = table.add_row().cells
        cells[0].text = item["issue"]
        cells[1].text = str(item["count"])


def _add_worst_table(doc: Document, worst: list[dict], lang: str = "tr") -> None:
    table = doc.add_table(rows=1, cols=3)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_material")
    hdr[1].text = _t(lang, "col_overall")
    hdr[2].text = _t(lang, "col_top_issue")
    _style_header_row(table)
    for m in worst:
        cells = table.add_row().cells
        cells[0].text = m["material"]
        cells[1].text = str(m["overall"])
        if cells[1].paragraphs[0].runs:
            cells[1].paragraphs[0].runs[0].font.color.rgb = _score_color(m["overall"])
        cells[2].text = m.get("top_issue") or "-"


def _add_matgrp_table(doc: Document, matgrp_breakdown: list[dict], lang: str = "tr") -> None:
    table = doc.add_table(rows=1, cols=3)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_matgrp")
    hdr[1].text = _t(lang, "col_material_count")
    hdr[2].text = _t(lang, "col_avg_overall")
    _style_header_row(table)
    for g in matgrp_breakdown:
        cells = table.add_row().cells
        cells[0].text = g["matgrp"]
        cells[1].text = str(g["count"])
        cells[2].text = str(g["avg_overall"])


def _add_avg_scores_table(doc: Document, average_scores: dict, lang: str = "tr") -> None:
    """Genel/filtreli raporun sadece Overall degil, TUM alt skorlarin (Completeness,
    Translation, Classification, Unit Consistency, Overall) ortalamasini gosteren
    tablosu - onceden rapor sadece Overall'a odakliydi, kullanici talebiyle
    ('genel her seyiyle olsun') eklendi."""
    labels = [
        ("completeness", "Completeness"), ("translation", "Translation"),
        ("classification", "Classification"), ("unit_consistency", "Unit Consistency"),
        ("overall", "Overall"),
    ]
    table = doc.add_table(rows=1, cols=2)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_score_name")
    hdr[1].text = _t(lang, "col_score_value")
    _style_header_row(table)
    for key, label in labels:
        value = average_scores.get(key)
        if value is None:
            continue
        cells = table.add_row().cells
        cells[0].text = label
        cells[1].text = f"{value}/100"


def _add_dup_distribution_table(doc: Document, distribution: dict, lang: str = "tr") -> None:
    """Mukerrer kayit riski dagilimini (Dusuk/Orta/Yuksek kac malzeme) gosterir -
    onceden sadece 'orta+yuksek' TOPLAM sayisi vardi, dagilimin kendisi yoktu."""
    dup_labels = _t(lang, "dup_risk_labels")
    table = doc.add_table(rows=1, cols=2)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_dup_level")
    hdr[1].text = _t(lang, "col_dup_count")
    _style_header_row(table)
    for key in ("Dusuk", "Orta", "Yuksek"):
        if key not in distribution:
            continue
        cells = table.add_row().cells
        cells[0].text = dup_labels.get(key, key)
        cells[1].text = str(distribution[key])


def _add_best_table(doc: Document, best: list[dict], lang: str = "tr") -> None:
    """_add_worst_table ile ayni sekil, ama EN IYI performansli malzemeler icin -
    rapor onceden SADECE sorunlu malzemeleri gosteriyordu ('hata bazli'),
    kullanici talebiyle genel bir gorunum icin iyi performans da eklendi."""
    table = doc.add_table(rows=1, cols=2)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_material")
    hdr[1].text = _t(lang, "col_overall")
    _style_header_row(table)
    for m in best:
        cells = table.add_row().cells
        cells[0].text = m["material"]
        cells[1].text = str(m["overall"])
        if cells[1].paragraphs[0].runs:
            cells[1].paragraphs[0].runs[0].font.color.rgb = _score_color(m["overall"])


def _add_portfolio_insights_table(doc: Document, insights: list[dict], lang: str = "tr") -> None:
    """Malzeme bazli degil, PORTFOY genelindeki nadir konfigurasyon secenekleri
    (bkz. app/quality_analysis.py compute_portfolio_insights) - raporun 'sadece
    hata bazli' olmaktan cikip genel bir gorunum sunmasi icin eklendi."""
    table = doc.add_table(rows=1, cols=4)
    table.style = TABLE_STYLE
    hdr = table.rows[0].cells
    hdr[0].text = _t(lang, "col_table_name")
    hdr[1].text = _t(lang, "col_field_name")
    hdr[2].text = _t(lang, "col_selected_total")
    hdr[3].text = _t(lang, "col_pct")
    _style_header_row(table)
    for row in insights:
        cells = table.add_row().cells
        cells[0].text = str(row.get("table"))
        cells[1].text = str(row.get("field"))
        cells[2].text = f"{row.get('selected_count')} / {row.get('total_count')}"
        cells[3].text = f"%{row.get('selected_pct')}"


def _add_footer_note(doc: Document, text: str) -> None:
    footer = doc.add_paragraph()
    footer_run = footer.add_run(text)
    footer_run.italic = True
    footer_run.font.size = Pt(8)
    footer_run.font.color.rgb = MUTED_COLOR


# --------------------------------------------------------------------------
# Genel (tum veri seti / filtrelenmis) kalite raporu
# --------------------------------------------------------------------------

def build_quality_report(
    *,
    generated_at: datetime,
    stats: dict,
    summary: dict | None,
    worst: list[dict],
    matgrp_breakdown: list[dict],
    executive_summary_text: str,
    executive_summary_is_ai: bool,
    scope_description: str | None = None,
    lang: str = "tr",
    best: list[dict] | None = None,
    portfolio_insights: list[dict] | None = None,
) -> BytesIO:
    if lang not in SUPPORTED_REPORT_LANGS:
        lang = "tr"
    doc = Document()

    section = doc.sections[0]
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(2.2)
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)

    _add_cover_page(doc, _t(lang, "report_title"), scope_description, generated_at, lang)
    _add_page_number_footer(doc, lang)

    doc.add_heading(_t(lang, "toc_heading"), level=1)
    _add_toc(doc, lang)
    doc.add_page_break()

    section_no = 1

    doc.add_heading(f"{section_no}. {_t(lang, 'sec_exec_summary')}", level=1)
    section_no += 1
    doc.add_paragraph(executive_summary_text)
    if executive_summary_is_ai:
        note = doc.add_paragraph()
        note_run = note.add_run(_t(lang, "ai_summary_note"))
        note_run.italic = True
        note_run.font.size = Pt(9)
        note_run.font.color.rgb = MUTED_COLOR

    doc.add_heading(f"{section_no}. {_t(lang, 'sec_overview')}", level=1)
    section_no += 1
    doc.add_paragraph(_build_general_overview_text(stats, lang))

    if summary and summary.get("average_scores"):
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_avg_scores')}", level=1)
        section_no += 1
        _add_avg_scores_table(doc, summary["average_scores"], lang)

    if summary and summary.get("duplicate_risk_distribution"):
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_dup_distribution')}", level=1)
        section_no += 1
        _add_dup_distribution_table(doc, summary["duplicate_risk_distribution"], lang)

    if summary and summary.get("top_5_issue_types"):
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_top_issues')}", level=1)
        section_no += 1
        _add_issue_table(doc, summary, lang)

    doc.add_heading(f"{section_no}. {_t(lang, 'sec_worst')}", level=1)
    section_no += 1
    if worst:
        _add_worst_table(doc, worst, lang)
    else:
        doc.add_paragraph(_t(lang, "no_records"))

    if best:
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_best')}", level=1)
        section_no += 1
        _add_best_table(doc, best, lang)

    if matgrp_breakdown:
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_matgrp')}", level=1)
        section_no += 1
        _add_matgrp_table(doc, matgrp_breakdown, lang)

    if portfolio_insights:
        doc.add_heading(f"{section_no}. {_t(lang, 'sec_portfolio')}", level=1)
        section_no += 1
        doc.add_paragraph(_t(lang, "portfolio_intro"))
        _add_portfolio_insights_table(doc, portfolio_insights, lang)

    _add_footer_note(doc, _t(lang, "footer_note"))

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer


# --------------------------------------------------------------------------
# Tek malzeme raporu
# --------------------------------------------------------------------------

def _add_material_score_summary(doc: Document, result: dict) -> None:
    """Tek malzemenin skor ozetini, sekiz satirlik bir Gosterge/Deger tablosu
    yerine iki cumlelik duz metin olarak yazar - bir analistin gercekte
    yazacagi sekilde. Overall degeri yine renkli/kalin vurgulanir."""
    p = doc.add_paragraph()
    p.add_run("Overall (genel kalite) skoru: ")
    score_run = p.add_run(f"{result['overall']}/100")
    score_run.bold = True
    score_run.font.color.rgb = _score_color(result["overall"])
    p.add_run(
        f" — durum: {result['durum']}, önerilen aksiyon: {result['recommended_action']}."
    )
    doc.add_paragraph(
        f"Alt skorlar: Completeness {result['completeness']}/100, "
        f"Translation {result['translation']}/100, "
        f"Classification {result['classification']}/100, "
        f"Unit Consistency {result['unit_consistency']}/100. "
        f"Mükerrer kayıt riski: {result['duplicate_risk']}."
    )


def _add_descriptions_list(doc: Document, descriptions_view: list[dict]) -> None:
    for d in descriptions_view:
        p = doc.add_paragraph(style="List Bullet")
        label_run = p.add_run(f"{d['label']} ({d['lang']}): ")
        label_run.bold = True
        p.add_run(d.get("stext") or "(yok)")


def _build_extras_text(extras: dict) -> str:
    parts = []
    if extras.get("has_picture") is not None:
        parts.append("görsel tanımlı" if extras["has_picture"] else "görsel tanımlı değil")
    if extras.get("vendor_count") is not None:
        vc = extras["vendor_count"]
        parts.append(f"{vc} tedarikçi atanmış" if vc else "tedarikçi atanmamış")
    if extras.get("has_warehouse") is not None:
        parts.append("depo kaydı var" if extras["has_warehouse"] else "depo kaydı yok")
    if extras.get("has_mrp_params") is not None:
        parts.append("MRP parametresi tanımlı" if extras["has_mrp_params"] else "MRP parametresi tanımlı değil")
    if extras.get("has_barcode") is not None:
        parts.append("barkod atanmış" if extras["has_barcode"] else "barkod atanmamış")
    if extras.get("has_fms") is not None:
        parts.append("FMS kaydı var" if extras["has_fms"] else "FMS kaydı yok")
    if extras.get("has_price") is not None:
        parts.append("fiyat tanımı var" if extras["has_price"] else "fiyat tanımı yok")
    if extras.get("has_tech_spec_record") is not None:
        parts.append(
            "teknik spesifikasyon kaydı var" if extras["has_tech_spec_record"]
            else "teknik spesifikasyon kaydı yok"
        )
    if not parts:
        return "Ek sinyal bulunamadı."
    return "Bu malzeme için " + ", ".join(parts) + "."


def _add_identity_card_section(doc: Document, extras: dict) -> None:
    """Malzeme detay sayfasindaki 'Dijital Kimlik Karti'nin Word karsiligi -
    sadece doluluk yuzdesi degil, HAK* teknik spesifikasyon tablosundan okunan
    GERCEK deger(ler)i (model/kapasite/guc vb.) ve MATGRP dogrulamasini
    (spec_table_validation) gosterir. Caller, extras['tech_spec_identity']
    dolu oldugunda cagirir (bkz. build_material_report)."""
    identity = extras["tech_spec_identity"]
    p = doc.add_paragraph()
    p.add_run(f"Teknik spesifikasyon tablosu: ").bold = False
    p.add_run(identity["table"]).bold = True
    for label, value in identity["fields"]:
        doc.add_paragraph(f"{label}: {value}", style="List Bullet")
    validation = extras.get("spec_table_validation")
    if validation:
        if validation.get("mismatch"):
            note = doc.add_paragraph()
            note_run = note.add_run(
                f"Uyarı: malzeme grubu için beklenen teknik tablo {validation['dominant_table']} "
                f"iken, bu malzeme {validation['own_table']} tablosunda kayıtlı."
            )
            note_run.font.color.rgb = BAD_COLOR
        else:
            doc.add_paragraph(
                f"Malzeme grubu için beklenen teknik tablo ile uyumlu ({validation['own_table']})."
            )


def _build_supply_signals_paragraphs(doc: Document, extras: dict) -> None:
    """Webapp'in 'Ek Sinyaller' akordeonundaki, tek satirlik boolean'larin
    (_build_extras_text) OTESINDE kalan cok-parcali/tedarik-odakli bilgileri
    (resmi alternatifler, son revizyon, talep tahmini, tedarikci minimum
    stok taahhudu, teknik spesifikasyon tamligi) rapor tarafina tasir -
    onceden sadece webapp'te gorunuyordu, raporda hic yoktu."""
    official_alternates = extras.get("official_alternates")
    if official_alternates:
        doc.add_paragraph("Resmi alternatif/muadil malzemeler (HAKMATALTER):")
        for alt in official_alternates:
            text = alt.get("alt_material") or ""
            if alt.get("text"):
                text += f" — {alt['text']}"
            doc.add_paragraph(text, style="List Bullet")

    last_revision = extras.get("last_revision")
    if last_revision:
        by = last_revision.get("by") or "bilinmiyor"
        at = last_revision.get("at")
        text_part = last_revision.get("text")
        sentence = f"Son revizyon: {by} tarafından"
        if at:
            sentence += f" {at} tarihinde"
        if text_part:
            sentence += f" — {text_part}"
        doc.add_paragraph(sentence + ".")

    forecast = extras.get("forecast")
    if forecast:
        sentence = f"Talep tahmini: {forecast.get('forecast')}"
        if forecast.get("score") is not None:
            sentence += f" (skor: {forecast['score']})"
        if forecast.get("method"):
            sentence += f", yöntem: {forecast['method']}"
        doc.add_paragraph(sentence + ".")

    supplier_min_stock = extras.get("supplier_min_stock")
    if supplier_min_stock:
        doc.add_paragraph("Tedarikçi minimum stok taahhütleri (HAKSUPPSTOCK):")
        for s in supplier_min_stock:
            text = f"{s.get('vendor')}: minimum {s.get('min_stock')}"
            if s.get("curr_min_stock") is not None:
                text += f" (güncel: {s['curr_min_stock']})"
            doc.add_paragraph(text, style="List Bullet")

    tech_spec_completeness = extras.get("tech_spec_completeness")
    if tech_spec_completeness:
        doc.add_paragraph(
            f"Teknik spesifikasyon tamlığı ({tech_spec_completeness.get('table')}): "
            f"%{tech_spec_completeness.get('completeness_pct')} "
            f"({tech_spec_completeness.get('filled')}/{tech_spec_completeness.get('total')} işaretli alan dolu)."
        )

    language_consistency = extras.get("language_consistency")
    if language_consistency:
        doc.add_paragraph(
            f"Dil tutarlılığı taraması (toplu, AI): {language_consistency.get('status')} — "
            f"{language_consistency.get('reason')}"
        )


def build_material_report(
    *,
    material_no: str,
    result: dict,
    descriptions_view: list[dict],
    extras: dict,
    generated_at: datetime,
    ai_explanation: str | None = None,
    ai_lang: str = "tr",
) -> BytesIO:
    """Tek bir malzeme icin kurumsal Word raporu - dashboard/filtre raporundan
    BAGIMSIZ, sadece o malzemenin onceden hesaplanmis skorlarini/tespitlerini/
    ek sinyallerini kapsar. app/webapp.py'deki /material/<no>/export.docx
    route'u tarafindan cagrilir."""
    doc = Document()

    section = doc.sections[0]
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(2.2)
    section.top_margin = Cm(2)
    section.bottom_margin = Cm(2)

    _add_cover_page(doc, "Malzeme Kalite Raporu", f"Malzeme {material_no}", generated_at)
    _add_page_number_footer(doc)

    section_no = 1

    doc.add_heading(f"{section_no}. Skor Özeti", level=1)
    section_no += 1
    _add_material_score_summary(doc, result)

    if extras.get("tech_spec_identity") and extras["tech_spec_identity"].get("fields"):
        doc.add_heading(f"{section_no}. Dijital Kimlik Kartı", level=1)
        section_no += 1
        _add_identity_card_section(doc, extras)

    doc.add_heading(f"{section_no}. Açıklamalar", level=1)
    section_no += 1
    if descriptions_view:
        _add_descriptions_list(doc, descriptions_view)
    else:
        doc.add_paragraph("Açıklama bulunamadı.")

    doc.add_heading(f"{section_no}. Tespitler", level=1)
    section_no += 1
    if result.get("issues"):
        for issue in result["issues"]:
            doc.add_paragraph(issue, style="List Bullet")
    else:
        doc.add_paragraph("Tespit edilen bir sorun yok.")

    doc.add_heading(f"{section_no}. Ek Sinyaller", level=1)
    section_no += 1
    doc.add_paragraph(_build_extras_text(extras))
    _build_supply_signals_paragraphs(doc, extras)

    if ai_explanation:
        if ai_lang not in SUPPORTED_REPORT_LANGS:
            ai_lang = "tr"
        doc.add_heading(f"{section_no}. {_t(ai_lang, 'ai_eval_heading')}", level=1)
        section_no += 1
        doc.add_paragraph(ai_explanation)
        note = doc.add_paragraph()
        note_run = note.add_run(_t(ai_lang, "ai_eval_note"))
        note_run.italic = True
        note_run.font.size = Pt(9)
        note_run.font.color.rgb = MUTED_COLOR

    _add_footer_note(
        doc,
        "Bu rapor, önceden hesaplanmış deterministik kalite kurallarına (Completeness, "
        "Translation, Duplicate Risk, Classification, Unit Consistency) dayanmaktadır ve "
        "otomatik olarak üretilmiştir.",
    )

    buffer = BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer
