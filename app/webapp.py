"""Sorgulama arayuzu: dashboard (KPI'lar, en dusuk/en yuksek skorlu malzemeler,
MATGRP filtresi, dogal dil arama), malzeme detay sayfasi (onceden hesaplanmis
skorlar + istege bagli canli AI aciklamasi) ve CSV disa aktarma.

GUVENLIK / MIMARI NOTU: Kalite skorlari VE malzeme aciklamalari (STEXT/LTEXT,
5 dil) artik Oracle'da degil, app/quality_analysis.py'nin yazdigi yerel bir
SQLite dosyasindadir (app/reports/mat_quality_scores.db). Bu dosya (webapp.py
dahil) HICBIR ZAMAN Oracle'a baglanmaz/sorgu atmaz - gercek IASMATX tablosu
milyonlarca satir olabilir (bu ortamda ~27M) ve indexsiz bir arama (orn.
MATERIAL'daki tutarsiz bosluk doldurmasi yuzunden TRIM(MATERIAL) gerekirdi)
her sayfa yuklemesinde cok pahali/yavas olurdu. Bunun yerine
app/quality_analysis.py zaten okudugu aciklama metnini (sadece isledigi
malzeme orneklemi kadar - orn. --limit 200 ile calistirilirsa sadece o 200
malzeme) yerel dosyaya kaydeder, webapp bunu okur.

"AI ile Acikla", "Dogal dilde ara" ve "Genel Sorgu Asistani" ozellikleri
(canli AI cagrisi, gercek malzeme verisini/arama sorgusunu yerel Ollama
modeline gonderir - hicbir bulut saglayiciya CIKMAZ) settings.allow_live_ai
ile kapatilabilir - varsayilan KAPALI (.env -> ALLOW_LIVE_AI=false). Kapaliyken
bu butonlar/formlar arayuzde hic gorunmez; route'lar da dogrudan cagrilsa bile
ayni sekilde reddeder (bkz. app/generators/live_ai.py'deki merkezi kontrol).

Route'lar:
  GET  /                                  -> dashboard (KPI kartlari, arama kutusu,
                                              dogal dil arama, en dusuk 10 / en yuksek
                                              10 malzeme, MATGRP filtresi, filtre/sorgu
                                              sonuclari)
  POST /search                            -> arama kutusundan gelen malzeme no'yu
                                              /material/<material_no>'ya yonlendirir
  POST /nl-search                         -> dogal dil sorguyu AI ile yapisal
                                              filtreye cevirip dashboard'a filtre
                                              query-string'iyle yonlendirir
  GET  /material/<material_no>            -> malzeme detay sayfasi (ONCEDEN
                                              HESAPLANMIS skorlar, hesaplama yapmaz)
  POST /material/<material_no>/explain    -> CANLI AI cagrisi ile 2-3 cumlelik
                                              sade aciklama uretir
  POST /ai-summary                        -> quality_summary.json'daki agrege
                                              rapor ozerine 3-4 cumlelik AI yorumu ekler
  POST /nl-query                          -> Genel Sorgu Asistani: app/nl_query/
                                              registry'sindeki tablolarda (mat_quality_
                                              scores, IASMATVENDORS, IASMATSTOCK)
                                              dogal dilde sorgu calistirir
  GET  /export.csv                        -> mevcut filtreyi (matgrp/missing_en/
                                              missing_tr/min_overall/max_overall/
                                              duplicate_risk query param'lariyla)
                                              CSV olarak indirir; filtre yoksa tum
                                              tabloyu indirir

Skorlar icin once app/quality_analysis.py calistirilmis olmalidir:
    .venv\\Scripts\\python.exe -m app.quality_analysis

Calistirma:
    .venv\\Scripts\\python.exe -m app.webapp

Tarayicida http://localhost:5000 acilir.
"""

import csv
import io
import json
import math
import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, redirect, render_template_string, request, url_for

from app.config import settings
from app.generators import quality_prompts, report_docx
from app.generators.live_ai import generate_explanation, generate_filter, generate_json
from app.nl_query import QueryRejected, execute as nl_query_execute, generate_query_intent
from app.translation_writeback import apply_translation
from app.field_writeback import add_alternate_material, add_barcode, add_mrp_params, add_price, add_vendor
from app.quality_analysis import (
    ALL_TEXTTYPES,
    DUPLICATE_RISK_SCORE,
    OVERALL_WEIGHTS,
    TEXTTYPE_LABELS,
    check_draft_preserves_codes,
    score_completeness,
    score_completeness_all_texttypes,
    score_translation,
    score_translation_all_texttypes,
)

app = Flask(__name__)

# Kurumsal Word raporunun (export_docx) indirme aninda secilebilecek dilleri -
# sadece bu genel/filtreli rapor coklu dilli, tekil malzeme raporu ve haftalik
# rapor kapsam disi (bkz. report_docx.py REPORT_STRINGS).
REPORT_LANGS = [("tr", "Türkçe"), ("en", "English"), ("ru", "Русский"), ("it", "Italiano"), ("es", "Español")]


def _ai_lang_from_form() -> str:
    """Malzeme detay/dashboard sayfalarindaki AI arac formlarindan gelen `lang`
    alanini okur, whitelist disi bir deger gelirse (form kurcalanmis olsa bile)
    sessizce 'tr'ye duser."""
    lang = request.form.get("lang", "tr")
    return lang if lang in report_docx.SUPPORTED_REPORT_LANGS else "tr"


def _generate_ai_text(prompt: str, lang: str) -> str:
    """generate_explanation() sarmalayicisi: RU/ES icin (bkz. quality_prompts.
    TRANSLATE_FALLBACK_LANGS docstring'i - canli testte gozlemlenen bir
    llama3.1 siniri) IKINCI bir 'sadece cevir' cagrisiyla sonucu guvenceye
    alir. EN/IT/TR'de ilk gecis zaten guvenilir - gereksiz ikinci cagri
    yapilmaz (hem hiz hem sadelik icin)."""
    text = generate_explanation(prompt)
    if lang in quality_prompts.TRANSLATE_FALLBACK_LANGS:
        try:
            text = generate_explanation(quality_prompts.build_translate_prompt(text, lang))
        except Exception as exc:
            print(f"[uyari] Ikinci asama ceviri basarisiz, ilk sonuc kullanildi: {exc}")
    return text


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _generate_long_ai_text(prompt: str, lang: str) -> str:
    """_generate_ai_text ile ayni amac, ama SERBEST/COK CUMLELIK paragraf ureten
    promptlar icin (Dashboard AI Ozeti, AI ile Acikla vb.). Canli testte
    gozlemlendi: kisa/etiketli cevaplarda ise yarayan yaklasimlar (dogrudan
    hedef dilde uret VEYA tum paragrafi tek seferde cevir) burada GUVENILMEZ -
    llama3.1 birden fazla cumlelik bir metinde talimati sessizce yok sayip
    Turkce yazmaya devam edebiliyor. Bunun yerine: paragraf HER ZAMAN once
    Turkce uretilir (prompt zaten lang="tr" ile cagrilir), sonra CUMLE CUMLE
    (build_translate_prompt ile ayni - tek cumle cevirisi guvenilir calisiyor)
    cevrilip yeniden birlestirilir."""
    text = generate_explanation(prompt)
    if lang == "tr":
        return text
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]
    if not sentences:
        return text
    translated_sentences = []
    for sentence in sentences:
        try:
            translated_sentences.append(generate_explanation(quality_prompts.build_translate_prompt(sentence, lang)))
        except Exception as exc:
            print(f"[uyari] Cumle cevrilemedi, orijinal kullanildi: {exc}")
            translated_sentences.append(sentence)
    return " ".join(translated_sentences)

QUALITY_DB_PATH = Path(__file__).resolve().parent / "reports" / "mat_quality_scores.db"
SUMMARY_JSON_PATH = Path(__file__).resolve().parent / "reports" / "quality_summary.json"
PORTFOLIO_INSIGHTS_JSON_PATH = Path(__file__).resolve().parent / "reports" / "portfolio_insights.json"

MANUAL_REVIEW_THRESHOLD = 60
DASHBOARD_LIMIT = 10
FILTER_RESULT_LIMIT = 25
GAUGE_RADIUS = 30
GAUGE_CIRCUMFERENCE = 2 * math.pi * GAUGE_RADIUS

DUPLICATE_RISK_DISPLAY = {"Dusuk": "Düşük", "Orta": "Orta", "Yuksek": "Yüksek"}
DUPLICATE_RISK_CLASS = {"Dusuk": "good", "Orta": "warn", "Yuksek": "bad"}
CLASS_HEX = {"good": "#2f8f5b", "warn": "#b5790f", "bad": "#c73a3a", "neutral": "#8a8985"}

CSV_COLUMNS = ["MATERIAL", "COMPLETENESS", "TRANSLATION", "DUPLICATE_RISK",
               "CLASSIFICATION", "UNIT_CONSISTENCY", "OVERALL", "RECOMMENDED_ACTION", "FLAGGED_ISSUES"]

TABLER_ICONS = '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@tabler/icons-webfont/dist/tabler-icons.min.css">'

STYLE = """
:root {
  --paper: #eef1f4;
  --surface: #ffffff;
  --surface-alt: #f4f6f8;
  --ink: #16202c;
  --muted: #5b6b7c;
  --faint: #8b98a6;
  --border: #dce2e8;

  --brand: #1f3a5f;
  --brand-dark: #16293f;
  --brand-tint: #e7edf3;

  --accent: #b9803a;
  --accent-tint: #f6ebdc;

  --good: #2f7d52;    --good-bg: #e3f3ea;
  --warn: #b4791a;    --warn-bg: #fbf0dd;
  --bad: #c43b3b;     --bad-bg: #fbe7e7;
  --neutral: #6b7684;  --neutral-bg: #e9ecef;

  --shadow: 0 1px 2px rgba(22,32,44,0.04), 0 4px 14px rgba(22,32,44,0.06);
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif;
  background: var(--paper);
  color: var(--ink);
  margin: 0;
  padding: 40px 16px 80px;
  line-height: 1.5;
}
.wrap { max-width: 1000px; margin: 0 auto; }
a { color: var(--brand); text-decoration: none; }
a:hover { text-decoration: underline; }
.back-link { display: inline-flex; align-items: center; gap: 6px; margin-bottom: 16px; font-size: 0.88rem; color: var(--muted); font-weight: 600; }

.header-row { display: flex; align-items: center; gap: 14px; margin-bottom: 24px; }
.icon-box {
  width: 46px; height: 46px; border-radius: 10px;
  background: linear-gradient(145deg, var(--brand), var(--brand-dark)); color: #fff;
  display: flex; align-items: center; justify-content: center;
  font-size: 1.35rem; flex-shrink: 0;
  box-shadow: 0 3px 10px rgba(31,58,95,0.35);
}
.header-text h1 { margin: 0; font-size: 1.32rem; font-weight: 700; letter-spacing: -0.01em; }
.header-text p { margin: 3px 0 0; color: var(--muted); font-size: 0.86rem; }

.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow);
  padding: 22px 24px;
  margin-bottom: 18px;
  animation: fadeInUp 0.35s ease both;
  transition: box-shadow 0.2s ease;
}

@keyframes fadeInUp {
  from { opacity: 0; transform: translateY(8px); }
  to { opacity: 1; transform: translateY(0); }
}
@keyframes fadeIn {
  from { opacity: 0; transform: translateY(-3px); }
  to { opacity: 1; transform: translateY(0); }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
  }
}

.search-bar {
  display: flex; align-items: center; gap: 10px;
  border: 1.5px solid var(--border); border-radius: 10px;
  padding: 0 8px 0 16px; height: 46px; margin-bottom: 12px;
  background: var(--surface-alt);
}
.search-bar i { color: var(--faint); font-size: 1.1rem; }
.search-bar input {
  flex: 1; border: none; outline: none; font-size: 1rem;
  height: 100%; background: transparent; color: var(--ink);
}
.btn {
  display: inline-flex; align-items: center; gap: 6px;
  border: none; border-radius: 8px; height: 38px; padding: 0 18px;
  font-weight: 600; font-size: 0.88rem; cursor: pointer;
  transition: background 0.15s, opacity 0.15s, border-color 0.15s, transform 0.1s, box-shadow 0.15s;
}
.btn:active:not(:disabled) { transform: translateY(1px); }
.btn-brand { background: var(--brand); color: #fff; box-shadow: 0 1px 2px rgba(31,58,95,0.25); }
.btn-brand:hover { background: var(--brand-dark); box-shadow: 0 3px 8px rgba(31,58,95,0.3); }
.btn-dark { background: var(--ink); color: #fff; }
.btn-dark:hover { opacity: 0.85; }
.btn-outline { background: var(--surface); color: var(--ink); border: 1.5px solid var(--border); }
.btn-outline:hover { border-color: var(--brand); color: var(--brand); }
.btn-accent { background: var(--accent-tint); color: var(--accent); border: 1.5px solid transparent; }
.btn-accent:hover { border-color: var(--accent); }
.btn:disabled { opacity: 0.7; cursor: wait; }
.nl-form { display: flex; gap: 10px; }
.nl-form input {
  flex: 1; padding: 0 14px; height: 44px; font-size: 0.95rem;
  border: 1.5px solid var(--border); border-radius: 10px; outline: none;
  background: var(--surface-alt);
}
.nl-form input:focus { border-color: var(--brand); background: var(--surface); }
.hint { font-size: 0.8rem; color: var(--faint); margin: 6px 0 0; }

.notice { background: var(--warn-bg); border: 1px solid #f0d9a8; color: #7a4e0b; padding: 14px 18px; border-radius: 10px; font-size: 0.92rem; }

.info-box { background: #eef3fa; border: 1px solid #cfdcee; color: #2c4a6e; padding: 12px 16px; border-radius: 10px; font-size: 0.85rem; line-height: 1.5; margin-top: 10px; }
.info-box strong { color: var(--brand); }
.info-box.small-top { margin-top: 0; margin-bottom: 12px; }

/* --- Sekmeler (tabs) --- */
.tab-input { position: absolute; opacity: 0; pointer-events: none; }
.tab-bar { display: flex; gap: 4px; margin-bottom: 0; flex-wrap: wrap; }
.tab-label {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 11px 18px; border-radius: 10px 10px 0 0;
  cursor: pointer; font-weight: 600; font-size: 0.88rem; color: var(--muted);
  border: 1px solid transparent; border-bottom: none;
  transition: color 0.15s, background 0.15s;
}
.tab-label:hover { color: var(--brand); }
#tab-genel:checked ~ .tab-bar label[for="tab-genel"],
#tab-ai:checked ~ .tab-bar label[for="tab-ai"],
#tab-arama:checked ~ .tab-bar label[for="tab-arama"],
#tab-portfoy:checked ~ .tab-bar label[for="tab-portfoy"] {
  color: var(--brand); background: var(--surface);
  border-color: var(--border); box-shadow: 0 -2px 0 var(--brand) inset;
}
.tab-panel { display: none; }
#tab-genel:checked ~ #panel-genel,
#tab-ai:checked ~ #panel-ai,
#tab-arama:checked ~ #panel-arama,
#tab-portfoy:checked ~ #panel-portfoy { display: block; }
.tab-panel .card:first-child { border-top-left-radius: 0; }

.kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin-bottom: 24px; }
.kpi-card { background: var(--surface); border: 1px solid var(--border); border-left: 4px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); padding: 18px; display: flex; align-items: center; gap: 14px; transition: box-shadow 0.2s ease, transform 0.2s ease, border-color 0.2s ease; }
.kpi-card:hover { box-shadow: 0 6px 20px rgba(22,32,44,0.12); transform: translateY(-2px); }
.kpi-card:first-child { border-left-color: var(--brand); }
.kpi-card:has(.kpi-icon.red) { border-left-color: var(--bad); }
.kpi-card:has(.kpi-icon.amber) { border-left-color: var(--warn); }
.kpi-card:has(.kpi-icon.purple) { border-left-color: var(--accent); }
.kpi-icon { width: 36px; height: 36px; border-radius: 9px; display: flex; align-items: center; justify-content: center; font-size: 1.05rem; flex-shrink: 0; }
.kpi-icon.red { background: var(--bad-bg); color: var(--bad); }
.kpi-icon.amber { background: var(--warn-bg); color: var(--warn); }
.kpi-icon.purple { background: var(--accent-tint); color: var(--accent); }
.kpi-value { font-size: 1.7rem; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }
.kpi-label { font-size: 0.78rem; color: var(--muted); margin-top: 5px; }

.section-heading { font-size: 1.02rem; font-weight: 700; margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
.section-heading.bad-heading { color: var(--bad); }
.section-heading.good-heading { color: var(--good); }
.section-sub { color: var(--muted); font-size: 0.84rem; margin: 0 0 16px; }
.section-title { font-size: 0.74rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 16px 0 8px; }

.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
@media (max-width: 760px) { .two-col { grid-template-columns: 1fr; } }

.top-row { display: grid; grid-template-columns: minmax(260px, 340px) 1fr; gap: 18px; margin-bottom: 24px; align-items: stretch; }
@media (max-width: 900px) { .top-row { grid-template-columns: 1fr; } }

.deficiency-card {
  background: var(--surface); border: 1px solid var(--border); border-left: 4px solid var(--bad);
  border-radius: 12px; padding: 22px; box-shadow: var(--shadow); width: 100%; box-sizing: border-box;
  display: flex; flex-direction: column;
}
.deficiency-card .deficiency-head { display: flex; align-items: center; gap: 14px; margin-bottom: 18px; }
.deficiency-card .deficiency-icon {
  width: 44px; height: 44px; border-radius: 10px; background: var(--bad-bg); color: var(--bad);
  display: flex; align-items: center; justify-content: center; font-size: 1.3rem; flex-shrink: 0;
}
.deficiency-card .deficiency-count { font-size: 1.9rem; font-weight: 800; color: var(--ink); line-height: 1; font-variant-numeric: tabular-nums; }
.deficiency-card .deficiency-label { font-size: 0.8rem; color: var(--muted); margin-top: 4px; }
.deficiency-card .deficiency-cta {
  background: var(--bad); color: #fff; border: none; border-radius: 9px;
  padding: 12px 18px; font-weight: 700; font-size: 0.9rem; text-decoration: none;
  display: flex; align-items: center; gap: 8px; white-space: nowrap; transition: opacity 0.15s ease, transform 0.15s ease;
}
.deficiency-card .deficiency-cta:hover { opacity: 0.85; transform: translateY(-1px); }
.deficiency-chips { display: flex; flex-direction: column; gap: 2px; margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--border); }
.deficiency-chip {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 7px 4px; font-size: 0.82rem; font-weight: 600; color: var(--muted);
  text-decoration: none; border-radius: 6px; transition: background 0.15s ease, color 0.15s ease;
}
.deficiency-chip:hover { background: var(--surface-alt); color: var(--ink); }
.deficiency-chip .chip-count { color: var(--bad); font-weight: 800; font-variant-numeric: tabular-nums; }

.collapsible-list summary { cursor: pointer; list-style: none; display: flex; align-items: center; gap: 8px; transition: opacity 0.15s ease; }
.collapsible-list summary:hover { opacity: 0.7; }
.collapsible-list summary::-webkit-details-marker { display: none; }
.collapsible-list summary::after { content: "▾"; margin-left: auto; color: var(--faint); font-size: 0.85rem; }
.collapsible-list[open] summary::after { content: "▴"; }

/* --- /eksiklikler agaci: TEK katmanli - kategori sabit baslik, sadece
   detay (spesifik tespit) acilir/kapanir, bkz. build_issue_tree --- */
.issue-category { margin-bottom: 22px; }
.issue-category-title { font-size: 0.98rem; font-weight: 700; display: flex; align-items: center; gap: 8px; margin: 0 0 10px; padding-bottom: 8px; border-bottom: 2px solid var(--border); }
.issue-detail { border: 1px solid var(--border); border-radius: 8px; margin-bottom: 8px; overflow: hidden; background: var(--surface); transition: border-color 0.15s ease; }
.issue-detail:hover { border-color: var(--accent); }
.issue-detail summary {
  list-style: none; cursor: pointer; padding: 10px 14px;
  display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 0.86rem;
  color: var(--ink); background: var(--surface-alt);
}
.issue-detail summary::-webkit-details-marker { display: none; }
.issue-detail summary::after { content: "+"; margin-left: auto; color: var(--faint); font-size: 1rem; font-weight: 400; }
.issue-detail[open] summary::after { content: "–"; }
/* Matris hucresinden (#cell-...) gelen anchor linki tikladiginda, tarayici
   [open] ozniteligini otomatik eklemeyebilir (Chrome'un yeni bir ozelligi,
   Firefox/Safari desteklemez) - bu yuzden :target ile ICERIGI CSS'te
   zorla goster (native <details> davranisindan bagimsiz, tum
   tarayicilarda calisir) ve satiri vurgula. */
.issue-detail:target { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-tint); }
.issue-detail:target > div { display: block !important; }

/* --- Dil eksikligi matrisi: 12 tekrarli blok yerine tek bakista taranan
   kompakt bir tablo (kullanici geri bildirimi: "dagimik") --- */
.lang-matrix { display: grid; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; margin-bottom: 24px; }
.lang-matrix-header, .lang-matrix-row { display: grid; grid-template-columns: 120px repeat(4, 1fr); }
.lang-matrix-header { background: var(--surface-alt); font-size: 0.72rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
.lang-matrix-header > div, .lang-matrix-row > div, .lang-matrix-row > a { padding: 10px 8px; display: flex; align-items: center; justify-content: center; border-bottom: 1px solid var(--border); border-left: 1px solid var(--border); text-align: center; }
.lang-matrix-header > div:first-child, .lang-matrix-row > div:first-child { border-left: none; justify-content: flex-start; padding-left: 14px; }
.lang-matrix-row:last-child > * { border-bottom: none; }
.lang-matrix-lang { font-weight: 700; font-size: 0.86rem; }
.lang-matrix-cell {
  font-weight: 800; font-variant-numeric: tabular-nums; font-size: 0.94rem; color: var(--bad);
  background: var(--bad-bg); text-decoration: none; transition: opacity 0.15s ease;
}
.lang-matrix-cell:hover { opacity: 0.7; }
.lang-matrix-cell.empty { color: var(--faint); background: transparent; font-weight: 400; }
@media (max-width: 640px) {
  .lang-matrix-header, .lang-matrix-row { grid-template-columns: 80px repeat(4, 1fr); font-size: 0.78rem; }
}

.row-list a.row-card { display: flex; }
.row-card {
  align-items: center; gap: 14px; background: var(--surface); border: 1px solid var(--border);
  border-left: 3px solid var(--border); border-radius: 10px; padding: 12px 14px;
  margin-bottom: 8px; transition: box-shadow 0.15s, transform 0.15s, border-color 0.15s;
}
.row-card:hover { box-shadow: 0 4px 14px rgba(22,32,44,0.1); transform: translateY(-1px) translateX(1px); border-color: var(--brand); text-decoration: none; }
.row-card:has(.row-score.bad) { border-left-color: var(--bad); }
.row-card:has(.row-score.warn) { border-left-color: var(--warn); }
.row-card:has(.row-score.good) { border-left-color: var(--good); }
.row-score { width: 36px; height: 36px; border-radius: 9px; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 0.78rem; flex-shrink: 0; font-variant-numeric: tabular-nums; }
.row-main { flex: 1; min-width: 0; }
.row-material { font-weight: 600; color: var(--ink); font-variant-numeric: tabular-nums; }
.row-desc { font-size: 0.8rem; color: var(--faint); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.row-chevron { color: var(--faint); font-size: 1.1rem; flex-shrink: 0; transition: transform 0.15s ease; }
.row-card:hover .row-chevron { transform: translateX(2px); color: var(--brand); }

.filter-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; background: var(--surface-alt); border-radius: 10px; padding: 14px 16px; }
.filter-row i { color: var(--brand); font-size: 1.2rem; }
.filter-row select, .filter-row input.matgrp-input { padding: 10px 14px; border: 1.5px solid var(--border); border-radius: 999px; background: var(--surface); font-size: 0.9rem; min-width: 180px; }
.filter-row select:focus, .filter-row input.matgrp-input:focus { border-color: var(--brand); outline: none; }
.filter-row .filter-label { color: var(--muted); font-size: 0.88rem; }
.struct-filter-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px; }
.struct-filter-grid label { display: flex; flex-direction: column; gap: 6px; font-size: 0.85rem; color: var(--muted); }
.struct-filter-grid select, .struct-filter-grid input[type="number"], .struct-filter-grid input[type="text"] { padding: 9px 12px; border: 1.5px solid var(--border); border-radius: 8px; background: var(--surface); font-size: 0.9rem; color: var(--text); }
.struct-filter-grid select:focus, .struct-filter-grid input:focus { border-color: var(--brand); outline: none; }
.struct-filter-checkbox { flex-direction: row !important; align-items: center; gap: 8px !important; }
.struct-filter-checkbox input[type="checkbox"] { width: 16px; height: 16px; }
.confirm-overlay { display: none; position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); z-index: 1000; align-items: center; justify-content: center; padding: 20px; }
.confirm-overlay.open { display: flex; }
.confirm-box { background: var(--surface); border-radius: 14px; padding: 24px; max-width: 420px; width: 100%; box-shadow: 0 20px 50px rgba(0,0,0,0.25); }
.confirm-box p { margin: 0 0 20px; color: var(--text); font-size: 0.95rem; line-height: 1.5; }
.confirm-actions { display: flex; justify-content: flex-end; gap: 10px; }

.table-scroll { overflow-x: auto; }
table.data-table { width: 100%; border-collapse: collapse; margin-top: 16px; }
table.data-table th, table.data-table td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 0.9rem; }
table.data-table th { color: var(--muted); font-weight: 700; text-transform: uppercase; font-size: 0.7rem; letter-spacing: 0.04em; }
table.data-table td { font-variant-numeric: tabular-nums; }
table.data-table tr:hover td { background: var(--surface-alt); }
.table-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 10px; margin-top: 12px; margin-bottom: 18px; }
.pager { display: flex; align-items: center; justify-content: center; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
.pager .btn.disabled { opacity: 0.4; pointer-events: none; }
.pager-jump { display: flex; align-items: center; gap: 6px; font-size: 0.85rem; color: var(--muted); }
.pager-jump input[type="number"] { width: 64px; padding: 6px 8px; border: 1.5px solid var(--border); border-radius: 8px; background: var(--surface-alt); color: var(--ink); font-family: inherit; font-size: 0.85rem; }
.search-inline { display: flex; gap: 8px; margin: 12px 0 16px; }
.search-inline input[type="text"] { flex: 1; padding: 10px 14px; border: 1.5px solid var(--border); border-radius: 10px; background: var(--surface-alt); color: var(--ink); font-family: inherit; font-size: 0.9rem; }
.lang-report-form { display: inline-flex; gap: 0; }
.lang-select {
  height: 42px; padding: 0 10px; border: 1.5px solid var(--border); border-right: none;
  border-radius: 10px 0 0 10px; background: var(--surface-alt); color: var(--ink);
  font-size: 0.85rem; font-family: inherit; cursor: pointer;
}
.lang-report-form .btn { border-radius: 0 10px 10px 0; }
.field-add-form { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
.field-add-label { font-size: 0.82rem; color: var(--muted); font-weight: 600; white-space: nowrap; }
.field-add-form input, .field-add-form select {
  height: 34px; padding: 0 10px; border: 1.5px solid var(--border); border-radius: 8px;
  background: var(--surface-alt); color: var(--ink); font-size: 0.82rem; font-family: inherit;
}
.field-add-form .btn { padding: 6px 12px; font-size: 0.78rem; }

.badge { display: inline-block; padding: 4px 12px; border-radius: 999px; font-weight: 700; font-size: 0.8rem; letter-spacing: 0.02em; font-variant-numeric: tabular-nums; }
.badge.good { background: var(--good-bg); color: var(--good); }
.badge.warn { background: var(--warn-bg); color: var(--warn); }
.badge.bad  { background: var(--bad-bg);  color: var(--bad); }
.badge.neutral { background: var(--neutral-bg); color: var(--neutral); }

.action-banner { display: flex; align-items: center; justify-content: space-between; padding: 16px 20px; border-radius: 10px; margin-bottom: 18px; font-size: 1rem; }
.action-banner.good { background: var(--good-bg); color: var(--good); }
.action-banner.bad  { background: var(--bad-bg);  color: var(--bad); }
.action-banner .material { font-weight: 700; font-size: 1.08rem; font-variant-numeric: tabular-nums; }
.action-banner .action { font-weight: 800; font-size: 1.02rem; }

.score-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 12px; margin-bottom: 12px; }
.score-tile { border: 1px solid var(--border); border-radius: 10px; padding: 14px; text-align: center; background: var(--surface-alt); }
.score-tile .label { font-size: 0.74rem; color: var(--muted); margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.04em; display: flex; align-items: center; justify-content: center; gap: 5px; font-weight: 600; }

.desc-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 12px; }
.desc-tile { border: 1px solid var(--border); border-radius: 10px; padding: 14px; text-align: left; }
.desc-tile .label { font-size: 0.74rem; color: var(--muted); margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.04em; font-weight: 600; }
.desc-tile .stext { font-weight: 600; }
.desc-tile .ltext { font-size: 0.8rem; color: var(--muted); margin-top: 4px; }
.desc-tile .empty { color: var(--faint); font-size: 0.85rem; }

.overall-box { text-align: center; padding: 22px; border-radius: 10px; margin-bottom: 12px; }
.overall-box .value { font-size: 2.3rem; font-weight: 800; font-variant-numeric: tabular-nums; }
.overall-box .label { font-size: 0.82rem; text-transform: uppercase; letter-spacing: 0.04em; font-weight: 600; }

.issues { margin: 0; padding: 0; list-style: none; border-top: 1px solid var(--border); }
.issues li { display: flex; gap: 8px; align-items: flex-start; padding: 6px 2px; border-bottom: 1px solid var(--border); font-size: 0.86rem; line-height: 1.4; }
.issues li .icon { flex-shrink: 0; font-size: 0.8rem; margin-top: 1px; }
.no-issues { color: var(--good); font-size: 0.94rem; display: flex; align-items: center; gap: 8px; }

.ai-section { margin-top: 8px; }
.ai-result { background: var(--accent-tint); border: 1px solid #ecd7b8; border-radius: 10px; padding: 18px; margin-top: 14px; font-size: 0.94rem; line-height: 1.65; }
.ai-result .ai-label { font-weight: 700; color: var(--accent); margin-bottom: 8px; display: flex; align-items: center; gap: 6px; }

/* --- AI Kalite Araclari akordeonu --- */
.ai-tool { border: 1px solid var(--border); border-radius: 8px; margin-bottom: 4px; overflow: hidden; background: var(--surface); }
.ai-tool summary {
  list-style: none; cursor: pointer; padding: 8px 14px;
  display: flex; align-items: center; gap: 8px; font-weight: 600; font-size: 0.84rem;
  color: var(--ink); background: var(--surface-alt);
}
.ai-tool summary::-webkit-details-marker { display: none; }
.ai-tool summary::after { content: "+"; margin-left: auto; color: var(--faint); font-size: 1rem; font-weight: 400; }
.ai-tool[open] summary::after { content: "–"; }
.ai-tool summary .tool-icon { color: var(--accent); font-size: 0.9rem; }
.ai-tool-body { padding: 12px 14px; border-top: 1px solid var(--border); animation: fadeIn 0.25s ease; }
.ai-tool { transition: border-color 0.15s ease; }
.ai-tool:hover { border-color: var(--accent); }
"""

