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
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, redirect, render_template_string, request, url_for

from app.config import settings
from app.generators import quality_prompts, report_docx
from app.generators.live_ai import generate_explanation, generate_filter, generate_json
from app.nl_query import QueryRejected, execute as nl_query_execute, generate_query_intent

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
FILTER_RESULT_LIMIT = 50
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

.kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin-bottom: 18px; }
.kpi-card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; box-shadow: var(--shadow); padding: 18px; display: flex; align-items: center; gap: 14px; transition: box-shadow 0.2s ease, transform 0.2s ease; }
.kpi-card:hover { box-shadow: 0 4px 16px rgba(22,32,44,0.1); transform: translateY(-2px); }
.kpi-icon { width: 32px; height: 32px; border-radius: 8px; display: flex; align-items: center; justify-content: center; font-size: 1rem; flex-shrink: 0; }
.kpi-icon.red { background: var(--bad-bg); color: var(--bad); }
.kpi-icon.amber { background: var(--warn-bg); color: var(--warn); }
.kpi-icon.purple { background: var(--accent-tint); color: var(--accent); }
.kpi-value { font-size: 1.55rem; font-weight: 800; line-height: 1; font-variant-numeric: tabular-nums; }
.kpi-label { font-size: 0.76rem; color: var(--muted); margin-top: 4px; }