BASE_HEAD = TABLER_ICONS + "<style>" + STYLE + "</style>"

HEADER_BLOCK = """
    <div class="header-row">
      <div class="icon-box"><i class="ti ti-brain"></i></div>
      <div class="header-text">
        <h1>Canias AI malzeme kalite asistanı</h1>
        <p>{{ header_subtitle }}</p>
      </div>
      <a class="btn btn-outline" href="{{ url_for('issue_tree') }}" style="margin-left:auto; white-space:nowrap;">
        <i class="ti ti-list-tree"></i> Eksiklikler
      </a>
    </div>

    <div class="confirm-overlay" id="confirm-overlay">
      <div class="confirm-box">
        <p id="confirm-message"></p>
        <div class="confirm-actions">
          <button type="button" class="btn btn-outline" id="confirm-cancel">Vazgeç</button>
          <button type="button" class="btn btn-accent" id="confirm-ok">Onayla</button>
        </div>
      </div>
    </div>
    <script>
      (function () {
        var pendingForm = null;
        var overlay = document.getElementById('confirm-overlay');
        var messageEl = document.getElementById('confirm-message');
        function close() { overlay.classList.remove('open'); pendingForm = null; }
        document.getElementById('confirm-cancel').addEventListener('click', close);
        overlay.addEventListener('click', function (e) { if (e.target === overlay) close(); });
        document.addEventListener('keydown', function (e) {
          if (e.key === 'Escape' && overlay.classList.contains('open')) close();
        });
        document.getElementById('confirm-ok').addEventListener('click', function () {
          var form = pendingForm;
          overlay.classList.remove('open');
          pendingForm = null;
          if (form) form.submit();
        });
        window.appConfirm = function (event, message) {
          event.preventDefault();
          pendingForm = event.target.closest('form');
          messageEl.textContent = message;
          overlay.classList.add('open');
          return false;
        };
      })();
    </script>
"""

DASHBOARD_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Canias AI Malzeme Kartı Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
""" + HEADER_BLOCK + """

    <div class="card">
      <form class="search-bar" method="post" action="{{ url_for('search') }}">
        <i class="ti ti-search"></i>
        <input type="text" name="material" placeholder="Malzeme numarası (örn. 10004567)" required>
        <button type="submit" class="btn btn-brand"><i class="ti ti-sparkles"></i> AI analiz</button>
      </form>
    </div>

    {% if error %}
      <div class="notice">⚠ {{ error }}</div>
    {% endif %}

    <input type="radio" name="tabs" id="tab-genel" class="tab-input" {{ "checked" if active_tab == "genel" else "" }}>
    <input type="radio" name="tabs" id="tab-ai" class="tab-input" {{ "checked" if active_tab == "ai" else "" }}>
    <input type="radio" name="tabs" id="tab-arama" class="tab-input" {{ "checked" if active_tab == "arama" else "" }}>
    <input type="radio" name="tabs" id="tab-portfoy" class="tab-input" {{ "checked" if active_tab == "portfoy" else "" }}>

    <div class="tab-bar">
      <label for="tab-genel" class="tab-label"><i class="ti ti-layout-dashboard"></i> Genel Bakış</label>
      <label for="tab-ai" class="tab-label"><i class="ti ti-sparkles"></i> AI Araçları</label>
      <label for="tab-arama" class="tab-label"><i class="ti ti-filter"></i> Arama &amp; Filtre</label>
      <label for="tab-portfoy" class="tab-label"><i class="ti ti-chart-bar"></i> Portföy İçgörüsü</label>
    </div>

    <div class="tab-panel" id="panel-genel">
      <div class="top-row">
        <div class="deficiency-card">
          <div class="deficiency-head">
            <div class="deficiency-icon"><i class="ti ti-alert-triangle"></i></div>
            <div>
              <div class="deficiency-count">{{ flagged_count }}</div>
              <div class="deficiency-label">malzemede en az bir eksiklik/tespit var</div>
            </div>
          </div>
          <a href="{{ url_for('issue_tree') }}" class="deficiency-cta" style="width:100%; justify-content:center; margin-bottom:14px;"><i class="ti ti-list-tree"></i> Tüm Eksiklikleri Gör</a>
          {% if top_categories %}
            <div class="deficiency-chips">
              {% for cat in top_categories %}
                <a href="{{ url_for('issue_tree', open=cat.category) }}" class="deficiency-chip">{{ cat.category }} <span class="chip-count">{{ cat.count }}</span></a>
              {% endfor %}
            </div>
          {% endif %}
        </div>

        <div class="card" style="margin-bottom:0;">
          <div class="kpi-grid" style="margin-bottom:0;">
            <div class="kpi-card">
              <svg width="64" height="64" viewBox="0 0 64 64">
                <circle cx="32" cy="32" r="{{ gauge_radius }}" fill="none" stroke="var(--border)" stroke-width="7"/>
                <circle cx="32" cy="32" r="{{ gauge_radius }}" fill="none" stroke="{{ stats.avg_color }}" stroke-width="7"
                        stroke-dasharray="{{ stats.gauge_dasharray }}" stroke-linecap="round"
                        transform="rotate(-90 32 32)"/>
              </svg>
              <div>
                <div class="kpi-value">{{ stats.avg_overall }}</div>
                <div class="kpi-label">Ortalama skor</div>
              </div>
            </div>
            <div class="kpi-card">
              <div class="kpi-icon red"><i class="ti ti-alert-triangle"></i></div>
              <div>
                <div class="kpi-value">{{ stats.review_count }}</div>
                <div class="kpi-label">İncelenmesi gereken</div>
              </div>
            </div>
            <div class="kpi-card">
              <div class="kpi-icon amber"><i class="ti ti-language"></i></div>
              <div>
                <div class="kpi-value">{{ stats.translation_mismatch_count }}</div>
                <div class="kpi-label">Dil eksikliği olan</div>
              </div>
            </div>
            <div class="kpi-card">
              <div class="kpi-icon purple"><i class="ti ti-copy"></i></div>
              <div>
                <div class="kpi-value">{{ stats.duplicate_risk_count }}</div>
                <div class="kpi-label">Mükerrer risk</div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="two-col">
        <details class="card collapsible-list" open>
          <summary>
            <h2 class="section-heading bad-heading" style="margin:0;"><i class="ti ti-alert-triangle"></i> İncelenmesi Gereken Malzemeler</h2>
          </summary>
          <p class="section-sub" style="margin-top:8px;">En düşük Overall skorlu {{ worst|length }} malzeme</p>
          {% if allow_live_ai and worst %}
            <form method="post" action="{{ url_for('priority_reasons_route') }}" class="lang-report-form" style="margin-bottom:12px;"
                  onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Gerekçeler hazırlanıyor...';">
              <select name="lang" class="lang-select" aria-label="AI dili">
                {% for code, label in REPORT_LANGS %}<option value="{{ code }}" {{ 'selected' if code==ai_lang else '' }}>{{ label }}</option>{% endfor %}
              </select>
              <button type="submit" class="btn btn-outline"><i class="ti ti-sparkles"></i> Öncelik Gerekçelerini Göster</button>
            </form>
            {% if priority_reasons_error %}
              <div class="notice" style="margin-bottom:12px;">⚠ {{ priority_reasons_error }}</div>
            {% endif %}
          {% endif %}
          <div class="row-list">
            {% for m in worst %}
              <a class="row-card" href="{{ url_for('material_detail', material_no=m.material) }}">
                <span class="row-score badge {{ m.overall_class }}">{{ m.overall|round|int }}</span>
                <span class="row-main">
                  <span class="row-material">{{ m.material }}</span>
                  <span class="row-desc">{{ priority_reasons.get(m.material) or m.top_issue or 'Detay için tıklayın' }}</span>
                </span>
                <i class="ti ti-chevron-right row-chevron"></i>
              </a>
            {% else %}
              <p class="section-sub">Kayıt yok.</p>
            {% endfor %}
          </div>
        </details>

        <details class="card collapsible-list" open>
          <summary>
            <h2 class="section-heading good-heading" style="margin:0;"><i class="ti ti-circle-check"></i> Temiz Malzemeler</h2>
          </summary>
          <p class="section-sub" style="margin-top:8px;">En yüksek Overall skorlu {{ best|length }} malzeme</p>
          <div class="row-list">
            {% for m in best %}
              <a class="row-card" href="{{ url_for('material_detail', material_no=m.material) }}">
                <span class="row-score badge {{ m.overall_class }}">{{ m.overall|round|int }}</span>
                <span class="row-main">
                  <span class="row-material">{{ m.material }}</span>
                  <span class="row-desc">{{ m.top_issue or 'Sorun tespit edilmedi' }}</span>
                </span>
                <i class="ti ti-chevron-right row-chevron"></i>
              </a>
            {% else %}
              <p class="section-sub">Kayıt yok.</p>
            {% endfor %}
          </div>
        </details>
      </div>

    </div>

    <div class="tab-panel" id="panel-ai">
      <div class="card ai-section">
        <p class="section-title">AI Rapor Özeti</p>
        {% if allow_live_ai %}
          <form method="post" action="{{ url_for('dashboard_ai_summary') }}" class="lang-report-form"
                onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 AI düşünüyor...';">
            <select name="lang" class="lang-select" aria-label="AI dili">
              {% for code, label in REPORT_LANGS %}<option value="{{ code }}" {{ 'selected' if code==ai_lang else '' }}>{{ label }}</option>{% endfor %}
            </select>
            <button type="submit" class="btn btn-brand"><i class="ti ti-sparkles"></i> AI Özeti Oluştur</button>
          </form>
          <p class="hint">Aşağıdaki KPI'ları özetleyen 3-4 cümlelik bir yorum üretir — rapor verisini değiştirmez.</p>
        {% else %}
          <p class="hint">🔒 Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — rapor verisi AI sağlayıcısına gönderilmiyor.</p>
        {% endif %}
        {% if ai_summary %}
          <div class="ai-result">
            <span class="ai-label"><i class="ti ti-sparkles"></i> AI özeti</span>
            {{ ai_summary }}
          </div>
        {% elif ai_summary_error %}
          <div class="notice" style="margin-top:14px;">⚠ {{ ai_summary_error }}</div>
        {% endif %}
      </div>

      <div class="card">
        <h2 class="section-heading"><i class="ti ti-database-search"></i> Genel Sorgu Asistanı</h2>
        <p class="section-sub">Malzeme kalite skorları, tedarikçi (IASMATVENDORS) ve depo (IASMATSTOCK) verilerinde doğal dilde arama yapar — yalnızca önceden tanımlı (whitelist'li) tablo/kolonları kullanır.</p>
        <div class="info-box">
          ℹ️ <strong>Sadece TAM eşleşme sorguları için</strong> (örn. "9230.1.000367 malzemesinin depo kayıtlarını göster", "X tedarikçisine ait malzemeler"). "60'tan az", "yüksek/düşük" gibi eşik/aralık ifadeleri burada <strong>çalışmaz</strong> — skor aralığı, mükerrer risk gibi eşik bazlı aramalar için <strong>"Arama &amp; Filtre"</strong> sekmesindeki "Doğal Dilde Ara"yı kullanın.
        </div>
        {% if allow_live_ai %}
          <form class="nl-form" method="post" action="{{ url_for('nl_query_route') }}"
                onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Sorgu çalıştırılıyor...';">
            <input type="text" name="query" placeholder='örn. "9230.1.000367 malzemesinin depo kayıtlarını göster"' value="{{ nl_query_text or '' }}">
            <button type="submit" class="btn btn-outline"><i class="ti ti-message-chatbot"></i> Sorguyu Çalıştır</button>
          </form>
        {% else %}
          <p class="hint">🔒 Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — sorgu metni AI'a gönderilmiyor.</p>
        {% endif %}
        {% if nl_query_error %}
          <div class="notice" style="margin-top:14px;">⚠ {{ nl_query_error }}</div>
        {% endif %}
        {% if nl_query_rows %}
          <div class="table-scroll" style="margin-top:14px;">
            <table class="data-table">
              <thead><tr>{% for c in nl_query_columns %}<th>{{ c }}</th>{% endfor %}</tr></thead>
              <tbody>
                {% for row in nl_query_rows %}
                  <tr>{% for c in nl_query_columns %}<td>{{ row[c] }}</td>{% endfor %}</tr>
                {% endfor %}
              </tbody>
            </table>
          </div>
        {% elif nl_query_rows is not none %}
          <p class="section-sub" style="margin-top:14px;">Bu sorguya uyan kayıt bulunamadı.</p>
        {% endif %}
      </div>
    </div>

    <div class="tab-panel" id="panel-arama">
      <div class="card">
        <h2 class="section-heading"><i class="ti ti-message-chatbot"></i> Doğal Dilde Ara</h2>
        <p class="section-sub">Sorguyu yapılandırılmış bir filtreye çevirir (malzeme grubu, skor aralığı, mükerrer risk, tarih vb.).</p>
        {% if allow_live_ai %}
          <form class="nl-form" method="post" action="{{ url_for('nl_search') }}"
                onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Aranıyor...';">
            <input type="text" name="query" placeholder="örn. &quot;EN açıklaması olmayan UR01 malzemeleri göster&quot;" value="{{ nl_query or '' }}">
            <button type="submit" class="btn btn-outline"><i class="ti ti-message-chatbot"></i> Ara</button>
          </form>
          <p class="hint">Örnek: "skoru 60 altında olan malzemeler", "mükerrer riski yüksek malzemeler", "son 30 günde açılan malzemeler"</p>
        {% else %}
          <p class="hint">🔒 Doğal dilde arama şu an kapalı (ALLOW_LIVE_AI=false) — arama sorgusu AI sağlayıcısına gönderilmiyor.</p>
        {% endif %}
        {% if nl_error %}
          <div class="notice" style="margin-top:14px;">
            ⚠ {% if nl_error_reason %}Bu sorgu çalıştırılamadı: {{ nl_error_reason }}{% else %}Sorgu anlaşılamadı, lütfen farklı ifade edin.{% endif %} ("{{ nl_query }}")
          </div>
        {% endif %}
        {% if nl_disabled %}
          <div class="notice" style="margin-top:14px;">🔒 Doğal dilde arama şu an kapalı (ALLOW_LIVE_AI=false).</div>
        {% endif %}
      </div>

      <div class="card">
        <h2 class="section-heading"><i class="ti ti-filter"></i> Filtrele</h2>
        <p class="section-sub">Doğal dil olmadan, doğrudan seçerek filtrele — aşağıdaki alanlar birlikte (VE) uygulanır.</p>
        <form method="get" action="{{ url_for('dashboard') }}">
          <div class="struct-filter-grid">
            <label>Malzeme grubu
              <input type="text" name="matgrp" list="matgrp-options" placeholder="Kod yazın veya seçin" value="{{ filters.matgrp or '' }}" autocomplete="off">
              <datalist id="matgrp-options">
                {% for g in matgrp_options %}<option value="{{ g }}">{% endfor %}
              </datalist>
            </label>
            <label>Min. Overall skor
              <input type="number" name="min_overall" min="0" max="100" placeholder="örn. 0" value="{{ filters.min_overall if filters.min_overall is not none else '' }}">
            </label>
            <label>Max. Overall skor
              <input type="number" name="max_overall" min="0" max="100" placeholder="örn. 60" value="{{ filters.max_overall if filters.max_overall is not none else '' }}">
            </label>
            <label>Mükerrer risk
              <select name="duplicate_risk">
                <option value="">-- hepsi --</option>
                <option value="Orta" {{ "selected" if filters.duplicate_risk == "Orta" else "" }}>Orta</option>
                <option value="Yuksek" {{ "selected" if filters.duplicate_risk == "Yuksek" else "" }}>Yüksek</option>
              </select>
            </label>
            <label>Son kaç gün içinde açılan
              <input type="number" name="created_within_days" min="1" placeholder="örn. 30" value="{{ filters.created_within_days if filters.created_within_days is not none else '' }}">
            </label>
            <label class="struct-filter-checkbox">
              <input type="checkbox" name="missing_en" value="1" {{ "checked" if filters.missing_en else "" }}> İngilizce açıklaması eksik
            </label>
            <label class="struct-filter-checkbox">
              <input type="checkbox" name="missing_tr" value="1" {{ "checked" if filters.missing_tr else "" }}> Türkçe açıklaması eksik
            </label>
          </div>
          <div style="margin-top:14px; display:flex; gap:10px;">
            <button type="submit" class="btn btn-dark"><i class="ti ti-filter"></i> Filtrele</button>
            {% if has_filters %}<a class="btn btn-outline" href="{{ url_for('dashboard') }}">Temizle</a>{% endif %}
          </div>
        </form>
      </div>

      {% if has_filters %}
        <div class="card">
          <h2 class="section-heading"><i class="ti ti-filter"></i> Filtre / Sorgu Sonuçları</h2>
          <p class="section-sub">
            {% if nl_query %}"{{ nl_query }}" için {% endif %}{{ filter_total }} sonuç
            {% if filter_total_pages > 1 %} — sayfa {{ filter_page }} / {{ filter_total_pages }} ({{ filter_limit }}/sayfa){% endif %}
          </p>
          {% if filtered %}
            <div class="table-scroll">
              <table class="data-table">
                <thead><tr><th>Malzeme</th><th>Overall</th><th>Önerilen Aksiyon</th></tr></thead>
                <tbody>
                  {% for m in filtered %}
                    <tr>
                      <td><a href="{{ url_for('material_detail', material_no=m.material) }}">{{ m.material }}</a></td>
                      <td><span class="badge {{ m.overall_class }}">{{ m.overall }}/100</span></td>
                      <td><span class="badge {{ 'bad' if m.is_review else 'good' }}">{{ m.recommended_action }}</span></td>
                    </tr>
                  {% endfor %}
                </tbody>
              </table>
            </div>
            {% if filter_total_pages > 1 %}
              <div class="pager">
                <a class="btn btn-outline {{ 'disabled' if filter_page <= 1 else '' }}"
                   href="{{ url_for('dashboard', fpage=filter_page-1, **filter_args_with_page) if filter_page > 1 else '#' }}">‹ Önceki</a>
                <form method="get" action="{{ url_for('dashboard') }}" class="pager-jump">
                  {% for k, v in filter_args_with_page.items() %}<input type="hidden" name="{{ k }}" value="{{ v }}">{% endfor %}
                  <span>Sayfa</span>
                  <input type="number" name="fpage" value="{{ filter_page }}" min="1" max="{{ filter_total_pages }}">
                  <span>/ {{ filter_total_pages }}</span>
                  <button type="submit" class="btn btn-outline">Git</button>
                </form>
                <a class="btn btn-outline {{ 'disabled' if filter_page >= filter_total_pages else '' }}"
                   href="{{ url_for('dashboard', fpage=filter_page+1, **filter_args_with_page) if filter_page < filter_total_pages else '#' }}">Sonraki ›</a>
              </div>
            {% endif %}
          {% else %}
            <p class="section-sub">Bu filtreye uyan kayıt bulunamadı.</p>
          {% endif %}
          {% if filtered %}
            {% if allow_live_ai %}
              <form method="post" action="{{ url_for('filtered_ai_summary', **filter_args) }}" class="lang-report-form"
                    onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 AI düşünüyor...';">
                <select name="lang" class="lang-select" aria-label="AI dili">
                  {% for code, label in REPORT_LANGS %}<option value="{{ code }}" {{ 'selected' if code==ai_lang else '' }}>{{ label }}</option>{% endfor %}
                </select>
                <button type="submit" class="btn btn-outline"><i class="ti ti-sparkles"></i> Bu Sonuçlar İçin AI Özeti</button>
              </form>
            {% else %}
              <p class="hint">🔒 AI özeti şu an kapalı (ALLOW_LIVE_AI=false).</p>
            {% endif %}
            {% if filtered_ai_summary %}
              <div class="ai-result">
                <span class="ai-label"><i class="ti ti-sparkles"></i> AI özeti</span>
                {{ filtered_ai_summary }}
              </div>
            {% elif filtered_ai_summary_error %}
              <div class="notice" style="margin-top:14px;">⚠ {{ filtered_ai_summary_error }}</div>
            {% endif %}
          {% endif %}
          <div class="table-actions">
            <a class="btn btn-outline" href="{{ url_for('export_csv', **filter_args) }}"><i class="ti ti-download"></i> Dışa aktar (CSV)</a>
            <form method="get" action="{{ url_for('export_docx') }}" class="lang-report-form">
              {% for k, v in filter_args.items() %}<input type="hidden" name="{{ k }}" value="{{ v }}">{% endfor %}
              <select name="lang" class="lang-select" aria-label="Rapor dili">
                {% for code, label in REPORT_LANGS %}<option value="{{ code }}">{{ label }}</option>{% endfor %}
              </select>
              <button type="submit" class="btn btn-outline"><i class="ti ti-file-text"></i> Bu Filtre İçin Word Raporu</button>
            </form>
          </div>
        </div>
      {% endif %}

      <div class="card">
        <h2 class="section-heading"><i class="ti ti-file-text"></i> Dışa Aktar</h2>
        <p class="section-sub">Tüm veri seti için kurumsal rapor veya CSV indirin.</p>
        <div class="table-actions" style="justify-content:flex-start;">
          <a class="btn btn-dark" href="{{ url_for('export_csv') }}"><i class="ti ti-download"></i> CSV</a>
          <form method="get" action="{{ url_for('export_docx') }}" class="lang-report-form">
            <select name="lang" class="lang-select" aria-label="Rapor dili">
              {% for code, label in REPORT_LANGS %}<option value="{{ code }}">{{ label }}</option>{% endfor %}
            </select>
            <button type="submit" class="btn btn-dark"><i class="ti ti-file-text"></i> Kurumsal Rapor (Word)</button>
          </form>
          {% if allow_live_ai %}
            <form method="post" action="{{ url_for('export_docx') }}" style="display:inline;"
                  onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Rapor hazırlanıyor...';">
              <input type="hidden" name="with_ai" value="1">
              <button type="submit" class="btn btn-accent"><i class="ti ti-sparkles"></i> AI Özetiyle Word Raporu (TR)</button>
            </form>
          {% endif %}
        </div>
      </div>
    </div>

    <div class="tab-panel" id="panel-portfoy">
      <div class="card">
        <h2 class="section-heading"><i class="ti ti-chart-bar"></i> Nadir Konfigürasyon Seçenekleri</h2>
        <p class="section-sub">
          HAK* teknik spesifikasyon tablolarındaki (HAKSEPARATOR, HAKSCREWPRESS, HAKPRODUCTIONSALES vb.)
          IS&lt;ALAN&gt; bayrakları, TÜM portföy genelinde ne sıklıkta "uygulanabilir/seçili" işaretlenmiş -
          tek bir malzemeye değil, ürün portföyünün tamamına bakan deterministik bir istatistik
          (app/quality_analysis.py, AI kullanılmadan hesaplanır). Düşük yüzdeli satırlar, nadiren
          tercih edilen konfigürasyon seçenekleridir.
        </p>
        {% if portfolio_insights %}
          <div class="table-scroll">
            <table class="data-table">
              <thead><tr><th>Tablo</th><th>Alan</th><th>Seçili / Toplam</th><th>Oran</th></tr></thead>
              <tbody>
                {% for row in portfolio_insights %}
                  <tr>
                    <td>{{ row.table }}</td>
                    <td>{{ row.field }}</td>
                    <td>{{ row.selected_count }} / {{ row.total_count }}</td>
                    <td><span class="badge {{ 'bad' if row.selected_pct < 1 else 'warn' }}">%{{ row.selected_pct }}</span></td>
                  </tr>
                {% endfor %}
              </tbody>
            </table>
          </div>
        {% else %}
          <p class="section-sub">Henüz hesaplanmış bir portföy istatistiği yok - <code>python -m app.quality_analysis</code> çalıştırıldığında üretilir.</p>
        {% endif %}
      </div>
    </div>
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)

MATERIAL_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Malzeme {{ material_no }} — Canias AI Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
    <a class="back-link" href="{{ url_for('dashboard') }}"><i class="ti ti-arrow-left"></i> Dashboard'a dön</a>
""" + HEADER_BLOCK + """

    <div class="card">
      <form class="search-bar" method="post" action="{{ url_for('search') }}">
        <i class="ti ti-search"></i>
        <input type="text" name="material" placeholder="Malzeme numarası (örn. 10004567)" value="{{ material_no }}" required>
        <button type="submit" class="btn btn-brand"><i class="ti ti-sparkles"></i> AI analiz</button>
      </form>
    </div>

    {% if error %}
      <div class="notice">⚠ {{ error }}</div>
    {% endif %}

    {% if result %}
      <div class="card">
        <div class="action-banner {{ 'bad' if result.is_review else 'good' }}">
          <span class="material">Malzeme: {{ result.material }}</span>
          <span class="action">{{ '🔴' if result.is_review else '🟢' }} {{ result.recommended_action }}</span>
        </div>

        <div class="overall-box badge {{ result.overall_class }}">
          <div class="value">{{ result.overall }}<span style="font-size:1.1rem;">/100</span></div>
          <div class="label">Overall Quality · Durum: {{ result.durum }}</div>
        </div>

        {% if translation_write_result %}
          <div class="notice" style="background:var(--good-bg); color:var(--good); margin-bottom:14px;">
            ✅ {{ TEXTTYPE_LABELS.get(translation_write_result.texttype, translation_write_result.texttype) }} - {{ LANGUAGE_LABELS.get(translation_write_result.langu, translation_write_result.langu) }} açıklaması Oracle'a (IASMATX) yazıldı ({{ translation_write_result.action }}).
          </div>
        {% elif translation_write_error %}
          <div class="notice" style="margin-bottom:14px;">⚠ {{ translation_write_error }}</div>
        {% endif %}
        {% if field_write_result %}
          <div class="notice" style="background:var(--good-bg); color:var(--good); margin-bottom:14px;">
            ✅ {{ field_write_result.table }} tablosuna kayıt eklendi.
          </div>
        {% elif field_write_error %}
          <div class="notice" style="margin-bottom:14px;">⚠ {{ field_write_error }}</div>
        {% endif %}

        <div class="table-actions" style="justify-content:flex-start; margin-top:0;">
          <a class="btn btn-outline" href="{{ url_for('material_export_docx', material_no=material_no) }}"><i class="ti ti-file-text"></i> Rapor İndir (Word)</a>
          {% if allow_live_ai %}
            <form method="post" action="{{ url_for('material_export_docx', material_no=material_no) }}" class="lang-report-form"
                  onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Rapor hazırlanıyor...';">
              <input type="hidden" name="with_ai" value="1">
              <select name="lang" class="lang-select" aria-label="AI değerlendirme dili">
                {% for code, label in REPORT_LANGS %}<option value="{{ code }}" {{ 'selected' if code==ai_lang else '' }}>{{ label }}</option>{% endfor %}
              </select>
              <button type="submit" class="btn btn-accent"><i class="ti ti-sparkles"></i> AI Değerlendirmesiyle İndir</button>
            </form>
          {% endif %}
        </div>

        <p class="section-title">Skor Detayları</p>
        <div class="score-grid">
          <div class="score-tile"><div class="label"><i class="ti ti-checkbox"></i> Completeness</div><span class="badge {{ result.completeness_class }}">{{ result.completeness }}/100</span></div>
          <div class="score-tile"><div class="label"><i class="ti ti-language"></i> Translation</div><span class="badge {{ result.translation_class }}">{{ result.translation }}/100</span></div>
          <div class="score-tile"><div class="label"><i class="ti ti-tag"></i> Classification</div><span class="badge {{ result.classification_class }}">{{ result.classification }}/100</span></div>
          <div class="score-tile"><div class="label"><i class="ti ti-ruler"></i> Unit Consistency</div><span class="badge {{ result.unit_consistency_class }}">{{ result.unit_consistency }}/100</span></div>
          <div class="score-tile"><div class="label"><i class="ti ti-copy"></i> Duplicate Risk</div><span class="badge {{ result.duplicate_risk_class }}">{{ result.duplicate_risk }}</span></div>
        </div>

        {% if extras.tech_spec_identity %}
          <p class="section-title"><i class="ti ti-id-badge-2"></i> Dijital Kimlik Kartı ({{ extras.tech_spec_identity.table }})</p>
          <div class="score-grid">
            {% for field_label, field_value in extras.tech_spec_identity.fields %}
              <div class="score-tile"><div class="label">{{ field_label }}</div><span class="badge neutral">{{ field_value }}</span></div>
            {% endfor %}
          </div>
          {% if extras.spec_table_validation %}
            <p class="section-sub">
              <span class="badge {{ 'bad' if extras.spec_table_validation.mismatch else 'good' }}">{{ 'Uyumsuz' if extras.spec_table_validation.mismatch else 'Uyumlu' }}</span>
              Malzeme grubu için beklenen teknik tablo <strong>{{ extras.spec_table_validation.dominant_table }}</strong>, bu malzeme <strong>{{ extras.spec_table_validation.own_table }}</strong> tablosunda kayıtlı.
            </p>
          {% endif %}
        {% endif %}

        <p class="section-title">Açıklamalar</p>
        <div class="desc-grid">
          {% for d in descriptions %}
            <div class="desc-tile">
              <div class="label">{{ d.label }} ({{ d.lang }})</div>
              {% if d.stext %}
                <div class="stext">{{ d.stext }}</div>
                {% if d.ltext %}<div class="ltext">{{ d.ltext }}</div>{% endif %}
              {% else %}
                <div class="empty">(yok)</div>
                {% if d.lang != 'T' %}
                  {% if not allow_live_ai %}
                    <p class="hint" style="margin-top:8px;">🔒 Tamamlamak için AI kapalı.</p>
                  {% elif single_translation_lang == d.lang and single_translation_texttype == 'B' %}
                    <form method="post" action="{{ url_for('material_apply_translation', material_no=material_no) }}" style="margin-top:8px;">
                      <input type="hidden" name="target_langu" value="{{ d.lang }}">
                      <input type="hidden" name="texttype" value="B">
                      <input type="hidden" name="lang" value="{{ ai_lang }}">
                      <textarea name="stext" maxlength="40" rows="2" style="width:100%; font-size:0.85rem; padding:6px; border-radius:6px; border:1px solid var(--border);">{{ single_translation_draft }}</textarea>
                      {% if single_translation_code_warnings %}
                        <p class="hint" style="margin-top:6px; color:#a15c00;">⚠ Şu terim(ler) taslakta bulunamadı, kontrol edin (kod/standart adı olabilir): {{ single_translation_code_warnings|join(', ') }}</p>
                      {% endif %}
                      {% if not allow_write_back %}
                        <p class="hint" style="margin-top:6px;">🔒 Oracle'a yazma şu an kapalı (ALLOW_WRITE_BACK=false) — taslak sadece önizleme.</p>
                      {% else %}
                        <button type="submit" class="btn btn-accent" style="margin-top:6px; font-size:0.78rem; padding:6px 10px;" onclick="return appConfirm(event, '{{ d.label }} açıklaması Oracle\'a (IASMATX) yazılacak. Emin misiniz?');"><i class="ti ti-database-check"></i> Onayla ve Oracle'a Yaz</button>
                      {% endif %}
                    </form>
                  {% else %}
                    <form method="post" action="{{ url_for('material_generate_single_translation', material_no=material_no) }}" style="margin-top:8px;">
                      <input type="hidden" name="target_langu" value="{{ d.lang }}">
                      <input type="hidden" name="texttype" value="B">
                      <input type="hidden" name="lang" value="{{ ai_lang }}">
                      <button type="submit" class="btn btn-outline" style="font-size:0.78rem; padding:6px 10px;"><i class="ti ti-wand"></i> Tamamla</button>
                    </form>
                  {% endif %}
                {% endif %}
              {% endif %}
            </div>
          {% endfor %}
        </div>

        {% set other_texttypes = ['P', 'S', 'M'] %}
        {% if descriptions_by_texttype %}
          <details class="ai-tool">
            <summary><i class="ti ti-file-text tool-icon"></i> Diğer Metinler (Satınalma / Satış / MRP)</summary>
            <div class="ai-tool-body">
              {% for tt in other_texttypes %}
                {% set tt_descs = descriptions_by_texttype.get(tt, []) %}
                {% if tt_descs and tt_descs|selectattr('stext')|list %}
                  <p class="section-sub" style="margin-top:10px;"><strong>{{ TEXTTYPE_LABELS.get(tt, tt) }}</strong></p>
                  <div class="desc-grid">
                    {% for d in tt_descs %}
                      <div class="desc-tile">
                        <div class="label">{{ d.label }} ({{ d.lang }})</div>
                        {% if d.stext %}
                          <div class="stext">{{ d.stext }}</div>
                          {% if d.ltext %}<div class="ltext">{{ d.ltext }}</div>{% endif %}
                        {% else %}
                          <div class="empty">(yok)</div>
                          {% if d.lang != 'T' %}
                            {% if not allow_live_ai %}
                              <p class="hint" style="margin-top:8px;">🔒 Tamamlamak için AI kapalı.</p>
                            {% elif single_translation_lang == d.lang and single_translation_texttype == tt %}
                              <form method="post" action="{{ url_for('material_apply_translation', material_no=material_no) }}" style="margin-top:8px;">
                                <input type="hidden" name="target_langu" value="{{ d.lang }}">
                                <input type="hidden" name="texttype" value="{{ tt }}">
                                <input type="hidden" name="lang" value="{{ ai_lang }}">
                                <textarea name="stext" maxlength="40" rows="2" style="width:100%; font-size:0.85rem; padding:6px; border-radius:6px; border:1px solid var(--border);">{{ single_translation_draft }}</textarea>
                                {% if single_translation_code_warnings %}
                                  <p class="hint" style="margin-top:6px; color:#a15c00;">⚠ Şu terim(ler) taslakta bulunamadı, kontrol edin (kod/standart adı olabilir): {{ single_translation_code_warnings|join(', ') }}</p>
                                {% endif %}
                                {% if not allow_write_back %}
                                  <p class="hint" style="margin-top:6px;">🔒 Oracle'a yazma şu an kapalı (ALLOW_WRITE_BACK=false) — taslak sadece önizleme.</p>
                                {% else %}
                                  <button type="submit" class="btn btn-accent" style="margin-top:6px; font-size:0.78rem; padding:6px 10px;" onclick="return appConfirm(event, '{{ TEXTTYPE_LABELS.get(tt, tt) }} - {{ d.label }} açıklaması Oracle\'a (IASMATX) yazılacak. Emin misiniz?');"><i class="ti ti-database-check"></i> Onayla ve Oracle'a Yaz</button>
                                {% endif %}
                              </form>
                            {% else %}
                              <form method="post" action="{{ url_for('material_generate_single_translation', material_no=material_no) }}" style="margin-top:8px;">
                                <input type="hidden" name="target_langu" value="{{ d.lang }}">
                                <input type="hidden" name="texttype" value="{{ tt }}">
                                <input type="hidden" name="lang" value="{{ ai_lang }}">
                                <button type="submit" class="btn btn-outline" style="font-size:0.78rem; padding:6px 10px;"><i class="ti ti-wand"></i> Tamamla</button>
                              </form>
                            {% endif %}
                          {% endif %}
                        {% endif %}
                      </div>
                    {% endfor %}
                  </div>
                {% endif %}
              {% endfor %}
            </div>
          </details>
        {% endif %}

        {% if result.issues %}
          <details class="ai-tool">
            <summary><i class="ti ti-alert-triangle tool-icon"></i> Tespitler <span class="badge neutral" style="margin-left:8px;">{{ result.issues|length }}</span></summary>
            <div class="ai-tool-body">
              <ul class="issues">
                {% for issue in result.issues %}
                  <li><span class="icon">⚠️</span><span>{{ issue }}</span></li>
                {% endfor %}
              </ul>
            </div>
          </details>
        {% else %}
          <p class="section-title">Tespitler</p>
          <p class="no-issues">✅ Tespit edilen bir sorun yok.</p>
        {% endif %}

        {% if extras %}
          <details class="ai-tool">
            <summary><i class="ti ti-list-details tool-icon"></i> Ek Sinyaller (HAK*/IASMAT* tabloları)</summary>
            <div class="ai-tool-body">
              <div class="score-grid">
                {% if extras.has_picture is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-photo"></i> Görsel</div><span class="badge {{ 'good' if extras.has_picture else 'bad' }}">{{ 'Var' if extras.has_picture else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.vendor_count is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-truck"></i> Tedarikçi</div><span class="badge {{ 'good' if extras.vendor_count > 1 else ('warn' if extras.vendor_count == 1 else 'bad') }}">{{ extras.vendor_count }}</span></div>
                {% endif %}
                {% if extras.has_warehouse is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-building-warehouse"></i> Depo Kaydı</div><span class="badge {{ 'good' if extras.has_warehouse else 'bad' }}">{{ 'Var' if extras.has_warehouse else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.has_mrp_params is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-clock"></i> MRP Parametresi</div><span class="badge {{ 'good' if extras.has_mrp_params else 'bad' }}">{{ 'Var' if extras.has_mrp_params else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.has_barcode is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-barcode"></i> Barkod</div><span class="badge {{ 'good' if extras.has_barcode else 'bad' }}">{{ 'Var' if extras.has_barcode else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.has_fms is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-file-description"></i> FMS Kaydı</div><span class="badge {{ 'good' if extras.has_fms else 'bad' }}">{{ 'Var' if extras.has_fms else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.has_price is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-currency-lira"></i> Fiyat Tanımı</div><span class="badge {{ 'good' if extras.has_price else 'bad' }}">{{ 'Var' if extras.has_price else 'Yok' }}</span></div>
                {% endif %}
                {% if extras.has_tech_spec_record is not none %}
                  <div class="score-tile"><div class="label"><i class="ti ti-settings"></i> Teknik Spesifikasyon</div><span class="badge {{ 'good' if extras.has_tech_spec_record else 'neutral' }}">{{ 'Var' if extras.has_tech_spec_record else 'Yok' }}</span></div>
                {% endif %}
              </div>

              {% if not allow_write_back %}
                <p class="hint">🔒 Aşağıdaki alanları doldurmak şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı.</p>
              {% else %}
                {% if extras.vendor_count == 0 %}
                  <form method="post" action="{{ url_for('material_add_vendor', material_no=material_no) }}" class="field-add-form">
                    <span class="field-add-label"><i class="ti ti-truck"></i> Tedarikçi ekle:</span>
                    <input type="text" name="vendor" placeholder="Tedarikçi kodu" required maxlength="20">
                    <input type="text" name="priority" placeholder="Öncelik (ops.)" maxlength="10">
                    <button type="submit" class="btn btn-outline" onclick="return appConfirm(event, 'Bu tedarikçi kaydı Oracle\'a (IASMATVENDORS) yazılacak. Emin misiniz?');"><i class="ti ti-plus"></i> Ekle</button>
                  </form>
                {% endif %}
                {% if extras.has_mrp_params is sameas false %}
                  <form method="post" action="{{ url_for('material_add_mrp_params', material_no=material_no) }}" class="field-add-form">
                    <span class="field-add-label"><i class="ti ti-clock"></i> MRP parametresi ekle:</span>
                    <input type="text" name="warehouse" placeholder="Depo kodu" required maxlength="10">
                    <input type="text" name="meanlead" placeholder="Lead time" required maxlength="10">
                    <input type="text" name="norlot" placeholder="Normal lot" required maxlength="10">
                    <input type="text" name="minlot" placeholder="Min lot" required maxlength="10">
                    <button type="submit" class="btn btn-outline" onclick="return appConfirm(event, 'Bu MRP parametreleri Oracle\'a (IASMATMRPSTO) yazılacak. Emin misiniz?');"><i class="ti ti-plus"></i> Ekle</button>
                  </form>
                {% endif %}
                {% if extras.has_barcode is sameas false %}
                  <form method="post" action="{{ url_for('material_add_barcode', material_no=material_no) }}" class="field-add-form">
                    <span class="field-add-label"><i class="ti ti-barcode"></i> Barkod ekle:</span>
                    <input type="text" name="barcode" placeholder="Barkod" required maxlength="30">
                    <input type="text" name="bunit" placeholder="Birim (örn. AD)" required maxlength="10">
                    <button type="submit" class="btn btn-outline" onclick="return appConfirm(event, 'Bu barkod Oracle\'a (IASMATCODES) yazılacak. Emin misiniz?');"><i class="ti ti-plus"></i> Ekle</button>
                  </form>
                {% endif %}
                {% if extras.has_price is sameas false %}
                  <form method="post" action="{{ url_for('material_add_price', material_no=material_no) }}" class="field-add-form">
                    <span class="field-add-label"><i class="ti ti-currency-lira"></i> Fiyat ekle:</span>
                    <select name="price_type">
                      <option value="std">Standart</option>
                      <option value="var">Değişken</option>
                    </select>
                    <input type="text" name="value" placeholder="Fiyat değeri" required maxlength="20">
                    <button type="submit" class="btn btn-outline" onclick="return appConfirm(event, 'Bu fiyat değeri Oracle\'a yazılacak. Emin misiniz?');"><i class="ti ti-plus"></i> Ekle</button>
                  </form>
                {% endif %}
              {% endif %}

              {% if extras.has_picture is not none %}
                <p class="hint">ℹ️ Görsel-açıklama uyum kontrolü şu an mümkün değil: Oracle'da sadece "görsel var mı" bilgisi (IASMATPICTURE) tutuluyor, gerçek görsel dosyasına erişimimiz yok.</p>
              {% endif %}
              {% if extras.official_alternates %}
                <p class="section-title">Resmi Alternatif / Muadil Malzemeler (HAKMATALTER)</p>
                <ul class="issues">
                  {% for alt in extras.official_alternates %}
                    <li><span class="icon">🔁</span><span>{{ alt.alt_material }}{% if alt.text %} — {{ alt.text }}{% endif %}</span></li>
                  {% endfor %}
                </ul>
              {% endif %}
              {% set official_alt_materials = (extras.official_alternates or []) | map(attribute='alt_material') | list %}
              {% set candidate_materials = (extras.similar_materials or []) | reject('in', official_alt_materials) | list %}
              {% if candidate_materials %}
                <p class="section-title">Mükerrer Kayıt Adayları — Resmi Olarak Kaydet</p>
                <p class="section-sub">
                  Aşağıdaki malzemeler, algoritmik karşılaştırmaya göre bu malzemeyle aynı ürün olabilir.
                  Gerçekten aynıysa "Kaydet" ile HAKMATALTER'e resmi bir alternatif/muadil kaydı olarak eklenir.
                </p>
                {% if not allow_write_back %}
                  <p class="hint">🔒 Kaydetmek şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı.</p>
                {% else %}
                  {% for cand in candidate_materials %}
                    <form method="post" action="{{ url_for('material_add_alternate', material_no=material_no) }}" class="field-add-form">
                      <span class="field-add-label"><i class="ti ti-git-compare"></i> {{ cand }}</span>
                      <input type="text" name="altmatcause" placeholder="Sebep kodu (ops.)" maxlength="10">
                      <input type="hidden" name="alt_material" value="{{ cand }}">
                      <input type="hidden" name="lang" value="{{ ai_lang }}">
                      <button type="submit" class="btn btn-outline" onclick="return appConfirm(event, '{{ cand }}, bu malzemenin resmi alternatifi olarak HAKMATALTER\'e kaydedilecek. Emin misiniz?');"><i class="ti ti-check"></i> Kaydet</button>
                    </form>
                  {% endfor %}
                {% endif %}
              {% endif %}
              {% if extras.last_revision %}
                <p class="section-title">Son Revizyon (HAKBAST03REVISIONS)</p>
                <p class="section-sub">{{ extras.last_revision.by or 'bilinmiyor' }} tarafından{% if extras.last_revision.at %} {{ extras.last_revision.at }} tarihinde{% endif %}{% if extras.last_revision.text %} — {{ extras.last_revision.text }}{% endif %}</p>
              {% endif %}
              {% if extras.forecast %}
                <p class="section-title">Talep Tahmini (IASFORECASTPROPOSAL)</p>
                <p class="section-sub">Tahmin: {{ extras.forecast.forecast }}{% if extras.forecast.score is not none %} · Skor: {{ extras.forecast.score }}{% endif %}{% if extras.forecast.method %} · Yöntem: {{ extras.forecast.method }}{% endif %}</p>
              {% endif %}
              {% if extras.supplier_min_stock %}
                <p class="section-title">Tedarikçi Minimum Stok (HAKSUPPSTOCK)</p>
                <ul class="issues">
                  {% for s in extras.supplier_min_stock %}
                    <li><span class="icon">📦</span><span>{{ s.vendor }}: min {{ s.min_stock }}{% if s.curr_min_stock is not none %} (güncel: {{ s.curr_min_stock }}){% endif %}</span></li>
                  {% endfor %}
                </ul>
              {% endif %}
              {% if extras.tech_spec_completeness %}
                <p class="section-title">Teknik Spesifikasyon Tamlığı ({{ extras.tech_spec_completeness.table }})</p>
                <p class="section-sub">
                  <span class="badge {{ 'good' if extras.tech_spec_completeness.completeness_pct >= 70 else 'bad' }}">%{{ extras.tech_spec_completeness.completeness_pct }}</span>
                  {{ extras.tech_spec_completeness.filled }}/{{ extras.tech_spec_completeness.total }} işaretli alan dolu
                </p>
              {% endif %}
              {% if extras.language_consistency %}
                <p class="section-title">Dil Tutarlılığı Taraması (toplu, AI)</p>
                <p class="section-sub">
                  <span class="badge {{ 'bad' if extras.language_consistency.status == 'TUTARSIZ' else ('good' if extras.language_consistency.status == 'TUTARLI' else 'neutral') }}">{{ extras.language_consistency.status }}</span>
                  {{ extras.language_consistency.reason }}
                </p>
              {% endif %}
            </div>
          </details>
        {% endif %}

        <div class="ai-section">
          <p class="section-title">AI Araçları</p>
          {% if not allow_live_ai %}
            <p class="hint">🔒 Bu özellikler şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor.</p>
          {% else %}
            <form method="get" action="{{ url_for('material_detail', material_no=material_no) }}" class="lang-report-form" style="margin-bottom:14px;">
              <select name="lang" class="lang-select" aria-label="AI yanıt dili">
                {% for code, label in REPORT_LANGS %}<option value="{{ code }}" {{ 'selected' if code==ai_lang else '' }}>{{ label }}</option>{% endfor %}
              </select>
              <button type="submit" class="btn btn-outline"><i class="ti ti-language"></i> AI Yanıt Dilini Ayarla</button>
            </form>
          {% endif %}

          <details class="ai-tool" {{ "open" if ai_explanation or ai_error else "" }}>
            <summary><i class="ti ti-sparkles tool-icon"></i> AI ile Açıkla</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_explain', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 AI düşünüyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-sparkles"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if ai_explanation %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-sparkles"></i> Sonuç</span>{{ ai_explanation }}</div>
              {% elif ai_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ ai_error }}</div>
              {% endif %}
            </div>
          </details>

          <details class="ai-tool" {{ "open" if language_check or language_check_error else "" }}>
            <summary><i class="ti ti-language tool-icon"></i> Dil Tutarlılığını Kontrol Et</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_check_language', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Kontrol ediliyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-language"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if language_check %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-language"></i> Sonuç</span>{{ language_check }}</div>
              {% elif language_check_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ language_check_error }}</div>
              {% endif %}
            </div>
          </details>

          <details class="ai-tool" {{ "open" if translation_suggestion or translation_suggestion_error else "" }}>
            <summary><i class="ti ti-language tool-icon"></i> Çeviri Taslağı Öner</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_suggest_translation', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Taslak hazırlanıyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-language"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if translation_suggestion %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-language"></i> Sonuç</span>{{ translation_suggestion }}</div>
              {% elif translation_suggestion_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ translation_suggestion_error }}</div>
              {% endif %}
            </div>
          </details>

          <details class="ai-tool" {{ "open" if duplicate_check or duplicate_check_error else "" }}>
            <summary><i class="ti ti-copy tool-icon"></i> Semantik Mükerrer Kontrolü</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_check_duplicates', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Karşılaştırılıyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-copy"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if duplicate_check %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-copy"></i> Sonuç</span>{{ duplicate_check }}</div>
              {% elif duplicate_check_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ duplicate_check_error }}</div>
              {% endif %}
            </div>
          </details>

          <details class="ai-tool" {{ "open" if readability_check or readability_check_error else "" }}>
            <summary><i class="ti ti-eye tool-icon"></i> Okunabilirlik Kontrolü</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_check_readability', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Değerlendiriliyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-eye"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if readability_check %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-eye"></i> Sonuç</span>{{ readability_check }}</div>
              {% elif readability_check_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ readability_check_error }}</div>
              {% endif %}
            </div>
          </details>

          <details class="ai-tool" {{ "open" if classification_check or classification_check_error else "" }}>
            <summary><i class="ti ti-tag tool-icon"></i> AI ile Kategori Tahmini</summary>
            <div class="ai-tool-body">
              {% if allow_live_ai %}
                <form method="post" action="{{ url_for('material_classify', material_no=material_no) }}"
                      onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Sınıflandırılıyor...';">
                  <input type="hidden" name="lang" value="{{ ai_lang }}">
                  <button type="submit" class="btn btn-outline"><i class="ti ti-tag"></i> Çalıştır</button>
                </form>
              {% endif %}
              {% if classification_check %}
                <div class="ai-result"><span class="ai-label"><i class="ti ti-tag"></i> Sonuç</span>{{ classification_check }}</div>
              {% elif classification_check_error %}
                <div class="notice" style="margin-top:14px;">⚠ {{ classification_check_error }}</div>
              {% endif %}
            </div>
          </details>

          {% if extras.tech_spec_identity %}
            <details class="ai-tool" {{ "open" if spec_consistency_check or spec_consistency_check_error else "" }}>
              <summary><i class="ti ti-clipboard-check tool-icon"></i> Spesifikasyon ↔ Açıklama Tutarlılığı</summary>
              <div class="ai-tool-body">
                {% if allow_live_ai %}
                  <form method="post" action="{{ url_for('material_check_spec_consistency', material_no=material_no) }}"
                        onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Karşılaştırılıyor...';">
                    <input type="hidden" name="lang" value="{{ ai_lang }}">
                    <button type="submit" class="btn btn-outline"><i class="ti ti-clipboard-check"></i> Çalıştır</button>
                  </form>
                {% endif %}
                {% if spec_consistency_check %}
                  <div class="ai-result"><span class="ai-label"><i class="ti ti-clipboard-check"></i> Sonuç</span>{{ spec_consistency_check }}</div>
                {% elif spec_consistency_check_error %}
                  <div class="notice" style="margin-top:14px;">⚠ {{ spec_consistency_check_error }}</div>
                {% endif %}
              </div>
            </details>
          {% endif %}

          {% if extras.tech_spec_identity %}
            <details class="ai-tool" {{ "open" if spec_duplicate_check or spec_duplicate_check_error else "" }}>
              <summary><i class="ti ti-copy tool-icon"></i> Sayısal Spesifikasyona Göre Mükerrer Kontrolü</summary>
              <div class="ai-tool-body">
                {% if allow_live_ai %}
                  <form method="post" action="{{ url_for('material_check_spec_duplicates', material_no=material_no) }}"
                        onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Karşılaştırılıyor...';">
                    <input type="hidden" name="lang" value="{{ ai_lang }}">
                    <button type="submit" class="btn btn-outline"><i class="ti ti-copy"></i> Çalıştır</button>
                  </form>
                {% endif %}
                {% if spec_duplicate_check %}
                  <div class="ai-result"><span class="ai-label"><i class="ti ti-copy"></i> Sonuç</span>{{ spec_duplicate_check }}</div>
                {% elif spec_duplicate_check_error %}
                  <div class="notice" style="margin-top:14px;">⚠ {{ spec_duplicate_check_error }}</div>
                {% endif %}
              </div>
            </details>
          {% endif %}

          {% if result.duplicate_risk != 'Düşük' %}
            <details class="ai-tool" {{ "open" if alternative_suggestion or alternative_suggestion_error else "" }}>
              <summary><i class="ti ti-replace tool-icon"></i> Gerekçeli Alternatif Öner</summary>
              <div class="ai-tool-body">
                {% if allow_live_ai %}
                  <form method="post" action="{{ url_for('material_suggest_alternative', material_no=material_no) }}"
                        onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='🤖 Aranıyor...';">
                    <input type="hidden" name="lang" value="{{ ai_lang }}">
                    <button type="submit" class="btn btn-outline"><i class="ti ti-replace"></i> Çalıştır</button>
                  </form>
                {% endif %}
                {% if alternative_suggestion %}
                  <div class="ai-result"><span class="ai-label"><i class="ti ti-replace"></i> Sonuç</span>{{ alternative_suggestion }}</div>
                {% elif alternative_suggestion_error %}
                  <div class="notice" style="margin-top:14px;">⚠ {{ alternative_suggestion_error }}</div>
                {% endif %}
              </div>
            </details>
          {% endif %}
        </div>
      </div>
    {% endif %}
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)