.section-heading { font-size: 1.02rem; font-weight: 700; margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
.section-heading.bad-heading { color: var(--bad); }
.section-heading.good-heading { color: var(--good); }
.section-sub { color: var(--muted); font-size: 0.84rem; margin: 0 0 16px; }
.section-title { font-size: 0.74rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin: 16px 0 8px; }

.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
@media (max-width: 760px) { .two-col { grid-template-columns: 1fr; } }

.row-list a.row-card { display: flex; }
.row-card {
  align-items: center; gap: 14px; background: var(--surface); border: 1px solid var(--border);
  border-radius: 10px; padding: 12px 14px;
  margin-bottom: 8px; transition: box-shadow 0.15s, transform 0.15s, border-color 0.15s;
}
.row-card:hover { box-shadow: var(--shadow); transform: translateY(-1px); border-color: var(--brand); text-decoration: none; }
.row-score { width: 34px; height: 34px; border-radius: 8px; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 0.76rem; flex-shrink: 0; font-variant-numeric: tabular-nums; }
.row-main { flex: 1; min-width: 0; }
.row-material { font-weight: 600; color: var(--ink); font-variant-numeric: tabular-nums; }
.row-desc { font-size: 0.8rem; color: var(--faint); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.row-chevron { color: var(--faint); font-size: 1.1rem; flex-shrink: 0; }

.filter-row { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.filter-row i { color: var(--faint); font-size: 1.1rem; }
.filter-row select { padding: 10px 12px; border: 1.5px solid var(--border); border-radius: 8px; background: var(--surface); font-size: 0.9rem; }
.filter-row .filter-label { color: var(--muted); font-size: 0.88rem; }

.table-scroll { overflow-x: auto; }
table.data-table { width: 100%; border-collapse: collapse; margin-top: 16px; }
table.data-table th, table.data-table td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 0.9rem; }
table.data-table th { color: var(--muted); font-weight: 700; text-transform: uppercase; font-size: 0.7rem; letter-spacing: 0.04em; }
table.data-table td { font-variant-numeric: tabular-nums; }
table.data-table tr:hover td { background: var(--surface-alt); }
.table-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 10px; margin-top: 12px; margin-bottom: 18px; }
.lang-report-form { display: inline-flex; gap: 0; }
.lang-select {
  height: 42px; padding: 0 10px; border: 1.5px solid var(--border); border-right: none;
  border-radius: 10px 0 0 10px; background: var(--surface-alt); color: var(--ink);
  font-size: 0.85rem; font-family: inherit; cursor: pointer;
}
.lang-report-form .btn { border-radius: 0 10px 10px 0; }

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
    </div>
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
      <div class="card">
        <div class="kpi-grid">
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

      <div class="two-col">
        <div class="card">
          <h2 class="section-heading bad-heading"><i class="ti ti-alert-triangle"></i> İncelenmesi Gereken Malzemeler</h2>
          <p class="section-sub">En düşük Overall skorlu {{ worst|length }} malzeme</p>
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
        </div>

        <div class="card">
          <h2 class="section-heading good-heading"><i class="ti ti-circle-check"></i> Temiz Malzemeler</h2>
          <p class="section-sub">En yüksek Overall skorlu {{ best|length }} malzeme</p>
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
        </div>
      </div>

      <div class="card">
        <h2 class="section-heading"><i class="ti ti-filter"></i> Malzeme Grubuna Göre Listele</h2>
        <form class="filter-row" method="get" action="{{ url_for('dashboard') }}">
          <span class="filter-label">Malzeme grubu</span>
          <select name="matgrp">
            <option value="">-- seçin --</option>
            {% for g in matgrp_options %}
              <option value="{{ g }}" {{ "selected" if g == matgrp_selected else "" }}>{{ g }}</option>
            {% endfor %}
          </select>
          <button type="submit" class="btn btn-dark">Filtrele</button>
        </form>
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
        {% if allow_live_ai %}
          <form class="nl-form" method="post" action="{{ url_for('nl_query_route') }}">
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
          <form class="nl-form" method="post" action="{{ url_for('nl_search') }}">
            <input type="text" name="query" placeholder="örn. &quot;EN açıklaması olmayan UR01 malzemeleri göster&quot;" value="{{ nl_query or '' }}">
            <button type="submit" class="btn btn-outline"><i class="ti ti-message-chatbot"></i> Ara</button>
          </form>
          <p class="hint">Örnek: "skoru 60 altında olan malzemeler", "mükerrer riski yüksek malzemeler", "son 30 günde açılan malzemeler"</p>
        {% else %}
          <p class="hint">🔒 Doğal dilde arama şu an kapalı (ALLOW_LIVE_AI=false) — arama sorgusu AI sağlayıcısına gönderilmiyor.</p>
        {% endif %}
        {% if nl_error %}
          <div class="notice" style="margin-top:14px;">⚠ Sorgu anlaşılamadı, lütfen farklı ifade edin. ("{{ nl_query }}")</div>
        {% endif %}
        {% if nl_disabled %}
          <div class="notice" style="margin-top:14px;">🔒 Doğal dilde arama şu an kapalı (ALLOW_LIVE_AI=false).</div>
        {% endif %}
      </div>

      {% if has_filters %}
        <div class="card">
          <h2 class="section-heading"><i class="ti ti-filter"></i> Filtre / Sorgu Sonuçları</h2>
          <p class="section-sub">
            {% if nl_query %}"{{ nl_query }}" için {% endif %}{{ filtered|length }} sonuç (en fazla {{ filter_limit }} gösterilir)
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
              {% endif %}
            </div>
          {% endfor %}
        </div>

        <p class="section-title">Tespitler</p>
        {% if result.issues %}
          <ul class="issues">
            {% for issue in result.issues %}
              <li><span class="icon">⚠️</span><span>{{ issue }}</span></li>
            {% endfor %}
          </ul>
        {% else %}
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
    conn = sqlite3.connect(QUALITY_DB_PATH)
    conn.row_factory = sqlite3.Row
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
    gelmez - bu yuzden dogrudan sorguya gomulmesi guvenlidir."""
    direction = "ASC" if order == "ASC" else "DESC"
    with _local_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM mat_quality_scores ORDER BY overall {direction} LIMIT ?",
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


def fetch_filtered(filters: dict, limit: int | None = FILTER_RESULT_LIMIT) -> list[dict]:
    """MATGRP ve CREATEDAT quality_analysis.py tarafindan skor hesaplanirken zaten
    yerel dosyaya (matgrp, created_at kolonlari) kaydedildigi icin, filtreleme de
    (matgrp dahil) hicbir zaman Oracle'a gitmez - tamamen yerel SQLite sorgusu."""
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
    limit_clause = "LIMIT ?" if limit else ""
    query_params = list(params)
    if limit:
        query_params.append(limit)

    query = f"SELECT * FROM mat_quality_scores {where} ORDER BY overall ASC {limit_clause}"
    with _local_connection() as conn:
        rows = conn.execute(query, query_params).fetchall()
    return [_row_to_quality_dict(r) for r in rows]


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
    total = stats.get("total") or 0
    last = stats.get("last_analyzed")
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
    stats = {
        "total": 0, "avg_overall": "—", "avg_color": CLASS_HEX["neutral"],
        "gauge_dasharray": _gauge_dasharray(None), "last_analyzed": None,
        "review_count": 0, "translation_mismatch_count": 0, "duplicate_risk_count": 0,
    }

    filters = parse_filters(args)
    nl_query = args.get("nl_query")
    nl_error = args.get("nl_error") == "1"
    nl_disabled = args.get("nl_disabled") == "1"

    try:
        stats = fetch_dashboard_stats()
        worst = [build_summary_row(r) for r in fetch_extremes("ASC")]
        best = [build_summary_row(r) for r in fetch_extremes("DESC")]
        matgrp_options = fetch_matgrp_options()
        if has_active_filters(filters):
            filtered = [build_summary_row(r) for r in fetch_filtered(filters)]
    except Exception as exc:
        error = (
            f"Veriler okunamadı ({exc}). Önce 'python -m app.quality_analysis' "
            "çalıştırılmış olmalı."
        )

    return {
        "error": error,
        "stats": stats,
        "header_subtitle": _header_subtitle(stats),
        "worst": worst,
        "best": best,
        "matgrp_options": matgrp_options,
        "matgrp_selected": filters["matgrp"],
        "has_filters": has_active_filters(filters),
        "filtered": filtered,
        "filter_limit": FILTER_RESULT_LIMIT,
        "filter_args": filters_to_url_args(filters),
        "nl_query": nl_query,
        "nl_error": nl_error,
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


@app.route("/", methods=["GET"])
def dashboard():
    ctx = _build_dashboard_context(request.args)
    # Kullanicinin az once yaptigi eylemle ilgili sekmeyi acik getir (orn. bir
    # filtre/dogal dil arama sonucundan geldiyse "Arama & Filtre" sekmesi).
    active_tab = "arama" if (ctx["has_filters"] or ctx["nl_error"] or ctx["nl_disabled"]) else "genel"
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


@app.route("/nl-search", methods=["POST"])
def nl_search():
    query = request.form.get("query", "").strip()
    if not query:
        return redirect(url_for("dashboard"))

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
    return render_template_string(
        MATERIAL_TEMPLATE, material_no=material_no, result=result, error=error,
        header_subtitle="Önceden hesaplanmış malzeme kalite skoru",
        descriptions=build_descriptions_view(descriptions),
        extras=extras,
        allow_live_ai=settings.allow_live_ai,
        REPORT_LANGS=REPORT_LANGS,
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
                    duplicate_check = _generate_ai_text(prompt, ai_lang)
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
                        spec_duplicate_check = _generate_ai_text(prompt, ai_lang)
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
                    alternative_suggestion = _generate_ai_text(prompt, ai_lang)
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
    app.run(debug=True)