# --------------------------------------------------------------------------
# Yardimci fonksiyonlar
# --------------------------------------------------------------------------

def _to_text(value) -> str:
    """FLAGGED_ISSUES beklenmedik sekilde bir LOB nesnesi olarak donerse (normalde
    app/db/oracle_client.py'deki outputtypehandler CLOB'u zaten fetch aninda str'e
    cevirir) yine de guvenli sekilde duz metne cevirir - ek bir savunma katmani."""
    if value is None:
        return ""
    if hasattr(value, "read"):
        return value.read() or ""
    return str(value)


def _score_class(score) -> str:
    if score is None:
        return "neutral"
    if score >= 80:
        return "good"
    if score >= 50:
        return "warn"
    return "bad"


def _gauge_dasharray(score) -> str:
    if score is None:
        return f"0 {GAUGE_CIRCUMFERENCE:.1f}"
    filled = GAUGE_CIRCUMFERENCE * max(0.0, min(float(score), 100.0)) / 100.0
    return f"{filled:.1f} {GAUGE_CIRCUMFERENCE:.1f}"


# --------------------------------------------------------------------------
# Veri erisimi - kalite skorlari VE malzeme aciklamalari, app/quality_analysis.py'nin
# yazdigi YEREL SQLite dosyasindan okunur. Bu modul Oracle'a HIC BAGLANMAZ.
# --------------------------------------------------------------------------

def _local_connection() -> sqlite3.Connection:
    """DIKKAT (canli testte gozlemlendi - bkz. proje notlari): sunucu
    threaded=True ile calisirken (bkz. app.run() - bulk-generate'in sunucuyu
    tikamasini onlemek icin eklendi), arka planda surekli atilan HEAD/GET
    istekleri (saglik kontrolu vb.) ile bir yazma islemi (orn.
    _update_local_cache_after_write) AYNI ANDA bu SQLite dosyasina baglanmaya
    calisirsa, varsayilan (rollback-journal) modda yazma SESSIZCE kaybolabilir
    (hata firlatilmadan). WAL modu + busy_timeout, okuyucularin yazariyi
    ENGELLEMEMESINI saglayarak bu sorunu cozer - tam olarak bu 'cok okuyucu +
    ara sira yazici' erisim deseni icin tasarlanmis bir SQLite ozelligi."""
    conn = sqlite3.connect(QUALITY_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _row_to_quality_dict(row: sqlite3.Row) -> dict:
    return {
        "MATERIAL": row["material"],
        "MATGRP": row["matgrp"] if "matgrp" in row.keys() else None,
        "COMPLETENESS": row["completeness"],
        "TRANSLATION": row["translation"],
        "DUPLICATE_RISK": row["duplicate_risk"],
        "CLASSIFICATION": row["classification"] if "classification" in row.keys() else None,
        "UNIT_CONSISTENCY": row["unit_consistency"] if "unit_consistency" in row.keys() else None,
        "OVERALL": row["overall"],
        "FLAGGED_ISSUES": row["flagged_issues"],
    }


def fetch_quality_row(material: str) -> dict | None:
    """Yerel mat_quality_scores.db'den tek satir okur (bkz. app/quality_analysis.py)."""
    with _local_connection() as conn:
        row = conn.execute("SELECT * FROM mat_quality_scores WHERE material = ?", (material,)).fetchone()
    return _row_to_quality_dict(row) if row else None


def fetch_extremes(order: str, limit: int = DASHBOARD_LIMIT) -> list[dict]:
    """order Python icinde sabit ('ASC'/'DESC') olarak cagrilir, kullanici girdisinden
    gelmez - bu yuzden dogrudan sorguya gomulmesi guvenlidir.

    DIKKAT (canli testte gozlemlendi): eskiden SELECT * kullaniliyordu - bu,
    build_summary_row()'un HIC ihtiyaci olmadigi 3 buyuk JSON metin kolonunu
    (descriptions_json/extras_json/descriptions_by_texttype_json, satir
    basina KB mertebesinde) da diske okutup aktariyordu. SQLite satirlari
    TEK PARCA halinde sakladigi icin (sutun bazli degil), sadece "overall"
    sirlanirken bile bu buyuk kolonlar disk'ten okunuyordu. Artik SADECE
    build_summary_row()'un kullandigi kolonlar seciliyor - bu, idx_light_cols
    KAPSAYICI indeksiyle (bkz. ensure_local_store) birlikte, sorgunun ana
    tabloya hic dokunmadan, cok daha kucuk indeksten cevaplanmasini saglar."""
    direction = "ASC" if order == "ASC" else "DESC"
    with _local_connection() as conn:
        rows = conn.execute(
            "SELECT material, completeness, translation, duplicate_risk, overall, flagged_issues "
            f"FROM mat_quality_scores ORDER BY overall {direction} LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_quality_dict(r) for r in rows]


def fetch_matgrp_options() -> list[str]:
    """MATGRP, quality_analysis.py tarafindan skor hesaplanirken zaten yerel dosyaya
    kaydedildigi icin burada Oracle/IASMATBASIC'e tekrar gitmeye gerek yok."""
    with _local_connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT matgrp FROM mat_quality_scores WHERE matgrp IS NOT NULL ORDER BY matgrp"
        ).fetchall()
    return [r["matgrp"] for r in rows]


def fetch_matgrp_breakdown() -> list[dict]:
    """Kurumsal Word raporundaki 'Malzeme Grubuna Göre Dağılım' tablosu icin -
    her MATGRP'nin malzeme sayisi ve ortalama Overall skoru, yerel dosyadan."""
    with _local_connection() as conn:
        rows = conn.execute(
            "SELECT matgrp, COUNT(*) AS cnt, ROUND(AVG(overall), 1) AS avg_overall "
            "FROM mat_quality_scores WHERE matgrp IS NOT NULL GROUP BY matgrp ORDER BY matgrp"
        ).fetchall()
    return [{"matgrp": r["matgrp"], "count": r["cnt"], "avg_overall": r["avg_overall"]} for r in rows]


def fetch_dashboard_stats() -> dict:
    with _local_connection() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                ROUND(AVG(overall), 1) AS avg_overall,
                MAX(analyzed_at) AS last_analyzed,
                SUM(CASE WHEN overall < ? THEN 1 ELSE 0 END) AS review_count,
                SUM(CASE WHEN flagged_issues LIKE ? THEN 1 ELSE 0 END) AS translation_mismatch_count,
                SUM(CASE WHEN duplicate_risk IN ('Orta', 'Yuksek') THEN 1 ELSE 0 END) AS duplicate_risk_count
            FROM mat_quality_scores
            """,
            # Not: eskiden "TR/EN anlamsal tutarsizlik" araniyordu - 5 dilli (T/E/I/S/RU)
            # modele geciste bu kontrol kaldirildi (gercek ceviri sozlugu yok, bkz.
            # score_translation() docstring'i). Burada artik herhangi bir dilde
            # aciklamasi eksik olan malzeme sayisi gosteriliyor.
            (MANUAL_REVIEW_THRESHOLD, "%açıklaması eksik%"),
        ).fetchone()

    avg_overall = row["avg_overall"] if row else None
    avg_class = _score_class(avg_overall)
    return {
        "total": (row["total"] if row else 0) or 0,
        "avg_overall": avg_overall if avg_overall is not None else "—",
        "avg_color": CLASS_HEX[avg_class],
        "gauge_dasharray": _gauge_dasharray(avg_overall),
        "last_analyzed": row["last_analyzed"] if row else None,
        "review_count": (row["review_count"] if row else 0) or 0,
        "translation_mismatch_count": (row["translation_mismatch_count"] if row else 0) or 0,
        "duplicate_risk_count": (row["duplicate_risk_count"] if row else 0) or 0,
    }


def parse_filters(args) -> dict:
    def to_float(value):
        if value in (None, ""):
            return None
        try:
            return float(value)
        except ValueError:
            return None

    def to_int(value):
        if value in (None, ""):
            return None
        try:
            return int(float(value))
        except ValueError:
            return None

    return {
        "matgrp": (args.get("matgrp") or "").strip() or None,
        "missing_en": args.get("missing_en") == "1",
        "missing_tr": args.get("missing_tr") == "1",
        "min_overall": to_float(args.get("min_overall")),
        "max_overall": to_float(args.get("max_overall")),
        "duplicate_risk": args.get("duplicate_risk") if args.get("duplicate_risk") in ("Orta", "Yuksek") else None,
        "created_within_days": to_int(args.get("created_within_days")),
    }


def has_active_filters(filters: dict) -> bool:
    return bool(
        filters["matgrp"] or filters["missing_en"] or filters["missing_tr"]
        or filters["min_overall"] is not None or filters["max_overall"] is not None
        or filters["duplicate_risk"] or filters["created_within_days"] is not None
    )


def filters_to_url_args(filters: dict) -> dict:
    """Yeniden URL/CSV export icin - sadece aktif olan filtreleri dondurur."""
    args = {}
    if filters["matgrp"]:
        args["matgrp"] = filters["matgrp"]
    if filters["missing_en"]:
        args["missing_en"] = "1"
    if filters["missing_tr"]:
        args["missing_tr"] = "1"
    if filters["min_overall"] is not None:
        args["min_overall"] = filters["min_overall"]
    if filters["max_overall"] is not None:
        args["max_overall"] = filters["max_overall"]
    if filters["duplicate_risk"]:
        args["duplicate_risk"] = filters["duplicate_risk"]
    if filters["created_within_days"] is not None:
        args["created_within_days"] = filters["created_within_days"]
    return args


def _filter_where_clause(filters: dict) -> tuple[str, list]:
    conditions = []
    params: list = []

    if filters["matgrp"]:
        conditions.append("matgrp = ?")
        params.append(filters["matgrp"])

    if filters["created_within_days"] is not None:
        conditions.append("created_at IS NOT NULL AND julianday('now') - julianday(created_at) <= ?")
        params.append(filters["created_within_days"])

    if filters["min_overall"] is not None:
        conditions.append("overall >= ?")
        params.append(filters["min_overall"])
    if filters["max_overall"] is not None:
        conditions.append("overall <= ?")
        params.append(filters["max_overall"])
    if filters["duplicate_risk"]:
        conditions.append("duplicate_risk = ?")
        params.append(filters["duplicate_risk"])
    if filters["missing_en"]:
        conditions.append("flagged_issues LIKE ?")
        params.append("%İngilizce açıklaması eksik%")
    if filters["missing_tr"]:
        conditions.append("flagged_issues LIKE ?")
        params.append("%Türkçe açıklaması eksik%")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, params


def fetch_filtered(filters: dict, limit: int | None = FILTER_RESULT_LIMIT, offset: int = 0) -> list[dict]:
    """MATGRP ve CREATEDAT quality_analysis.py tarafindan skor hesaplanirken zaten
    yerel dosyaya (matgrp, created_at kolonlari) kaydedildigi icin, filtreleme de
    (matgrp dahil) hicbir zaman Oracle'a gitmez - tamamen yerel SQLite sorgusu.

    DIKKAT (canli testte gozlemlendi, fetch_extremes'teki ayni bulgu): eskiden
    SELECT * kullaniliyordu - sadece bu fonksiyonun gerceklten ihtiyaci olan
    kolonlar seciliyor, boylece buyuk JSON kolonlarina (descriptions_json vb.)
    hic dokunulmuyor."""
    where, params = _filter_where_clause(filters)
    limit_clause = "LIMIT ? OFFSET ?" if limit else ""
    query_params = list(params)
    if limit:
        query_params.extend([limit, offset])

    query = (
        "SELECT material, completeness, translation, duplicate_risk, overall, flagged_issues "
        f"FROM mat_quality_scores {where} ORDER BY overall ASC {limit_clause}"
    )
    with _local_connection() as conn:
        rows = conn.execute(query, query_params).fetchall()
    return [_row_to_quality_dict(r) for r in rows]


def fetch_filtered_count(filters: dict) -> int:
    """fetch_filtered() ile AYNI WHERE kosulunu kullanir, ama sadece toplam
    satir sayisini doner - sayfalama (toplam sayfa sayisi) icin gerekli."""
    where, params = _filter_where_clause(filters)
    with _local_connection() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM mat_quality_scores {where}", params).fetchone()
    return row["cnt"] if row else 0


def fetch_material_descriptions(material_no: str) -> dict:
    """IASMATX'e HIC gitmez - app/quality_analysis.py'nin batch calisirken zaten
    okuyup yerel dosyaya (descriptions_json kolonu) kaydettigi aciklama metnini
    okur. Bu malzeme quality_analysis.py'nin isledigi orneklemde yoksa (orn.
    --limit ile sinirli bir calistirmada disarida kalmissa), bos sozluk doner -
    Oracle'a asla ek bir sorgu atilmaz."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT descriptions_json FROM mat_quality_scores WHERE material = ?", (material_no,)
        ).fetchone()
    if not row or not row["descriptions_json"]:
        return {}
    try:
        return json.loads(row["descriptions_json"])
    except (TypeError, ValueError):
        return {}


def fetch_material_descriptions_by_texttype(material_no: str) -> dict:
    """fetch_material_descriptions() ile ayni kaynaktan (yerel SQLite onbellek,
    IASMATX'e HIC gitmez) ama TUM TEXTTYPE'lari (P/S/M/B - kullanici karari:
    hepsi kullanilacak) iceren descriptions_by_texttype_json kolonunu okur.
    Bu kolon Gorev'in eklendigi tarihten ONCE hesaplanmis eski bir yerel
    dosyada bulunmayabilir (OperationalError) - bu durumda bos sozluk doner,
    sayfa eski/flat "Açıklamalar" bolumuyle calismaya devam eder."""
    try:
        with _local_connection() as conn:
            row = conn.execute(
                "SELECT descriptions_by_texttype_json FROM mat_quality_scores WHERE material = ?", (material_no,)
            ).fetchone()
    except sqlite3.OperationalError:
        return {}
    if not row or not row["descriptions_by_texttype_json"]:
        return {}
    try:
        return json.loads(row["descriptions_by_texttype_json"])
    except (TypeError, ValueError):
        return {}


def build_descriptions_by_texttype_view(descs_by_texttype: dict) -> dict:
    """P/S/M/B'nin HER BIRI icin build_descriptions_view ile ayni sekilde
    sabit sirali bir dil listesi uretir (kullanici karari: 4 TEXTTYPE de
    ayri ayri gosterilecek, bkz. proje notlari)."""
    return {tt: build_descriptions_view(descs_by_texttype.get(tt) or {}) for tt in ALL_TEXTTYPES}


def _update_local_cache_after_write(
    material_no: str, target_langu: str, stext: str, ltext: str, texttype: str = "B",
) -> None:
    """Oracle'a basarili bir ceviri yazmadan (maker-checker onayi) SONRA, yerel
    rapor onbellegini (mat_quality_scores.db) de gunceller - boylece kullanici
    bir sonraki TAM 'python -m app.quality_analysis' calistirmasini beklemeden
    sayfada 'tamamlandi' gorur. SADECE bu malzemenin Completeness/Translation/
    Overall skorlarini ve ilgili 'X açıklaması eksik' tespitini gunceller -
    Duplicate Risk/Classification/Unit Consistency butun veri setine bagli
    hesaplandigi icin burada YENIDEN HESAPLANMAZ, bir sonraki tam analiz
    calistirildiginda dogru degerine kavusur (bu satirlar zaten degismiyor).

    texttype: hangi TEXTTYPE'a (P/S/M/B) yazildigi - hem descriptions_json
    (SADECE B icin, geriye donuk uyumluluk) hem descriptions_by_texttype_json
    (TUM texttype'lar) guncellenir; completeness/translation skorlari
    quality_analysis.py'nin TAM calistirmasindaki gibi 4 texttype'in
    ORTALAMASI olarak yeniden hesaplanir (kullanici karari)."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT descriptions_json, descriptions_by_texttype_json, flagged_issues, "
            "duplicate_risk, classification, unit_consistency FROM mat_quality_scores WHERE material = ?",
            (material_no,),
        ).fetchone()
        if not row:
            return
        try:
            descs = json.loads(row["descriptions_json"]) if row["descriptions_json"] else {}
        except (TypeError, ValueError):
            descs = {}
        try:
            descs_by_texttype = json.loads(row["descriptions_by_texttype_json"]) if row["descriptions_by_texttype_json"] else {}
        except (TypeError, ValueError):
            descs_by_texttype = {}

        descs_by_texttype.setdefault(texttype, {})[target_langu] = {"stext": stext, "ltext": ltext}
        if texttype == "B":
            descs[target_langu] = {"stext": stext, "ltext": ltext}

        completeness, _ = score_completeness_all_texttypes(descs_by_texttype)
        translation, _ = score_translation_all_texttypes(descs_by_texttype)
        overall = round(
            completeness * OVERALL_WEIGHTS["completeness"]
            + translation * OVERALL_WEIGHTS["translation"]
            + DUPLICATE_RISK_SCORE.get(row["duplicate_risk"], 50.0) * OVERALL_WEIGHTS["duplicate_risk"]
            + (row["classification"] if row["classification"] is not None else 50.0) * OVERALL_WEIGHTS["classification"]
            + (row["unit_consistency"] if row["unit_consistency"] is not None else 50.0) * OVERALL_WEIGHTS["unit_consistency"],
            2,
        )

        lang_label = LANGUAGE_LABELS.get(target_langu, target_langu)
        tt_label = TEXTTYPE_LABELS.get(texttype, texttype)
        issues = [i.strip() for i in _to_text(row["flagged_issues"]).split(";") if i.strip()]
        issues = [i for i in issues if i != f"{tt_label} - {lang_label} açıklaması eksik"]
        new_flagged_issues = "; ".join(issues) if issues else None

        conn.execute(
            "UPDATE mat_quality_scores SET descriptions_json = ?, descriptions_by_texttype_json = ?, "
            "completeness = ?, translation = ?, overall = ?, flagged_issues = ? WHERE material = ?",
            (
                json.dumps(descs, ensure_ascii=False),
                json.dumps(descs_by_texttype, ensure_ascii=False),
                completeness, translation, overall, new_flagged_issues, material_no,
            ),
        )


def _update_extras_cache_after_write(material_no: str, extras_updates: dict, remove_issue_contains: list[str]) -> None:
    """app/field_writeback.py ile basarili bir yazmadan SONRA, yerel extras_json
    onbellegini ve flagged_issues'u gunceller - boylece sayfa bir sonraki tam
    analiz calistirilmadan 'tamamlandi' gosterir. Bu alanlar (vendor/mrp/
    barcode/price) Overall skoruna dahil DEGILDIR (bkz. OVERALL_WEIGHTS), bu
    yuzden sadece extras_json + flagged_issues guncellenir, skorlar degismez."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT extras_json, flagged_issues FROM mat_quality_scores WHERE material = ?", (material_no,)
        ).fetchone()
        if not row:
            return
        try:
            extras = json.loads(row["extras_json"]) if row["extras_json"] else {}
        except (TypeError, ValueError):
            extras = {}
        extras.update(extras_updates)

        issues = [i.strip() for i in _to_text(row["flagged_issues"]).split(";") if i.strip()]
        for needle in remove_issue_contains:
            issues = [i for i in issues if needle not in i]
        new_flagged_issues = "; ".join(issues) if issues else None

        conn.execute(
            "UPDATE mat_quality_scores SET extras_json = ?, flagged_issues = ? WHERE material = ?",
            (json.dumps(extras, ensure_ascii=False), new_flagged_issues, material_no),
        )


def fetch_material_extras(material_no: str) -> dict:
    """app/quality_analysis.py'nin HAKMATALTER/IASMATPICTURE/IASMATVENDORS/
    IASMATSTOCK/IASMATMRPSTO/IASMATCODES/HAKBAST03REVISIONS/IASFORECASTPROPOSAL
    tablolarindan okuyup yerel dosyaya (extras_json kolonu) kaydettigi ek
    sinyalleri okur - burada da Oracle'a hicbir sorgu atilmaz."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT extras_json FROM mat_quality_scores WHERE material = ?", (material_no,)
        ).fetchone()
    if not row or not row["extras_json"]:
        return {}
    try:
        return json.loads(row["extras_json"])
    except (TypeError, ValueError):
        return {}


def fetch_material_matgrp(material_no: str) -> str | None:
    """Semantik mukerrer/alternatif/kategori AI ozellikleri icin - malzemenin
    MATGRP'sini yerel dosyadan okur (Oracle'a gitmez)."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT matgrp FROM mat_quality_scores WHERE material = ?", (material_no,)
        ).fetchone()
    return row["matgrp"] if row and row["matgrp"] else None


def fetch_matgrp_peers(material_no: str, matgrp: str | None, limit: int = 8) -> list[tuple[str, str]]:
    """Ayni MATGRP'deki diger malzemelerin (kendisi haric) referans dil (T)
    aciklamalarini yerel dosyadan okur - semantik mukerrer/alternatif/kategori
    karsilastirmalari icin AI'a "aday" listesi olarak verilir. Oracle'a gitmez."""
    if not matgrp:
        return []
    with _local_connection() as conn:
        rows = conn.execute(
            "SELECT material, descriptions_json FROM mat_quality_scores "
            "WHERE matgrp = ? AND material != ? LIMIT ?",
            (matgrp, material_no, limit),
        ).fetchall()
    peers: list[tuple[str, str]] = []
    for r in rows:
        try:
            descs = json.loads(r["descriptions_json"]) if r["descriptions_json"] else {}
        except (TypeError, ValueError):
            descs = {}
        text = (descs.get("T") or {}).get("stext")
        if text:
            peers.append((r["material"], text))
    return peers


def fetch_spec_peers(
    material_no: str, matgrp: str | None, spec_table: str, limit: int = 8
) -> list[tuple[str, list]]:
    """fetch_matgrp_peers ile ayni desen, ama aciklama metni yerine tech_spec_identity
    (Gorev 22'de eklenen dijital kimlik karti alanlari - MODEL/KAPASITE/GUC vb.)
    kullanir. Ayni MATGRP'de VE ayni normalize teknik tabloda (orn. ikisi de
    HAKSEPARATOR) kayitli malzemeleri getirir - sayisal spec benzerligine dayali
    mukerrer tespiti (Gorev 26) icin aday listesi. Oracle'a gitmez."""
    if not matgrp:
        return []
    with _local_connection() as conn:
        rows = conn.execute(
            "SELECT material, extras_json FROM mat_quality_scores "
            "WHERE matgrp = ? AND material != ?",
            (matgrp, material_no),
        ).fetchall()
    peers: list[tuple[str, list]] = []
    for r in rows:
        try:
            extras = json.loads(r["extras_json"]) if r["extras_json"] else {}
        except (TypeError, ValueError):
            extras = {}
        identity = extras.get("tech_spec_identity")
        if identity and identity.get("table") == spec_table and identity.get("fields"):
            peers.append((r["material"], identity["fields"]))
        if len(peers) >= limit:
            break
    return peers


# Gercek IASMATX'te gozlemlenen LANGU kodlari (mock TR/EN/RU'dan farkli - bkz.
# app/quality_analysis.py LANGUAGES sabiti, ayni kaynaktan yonetilmiyor cunku
# bu script'ler birbirinden bagimsiz kalsin diye tasarlandi).
LANGUAGE_ORDER = ["T", "E", "I", "S", "RU"]
LANGUAGE_LABELS = {"T": "Türkçe", "E": "İngilizce", "I": "İtalyanca", "S": "İspanyolca", "RU": "Rusça"}


def build_descriptions_view(descriptions: dict) -> list[dict]:
    """fetch_material_descriptions() ciktisini (LANGU -> {stext,ltext}) detay
    sayfasindaki Aciklamalar bolumu icin sabit sirali bir listeye cevirir.
    Eksik diller de listede kalir (stext=None), boylece 'Rusça (yok)' gibi
    gorunur - eksik ceviri senaryosu kullaniciya acikca gosterilmis olur."""
    view = []
    for lang in LANGUAGE_ORDER:
        entry = descriptions.get(lang)
        view.append({
            "lang": lang,
            "label": LANGUAGE_LABELS[lang],
            "stext": entry.get("stext") if entry else None,
            "ltext": entry.get("ltext") if entry else None,
        })
    return view


# --------------------------------------------------------------------------
# Sunum katmani (DB satirini template'in bekledigi sekle cevirir)
# --------------------------------------------------------------------------

def build_summary_row(row: dict) -> dict:
    """Dashboard'daki satir kartlari ve filtre/sorgu tablosu icin ortak, kucultulmus gosterim."""
    overall = row["OVERALL"]
    is_review = overall is not None and overall < MANUAL_REVIEW_THRESHOLD
    duplicate_risk = row.get("DUPLICATE_RISK")
    issues_text = _to_text(row.get("FLAGGED_ISSUES"))
    top_issue = issues_text.split(";")[0].strip() if issues_text else None
    return {
        "material": row["MATERIAL"],
        "overall": overall,
        "overall_class": _score_class(overall),
        "top_issue": top_issue,
        "duplicate_risk": DUPLICATE_RISK_DISPLAY.get(duplicate_risk, duplicate_risk),
        "duplicate_risk_class": DUPLICATE_RISK_CLASS.get(duplicate_risk, "neutral"),
        "is_review": is_review,
        "recommended_action": "MANUAL REVIEW" if is_review else "OK",
    }


def build_result(row: dict) -> dict:
    """Malzeme detay sayfasi icin tam skor karti."""
    overall = row["OVERALL"]
    is_review = overall is not None and overall < MANUAL_REVIEW_THRESHOLD
    duplicate_risk = row["DUPLICATE_RISK"]
    issues_text = _to_text(row["FLAGGED_ISSUES"])

    return {
        "material": row["MATERIAL"],
        "durum": "İncelenmeli" if is_review else "Uygun",
        "is_review": is_review,
        "recommended_action": "MANUAL REVIEW" if is_review else "OK",
        "completeness": row["COMPLETENESS"],
        "completeness_class": _score_class(row["COMPLETENESS"]),
        "translation": row["TRANSLATION"],
        "translation_class": _score_class(row["TRANSLATION"]),
        "duplicate_risk": DUPLICATE_RISK_DISPLAY.get(duplicate_risk, duplicate_risk),
        "duplicate_risk_class": DUPLICATE_RISK_CLASS.get(duplicate_risk, "neutral"),
        "classification": row["CLASSIFICATION"],
        "classification_class": _score_class(row["CLASSIFICATION"]),
        "unit_consistency": row["UNIT_CONSISTENCY"],
        "unit_consistency_class": _score_class(row["UNIT_CONSISTENCY"]),
        "overall": overall,
        "overall_class": _score_class(overall),
        "issues": [i.strip() for i in issues_text.split(";") if i.strip()],
    }


def build_explain_prompt(material_no: str, result: dict, descriptions: dict, lang: str = "tr") -> str:
    issues = "; ".join(result["issues"]) if result["issues"] else "(tespit edilen sorun yok)"
    description_lines = []
    for lang in LANGUAGE_ORDER:
        entry = descriptions.get(lang, {})
        label = LANGUAGE_LABELS[lang]
        description_lines.append(f"{label} aciklama (kisa): {entry.get('stext') or '(yok)'}")
        description_lines.append(f"{label} aciklama (uzun): {entry.get('ltext') or '(yok)'}")
    descriptions_block = "\n".join(description_lines)
    return (
        "Sen bir ERP master data kalite uzmanisin. Asagidaki malzeme icin, neden "
        "kalite kontrolunde incelemeye alindigini (veya neden temiz oldugunu) 2-3 "
        "cumlelik SADE, gunluk dilde acikla - teknik jargon kullanma, bir satin "
        "alma/kalite uzmaninin rahatca anlayacagi sekilde yaz. Sadece aciklama "
        "metnini yaz, baslik/madde isareti/JSON kullanma.\n\n"
        f"Malzeme: {material_no}\n"
        f"{descriptions_block}\n\n"
        f"Skorlar (0-100): Completeness={result['completeness']}, Translation={result['translation']}, "
        f"Classification={result['classification']}, Unit Consistency={result['unit_consistency']}, "
        f"Duplicate Risk={result['duplicate_risk']}, Overall={result['overall']}\n"
        f"Tespit edilen sorunlar: {issues}\n"
        f"{quality_prompts.build_explain_prompt_language_note(lang)}"
    )


def load_quality_summary() -> dict | None:
    """app/quality_analysis.py'nin her calistirmada bastan yazdigi ozet raporunu
    (app/reports/quality_summary.json) okur - burada da Oracle'a hicbir sorgu
    atilmaz, sadece zaten hesaplanmis ozet sayilar okunur."""
    if not SUMMARY_JSON_PATH.exists():
        return None
    try:
        with open(SUMMARY_JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_portfolio_insights() -> list[dict]:
    """app/quality_analysis.py'nin compute_portfolio_insights() ile ürettiği,
    malzeme-bazlı değil PORTFÖY genelindeki nadir konfigürasyon seçenekleri
    listesini (app/reports/portfolio_insights.json) okur - Oracle'a gitmez."""
    if not PORTFOLIO_INSIGHTS_JSON_PATH.exists():
        return []
    try:
        with open(PORTFOLIO_INSIGHTS_JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def build_dashboard_summary_prompt(summary: dict, lang: str = "tr") -> str:
    """'Otomatik rapor ustune AI ozeti' ozelligi icin prompt: rapor VERISI degismez
    (quality_summary.json zaten deterministik/AI'siz hesaplanmisti), AI sadece bu
    sayilari yoneticiye yonelik kisa bir yorum katmanina cevirir."""
    avg = summary.get("average_scores", {})
    dup = summary.get("duplicate_risk_distribution", {})
    top_issues = summary.get("top_5_issue_types", [])
    issues_text = "; ".join(f"{i['issue']} ({i['count']} malzeme)" for i in top_issues) or "(veri yok)"
    return (
        "Sen bir ERP master data kalite raporunu yorumlayan bir uzmansin. Asagida "
        "otomatik hesaplanmis (deterministik, AI kullanilmadan hesaplanmis) bir "
        "kalite ozet raporu var. Bu sayilara bakarak bir yoneticiye 3-4 cumlelik, "
        "SADE gunluk dilde, 'su an neye dikkat edilmeli, one cikan nedir' tarzinda "
        "bir yorum yaz. SADECE verilen sayilari yorumla, uydurma detay/orn ekleme. "
        "Baslik, madde isareti, JSON kullanma - sadece duz metin yaz.\n\n"
        f"Toplam malzeme: {summary.get('total_materials')}\n"
        f"Ortalama skorlar: Completeness={avg.get('completeness')}, Translation={avg.get('translation')}, "
        f"Classification={avg.get('classification')}, Unit Consistency={avg.get('unit_consistency')}, "
        f"Overall={avg.get('overall')}\n"
        f"Manuel inceleme gereken malzeme sayisi: {summary.get('manual_review_required_count')} "
        f"(esik: {summary.get('manual_review_threshold')})\n"
        f"Mukerrer risk dagilimi: {dup}\n"
        f"En sik gorulen sorun turleri: {issues_text}\n"
        f"{quality_prompts.build_explain_prompt_language_note(lang)}"
    )


def _describe_filters(filters: dict) -> str:
    """Filtre sozlugunu, AI prompt'u icinde kullanilacak okunakli bir cumleye
    cevirir (bkz. filtered_ai_summary route'u)."""
    parts = []
    if filters["matgrp"]:
        parts.append(f"Malzeme grubu={filters['matgrp']}")
    if filters["missing_en"]:
        parts.append("İngilizce açıklaması eksik")
    if filters["missing_tr"]:
        parts.append("Türkçe açıklaması eksik")
    if filters["min_overall"] is not None:
        parts.append(f"Overall >= {filters['min_overall']}")
    if filters["max_overall"] is not None:
        parts.append(f"Overall <= {filters['max_overall']}")
    if filters["duplicate_risk"]:
        parts.append(f"Mükerrer risk={filters['duplicate_risk']}")
    if filters["created_within_days"] is not None:
        parts.append(f"Son {filters['created_within_days']} günde açılan")
    return ", ".join(parts) if parts else "(filtre yok)"


def _stats_from_rows(rows: list[dict]) -> dict:
    """fetch_dashboard_stats() ile AYNI sekilli bir stats dict'i, ama TUM veri
    seti yerine ELDEKI (filtrelenmis) satirlardan hesaplar - filtrelenmis Word
    raporunun kendi kapsamina ozel KPI'lari gostermesi icin."""
    total = len(rows)
    avg_overall = round(sum(r.get("OVERALL") or 0 for r in rows) / total, 1) if total else None
    review_count = sum(1 for r in rows if (r.get("OVERALL") or 0) < MANUAL_REVIEW_THRESHOLD)
    translation_mismatch_count = sum(
        1 for r in rows if "açıklaması eksik" in _to_text(r.get("FLAGGED_ISSUES"))
    )
    duplicate_risk_count = sum(1 for r in rows if r.get("DUPLICATE_RISK") in ("Orta", "Yuksek"))
    return {
        "total": total,
        "avg_overall": avg_overall if avg_overall is not None else "—",
        "review_count": review_count,
        "translation_mismatch_count": translation_mismatch_count,
        "duplicate_risk_count": duplicate_risk_count,
    }


def _issue_type_counts(rows: list[dict], top_n: int = 5) -> list[dict]:
    """quality_summary.json'daki top_5_issue_types ile AYNI sekilde ({"issue","count"})
    ama SADECE eldeki (filtrelenmis) satirlardan hesaplanir."""
    counter: Counter = Counter()
    for r in rows:
        for issue in _to_text(r.get("FLAGGED_ISSUES")).split(";"):
            issue = issue.strip()
            if issue:
                counter[issue.split(":")[0].strip()] += 1
    return [{"issue": issue, "count": count} for issue, count in counter.most_common(top_n)]


def _average_scores_from_rows(rows: list[dict]) -> dict:
    """quality_summary.json'daki 'average_scores' ile AYNI sekilli, ama SADECE
    eldeki (filtrelenmis) satirlardan - build_summary()'nin (quality_analysis.py)
    filtrelenmis-rapor karsiligi. Word raporunun 'sadece Overall degil, TUM alt
    skorlar' bolumu icin kullanilir."""
    keys = ["COMPLETENESS", "TRANSLATION", "CLASSIFICATION", "UNIT_CONSISTENCY", "OVERALL"]
    total = len(rows)
    if not total:
        return {}
    return {
        key.lower(): round(sum(r.get(key) or 0 for r in rows) / total, 2)
        for key in keys
    }


def _dup_distribution_from_rows(rows: list[dict]) -> dict:
    """quality_summary.json'daki 'duplicate_risk_distribution' ile AYNI sekilli,
    ama SADECE eldeki (filtrelenmis) satirlardan."""
    counter: Counter = Counter(r.get("DUPLICATE_RISK") for r in rows if r.get("DUPLICATE_RISK"))
    return dict(counter)


def _matgrp_breakdown_from_rows(rows: list[dict]) -> list[dict]:
    """fetch_matgrp_breakdown() ile AYNI sekilli ama SADECE eldeki (filtrelenmis)
    satirlardan - zaten tek bir MATGRP'ye filtrelenmisse caller bu tabloyu hic
    cagirmaz (tekrar/gereksiz bilgi olur, bkz. export_docx)."""
    by_matgrp: dict[str, list[float]] = {}
    for r in rows:
        matgrp = r.get("MATGRP")
        if not matgrp:
            continue
        by_matgrp.setdefault(matgrp, []).append(r.get("OVERALL") or 0)
    return [
        {"matgrp": matgrp, "count": len(scores), "avg_overall": round(sum(scores) / len(scores), 1)}
        for matgrp, scores in sorted(by_matgrp.items())
    ]


def _header_subtitle(stats: dict) -> str:
    """DIKKAT (genel saglik taramasinda bulundu): quality_analysis.py analyzed_at'i
    SQLite'a HER ZAMAN duz metin (str(datetime)) olarak yazar (bkz. write_local_results) -
    sqlite3 bunu otomatik datetime'a CEVIRMEZ (detect_types kullanilmiyor), bu yuzden
    MAX(analyzed_at) sorgusundan donen deger HER ZAMAN bir str'dir, hicbir zaman
    hasattr(last, 'strftime') True olmaz - "Son analiz" alani analiz gercekten
    yapilmis olsa bile HER ZAMAN 'bilinmiyor' gosteriyordu. Once str->datetime
    parse denenir, basarisiz olursa (orn. hic analiz yapilmamis, deger None) yine
    'bilinmiyor'a duser."""
    total = stats.get("total") or 0
    last = stats.get("last_analyzed")
    if isinstance(last, str):
        try:
            last = datetime.fromisoformat(last.replace(" ", "T", 1))
        except ValueError:
            last = None
    last_text = last.strftime("%d.%m.%Y %H:%M") if hasattr(last, "strftime") else "bilinmiyor"
    return f"{total} malzeme analiz edildi · Son analiz: {last_text}"


# --------------------------------------------------------------------------
# Route'lar
# --------------------------------------------------------------------------

def _build_dashboard_context(args) -> dict:
    """dashboard() ve dashboard_ai_summary() arasinda paylasilan veri yukleme mantigi -
    ikisi de ayni KPI/liste/filtre verisiyle ayni sablonu render eder, aralarindaki
    tek fark AI ozeti alaninin dolu olup olmadigi (bkz. asagidaki iki route)."""
    error = None
    worst, best, matgrp_options, filtered = [], [], [], []
    flagged_count = 0
    top_categories: list[dict] = []
    stats = {
        "total": 0, "avg_overall": "—", "avg_color": CLASS_HEX["neutral"],
        "gauge_dasharray": _gauge_dasharray(None), "last_analyzed": None,
        "review_count": 0, "translation_mismatch_count": 0, "duplicate_risk_count": 0,
    }

    filters = parse_filters(args)
    nl_query = args.get("nl_query")
    nl_error = args.get("nl_error") == "1"
    nl_error_reason = args.get("nl_error_reason") or None
    nl_disabled = args.get("nl_disabled") == "1"
    try:
        filter_page = max(1, int(args.get("fpage", "1") or "1"))
    except ValueError:
        filter_page = 1
    filter_total = 0
    filter_total_pages = 1

    # DIKKAT (canli testte gozlemlendi - "Panele Dön" ile her donuste ~2.4s):
    # asagidaki 6 sorgunun HEPSI birbirinden BAGIMSIZ, yerel SQLite'tan (WAL
    # modunda, bkz. _local_connection) okuma yapiyor - eskiden sirayla
    # calistirilinca sureler toplaniyordu. WAL modu coklu okuyucuyu ayni anda
    # DESTEKLEDIGI icin (bkz. app/quality_analysis.py fetch_extra_signals'daki
    # ayni desen), bunlari ThreadPoolExecutor ile PARALEL calistirmak guvenli
    # ve dogru - toplam sure artik en YAVAS tek sorgunun suresine yaklasir,
    # hepsinin TOPLAMINA degil.
    try:
        tasks = {
            "stats": fetch_dashboard_stats,
            "worst": lambda: [build_summary_row(r) for r in fetch_extremes("ASC")],
            "best": lambda: [build_summary_row(r) for r in fetch_extremes("DESC")],
            "matgrp_options": fetch_matgrp_options,
            "flagged_count": count_flagged_materials,
            "top_categories": top_issue_categories,
        }
        if has_active_filters(filters):
            offset = (filter_page - 1) * FILTER_RESULT_LIMIT
            tasks["filtered"] = lambda: [
                build_summary_row(r) for r in fetch_filtered(filters, limit=FILTER_RESULT_LIMIT, offset=offset)
            ]
            tasks["filter_total"] = lambda: fetch_filtered_count(filters)
        results: dict = {}
        with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
            future_to_key = {executor.submit(fn): key for key, fn in tasks.items()}
            for future in as_completed(future_to_key):
                results[future_to_key[future]] = future.result()
        stats = results["stats"]
        worst = results["worst"]
        best = results["best"]
        matgrp_options = results["matgrp_options"]
        flagged_count = results["flagged_count"]
        top_categories = results["top_categories"]
        filtered = results.get("filtered", filtered)
        filter_total = results.get("filter_total", 0)
        filter_total_pages = max(1, math.ceil(filter_total / FILTER_RESULT_LIMIT))
        filter_page = min(filter_page, filter_total_pages)
    except Exception as exc:
        error = (
            f"Veriler okunamadı ({exc}). Önce 'python -m app.quality_analysis' "
            "çalıştırılmış olmalı."
        )

    return {
        "error": error,
        "flagged_count": flagged_count,
        "top_categories": top_categories,
        "stats": stats,
        "gauge_radius": GAUGE_RADIUS,
        "header_subtitle": _header_subtitle(stats),
        "worst": worst,
        "best": best,
        "matgrp_options": matgrp_options,
        "matgrp_selected": filters["matgrp"],
        "filters": filters,
        "has_filters": has_active_filters(filters),
        "filtered": filtered,
        "filter_limit": FILTER_RESULT_LIMIT,
        "filter_total": filter_total,
        "filter_page": filter_page,
        "filter_total_pages": filter_total_pages,
        "filter_args": filters_to_url_args(filters),
        "filter_args_with_page": {**filters_to_url_args(filters), **({"nl_query": nl_query} if nl_query else {})},
        "nl_query": nl_query,
        "nl_error": nl_error,
        "nl_error_reason": nl_error_reason,
        "nl_disabled": nl_disabled,
        "allow_live_ai": settings.allow_live_ai,
        "portfolio_insights": load_portfolio_insights(),
        "REPORT_LANGS": REPORT_LANGS,
    }


_NL_QUERY_DEFAULTS = {
    "nl_query_text": None, "nl_query_error": None, "nl_query_rows": None, "nl_query_columns": None,
}

# Filtre/sorgu sonuclarina ozel AI ozeti (filtered_ai_summary route'u) ve en kotu
# listeye eklenen AI oncelik gerekceleri (priority_reasons_route) icin varsayilan
# (bos) render kwargs - dashboard() ve digerlerinin hepsi bu ayni kwargs setiyle
# render eder, sadece kendi route'u dolduranini gecersiz kilar.
_EXTRA_DASHBOARD_DEFAULTS = {
    "filtered_ai_summary": None, "filtered_ai_summary_error": None,
    "priority_reasons": {}, "priority_reasons_error": None,
    "ai_lang": "tr",
}


def count_flagged_materials() -> int:
    """Dashboard'daki 'Eksiklikler' banner'i icin ucuz bir sayim - build_issue_tree()
    gibi TUM satirlari Python'a cekip gruplamaz, sadece COUNT(*) yapar."""
    with _local_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM mat_quality_scores WHERE flagged_issues IS NOT NULL AND flagged_issues != ''"
        ).fetchone()
    return row["cnt"] if row else 0


def _local_store_fingerprint() -> tuple:
    """Yerel deponun 'versiyonunu' ucuza ozetler (COUNT + MAX(analyzed_at)) -
    top_issue_categories()/build_issue_tree() gibi PAHALI (TUM satirlarin
    flagged_issues metnini okuyup parse eden) hesaplarin sonucunu onbelleklemek
    icin fingerprint/anahtar olarak kullanilir: DIKKAT (genel saglik
    taramasinda olculdu) - top_issue_categories() TEK BASINA dashboard
    yuklemesinin ~3.4s'sini, build_issue_tree() ise /eksiklikler sayfasinin
    buyuk kismini olusturuyordu (107K malzeme olceginde HER sayfa
    yuklemesinde TEKRAR TEKRAR TUM satirlar okunup parse ediliyordu). Veri
    (yeni tam/delta analiz calistirilana kadar) degismedigi surece bu
    fingerprint de degismez - onbellekleme bu durumda maliyeti ucuz bir
    COUNT(*) sorgusuna indirir."""
    with _local_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt, MAX(analyzed_at) AS last FROM mat_quality_scores").fetchone()
    return (row["cnt"], row["last"]) if row else (0, None)


_top_issue_categories_cache: dict = {"key": None, "value": None}


def top_issue_categories(limit: int = 6) -> list[dict]:
    """Dashboard'daki 'Eksiklikler' kartinda onizleme olarak gosterilecek en
    sik gorulen KATEGORILERI (build_issue_tree() ile ayni kategori mantigi -
    ' - ' ayracinin ONCESI, orn. 'Temel açıklama') dondurur. build_issue_tree()
    kadar detayli degildir (malzeme listesi/detay tutmaz) - sadece dashboard
    onizlemesi icin hafif bir sayim.

    Sonuc bir surec-ici onbellekte tutulur (bkz. _local_store_fingerprint) -
    veri degismedigi surece TEKRAR hesaplanmaz."""
    cache_key = (_local_store_fingerprint(), limit)
    if _top_issue_categories_cache["key"] == cache_key:
        return _top_issue_categories_cache["value"]

    with _local_connection() as conn:
        rows = conn.execute("SELECT flagged_issues FROM mat_quality_scores").fetchall()
    counter: Counter = Counter()
    for row in rows:
        for issue in _to_text(row["flagged_issues"]).split(";"):
            issue = issue.strip()
            if not issue:
                continue
            # build_issue_tree() ile AYNI sira: once dinamik kalip kontrolu
            # (bazi dinamik metinlerde " - " gecebilir, yanlis kategoriye
            # dusmesin), sonra TEXTTYPE ayraci.
            if _normalize_issue_detail(issue) != issue:
                category = "Diğer Tespitler"
            else:
                category = issue.split(" - ", 1)[0] if " - " in issue else "Diğer Tespitler"
            counter[category] += 1
    result = [{"category": c, "count": n} for c, n in counter.most_common(limit)]
    _top_issue_categories_cache["key"] = cache_key
    _top_issue_categories_cache["value"] = result
    return result


# Detay metninden ("Temel açıklama" kategorisi + "İtalyanca açıklaması eksik"
# detayı) hangi TEXTTYPE/LANGU koduna karşılık geldiğini bulmak için ters
# eşlemeler - "Hepsi İçin Taslak Oluştur" toplu işlemi (bkz. build_issue_tree)
# bu eşlemelerle hangi malzeme+dil+texttype kombinasyonunun eksik olduğunu
# tekrar koda çevirir.
_TEXTTYPE_LABEL_TO_CODE = {v: k for k, v in TEXTTYPE_LABELS.items()}
_LANGUAGE_LABEL_TO_CODE = {v: k for k, v in LANGUAGE_LABELS.items()}


# flagged_issues icindeki bazi tespit metinleri MALZEMEYE OZGU dinamik icerik
# tasir (orn. "Olası mükerrer kayıt: 980100008_22A017 ile benzer görünüyor." -
# malzeme numarasi HER satirda FARKLI). build_issue_tree() bunlari OLDUGU GIBI
# gruplama anahtari olarak kullanirsa, gercek 163K+ malzeme olceginde HER
# malzeme kendi TEK BASINA detay dugumunu olusturur (gercek ortamda gozlemlendi:
# 35.591 ayri "detay" - sayfa bunu render etmeye calisirken tikaniyordu). Bu
# desenler, sabit bir etikete NORMALIZE edilir (issue_type_counter'daki AYNI
# sabit anahtarlarla eslesecek sekilde) - detay artik "Olası mükerrer kayıt
# (numara ile spesifik eşleşme)" gibi TEK bir dugum olur, altindaki TUM
# malzemeler o dugumun materials listesinde toplanir.
_DYNAMIC_ISSUE_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^Olası mükerrer kayıt riski: "), "Olası mükerrer kayıt riski"),
    (re.compile(r"^Olası mükerrer kayıt: .+ ile benzer görünüyor\.$"), "Olası mükerrer kayıt (numara ile spesifik eşleşme)"),
    (re.compile(r"^\d+ tedarikçi tanımlı ama hiçbiri minimum stok taahhüdü vermemiş"), "Tedarikçi minimum stok taahhüdü yok"),
    (re.compile(r"^Teknik spesifikasyon sayfası %"), "Teknik spesifikasyon eksik"),
    (re.compile(r"^Malzeme grubu için beklenen teknik tablo "), "MATGRP ile teknik tablo uyumsuz"),
] + [
    (
        re.compile(rf"^{re.escape(tt_label)} - TR/{lang_code} terim tutarsızlığı: "),
        f"{tt_label} - TR/{lang_code} terim tutarsızlığı (olası çeviri hatası)",
    )
    for tt_label in TEXTTYPE_LABELS.values()
    for lang_code in ("EN", "RU", "ES", "IT")
]


def _normalize_issue_detail(issue: str) -> str:
    """Yukarida listelenen bilinen DINAMIK (malzemeye ozgu) tespit kaliplarini
    sabit bir etikete indirger; eslesme yoksa metni OLDUGU GIBI dondurur
    (zaten sabit metinler - orn. 'Barkod atanmamış' - icin gerek yok)."""
    for pattern, label in _DYNAMIC_ISSUE_PATTERNS:
        if pattern.search(issue):
            return label
    return issue


_build_issue_tree_cache: dict = {"key": None, "value": None}


def build_issue_tree() -> tuple[list[dict], int]:
    """Yerel SQLite'taki (mat_quality_scores) TUM malzemelerin flagged_issues
    metnini okuyup, her bir ayrı tespiti iki seviyeli bir ağaca gruplar:
    KATEGORİ (orn. 'Temel açıklama', 'Barkod') -> DETAY (spesifik tespit,
    orn. 'İtalyanca açıklaması eksik') -> o tespite sahip malzemelerin
    listesi. " - " ayracı olan tespitler (TEXTTYPE-dil tespitleri, bkz.
    app/quality_analysis.py TEXTTYPE_LABELS) iki parçaya bölünür; diğerleri
    (orn. 'Barkod atanmamış') 'Diğer Tespitler' kategorisi altında tek
    başına bir detay düğümü olur. Yönetici revizyonu: her eksiklik türü için
    TÜM etkilenen malzemeler ayrı bir sayfada, ağaç yapısında listelenmeli.

    ÖLÇEK NOTU: gerçek 5M+ malzeme ortamında bu fonksiyon TÜM satırları
    (material, overall, flagged_issues) tek seferde okur - küçük/orta
    ölçekte sorun değil, ama çok büyük veri setlerinde bellek/süre açısından
    yeniden değerlendirilmelidir (örn. sayfalama veya önceden hesaplanmış
    bir özet tablosu).

    DIKKAT (kullanici istegi - "hepsi listelensin ama sekme sekme"): eskiden
    her detay dugumundeki malzeme listesi limit_per_detail (300) ile
    KESILIYORDU - "Temel açıklama - İtalyanca eksik" gibi 106K+ malzemeli
    bir detay icin bu, kullaniciya sadece ilk 300'u gosteriyordu. Artik HIC
    bir kesme YOK - her detay dugumu KENDI TUM malzeme listesini tasir.
    Bu, /eksiklikler sayfasinda degil, /eksiklikler/detay sayfasinda (bkz.
    issue_detail_view route'u) arama+sayfalama ile GOSTERILECEGI icin
    guvenlidir - malzeme listesi bellekte (onbellekte) tam tutulur, ama HTML
    olarak TEK seferde asla tam basilmaz (sayfa basina 50 malzeme).

    Döner: (categories, total_flagged_materials) - categories sayıca azalan
    sırada [{"category", "count", "details": [{"detail","count","materials"}]}]
    - "materials" HER ZAMAN o detayin TUM malzemelerini icerir.

    Sonuc bir surec-ici onbellekte tutulur (bkz. _local_store_fingerprint,
    top_issue_categories() ile ayni desen) - /eksiklikler sayfasi 107K
    olcekte HER yuklemede bu fonksiyonu cagirdigi icin (genel saglik
    taramasinda olculdu: ~4-5s), onbellekleme veri degismedigi surece bu
    maliyeti ucuz bir COUNT(*) sorgusuna indirir."""
    cache_key = _local_store_fingerprint()
    if _build_issue_tree_cache["key"] == cache_key:
        return _build_issue_tree_cache["value"]

    with _local_connection() as conn:
        rows = conn.execute("SELECT material, overall, flagged_issues FROM mat_quality_scores").fetchall()

    tree: dict[str, dict] = {}
    total_flagged_materials = 0
    for row in rows:
        issues_text = _to_text(row["flagged_issues"])
        if not issues_text:
            continue
        total_flagged_materials += 1
        for issue in issues_text.split(";"):
            issue = issue.strip()
            if not issue:
                continue
            # ONCE dinamik (malzemeye ozgu) kalip kontrolu yapilir - bazi
            # dinamik metinler (orn. benzer malzemenin ACIKLAMASINDA " - "
            # geciyorsa) yanlislikla TEXTTYPE ayraciyla KARISABILIR, bu
            # yuzden " - " kontrolunden ONCE calismasi gerekir.
            normalized = _normalize_issue_detail(issue)
            if normalized != issue:
                category, detail = "Diğer Tespitler", normalized
            elif " - " in issue:
                category, detail = issue.split(" - ", 1)
            else:
                category, detail = "Diğer Tespitler", issue
            cat_node = tree.setdefault(category, {"count": 0, "details": {}})
            det_node = cat_node["details"].setdefault(detail, {"count": 0, "materials": []})
            cat_node["count"] += 1
            det_node["count"] += 1
            det_node["materials"].append({"material": row["material"], "overall": row["overall"]})

    categories = []
    for category, cat_node in sorted(tree.items(), key=lambda kv: kv[1]["count"], reverse=True):
        texttype_code = _TEXTTYPE_LABEL_TO_CODE.get(category)
        details = []
        for detail, det_node in sorted(cat_node["details"].items(), key=lambda kv: kv[1]["count"], reverse=True):
            # "Hepsi İçin Taslak Oluştur" toplu işlemi (kullanıcı isteği: işi
            # kolaylaştırmak) SADECE dil-eksikliği tespitleri için anlamlı -
            # kategori bir TEXTTYPE'a karşılık geliyorsa VE detay "<dil>
            # açıklaması eksik" kalıbındaysa, bu detayı toplu çeviri
            # akışına (bkz. /eksiklikler/bulk-generate) yönlendirilebilir
            # olarak işaretleriz.
            langu_code = None
            if texttype_code and detail.endswith(" açıklaması eksik"):
                lang_label = detail[: -len(" açıklaması eksik")]
                langu_code = _LANGUAGE_LABEL_TO_CODE.get(lang_label)
            details.append({
                "detail": detail, "count": det_node["count"], "materials": det_node["materials"],
                "texttype_code": texttype_code, "langu_code": langu_code,
                "bulk_translatable": bool(texttype_code and langu_code),
            })
        categories.append({"category": category, "count": cat_node["count"], "details": details})

    result = categories, total_flagged_materials
    _build_issue_tree_cache["key"] = cache_key
    _build_issue_tree_cache["value"] = result
    return result


def split_language_matrix(categories: list[dict]) -> tuple[list[dict], list[dict]]:
    """build_issue_tree()'nin TEXTTYPE-once gruplanmis ciktisini (Temel/
    Satınalma/Satış/MRP basliklari altinda AYNI 3 dilin tekrar tekrar
    listelenmesi - gorsel olarak dagimik/monoton bulundu, bkz. proje
    notlari) DIL-once gruplanmis kompakt bir matrise donusturur: her dil
    icin TEK bir baslik, altinda 4 TEXTTYPE hucresi (kucuk, yan yana).

    TEXTTYPE'a bagli OLMAYAN diger tum tespitler (Barkod/Görsel/Mükerrer
    vb. - build_issue_tree() bunlari zaten 'Diğer Tespitler' kategorisinde
    veya kendi kategorisinde tutar) DEGISTIRILMEDEN, ayni duz liste
    formatinda ayrica dondurulur.

    Doner: (language_groups, other_categories)
      language_groups: [{"language", "total", "cells": [{"texttype_label",
        "texttype_code", "langu_code", "count", "materials", "truncated"}]}]
      other_categories: categories ile AYNI sekil, sadece dil-matrisine
        dahil edilen kategoriler cikarilmis hali."""
    language_groups_map: dict[str, list[dict]] = {}
    other_categories: list[dict] = []
    for cat in categories:
        texttype_label = cat["category"]
        bulk_details = [d for d in cat["details"] if d["bulk_translatable"]]
        non_bulk_details = [d for d in cat["details"] if not d["bulk_translatable"]]

        for det in bulk_details:
            lang_label = LANGUAGE_LABELS[det["langu_code"]]
            language_groups_map.setdefault(lang_label, []).append({
                "texttype_label": texttype_label, "texttype_code": det["texttype_code"],
                "langu_code": det["langu_code"], "count": det["count"],
                # category/detail: issue_detail_view() route'unun build_issue_tree()
                # icindeki dugumu tekrar bulabilmesi icin AYNEN tasinir (bkz. o
                # route'un _lookup_issue_detail cagrisi).
                "category": texttype_label, "detail": det["detail"],
            })

        if non_bulk_details:
            other_categories.append({
                "category": texttype_label,
                "count": sum(d["count"] for d in non_bulk_details),
                "details": non_bulk_details,
            })

    language_groups = []
    for lang_label, cells in language_groups_map.items():
        cells.sort(key=lambda c: ALL_TEXTTYPES.index(c["texttype_code"]) if c["texttype_code"] in ALL_TEXTTYPES else 99)
        language_groups.append({
            "language": lang_label, "total": sum(c["count"] for c in cells), "cells": cells,
            "cells_by_texttype": {c["texttype_code"]: c for c in cells},
        })
    language_groups.sort(key=lambda g: g["total"], reverse=True)

    return language_groups, other_categories


def _lookup_issue_detail(category: str, detail: str) -> dict | None:
    """build_issue_tree()'nin (onbellekli) tam agacinda tek bir (category,
    detail) dugumunu bulur - /eksiklikler/detay sayfasinin (bkz.
    issue_detail_view) ve toplu taslak uretiminin (bkz. issue_bulk_generate)
    ortak veri kaynagi. build_issue_tree() zaten onbellekli oldugu icin bu
    fonksiyon EK bir maliyet getirmez (veri degismedigi surece)."""
    categories, _total = build_issue_tree()
    for cat in categories:
        if cat["category"] != category:
            continue
        for det in cat["details"]:
            if det["detail"] == detail:
                return det
    return None


ISSUE_DETAIL_PAGE_SIZE = 25


ISSUE_DETAIL_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ category }} · {{ detail }} · Canias AI Malzeme Kartı Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
""" + HEADER_BLOCK + """

    <div class="card">
      <a class="btn btn-outline" href="{{ url_for('issue_tree', open=back_open) if back_open else url_for('issue_tree') }}" style="margin-bottom:14px; display:inline-flex;"><i class="ti ti-arrow-left"></i> Eksikliklere Dön</a>

      {% if not found %}
        <p class="notice">⚠ Bu eksiklik türü bulunamadı (veri değişmiş olabilir, listeye geri dönüp tekrar deneyin).</p>
      {% else %}
        <h2 class="section-heading"><i class="ti ti-file-description"></i> {{ category }} — {{ detail }}</h2>
        <p class="section-sub">
          {% if q %}"{{ q }}" için {{ total }} sonuç ({{ total_all }} malzemenin içinde)
          {% else %}Toplam {{ total }} malzeme{% endif %}
          {% if total_pages > 1 %} — sayfa {{ page }} / {{ total_pages }} ({{ page_size }}/sayfa){% endif %}
        </p>

        <form method="get" action="{{ url_for('issue_detail_view') }}" class="search-inline">
          <input type="hidden" name="category" value="{{ category }}">
          <input type="hidden" name="detail" value="{{ detail }}">
          <input type="hidden" name="open" value="{{ back_open }}">
          <input type="text" name="q" value="{{ q }}" placeholder="Malzeme numarasında ara (örn. 501)">
          <button type="submit" class="btn btn-outline"><i class="ti ti-search"></i> Ara</button>
          {% if q %}<a class="btn btn-outline" href="{{ url_for('issue_detail_view', category=category, detail=detail, open=back_open) }}">Temizle</a>{% endif %}
        </form>

        {% if bulk_translatable and allow_live_ai and total > 0 %}
          <form method="post" action="{{ url_for('issue_bulk_generate') }}" style="margin-bottom:14px;">
            <input type="hidden" name="category" value="{{ category }}">
            <input type="hidden" name="detail" value="{{ detail }}">
            <input type="hidden" name="q" value="{{ q }}">
            <input type="hidden" name="open" value="{{ back_open }}">
            <input type="hidden" name="texttype" value="{{ texttype_code }}">
            <input type="hidden" name="target_langu" value="{{ langu_code }}">
            <button type="submit" class="btn btn-accent"><i class="ti ti-wand"></i> Hepsi İçin Taslak Oluştur
              ({{ total }} malzeme{% if total > bulk_cap %}, ilk {{ bulk_cap }} tanesi{% endif %})</button>
          </form>
          {% if total > bulk_cap %}
            <p class="hint" style="margin-top:-8px; margin-bottom:14px;">Tek seferde en fazla {{ bulk_cap }} malzeme için taslak üretilir (AI üretimi malzeme başına birkaç saniye sürer) — daha dar bir arama ile bölerek ilerleyebilirsiniz.</p>
          {% endif %}
        {% endif %}

        {% if page_materials %}
          <div class="row-list">
            {% for m in page_materials %}
              <a class="row-card" href="{{ url_for('material_detail', material_no=m.material) }}">
                <span class="row-score badge neutral">{{ (m.overall|round|int) if m.overall is not none else '—' }}</span>
                <span class="row-main"><span class="row-material">{{ m.material }}</span></span>
                <i class="ti ti-chevron-right row-chevron"></i>
              </a>
            {% endfor %}
          </div>
          {% if total_pages > 1 %}
            <div class="pager">
              <a class="btn btn-outline {{ 'disabled' if page <= 1 else '' }}"
                 href="{{ url_for('issue_detail_view', category=category, detail=detail, q=q, open=back_open, page=page-1) if page > 1 else '#' }}">‹ Önceki</a>
              <form method="get" action="{{ url_for('issue_detail_view') }}" class="pager-jump">
                <input type="hidden" name="category" value="{{ category }}">
                <input type="hidden" name="detail" value="{{ detail }}">
                <input type="hidden" name="q" value="{{ q }}">
                <input type="hidden" name="open" value="{{ back_open }}">
                <span>Sayfa</span>
                <input type="number" name="page" value="{{ page }}" min="1" max="{{ total_pages }}">
                <span>/ {{ total_pages }}</span>
                <button type="submit" class="btn btn-outline">Git</button>
              </form>
              <a class="btn btn-outline {{ 'disabled' if page >= total_pages else '' }}"
                 href="{{ url_for('issue_detail_view', category=category, detail=detail, q=q, open=back_open, page=page+1) if page < total_pages else '#' }}">Sonraki ›</a>
            </div>
          {% endif %}
        {% else %}
          <p class="no-issues">{% if q %}"{{ q }}" ile eşleşen malzeme yok.{% else %}✅ Malzeme yok.{% endif %}</p>
        {% endif %}
      {% endif %}
    </div>
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)


ISSUE_TREE_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Eksiklikler · Canias AI Malzeme Kartı Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
""" + HEADER_BLOCK + """

    {% if error %}
      <div class="notice">⚠ {{ error }}</div>
    {% endif %}

    <div class="card">
      <a class="btn btn-outline" href="{{ url_for('dashboard') }}" style="margin-bottom:14px; display:inline-flex;"><i class="ti ti-arrow-left"></i> Panele Dön</a>
      {% if open_category %}
        <a class="btn btn-outline" href="{{ url_for('issue_tree') }}" style="margin-bottom:14px; margin-left:8px; display:inline-flex;"><i class="ti ti-list-tree"></i> Tüm Eksiklikleri Gör</a>
        <p class="section-sub">Sadece <strong>{{ open_category }}</strong> eksiklikleri gösteriliyor (toplam {{ total_flagged }} malzemeden).</p>
      {% else %}
        <p class="section-sub">Toplam <strong>{{ total_flagged }}</strong> malzemede en az bir tespit var.</p>
      {% endif %}

      {% if show_matrix and language_groups %}
        <p class="section-title">Dil Eksiklikleri — Metin Türüne Göre</p>
        <p class="section-sub">Bir sayıya veya satıra tıklayınca o eksikliğin tüm malzemelerini (arama + sayfalama ile) gösteren ayrı bir sayfa açılır; orada "Hepsi İçin Taslak Oluştur" ile toplu tamamlayabilirsiniz.</p>
        <div class="lang-matrix">
          <div class="lang-matrix-header">
            <div>Dil</div>
            {% for tt in ALL_TEXTTYPES %}<div>{{ TEXTTYPE_LABELS[tt] }}</div>{% endfor %}
          </div>
          {% for grp in language_groups %}
            <div class="lang-matrix-row">
              <div class="lang-matrix-lang">{{ grp.language }}</div>
              {% for tt in ALL_TEXTTYPES %}
                {% set cell = grp.cells_by_texttype.get(tt) %}
                {% if cell %}
                  <a href="{{ url_for('issue_detail_view', category=cell.category, detail=cell.detail, open=open_category) }}" class="lang-matrix-cell has-value">{{ cell.count }}</a>
                {% else %}
                  <div class="lang-matrix-cell empty">—</div>
                {% endif %}
              {% endfor %}
            </div>
          {% endfor %}
        </div>
      {% endif %}

      {% if language_groups %}
        {% if open_category %}<p class="section-title">{{ open_category }} — Dile Göre</p>{% endif %}
        {% for grp in language_groups %}
          <div class="issue-category">
            <h3 class="issue-category-title"><i class="ti ti-language"></i> {{ grp.language }} <span class="badge neutral" style="margin-left:8px;">{{ grp.total }}</span></h3>
            <div class="row-list">
              {% for cell in grp.cells %}
                <a class="row-card" href="{{ url_for('issue_detail_view', category=cell.category, detail=cell.detail, open=open_category) }}">
                  <span class="row-main"><span class="row-material"><i class="ti ti-file-description"></i> {{ cell.texttype_label }}</span></span>
                  <span class="badge neutral">{{ cell.count }}</span>
                  <i class="ti ti-chevron-right row-chevron"></i>
                </a>
              {% endfor %}
            </div>
          </div>
        {% endfor %}
      {% endif %}

      {% if other_categories %}
        <p class="section-title">Diğer Tespitler</p>
        {% for cat in other_categories %}
          <div class="issue-category">
            <h3 class="issue-category-title"><i class="ti ti-folder tool-icon"></i> {{ cat.category }} <span class="badge neutral" style="margin-left:8px;">{{ cat.count }}</span></h3>
            <div class="row-list">
              {% for det in cat.details %}
                <a class="row-card" href="{{ url_for('issue_detail_view', category=cat.category, detail=det.detail, open=open_category) }}">
                  <span class="row-main"><span class="row-material"><i class="ti ti-file-description"></i> {{ det.detail }}</span></span>
                  <span class="badge neutral">{{ det.count }}</span>
                  <i class="ti ti-chevron-right row-chevron"></i>
                </a>
              {% endfor %}
            </div>
          </div>
        {% endfor %}
      {% endif %}

      {% if not language_groups and not other_categories %}
        <p class="no-issues">✅ Hiç tespit edilen eksiklik yok.</p>
      {% endif %}
    </div>
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)


BULK_TRANSLATE_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Toplu Çeviri Onayı · Canias AI Malzeme Kartı Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
""" + HEADER_BLOCK + """

    {% if error %}
      <div class="notice">⚠ {{ error }}</div>
    {% endif %}

    <div class="card">
      <a class="btn btn-outline" href="{{ url_for('issue_tree', open=back_open) if back_open else url_for('issue_tree') }}" style="margin-bottom:14px; display:inline-flex;"><i class="ti ti-arrow-left"></i> Eksikliklere Dön</a>
      <h2 class="section-heading"><i class="ti ti-wand"></i> {{ texttype_label }} — {{ langu_label }} Toplu Çeviri Taslağı</h2>
      <p class="section-sub">
        AI her malzeme için Türkçe (referans) açıklamadan bir taslak üretti. Aşağıda gözden geçirip
        gerekirse düzenleyin, sonra TEK seferde onaylayıp Oracle'a (IASMATX) yazın — insan onayı olmadan hiçbir şey yazılmaz.
      </p>
      <div class="info-box small-top">
        ℹ️ AI çıktıları hata içerebilir — özellikle ürün kodu/teknik standart adı (örn. "LIYCY") gibi ifadeleri yanlış çevirebilir. Onaylamadan önce her taslağı kontrol edin; olası kayıp terimler aşağıda ⚠ ile işaretlenir.
      </div>

      {% if not allow_write_back %}
        <p class="hint" style="margin-bottom:12px;">🔒 Oracle'a yazma şu an kapalı (ALLOW_WRITE_BACK=false) — taslaklar sadece önizleme.</p>
      {% endif %}

      {% if skipped %}
        <div class="notice" style="margin-bottom:14px;">⚠ {{ skipped|length }} malzeme atlandı (Türkçe referans açıklaması yok veya taslak üretilemedi): {{ skipped|join(', ') }}</div>
      {% endif %}

      {% if drafts %}
        <form method="post" action="{{ url_for('issue_bulk_apply') }}">
          <input type="hidden" name="texttype" value="{{ texttype }}">
          <input type="hidden" name="target_langu" value="{{ target_langu }}">
          <input type="hidden" name="open" value="{{ back_open }}">
          <div class="desc-grid">
            {% for d in drafts %}
              <div class="desc-tile">
                <div class="label">{{ d.material }}</div>
                <p class="section-sub" style="margin:0 0 6px;">Referans (T): {{ d.reference_text }}</p>
                <textarea name="stext__{{ d.material }}" maxlength="40" rows="2" style="width:100%; font-size:0.85rem; padding:6px; border-radius:6px; border:1px solid var(--border);">{{ d.draft }}</textarea>
                {% if d.code_warnings %}
                  <p class="hint" style="margin-top:4px; color:#a15c00;">⚠ Kayıp olabilir: {{ d.code_warnings|join(', ') }}</p>
                {% endif %}
              </div>
            {% endfor %}
          </div>
          {% if allow_write_back %}
            <button type="submit" class="btn btn-accent" style="margin-top:16px;" onclick="return appConfirm(event, '{{ drafts|length }} malzeme için {{ langu_label }} açıklaması Oracle\\'a yazılacak. Emin misiniz?');"><i class="ti ti-database-check"></i> Onayla ve Hepsini Yaz ({{ drafts|length }} malzeme)</button>
          {% endif %}
        </form>
      {% else %}
        <p class="no-issues">Taslak üretilebilecek malzeme kalmadı.</p>
      {% endif %}
    </div>
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)


BULK_APPLY_RESULT_TEMPLATE = ("""
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Toplu Yazma Sonucu · Canias AI Malzeme Kartı Kalite Asistanı</title>
  __STYLE__
</head>
<body>
  <div class="wrap">
""" + HEADER_BLOCK + """

    <div class="card">
      <a class="btn btn-outline" href="{{ url_for('issue_tree', open=back_open) if back_open else url_for('issue_tree') }}" style="margin-bottom:14px; display:inline-flex;"><i class="ti ti-arrow-left"></i> Eksikliklere Dön</a>
      <h2 class="section-heading"><i class="ti ti-database-check"></i> {{ texttype_label }} — {{ langu_label }} Toplu Yazma Sonucu</h2>

      {% if results %}
        <div class="notice" style="background:var(--good-bg); color:var(--good); margin-bottom:14px;">
          ✅ {{ results|length }} malzeme için Oracle'a (IASMATX) başarıyla yazıldı: {{ results|join(', ') }}
        </div>
      {% endif %}
      {% if errors %}
        <div class="notice" style="margin-bottom:14px;">⚠ {{ errors|length }} hata:<br>{{ errors|join('<br>')|safe }}</div>
      {% endif %}
      {% if not results and not errors %}
        <p class="no-issues">Yazılacak bir şey gönderilmedi.</p>
      {% endif %}
    </div>
  </div>
</body>
</html>
""").replace("__STYLE__", BASE_HEAD)


def _generate_one_bulk_draft(
    material_no: str, texttype: str, target_langu: str, langu_label: str
) -> tuple[str, dict | None]:
    """issue_bulk_generate()'in ThreadPoolExecutor worker'ı - TEK bir malzeme
    için taslak üretir (Oracle okuma + AI çağrısı, ikisi de I/O-bound). Döner:
    (material_no, draft_dict) - draft_dict None ise malzeme atlanmış demektir
    (referans metin yok veya AI hata verdi)."""
    try:
        if texttype == "B":
            reference_text = (fetch_material_descriptions(material_no).get("T") or {}).get("stext")
        else:
            descs_by_tt = fetch_material_descriptions_by_texttype(material_no)
            reference_text = (descs_by_tt.get(texttype, {}).get("T") or {}).get("stext")
        if not reference_text:
            return material_no, None
        prompt = quality_prompts.build_single_translation_draft_prompt(
            material_no, reference_text, langu_label
        )
        draft = _clean_single_translation_draft(generate_explanation(prompt))
        code_warnings = check_draft_preserves_codes(reference_text, draft)
        return material_no, {
            "material": material_no, "reference_text": reference_text, "draft": draft,
            "code_warnings": code_warnings,
        }
    except Exception as exc:
        print(f"[uyari] Toplu taslak başarısız (material={material_no}, langu={target_langu}): {exc}")
        return material_no, None


ISSUE_BULK_GENERATE_CAP = 50


@app.route("/eksiklikler/bulk-generate", methods=["POST"])
def issue_bulk_generate():
    """'Hepsi İçin Taslak Oluştur' (kullanıcı isteği: işi kolaylaştırmak) -
    bir eksiklik detayındaki (örn. 'Temel açıklama - İtalyanca eksik') TÜM
    malzemeler için AI taslak üretir ve TEK bir ekranda gösterir. İnsan
    onayı (bkz. proje kuralı - AI hiçbir zaman otonom yazmaz) HALA
    ZORUNLUDUR: burada hiçbir şey Oracle'a yazılmaz, sadece taslak
    gösterilir. Onay/yazma adımı issue_bulk_apply()'dadır - tıpkı tekil
    material_generate_single_translation/material_apply_translation
    akışının aynısı, sadece N malzeme için TEK ekranda.

    DIKKAT (kullanici istegi - arama sonucundaki TUM malzemeler icin taslak
    uretilsin): eskiden form, HER malzeme icin ayrı bir gizli <input> alani
    tasiyordu - binlerce malzeme icin bu ARTIK pratik degil (dev HTML,
    yavaş gönderim). Bunun yerine SADECE category/detail/q (arama metni)
    gonderilir; malzeme listesi burada, issue_detail_view() ile AYNI
    _lookup_issue_detail() + arama mantigiyla SUNUCU tarafinda yeniden
    kurulur - boylece kac malzeme oldugu HTML boyutunu etkilemez.

    GUVENLIK LIMITI: arama cok genis bir kumeyle eslesirse (orn. bos arama,
    106K+ malzeme) TEK istekte hepsi icin AI cagrisi yapmak pratik degil
    (paralel calissa bile saatler surer) - bu yuzden ISSUE_BULK_GENERATE_CAP
    ile sinirlanir, asimi kullaniciya acikca bildirilir.

    PERFORMANS NOTU (canlı Oracle ile test edilirken gözlemlendi): eskiden bu
    döngü SIRALI çalışıyordu - 300 malzemelik bir grupta her biri ayrı bir
    canlı AI çağrısı (1-3 sn) gerektirdiği için tek istek 10+ dakika sürüyor
    ve tek-thread'li Flask geliştirme sunucusunu o süre boyunca TAMAMEN
    tıkıyordu (başka hiçbir istek cevaplanamıyordu). Malzemeler birbirinden
    BAĞIMSIZ olduğu için (quality_analysis.py'deki fetch_extra_signals ile
    AYNI mantık) artık ThreadPoolExecutor ile PARALEL işleniyor."""
    texttype = request.form.get("texttype", "B")
    if texttype not in ALL_TEXTTYPES:
        texttype = "B"
    target_langu = request.form.get("target_langu", "")
    category = request.form.get("category", "")
    detail = request.form.get("detail", "")
    q = (request.form.get("q") or "").strip()
    back_open = request.form.get("open") or ""
    texttype_label = TEXTTYPE_LABELS.get(texttype, texttype)
    langu_label = LANGUAGE_LABELS.get(target_langu, target_langu)

    drafts: list[dict] = []
    skipped: list[str] = []
    error = None
    materials: list[str] = []

    det_node = _lookup_issue_detail(category, detail)
    if det_node is None:
        error = "Bu eksiklik türü bulunamadı (veri değişmiş olabilir)."
    else:
        all_materials = det_node["materials"]
        if q:
            q_lower = q.lower()
            all_materials = [m for m in all_materials if q_lower in m["material"].lower()]
        materials = [m["material"] for m in all_materials[:ISSUE_BULK_GENERATE_CAP]]

    if error:
        pass
    elif not settings.allow_live_ai:
        error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
    elif target_langu not in LANGUAGE_LABELS or target_langu == "T":
        error = "Geçersiz dil."
    else:
        draft_by_material: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(_generate_one_bulk_draft, m, texttype, target_langu, langu_label): m
                for m in materials
            }
            for future in as_completed(futures):
                material_no, draft_entry = future.result()
                if draft_entry is not None:
                    draft_by_material[material_no] = draft_entry
                else:
                    skipped.append(material_no)
        # Orijinal (sayfadaki) sırayı koru - ThreadPoolExecutor tamamlanma
        # sırası istek sırasıyla aynı olmayabilir, kullanıcı deneyimi için
        # tutarlı bir sıralama önemli.
        drafts = [draft_by_material[m] for m in materials if m in draft_by_material]

    return render_template_string(
        BULK_TRANSLATE_TEMPLATE, header_subtitle="Toplu çeviri taslağı - gözden geçirip onaylayın",
        texttype=texttype, target_langu=target_langu, texttype_label=texttype_label, langu_label=langu_label,
        drafts=drafts, skipped=skipped, error=error, allow_write_back=settings.allow_write_back,
        back_open=back_open,
    )


@app.route("/eksiklikler/bulk-apply", methods=["POST"])
def issue_bulk_apply():
    """Toplu çeviri akışının 'checker onayı + write' adımı - kullanıcının
    /bulk-generate ekranında gözden geçirip (gerekirse düzenlediği) TÜM
    taslakları GERÇEKTEN IASMATX'e yazar. İki bağımsız güvenlik kapısı
    (READ_ONLY=false VE ALLOW_WRITE_BACK=true) açık değilse hiçbir şey
    yazılmaz - bkz. app/translation_writeback.py. Her malzeme AYRI bir
    apply_translation() çağrısıdır (tek bir dev SQL değil) - biri
    başarısız olursa diğerleri etkilenmez, hata listede ayrıca gösterilir."""
    texttype = request.form.get("texttype", "B")
    if texttype not in ALL_TEXTTYPES:
        texttype = "B"
    target_langu = request.form.get("target_langu", "")
    back_open = request.form.get("open") or ""
    texttype_label = TEXTTYPE_LABELS.get(texttype, texttype)
    langu_label = LANGUAGE_LABELS.get(target_langu, target_langu)

    results: list[str] = []
    errors: list[str] = []

    if not settings.allow_write_back:
        errors.append("Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı.")
    elif target_langu not in LANGUAGE_LABELS or target_langu == "T":
        errors.append("Geçersiz dil.")
    else:
        for key, value in request.form.items():
            if not key.startswith("stext__"):
                continue
            material_no = key[len("stext__"):]
            stext = (value or "").strip()
            if not stext:
                continue
            try:
                apply_translation(material_no, target_langu, stext, stext, texttype=texttype)
                _update_local_cache_after_write(material_no, target_langu, stext, stext, texttype=texttype)
                results.append(material_no)
            except Exception as exc:
                print(f"[uyari] Toplu yazma başarısız (material={material_no}, langu={target_langu}): {exc}")
                errors.append(f"{material_no}: {exc}")

    return render_template_string(
        BULK_APPLY_RESULT_TEMPLATE, header_subtitle="Toplu yazma sonucu",
        texttype_label=texttype_label, langu_label=langu_label, results=results, errors=errors,
        back_open=back_open,
    )


@app.route("/eksiklikler/detay")
def issue_detail_view():
    """Tek bir eksiklik detayinin (orn. 'Temel açıklama' + 'İtalyanca
    açıklaması eksik') TAM malzeme listesini - arama kutusu + sayfalama
    (50/sayfa) ile - gosterir. Kullanici istegi: eskiden bu liste ana
    /eksiklikler sayfasina GOMULU ve 300 ile SINIRLI idi (106K+ malzemeli
    bir detay icin sadece ilk 300'u goruluyordu, sayfa da cok uzuyordu).
    Artik ana sayfa sadece SAYIYI + bu sayfaya bir link gosterir; malzeme
    listesinin TAMAMI (build_issue_tree() zaten onbellekte tam tutuyor)
    sadece BURADA, sayfa sayfa render edilir."""
    category = request.args.get("category", "")
    detail = request.args.get("detail", "")
    q = (request.args.get("q") or "").strip()
    back_open = request.args.get("open") or ""
    try:
        page = max(1, int(request.args.get("page", "1") or "1"))
    except ValueError:
        page = 1

    det_node = _lookup_issue_detail(category, detail)
    found = det_node is not None
    materials_all: list[dict] = det_node["materials"] if det_node else []
    total_all = len(materials_all)

    if q:
        q_lower = q.lower()
        materials = [m for m in materials_all if q_lower in m["material"].lower()]
    else:
        materials = materials_all

    total = len(materials)
    total_pages = max(1, math.ceil(total / ISSUE_DETAIL_PAGE_SIZE))
    page = min(page, total_pages)
    start = (page - 1) * ISSUE_DETAIL_PAGE_SIZE
    page_materials = materials[start:start + ISSUE_DETAIL_PAGE_SIZE]

    return render_template_string(
        ISSUE_DETAIL_TEMPLATE,
        header_subtitle=f"{category} — {detail}" if found else "Eksiklik bulunamadı",
        category=category, detail=detail, q=q, found=found, back_open=back_open,
        total=total, total_all=total_all, page=page, total_pages=total_pages,
        page_size=ISSUE_DETAIL_PAGE_SIZE, page_materials=page_materials,
        texttype_code=det_node.get("texttype_code") if det_node else None,
        langu_code=det_node.get("langu_code") if det_node else None,
        bulk_translatable=bool(det_node and det_node.get("bulk_translatable")),
        bulk_cap=ISSUE_BULK_GENERATE_CAP,
        allow_live_ai=settings.allow_live_ai,
    )


@app.route("/eksiklikler")
def issue_tree():
    """?open=<kategori> ile gelinirse (bkz. dashboard'daki deficiency-chip
    linkleri) sayfa SADECE o kategoriye FILTRELENIR - digerleri hic
    GORUNMEZ (kullanici karari: 'Tüm Eksiklikleri Gör' zaten hepsini
    gosteriyor, tek bir kategoriye tiklamak AYRI/dar bir gorunum vermeli,
    sadece satirlari acip kapatmak degil). Parametresiz gelinirse (genel
    'Tüm Eksiklikleri Gör' butonu) TAM liste + matris gorunur, hicbir satir
    onceden acilmaz.

    NOT: kategori bir TEXTTYPE ise (orn. 'MRP metni') dil-matrisinde O
    TEXTTYPE'a ait HER dil satirini (Italyanca-MRP, Ispanyolca-MRP,
    Rusca-MRP) icerir - bunlarin HEPSI gosterilir (baska texttype/dil
    YOK), her biri kullanici acana kadar KAPALI baslar."""
    open_category = request.args.get("open")
    open_texttype_code = _TEXTTYPE_LABEL_TO_CODE.get(open_category)
    try:
        categories, total_flagged = build_issue_tree()
        language_groups, other_categories = split_language_matrix(categories)
        error = None
    except Exception as exc:
        print(f"[uyari] Eksiklik ağacı hesaplanamadı: {exc}")
        language_groups, other_categories, total_flagged, error = [], [], 0, "Eksiklik verisi okunamadı."

    show_matrix = not open_category
    if open_texttype_code:
        filtered_groups = []
        for grp in language_groups:
            cell = grp["cells_by_texttype"].get(open_texttype_code)
            if cell:
                filtered_groups.append({
                    "language": grp["language"], "total": cell["count"],
                    "cells": [cell], "cells_by_texttype": {open_texttype_code: cell},
                })
        language_groups = filtered_groups
        other_categories = []
    elif open_category:
        other_categories = [c for c in other_categories if c["category"] == open_category]
        language_groups = []

    return render_template_string(
        ISSUE_TREE_TEMPLATE,
        header_subtitle=(f"Sadece: {open_category}" if open_category else "Tüm tespit edilen eksiklikler (malzeme bazında)"),
        language_groups=language_groups, other_categories=other_categories,
        total_flagged=total_flagged, error=error, open_category=open_category,
        open_texttype_code=open_texttype_code, show_matrix=show_matrix,
        allow_live_ai=settings.allow_live_ai, ALL_TEXTTYPES=ALL_TEXTTYPES, TEXTTYPE_LABELS=TEXTTYPE_LABELS,
    )


@app.route("/", methods=["GET"])
def dashboard():
    ctx = _build_dashboard_context(request.args)
    # DIKKAT (genel saglik taramasinda bulunan gercek hata): hem MATGRP
    # dropdown'u (Genel Bakış sekmesindeki form) hem dogal dilde arama
    # (Arama & Filtre sekmesindeki form) SONUCLARI, panel-arama icindeki
    # AYNI ortak 'Filtre / Sorgu Sonuçları' kutusuna (has_filters/filtered,
    # bkz. _build_dashboard_context) yazilir. active_tab HER ZAMAN "genel"
    # donseydi (eski davranis), bu sonuclar DOGRU HESAPLANMIS OLSA BILE
    # kullaniciya hic gorunmezdi - sekme "Arama & Filtre"ye acilmadigi icin.
    # Bu yuzden: gercekten gosterilecek bir sey varsa (filtre sonucu VEYA
    # dogal dil arama hatasi) sekme "arama" acilir; hicbir filtre/sonuc
    # yoksa (orn. eski bir bookmark'tan bos bir URL'e gelinmesi) "genel"de
    # kalinir - eski tasarim kararinin (kafa karistirici sekme atlamasini
    # onlemek) ozu boylece korunur, ama GERCEK bir sonuc varken gizlenmez.
    active_tab = "arama" if (ctx["nl_error"] or ctx["has_filters"]) else "genel"
    return render_template_string(
        DASHBOARD_TEMPLATE, ai_summary=None, ai_summary_error=None, active_tab=active_tab,
        **_NL_QUERY_DEFAULTS, **_EXTRA_DASHBOARD_DEFAULTS, **ctx
    )


@app.route("/ai-summary", methods=["POST"])
def dashboard_ai_summary():
    """'Otomatik rapor ustune AI ozeti' ozelligi: quality_analysis.py'nin zaten
    ureettigi deterministik ozet raporunu (quality_summary.json) AI'a okutup 3-4
    cumlelik bir yorum katmani ekler. Rapor VERISI degismez, sadece bu sayilar
    AI'a gonderilir - malzeme aciklamalari/skorlari degil, sadece toplam/
    ortalama gibi zaten agregelenmis rakamlar."""
    ctx = _build_dashboard_context(request.args)
    ai_summary = None
    ai_summary_error = None
    lang = request.form.get("lang", "tr")
    if lang not in report_docx.SUPPORTED_REPORT_LANGS:
        lang = "tr"

    if not settings.allow_live_ai:
        # Guvenlik: bkz. material_explain()/nl_search() ayni deseni - form UI'de
        # zaten gizli, route dogrudan cagrilsa bile AI'a hicbir sey
        # gonderilmeden reddedilir.
        ai_summary_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — rapor verisi AI sağlayıcısına gönderilmiyor."
    else:
        summary_data = load_quality_summary()
        if summary_data is None:
            ai_summary_error = (
                "Özet bulunamadı. Önce 'python -m app.quality_analysis' çalıştırılmış olmalı."
            )
        else:
            try:
                prompt = build_dashboard_summary_prompt(summary_data, "tr")
                ai_summary = _generate_long_ai_text(prompt, lang)
            except Exception as exc:
                print(f"[uyari] Dashboard AI ozeti basarisiz: {exc}")
                ai_summary_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    extra_defaults = dict(_EXTRA_DASHBOARD_DEFAULTS)
    extra_defaults["ai_lang"] = lang
    return render_template_string(
        DASHBOARD_TEMPLATE, ai_summary=ai_summary, ai_summary_error=ai_summary_error, active_tab="ai",
        **_NL_QUERY_DEFAULTS, **extra_defaults, **ctx
    )


@app.route("/nl-query", methods=["POST"])
def nl_query_route():
    """Genel dogal dil sorgu asistani: app/nl_query/ altindaki registry/validator/
    translator/executor katmanlarini kullanarak, kullanicinin serbest metin
    sorusunu (mat_quality_scores, IASMATVENDORS, IASMATSTOCK gibi registry'de
    tanimli tablolar uzerinde) calistirir. AI'in urettigi sorgu niyeti HER ZAMAN
    validate() edilir - registry disi bir tablo/kolon istenirse QueryRejected
    firlatir, kullaniciya acikca gosterilir (sessizce baska bir seye duzeltilmez).
    """
    ctx = _build_dashboard_context(request.args)
    query = request.form.get("query", "").strip()
    nl_query_error = None
    nl_query_rows = None
    nl_query_columns = None

    if not settings.allow_live_ai:
        nl_query_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — sorgu metni AI'a gönderilmiyor."
    elif not query:
        nl_query_error = "Lütfen bir soru yazın."
    else:
        try:
            intent = generate_query_intent(query)
            rows = nl_query_execute(intent)
            nl_query_rows = rows
            nl_query_columns = list(intent.columns) if intent.columns else (list(rows[0].keys()) if rows else [])
        except QueryRejected as exc:
            nl_query_error = f"Bu sorgu çalıştırılamadı: {exc}"
        except Exception as exc:
            print(f"[uyari] nl_query basarisiz: {exc}")
            nl_query_error = "AI şu an yoğun görünüyor veya bir hata oluştu, birkaç saniye sonra tekrar deneyin."

    return render_template_string(
        DASHBOARD_TEMPLATE, ai_summary=None, ai_summary_error=None, active_tab="ai",
        nl_query_text=query, nl_query_error=nl_query_error,
        nl_query_rows=nl_query_rows, nl_query_columns=nl_query_columns,
        **_EXTRA_DASHBOARD_DEFAULTS, **ctx,
    )


@app.route("/filtered-ai-summary", methods=["POST"])
def filtered_ai_summary():
    """Dashboard'daki 'Filtre / Sorgu Sonuçları' kartına özel AI özeti: butun
    veri seti icin degil, SADECE mevcut filtreye uyan alt kumeye odaklanir.
    AI Rapor Ozeti (/ai-summary) ile ayni desen (agregelenmis sayilar AI'a
    gonderilir, ham malzeme verisi degil)."""
    ctx = _build_dashboard_context(request.args)
    filters = parse_filters(request.args)
    filtered_ai_summary_text = None
    filtered_ai_summary_error = None
    lang = request.form.get("lang", "tr")
    if lang not in report_docx.SUPPORTED_REPORT_LANGS:
        lang = "tr"

    if not settings.allow_live_ai:
        filtered_ai_summary_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — rapor verisi AI sağlayıcısına gönderilmiyor."
    elif not has_active_filters(filters):
        filtered_ai_summary_error = "Önce bir filtre/sorgu seçin."
    else:
        try:
            rows = fetch_filtered(filters, limit=None)
            issue_counter: Counter = Counter()
            for r in rows:
                for issue in _to_text(r.get("FLAGGED_ISSUES")).split(";"):
                    issue = issue.strip()
                    if issue:
                        issue_counter[issue.split(":")[0].strip()] += 1
            top_issues = "; ".join(f"{i} ({c} malzeme)" for i, c in issue_counter.most_common(5)) or "(sorun yok)"
            avg_overall = round(sum(r.get("OVERALL") or 0 for r in rows) / len(rows), 1) if rows else None
            prompt = quality_prompts.build_filtered_summary_prompt(
                _describe_filters(filters), avg_overall, top_issues, len(rows), "tr"
            )
            filtered_ai_summary_text = _generate_long_ai_text(prompt, lang)
        except Exception as exc:
            print(f"[uyari] Filtrelenmis AI ozeti basarisiz: {exc}")
            filtered_ai_summary_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return render_template_string(
        DASHBOARD_TEMPLATE, ai_summary=None, ai_summary_error=None, active_tab="arama",
        filtered_ai_summary=filtered_ai_summary_text, filtered_ai_summary_error=filtered_ai_summary_error,
        priority_reasons={}, priority_reasons_error=None, ai_lang=lang,
        **_NL_QUERY_DEFAULTS, **ctx,
    )


@app.route("/priority-reasons", methods=["POST"])
def priority_reasons_route():
    """En dusuk skorlu (worst) listeye, salt siralamanin otesinde 'neden bu daha
    acil' gerekcesi ekler - tek bir AI cagrisinda toplu JSON (N ayri cagri degil)."""
    ctx = _build_dashboard_context(request.args)
    priority_reasons: dict = {}
    priority_reasons_error = None
    lang = request.form.get("lang", "tr")
    if lang not in report_docx.SUPPORTED_REPORT_LANGS:
        lang = "tr"

    if not settings.allow_live_ai:
        priority_reasons_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
    else:
        try:
            worst_rows = fetch_extremes("ASC")
            materials = [
                {
                    "material": r["MATERIAL"],
                    "overall": r["OVERALL"],
                    "issues": _to_text(r.get("FLAGGED_ISSUES")) or "(tespit yok)",
                }
                for r in worst_rows
            ]
            # JSON semasi kirilgan oldugu icin ilk gecis HER ZAMAN Turkce uretilir
            # (bkz. build_priority_reasons_prompt docstring'i), KUCUK gruplar
            # halinde: canli testte gozlemlendi ki 10 malzemeyi TEK seferde
            # istemek bazen bos/bozuk JSON'a yol aciyor (kucuk model, buyuk
            # toplu JSON gorevinde tutarsiz). 4'erli gruplar halinde istemek
            # cok daha guvenilir. Hedef dile ceviri gerekiyorsa da TEK bir
            # toplu ceviri cagrisi YAPILMAZ - HER gerekce cumlesi ayri ayri,
            # zaten guvenilir calisan build_translate_prompt ile cevrilir
            # (daha yavas ama kucuk model icin cok daha guvenilir).
            priority_reasons = {}
            chunk_size = 4
            for i in range(0, len(materials), chunk_size):
                chunk = materials[i:i + chunk_size]
                try:
                    prompt = quality_prompts.build_priority_reasons_prompt(chunk)
                    priority_reasons.update(generate_json(prompt))
                except Exception as exc:
                    print(f"[uyari] Oncelik gerekceleri grubu basarisiz (materyaller={[m['material'] for m in chunk]}): {exc}")
            if lang != "tr" and priority_reasons:
                translated: dict = {}
                for material_key, reason_text in priority_reasons.items():
                    try:
                        translated[material_key] = generate_explanation(
                            quality_prompts.build_translate_prompt(reason_text, lang)
                        )
                    except Exception as exc:
                        print(f"[uyari] '{material_key}' gerekcesi cevrilemedi, orijinal kullanildi: {exc}")
                        translated[material_key] = reason_text
                priority_reasons = translated
        except Exception as exc:
            print(f"[uyari] Oncelik gerekceleri basarisiz: {exc}")
            priority_reasons_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return render_template_string(
        DASHBOARD_TEMPLATE, ai_summary=None, ai_summary_error=None, active_tab="genel",
        filtered_ai_summary=None, filtered_ai_summary_error=None,
        priority_reasons=priority_reasons, priority_reasons_error=priority_reasons_error, ai_lang=lang,
        **_NL_QUERY_DEFAULTS, **ctx,
    )


@app.route("/search", methods=["POST"])
def search():
    material = request.form.get("material", "").strip()
    if not material:
        return redirect(url_for("dashboard"))
    return redirect(url_for("material_detail", material_no=material))


def _try_rule_based_nl_filter(query: str) -> dict | None:
    """'Doğal Dilde Ara' kutusundaki sorgu, ÖNCE burada - hiçbir AI çağrısı
    YAPMADAN - sabit kalıplarla ayrıştırılmaya çalışılır. generate_filter()
    (AI) her zaman AYNI 7 sabit anahtara (matgrp/missing_en/missing_tr/
    min_overall/max_overall/duplicate_risk/created_within_days) sahip bir
    JSON üretiyor - yani hedef şema zaten SABIT/KUCUK. Kullanicinin ekrandaki
    3 ornek sorgusu (ve benzer varyasyonlari) gibi TAHMIN EDILEBILIR
    kaliplarda AI'a hic ihtiyac yok - bu, projenin kendi tasarim ilkesiyle
    (Bolum 2: kesin/tekrarlanabilir olan KURAL motoruyla, sadece gercekten
    yorum gerektiren AI ile yapilir) birebir ortusuyor.

    Hicbir kalip eslesmezse (sorgu gercekten serbest metinse) None doner -
    cagiran taraf bu durumda generate_filter() (AI) ile devam eder, boylece
    kapsam daralmaz, sadece SIK kullanilan durumlar hizlanir."""
    q = query.strip().lower()
    if not q:
        return None

    filters: dict = {
        "matgrp": None, "missing_en": False, "missing_tr": False,
        "min_overall": None, "max_overall": None, "duplicate_risk": None,
        "created_within_days": None,
    }
    matched = False

    m = re.search(r"skoru?\s*(\d{1,3})\s*(?:’|')?[’']?\s*(?:n[iı]n|un|nun)?\s*alt[ıi]nda", q)
    if m:
        filters["max_overall"] = int(m.group(1))
        matched = True

    m = re.search(r"skoru?\s*(\d{1,3})\s*(?:’|')?[’']?\s*(?:n[iı]n|un|nun)?\s*(?:[uü]zerinde|[uü]st[uü]nde|[uü]zeri)", q)
    if m:
        filters["min_overall"] = int(m.group(1))
        matched = True

    m = re.search(r"m[uü]kerrer\s+risk\w*\s+y[uü]ksek", q)
    if m:
        filters["duplicate_risk"] = "Yuksek"
        matched = True
    elif re.search(r"m[uü]kerrer\s+risk\w*\s+orta", q):
        filters["duplicate_risk"] = "Orta"
        matched = True

    m = re.search(r"son\s+(\d{1,4})\s+g[uü]nde", q)
    if m:
        filters["created_within_days"] = int(m.group(1))
        matched = True

    if re.search(r"\b(en|i̇ngilizce|ingilizce)\b.{0,20}a[çc][ıi]klamas[ıi].{0,10}(olmayan|eksik|yok)", q) or \
       re.search(r"(olmayan|eksik|yok).{0,10}(en|i̇ngilizce|ingilizce).{0,20}a[çc][ıi]klama", q):
        filters["missing_en"] = True
        matched = True

    if re.search(r"\b(tr|t[uü]rk[çc]e)\b.{0,20}a[çc][ıi]klamas[ıi].{0,10}(olmayan|eksik|yok)", q):
        filters["missing_tr"] = True
        matched = True

    m = re.search(r"\b([a-zçğıöşü]{2,5}\d{2,4})\b\s+malzeme", q)
    if m:
        filters["matgrp"] = m.group(1).upper()
        matched = True

    return filters if matched else None


@app.route("/nl-search", methods=["POST"])
def nl_search():
    query = request.form.get("query", "").strip()
    if not query:
        return redirect(url_for("dashboard"))

    # Once AI'a HIC gitmeden kural-tabanli ayristirma denenir (bkz.
    # _try_rule_based_nl_filter docstring'i) - basarili olursa asagidaki
    # ALLOW_LIVE_AI kontrolu bile atlanir, cunku hicbir sey AI'a gonderilmez.
    filters = _try_rule_based_nl_filter(query)
    if filters is None:
        if not settings.allow_live_ai:
            # Guvenlik: bu route dogrudan cagrilsa bile (UI'de form zaten gizli), sorgu
            # metni AI'a gonderilmeden reddedilir. generate_filter zaten ayni
            # kontrolu kendi icinde de yapar (bkz. live_ai.py) - bu, kullaniciya
            # net bir mesaj gostermek icin erken cikis.
            return redirect(url_for("dashboard", nl_disabled="1"))
        try:
            filters = generate_filter(query)
        except Exception as exc:
            print(f"[uyari] Dogal dil sorgu cozumleme basarisiz: {exc}")
            return redirect(url_for("dashboard", nl_error="1", nl_query=query))
        if filters.get("unsupported"):
            # AI, bu sorgunun sabit filtre semasiyla (matgrp/skor/mukerrer-risk/
            # tarih/EN-TR eksikligi) ifade edilemedigini kendisi bildiriyor - bkz.
            # generate_filter() prompt'undaki KURALLAR. Sessizce bos/yanlis bir
            # filtreye DONUSTURMEK yerine nedenini acikca kullaniciya goster.
            reason = filters.get("reason") or "Bu sorgu mevcut filtrelerle ifade edilemiyor."
            return redirect(url_for("dashboard", nl_error="1", nl_query=query, nl_error_reason=str(reason)))

    args = {"nl_query": query}
    if filters.get("matgrp"):
        args["matgrp"] = filters["matgrp"]
    if filters.get("missing_en"):
        args["missing_en"] = "1"
    if filters.get("missing_tr"):
        args["missing_tr"] = "1"
    if filters.get("min_overall") is not None:
        args["min_overall"] = filters["min_overall"]
    if filters.get("max_overall") is not None:
        args["max_overall"] = filters["max_overall"]
    if filters.get("duplicate_risk") in ("Orta", "Yuksek"):
        args["duplicate_risk"] = filters["duplicate_risk"]
    if filters.get("created_within_days") is not None:
        try:
            args["created_within_days"] = int(filters["created_within_days"])
        except (TypeError, ValueError):
            pass

    return redirect(url_for("dashboard", **args))


def _load_material(material_no: str) -> tuple[dict | None, str | None]:
    try:
        row = fetch_quality_row(material_no)
    except Exception as exc:
        return None, (
            f"MAT_QUALITY_SCORES tablosu okunamadı ({exc}). "
            "Önce 'python -m app.quality_analysis' çalıştırılmış olmalı."
        )
    if row is None:
        return None, f"'{material_no}' numaralı malzeme MAT_QUALITY_SCORES tablosunda bulunamadı."
    return build_result(row), None


# material detay sayfasindaki TUM AI ozelliklerinin (AI ile Acikla + 6 yeni AI
# Kalite Araci) varsayilan (bos) sonuc alanlari - her route sadece kendi
# ilgilendigi alan(lar)i doldurur, geri kalani None kalir. Boylece MATERIAL_
# TEMPLATE her zaman ayni kwargs setiyle render edilir, route'lar arasinda
# kopya/eksik kwargs riski olmaz.
_MATERIAL_AI_DEFAULTS = {
    "ai_explanation": None, "ai_error": None,
    "language_check": None, "language_check_error": None,
    "translation_suggestion": None, "translation_suggestion_error": None,
    "duplicate_check": None, "duplicate_check_error": None,
    "readability_check": None, "readability_check_error": None,
    "classification_check": None, "classification_check_error": None,
    "alternative_suggestion": None, "alternative_suggestion_error": None,
    "spec_consistency_check": None, "spec_consistency_check_error": None,
    "spec_duplicate_check": None, "spec_duplicate_check_error": None,
    "ai_lang": "tr",
    # Maker-checker ceviri onay/yazma akisi (bkz. app/translation_writeback.py):
    # single_translation_* = AI'in ONERDIGI (henuz yazilmamis) taslak.
    # translation_write_* = kullanicinin ONAYLADIKTAN SONRA Oracle'a yazma sonucu.
    "single_translation_draft": None, "single_translation_lang": None, "single_translation_error": None,
    "single_translation_texttype": None, "single_translation_code_warnings": [],
    "translation_write_result": None, "translation_write_error": None,
    # Tedarikci/MRP/barkod/fiyat "Ekle" akisi (bkz. app/field_writeback.py) -
    # AI KARISMAZ, kullanicinin dogrudan girdigi deger yazilir.
    "field_write_result": None, "field_write_error": None,
}


def _load_material_page_data(material_no: str) -> tuple[dict | None, str | None, dict, dict]:
    """Doner: (result, error, descriptions_dict(LANGU->{stext,ltext}), extras_dict).
    Tum material/<no>/* route'lari ayni veri yukleme mantigini paylasir."""
    result, error = _load_material(material_no)
    descriptions: dict = {}
    extras: dict = {}
    if result is not None:
        try:
            descriptions = fetch_material_descriptions(material_no)
        except Exception as exc:
            print(f"[uyari] Aciklamalar okunamadi (material={material_no}): {exc}")
        try:
            extras = fetch_material_extras(material_no)
        except Exception as exc:
            print(f"[uyari] Ek sinyaller okunamadi (material={material_no}): {exc}")
    return result, error, descriptions, extras


def _render_material_page(
    material_no: str, result: dict | None, error: str | None, descriptions: dict, extras: dict, **ai_overrides
):
    ctx = dict(_MATERIAL_AI_DEFAULTS)
    ctx.update(ai_overrides)
    descs_by_texttype: dict = {}
    if result is not None:
        try:
            descs_by_texttype = fetch_material_descriptions_by_texttype(material_no)
        except Exception as exc:
            print(f"[uyari] TEXTTYPE bazli aciklamalar okunamadi (material={material_no}): {exc}")
    return render_template_string(
        MATERIAL_TEMPLATE, material_no=material_no, result=result, error=error,
        header_subtitle="Önceden hesaplanmış malzeme kalite skoru",
        descriptions=build_descriptions_view(descriptions),
        descriptions_by_texttype=build_descriptions_by_texttype_view(descs_by_texttype),
        TEXTTYPE_LABELS=TEXTTYPE_LABELS,
        extras=extras,
        allow_live_ai=settings.allow_live_ai,
        allow_write_back=settings.allow_write_back,
        REPORT_LANGS=REPORT_LANGS,
        LANGUAGE_LABELS=LANGUAGE_LABELS,
        **ctx,
    )


@app.route("/material/<material_no>")
def material_detail(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    lang = request.args.get("lang", "tr")
    if lang not in report_docx.SUPPORTED_REPORT_LANGS:
        lang = "tr"
    return _render_material_page(material_no, result, error, descriptions, extras, ai_lang=lang)


@app.route("/material/<material_no>/export.docx", methods=["GET", "POST"])
def material_export_docx(material_no):
    """Tek malzeme icin kurumsal Word raporu. GET her zaman calisir (AI
    gerektirmez). POST ile with_ai=1 gonderilirse VE ALLOW_LIVE_AI aciksa,
    rapora ayrica "AI Değerlendirmesi" bolumu (AI ile Acikla ile ayni prompt)
    eklenir."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    if result is None:
        return Response(error or f"'{material_no}' bulunamadı.", status=404, mimetype="text/plain")

    ai_lang = _ai_lang_from_form()
    ai_explanation = None
    if request.method == "POST" and request.form.get("with_ai") == "1" and settings.allow_live_ai:
        try:
            prompt = build_explain_prompt(material_no, result, descriptions, "tr")
            ai_explanation = _generate_long_ai_text(prompt, ai_lang)
        except Exception as exc:
            print(f"[uyari] Malzeme raporu AI değerlendirmesi başarısız (material={material_no}): {exc}")

    buffer = report_docx.build_material_report(
        material_no=material_no,
        result=result,
        descriptions_view=build_descriptions_view(descriptions),
        extras=extras,
        generated_at=datetime.now(),
        ai_lang=ai_lang,
        ai_explanation=ai_explanation,
    )
    return Response(
        buffer.read(),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename=malzeme_raporu_{material_no}.docx"},
    )


@app.route("/material/<material_no>/explain", methods=["POST"])
def material_explain(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_explanation = None
    ai_error = None
    lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            # Guvenlik: bkz. nl_search() yorumu - form UI'de zaten gizli, ama route
            # dogrudan cagrilsa bile AI'a hicbir sey gonderilmeden reddedilir.
            ai_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            try:
                prompt = build_explain_prompt(material_no, result, descriptions, "tr")
                ai_explanation = _generate_long_ai_text(prompt, lang)
            except Exception as exc:
                print(f"[uyari] AI aciklama basarisiz (material={material_no}): {exc}")
                ai_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        ai_explanation=ai_explanation, ai_error=ai_error, ai_lang=lang,
    )


@app.route("/material/<material_no>/check-language", methods=["POST"])
def material_check_language(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    language_check = None
    language_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            language_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            try:
                prompt = quality_prompts.build_language_consistency_prompt(material_no, descriptions, ai_lang)
                language_check = _generate_ai_text(prompt, ai_lang)
            except Exception as exc:
                print(f"[uyari] Dil tutarlilik kontrolu basarisiz (material={material_no}): {exc}")
                language_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        language_check=language_check, language_check_error=language_check_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/suggest-translation", methods=["POST"])
def material_suggest_translation(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    translation_suggestion = None
    translation_suggestion_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            translation_suggestion_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            reference_text = (descriptions.get("T") or {}).get("stext")
            missing_langs = [
                lang for lang in LANGUAGE_ORDER
                if lang != "T" and not (descriptions.get(lang) or {}).get("stext")
            ]
            if not reference_text:
                translation_suggestion_error = "Türkçe (referans) açıklama olmadan çeviri taslağı üretilemez."
            elif not missing_langs:
                translation_suggestion_error = "Tüm diller zaten dolu, çeviri taslağına gerek yok."
            else:
                try:
                    prompt = quality_prompts.build_translation_suggestion_prompt(
                        material_no, reference_text, missing_langs, ai_lang
                    )
                    translation_suggestion = generate_explanation(prompt)
                except Exception as exc:
                    print(f"[uyari] Ceviri taslagi basarisiz (material={material_no}): {exc}")
                    translation_suggestion_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        translation_suggestion=translation_suggestion, translation_suggestion_error=translation_suggestion_error,
        ai_lang=ai_lang,
    )


def _clean_single_translation_draft(text: str) -> str:
    """Canli Oracle verisiyle test edilirken gozlemlendi: build_single_translation_draft_prompt
    'SADECE ceviriyi yaz, baska hicbir sey ekleme' diye acikca istese de, AI
    bazen yine de 'Malzeme: 201702007' / 'English description: ...' gibi
    etiket/baslik satirlari ekliyor - bu, checker fark etmeden onaylarsa
    STEXT'e kirli veri yazilmasina yol acar. Bu fonksiyon bilinen etiket
    kaliplarini TEMIZLER (savunma katmani) - ama nihai sorumluluk yine
    checker'in yazmadan once taslagi gozden gecirmesindedir."""
    text = (text or "").strip()
    if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
        text = text[1:-1].strip()
    cleaned_lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # Sadece "Malzeme: 201702007" / "Material: 201702007" gibi kod-etiketi
        # satirlarini oldugu gibi at (gercek icerik tasimazlar).
        if re.match(r"^(malzeme|material)\s*:\s*\S+$", line, re.IGNORECASE):
            continue
        # Satir basindaki kisa "<Etiket>:" onekini kaldir (orn. "English description: ...").
        match = re.match(r"^[\wçğıöşüÇĞİÖŞÜ ]{1,40}:\s*(.+)$", line)
        if match:
            line = match.group(1).strip()
        if line:
            cleaned_lines.append(line)
    return " ".join(cleaned_lines) if cleaned_lines else text


@app.route("/material/<material_no>/generate-single-translation", methods=["POST"])
def material_generate_single_translation(material_no):
    """Maker-checker akisinin 1. adimi ('maker'): eksik olan TEK bir dil icin AI
    taslak uretir. Bu taslak HENUZ HICBIR YERE YAZILMAZ - sadece duzenlenebilir
    bir metin kutusunda gosterilir (bkz. MATERIAL_TEMPLATE), kullanici onaylamadan
    /apply-translation route'u tetiklenmez."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    target_langu = request.form.get("target_langu", "")
    texttype = request.form.get("texttype", "B")
    if texttype not in ALL_TEXTTYPES:
        texttype = "B"
    single_translation_draft = None
    single_translation_lang = None
    single_translation_texttype = None
    single_translation_error = None
    single_translation_code_warnings: list[str] = []

    if result is not None:
        if not settings.allow_live_ai:
            single_translation_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        elif target_langu not in LANGUAGE_LABELS or target_langu == "T":
            single_translation_error = "Geçersiz dil."
        else:
            if texttype == "B":
                reference_text = (descriptions.get("T") or {}).get("stext")
            else:
                descs_by_tt = fetch_material_descriptions_by_texttype(material_no)
                reference_text = (descs_by_tt.get(texttype, {}).get("T") or {}).get("stext")
            if not reference_text:
                single_translation_error = "Türkçe (referans) açıklama olmadan taslak üretilemez."
            else:
                try:
                    prompt = quality_prompts.build_single_translation_draft_prompt(
                        material_no, reference_text, LANGUAGE_LABELS[target_langu]
                    )
                    # NOT: burada _generate_ai_text/_generate_long_ai_text KULLANILMAZ -
                    # ai_lang (AI'in yorum/etiket dili) ile target_langu (Oracle'a
                    # yazilacak malzeme AÇIKLAMA dili) FARKLI kavramlardir. Cikti zaten
                    # target_langu'da isteniyor, ayrica ai_lang'e "cevrilmemeli".
                    single_translation_draft = _clean_single_translation_draft(generate_explanation(prompt))
                    single_translation_lang = target_langu
                    single_translation_texttype = texttype
                    single_translation_code_warnings = check_draft_preserves_codes(
                        reference_text, single_translation_draft
                    )
                except Exception as exc:
                    print(f"[uyari] Tekil ceviri taslagi basarisiz (material={material_no}, langu={target_langu}): {exc}")
                    single_translation_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        single_translation_draft=single_translation_draft,
        single_translation_lang=single_translation_lang,
        single_translation_texttype=single_translation_texttype,
        single_translation_error=single_translation_error,
        single_translation_code_warnings=single_translation_code_warnings,
        ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/apply-translation", methods=["POST"])
def material_apply_translation(material_no):
    """Maker-checker akisinin 2. adimi ('checker onayi + write'): kullanicinin
    ekranda gorup gerekirse duzenledigi metni GERCEKTEN IASMATX'e yazar (bkz.
    app/translation_writeback.py). Iki bagimsiz guvenlik kapisi (READ_ONLY=false
    VE ALLOW_WRITE_BACK=true) acik degilse hicbir sey yazilmaz."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    target_langu = request.form.get("target_langu", "")
    texttype = request.form.get("texttype", "B")
    if texttype not in ALL_TEXTTYPES:
        texttype = "B"
    stext = (request.form.get("stext") or "").strip()
    ltext = (request.form.get("ltext") or "").strip()
    translation_write_result = None
    translation_write_error = None

    if result is not None:
        if target_langu not in LANGUAGE_LABELS or target_langu == "T":
            translation_write_error = "Geçersiz dil."
        elif not stext:
            translation_write_error = "Kısa açıklama (STEXT) boş olamaz."
        elif not settings.allow_write_back:
            translation_write_error = (
                "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı. "
                ".env dosyasında bilerek/onayla açılmalıdır."
            )
        else:
            try:
                outcome = apply_translation(material_no, target_langu, stext, ltext or stext, texttype=texttype)
                translation_write_result = outcome
                _update_local_cache_after_write(material_no, target_langu, stext, ltext or stext, texttype=texttype)
                # Yazma sonrasi sayfayi guncel (artik 'tamamlanmis') veriyle goster.
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] Ceviri yazma basarisiz (material={material_no}, langu={target_langu}): {exc}")
                translation_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        translation_write_result=translation_write_result,
        translation_write_error=translation_write_error,
        ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/add-vendor", methods=["POST"])
def material_add_vendor(material_no):
    """AI KARISMAZ - kullanicinin dogrudan girdigi gercek tedarikci kodunu
    IASMATVENDORS'a yazar (bkz. app/field_writeback.py modul docstring'i)."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    vendor = (request.form.get("vendor") or "").strip()
    priority = (request.form.get("priority") or "").strip() or None
    field_write_result = None
    field_write_error = None

    if result is not None:
        if not vendor:
            field_write_error = "Tedarikçi kodu boş olamaz."
        elif not settings.allow_write_back:
            field_write_error = "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı."
        else:
            try:
                field_write_result = add_vendor(material_no, vendor, priority)
                current_count = (extras.get("vendor_count") or 0) + 1
                _update_extras_cache_after_write(
                    material_no, {"vendor_count": current_count}, ["Tedarikçi (vendor) atanmamış"]
                )
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] Tedarikçi yazma başarısız (material={material_no}): {exc}")
                field_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        field_write_result=field_write_result, field_write_error=field_write_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/add-mrp-params", methods=["POST"])
def material_add_mrp_params(material_no):
    """AI KARISMAZ - kullanicinin dogrudan girdigi lead time/lot buyuklugu
    degerlerini IASMATMRPSTO'ya yazar."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    warehouse = (request.form.get("warehouse") or "").strip()
    meanlead = (request.form.get("meanlead") or "").strip()
    norlot = (request.form.get("norlot") or "").strip()
    minlot = (request.form.get("minlot") or "").strip()
    field_write_result = None
    field_write_error = None

    if result is not None:
        if not (warehouse and meanlead and norlot and minlot):
            field_write_error = "Depo kodu, lead time, normal lot ve min lot alanlarının hepsi doldurulmalı."
        elif not settings.allow_write_back:
            field_write_error = "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı."
        else:
            try:
                field_write_result = add_mrp_params(material_no, warehouse, meanlead, norlot, minlot)
                _update_extras_cache_after_write(
                    material_no, {"has_mrp_params": True},
                    ["MRP parametreleri (lead time/lot büyüklüğü) tanımlı değil"],
                )
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] MRP parametresi yazma başarısız (material={material_no}): {exc}")
                field_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        field_write_result=field_write_result, field_write_error=field_write_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/add-barcode", methods=["POST"])
def material_add_barcode(material_no):
    """AI KARISMAZ - kullanicinin dogrudan girdigi gercek barkodu IASMATCODES'a yazar."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    barcode = (request.form.get("barcode") or "").strip()
    bunit = (request.form.get("bunit") or "").strip()
    field_write_result = None
    field_write_error = None

    if result is not None:
        if not barcode or not bunit:
            field_write_error = "Barkod ve birim alanlarının ikisi de doldurulmalı."
        elif not settings.allow_write_back:
            field_write_error = "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı."
        else:
            try:
                field_write_result = add_barcode(material_no, barcode, bunit)
                _update_extras_cache_after_write(
                    material_no, {"has_barcode": True}, ["Barkod atanmamış"]
                )
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] Barkod yazma başarısız (material={material_no}): {exc}")
                field_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        field_write_result=field_write_result, field_write_error=field_write_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/add-price", methods=["POST"])
def material_add_price(material_no):
    """AI KARISMAZ - kullanicinin dogrudan girdigi fiyat degerini IASMATACCSTDPRICE/
    IASMATVARPRICE'a yazar. Bu, projenin genelinde uygulanan 'fiyat DEGERLERI
    hicbir yerde gosterilmez/okunmaz' kuralinin BILEREK/ACIKCA istenmis bir
    istisnasidir - var olan bir fiyati okuyup gostermek DEGIL, henuz var
    OLMAYAN bir fiyati kullanicinin kendi bildigi degerle yazmaktir."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    price_type = request.form.get("price_type", "std")
    value = (request.form.get("value") or "").strip()
    field_write_result = None
    field_write_error = None

    if result is not None:
        if not value:
            field_write_error = "Fiyat değeri boş olamaz."
        elif not settings.allow_write_back:
            field_write_error = "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı."
        else:
            try:
                field_write_result = add_price(material_no, price_type, value)
                _update_extras_cache_after_write(
                    material_no, {"has_price": True}, ["Standart/değişken fiyat tanımlı değil"]
                )
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] Fiyat yazma başarısız (material={material_no}): {exc}")
                field_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        field_write_result=field_write_result, field_write_error=field_write_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/add-alternate", methods=["POST"])
def material_add_alternate(material_no):
    """Mukerrer risk icin 'eksik alan' yoktur - burada ADAY (alt_material)
    zaten sistemde gercekten var olan bir malzeme numarasidir (bkz.
    app/field_writeback.py add_alternate_material docstring'i). Kullanici
    ekrandaki adaylardan birini onaylar, HAKMATALTER'e resmi kayit olarak
    yazilir."""
    result, error, descriptions, extras = _load_material_page_data(material_no)
    ai_lang = _ai_lang_from_form()
    alt_material = (request.form.get("alt_material") or "").strip()
    altmatcause = (request.form.get("altmatcause") or "").strip() or None
    field_write_result = None
    field_write_error = None

    if result is not None:
        if not alt_material:
            field_write_error = "Aday malzeme numarası boş olamaz."
        elif not settings.allow_write_back:
            field_write_error = "Bu özellik şu an kapalı (ALLOW_WRITE_BACK=false) — Oracle'a yazma devre dışı."
        else:
            try:
                field_write_result = add_alternate_material(material_no, alt_material, altmatcause=altmatcause)
                extras_alternates = list(extras.get("official_alternates") or [])
                extras_alternates.append({"alt_material": alt_material, "text": None})
                _update_extras_cache_after_write(material_no, {"official_alternates": extras_alternates}, [])
                result, error, descriptions, extras = _load_material_page_data(material_no)
            except Exception as exc:
                print(f"[uyari] Resmi alternatif kaydı başarısız (material={material_no}, alt={alt_material}): {exc}")
                field_write_error = f"Yazma başarısız: {exc}"

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        field_write_result=field_write_result, field_write_error=field_write_error, ai_lang=ai_lang,
    )


def _strip_self_from_candidate_list(text: str, material_no: str, ai_lang: str) -> str:
    """Canli testte gozlemlendi: check-duplicates/check-spec-duplicates/
    suggest-alternative promptlari AI'a ACIKCA 'SADECE verilen peer listesinden
    sec' diyor (bkz. quality_prompts.py) ve fetch_matgrp_peers()/fetch_spec_peers()
    zaten INCELENEN malzemeyi peer listesinden CIKARIYOR - buna ragmen AI (Ollama)
    bazen ilk satirdaki (virgullu malzeme listesi) cevaba INCELENEN malzemenin
    KENDI numarasini da ekliyor (orn. 'MÜKERRER ADAYLARI: 201702007,201703007'
    iken 201702007 incelenen malzemenin kendisi). Bu, sadece cikti biciminin
    BILINEN ILK SATIRINDAN (malzeme listesi) kendi numarasini siler - ikinci
    satirdaki (gerekce) serbest metne DOKUNMAZ, cunku orada malzeme numarasindan
    bahsedilmesi (orn. '201702007 ile ayni pozisyonda') gecerli/beklenen bir
    durumdur."""
    lines = text.splitlines()
    if not lines or ":" not in lines[0]:
        return text
    label, _, value = lines[0].partition(":")
    items = [v.strip() for v in value.split(",") if v.strip()]
    filtered = [v for v in items if v != material_no]
    if len(filtered) == len(items):
        return text  # kendi numarasi zaten yoktu
    if filtered:
        new_value = ", ".join(filtered)
    else:
        new_value = quality_prompts._l(ai_lang)["none_word"]
    lines[0] = f"{label}: {new_value}"
    return "\n".join(lines)


@app.route("/material/<material_no>/check-duplicates", methods=["POST"])
def material_check_duplicates(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    duplicate_check = None
    duplicate_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            duplicate_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            own_text = (descriptions.get("T") or {}).get("stext")
            matgrp = fetch_material_matgrp(material_no)
            peers = fetch_matgrp_peers(material_no, matgrp)
            if not own_text:
                duplicate_check_error = "Türkçe (referans) açıklama olmadan karşılaştırma yapılamaz."
            elif not peers:
                duplicate_check_error = "Aynı malzeme grubunda karşılaştırılacak başka malzeme bulunamadı."
            else:
                try:
                    prompt = quality_prompts.build_semantic_duplicate_prompt(material_no, own_text, peers, ai_lang)
                    duplicate_check = _strip_self_from_candidate_list(_generate_ai_text(prompt, ai_lang), material_no, ai_lang)
                except Exception as exc:
                    print(f"[uyari] Semantik mukerrer kontrolu basarisiz (material={material_no}): {exc}")
                    duplicate_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        duplicate_check=duplicate_check, duplicate_check_error=duplicate_check_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/check-readability", methods=["POST"])
def material_check_readability(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    readability_check = None
    readability_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            readability_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            text = (descriptions.get("T") or {}).get("stext")
            if not text:
                readability_check_error = "Değerlendirilecek bir açıklama bulunamadı."
            else:
                try:
                    prompt = quality_prompts.build_readability_prompt(material_no, text, ai_lang)
                    readability_check = _generate_ai_text(prompt, ai_lang)
                except Exception as exc:
                    print(f"[uyari] Okunabilirlik kontrolu basarisiz (material={material_no}): {exc}")
                    readability_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        readability_check=readability_check, readability_check_error=readability_check_error, ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/classify", methods=["POST"])
def material_classify(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    classification_check = None
    classification_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            classification_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            text = (descriptions.get("T") or {}).get("stext")
            matgrp = fetch_material_matgrp(material_no)
            peers = fetch_matgrp_peers(material_no, matgrp)
            if not text:
                classification_check_error = "Değerlendirilecek bir açıklama bulunamadı."
            else:
                try:
                    prompt = quality_prompts.build_classification_prompt(
                        material_no, text, matgrp, [t for _, t in peers], ai_lang
                    )
                    classification_check = _generate_ai_text(prompt, ai_lang)
                except Exception as exc:
                    print(f"[uyari] AI kategori tahmini basarisiz (material={material_no}): {exc}")
                    classification_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        classification_check=classification_check, classification_check_error=classification_check_error,
        ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/check-spec-consistency", methods=["POST"])
def material_check_spec_consistency(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    spec_consistency_check = None
    spec_consistency_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            spec_consistency_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            text = (descriptions.get("T") or {}).get("stext")
            identity = extras.get("tech_spec_identity")
            if not text:
                spec_consistency_check_error = "Değerlendirilecek bir açıklama bulunamadı."
            elif not identity:
                spec_consistency_check_error = "Bu malzeme için teknik spesifikasyon tablosunda kayıt bulunamadı."
            else:
                try:
                    prompt = quality_prompts.build_spec_consistency_prompt(
                        material_no, text, identity["table"], identity["fields"], ai_lang
                    )
                    spec_consistency_check = _generate_ai_text(prompt, ai_lang)
                except Exception as exc:
                    print(f"[uyari] Spesifikasyon tutarlilik kontrolu basarisiz (material={material_no}): {exc}")
                    spec_consistency_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        spec_consistency_check=spec_consistency_check, spec_consistency_check_error=spec_consistency_check_error,
        ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/check-spec-duplicates", methods=["POST"])
def material_check_spec_duplicates(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    spec_duplicate_check = None
    spec_duplicate_check_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            spec_duplicate_check_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            identity = extras.get("tech_spec_identity")
            matgrp = fetch_material_matgrp(material_no)
            if not identity:
                spec_duplicate_check_error = "Bu malzeme için teknik spesifikasyon tablosunda kayıt bulunamadı."
            else:
                peers = fetch_spec_peers(material_no, matgrp, identity["table"])
                if not peers:
                    spec_duplicate_check_error = "Aynı teknik tabloda karşılaştırılacak başka malzeme bulunamadı."
                else:
                    try:
                        prompt = quality_prompts.build_spec_duplicate_prompt(
                            material_no, identity["table"], identity["fields"], peers, ai_lang
                        )
                        spec_duplicate_check = _strip_self_from_candidate_list(_generate_ai_text(prompt, ai_lang), material_no, ai_lang)
                    except Exception as exc:
                        print(f"[uyari] Sayisal spec mukerrer kontrolu basarisiz (material={material_no}): {exc}")
                        spec_duplicate_check_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        spec_duplicate_check=spec_duplicate_check, spec_duplicate_check_error=spec_duplicate_check_error,
        ai_lang=ai_lang,
    )


@app.route("/material/<material_no>/suggest-alternative", methods=["POST"])
def material_suggest_alternative(material_no):
    result, error, descriptions, extras = _load_material_page_data(material_no)
    alternative_suggestion = None
    alternative_suggestion_error = None
    ai_lang = _ai_lang_from_form()

    if result is not None:
        if not settings.allow_live_ai:
            alternative_suggestion_error = "Bu özellik şu an kapalı (ALLOW_LIVE_AI=false) — malzeme verisi AI sağlayıcısına gönderilmiyor."
        else:
            own_text = (descriptions.get("T") or {}).get("stext")
            matgrp = fetch_material_matgrp(material_no)
            peers = fetch_matgrp_peers(material_no, matgrp)
            if not own_text:
                alternative_suggestion_error = "Türkçe (referans) açıklama olmadan öneri üretilemez."
            elif not peers:
                alternative_suggestion_error = "Aynı malzeme grubunda aday malzeme bulunamadı."
            else:
                try:
                    prompt = quality_prompts.build_alternative_suggestion_prompt(material_no, own_text, peers, ai_lang)
                    alternative_suggestion = _strip_self_from_candidate_list(_generate_ai_text(prompt, ai_lang), material_no, ai_lang)
                except Exception as exc:
                    print(f"[uyari] Alternatif oneri basarisiz (material={material_no}): {exc}")
                    alternative_suggestion_error = "AI şu an yoğun görünüyor, birkaç saniye sonra tekrar deneyin."

    return _render_material_page(
        material_no, result, error, descriptions, extras,
        alternative_suggestion=alternative_suggestion, alternative_suggestion_error=alternative_suggestion_error,
        ai_lang=ai_lang,
    )


@app.route("/export.csv", methods=["GET"])
def export_csv():
    filters = parse_filters(request.args)
    try:
        # filtre yoksa fetch_filtered zaten kosulsuz "SELECT * ... ORDER BY overall ASC"
        # calistirir - ayri bir "hepsini getir" yolu tutmaya gerek yok.
        rows = fetch_filtered(filters, limit=None)
    except Exception as exc:
        return Response(f"CSV uretilemedi: {exc}", status=500, mimetype="text/plain")

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for r in rows:
        overall = r.get("OVERALL")
        action = "MANUAL REVIEW" if (overall is not None and overall < MANUAL_REVIEW_THRESHOLD) else "OK"
        writer.writerow([
            r.get("MATERIAL"), r.get("COMPLETENESS"), r.get("TRANSLATION"), r.get("DUPLICATE_RISK"),
            r.get("CLASSIFICATION"), r.get("UNIT_CONSISTENCY"), overall, action,
            _to_text(r.get("FLAGGED_ISSUES")),
        ])

    csv_content = "﻿" + buffer.getvalue()
    return Response(
        csv_content,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=mat_quality_scores.csv"},
    )


@app.route("/export.docx", methods=["GET", "POST"])
def export_docx():
    """Kurumsal Word raporu: GET her zaman calisir (AI gerektirmez, deterministik
    bir yonetici ozeti kullanir - bkz. report_docx.build_deterministic_summary).
    POST ile with_ai=1 gonderilirse VE ALLOW_LIVE_AI aciksa, yonetici ozeti yerine
    yerel Ollama'nin uretttigi bir ozet kullanilir.

    CSV'de oldugu gibi, mevcut dashboard filtresi (matgrp/skor araligi/mukerrer
    risk/tarih) query-string'te varsa rapor SADECE o alt kumeyi kapsar - tum veri
    setini degil. Filtre yoksa (varsayilan) rapor tum malzemeleri kapsar."""
    filters = parse_filters(request.args)
    filtered_mode = has_active_filters(filters)
    scope_description = _describe_filters(filters) if filtered_mode else None
    lang = request.values.get("lang", "tr")
    if lang not in report_docx.SUPPORTED_REPORT_LANGS:
        lang = "tr"

    try:
        if filtered_mode:
            rows = fetch_filtered(filters, limit=None)
            stats = _stats_from_rows(rows)
            rows_by_overall = sorted(rows, key=lambda r: r.get("OVERALL") or 0)
            worst = [build_summary_row(r) for r in rows_by_overall[:20]]
            best = [build_summary_row(r) for r in reversed(rows_by_overall[-20:])]
            issue_types = _issue_type_counts(rows)
            summary = {
                "top_5_issue_types": issue_types,
                "average_scores": _average_scores_from_rows(rows),
                "duplicate_risk_distribution": _dup_distribution_from_rows(rows),
            } if rows else None
            # Zaten tek bir malzeme grubuna filtrelenmisse, "gruba gore dagilim"
            # tablosu tek satirlik/gereksiz bilgi olur - o durumda atlanir.
            matgrp_breakdown = [] if filters["matgrp"] else _matgrp_breakdown_from_rows(rows)
        else:
            stats = fetch_dashboard_stats()
            summary = load_quality_summary()
            worst = [build_summary_row(r) for r in fetch_extremes("ASC", limit=20)]
            best = [build_summary_row(r) for r in fetch_extremes("DESC", limit=20)]
            matgrp_breakdown = fetch_matgrp_breakdown()
        # Portfoy icgorusu (Gorev 27) - malzeme/filtre bazli degil, tum HAK*
        # tablolarina bakan sirket capinda bir istatistik oldugu icin filtre
        # modundan BAGIMSIZ olarak ayni sekilde dahil edilir.
        portfolio_insights = load_portfolio_insights()
    except Exception as exc:
        return Response(f"Rapor üretilemedi: {exc}", status=500, mimetype="text/plain")

    want_ai = request.method == "POST" and request.form.get("with_ai") == "1"
    executive_summary_is_ai = False
    executive_summary_text = report_docx.build_deterministic_summary(stats, summary, scope_description, lang)

    if want_ai:
        if not settings.allow_live_ai:
            print("[uyari] Word raporu: with_ai istendi ama ALLOW_LIVE_AI=false, deterministik ozete dusuldu.")
        elif lang != "tr":
            # AI ozeti prompt'lari (quality_prompts.py) sadece Turkce - baska bir
            # dil secilmisse AI ozetiyle karisik dilli bir rapor uretmek yerine,
            # coklu dil destegi olan deterministik ozete sessizce dusulur.
            print(f"[uyari] Word raporu: with_ai istendi ama lang={lang} icin AI ozeti desteklenmiyor, deterministik ozete dusuldu.")
        else:
            try:
                if filtered_mode:
                    top_issues_text = "; ".join(
                        f"{i['issue']} ({i['count']} malzeme)" for i in (summary or {}).get("top_5_issue_types", [])
                    ) or "(sorun yok)"
                    avg_overall = stats.get("avg_overall")
                    prompt = quality_prompts.build_filtered_summary_prompt(
                        scope_description, avg_overall if avg_overall != "—" else None,
                        top_issues_text, stats.get("total") or 0,
                    )
                    executive_summary_text = generate_explanation(prompt)
                    executive_summary_is_ai = True
                elif summary:
                    prompt = build_dashboard_summary_prompt(summary)
                    executive_summary_text = generate_explanation(prompt)
                    executive_summary_is_ai = True
                else:
                    print("[uyari] Word raporu: quality_summary.json bulunamadi, deterministik ozete dusuldu.")
            except Exception as exc:
                print(f"[uyari] Word raporu AI özeti başarısız, deterministik özete düşüldü: {exc}")

    buffer = report_docx.build_quality_report(
        generated_at=datetime.now(),
        stats=stats,
        summary=summary,
        worst=worst,
        matgrp_breakdown=matgrp_breakdown,
        executive_summary_text=executive_summary_text,
        executive_summary_is_ai=executive_summary_is_ai,
        scope_description=scope_description,
        lang=lang,
        best=best,
        portfolio_insights=portfolio_insights,
    )
    lang_suffix = "" if lang == "tr" else f"_{lang}"
    filename = f"malzeme_kalite_raporu_{filters['matgrp']}{lang_suffix}.docx" if filters["matgrp"] else (
        f"malzeme_kalite_raporu_filtreli{lang_suffix}.docx" if filtered_mode else f"malzeme_kalite_raporu{lang_suffix}.docx"
    )
    return Response(
        buffer.read(),
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


if __name__ == "__main__":
    # threaded=True: bulk-generate gibi uzun suren (10lu/100lu AI cagrisi
    # gerektiren) istekler artik kendi icinde paralel calissa da TEK bir HTTP
    # istegi olarak sunucuyu bir sure mesgul eder - threaded=True olmadan
    # Flask'in gelistirme sunucusu tek seferde SADECE 1 istegi isler, yani bu
    # sure boyunca kullanici baska hicbir sayfayi (orn. ayni tarayicida farkli
    # bir tab'da) acamaz. threaded=True ile bu tip uzun istekler diger
    # isteklerin cevaplanmasini ENGELLEMEZ (gercek Oracle ile canli testte
    # gozlemlendi - bkz. proje notlari).
    app.run(debug=True, threaded=True)
