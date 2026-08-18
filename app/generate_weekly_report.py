"""Periyodik (haftalık) rapor üretimi - taze veri + tarihli Word raporu.

Sırasıyla:
  1) `python -m app.quality_analysis` çalıştırır (VPN üzerinden Oracle'dan taze
     veri çeker, yerel SQLite'ı yeniden üretir).
  2) O anki yerel veriden DETERMİNİSTİK (AI'sız - hiçbir zaman internete/Ollama'ya
     bağımlı olmasın diye, zamanlanmış/insansız çalışmada güvenilir olsun diye
     bilinçli tercih) bir Word raporu üretip app/reports/haftalik/ altına
     tarihli bir dosya olarak kaydeder.

ÖNEMLİ KISIT: quality_analysis.py Oracle'a VPN üzerinden bağlanır. Bu script
zamanlanmış (örn. Windows Görev Zamanlayıcısı ile) çalıştırılırsa VE o an VPN
bağlı DEĞİLSE, 1. adım başarısız olur ve script HİÇBİR RAPOR ÜRETMEDEN durur -
eski/yanlış veriyle sessizce devam ETMEZ. VPN bağlantısını otomatik kurmak bu
scriptin kapsamı dışındadır (insan müdahalesi gerektirir).

Manuel çalıştırma:
    .venv\\Scripts\\python.exe -m app.generate_weekly_report        # tüm malzemeler
    .venv\\Scripts\\python.exe -m app.generate_weekly_report 200    # ilk 200 (hızlı test)

Windows Görev Zamanlayıcısı ile haftalık otomatik çalıştırmak için (Pazartesi
08:00, VPN'in o saatte bağlı olması gerektiğini unutmayın):
    schtasks /create /tn "CaniasKaliteRaporu" ^
        /tr "\"C:\\Users\\haticeperk\\canias-ai-assistant\\.venv\\Scripts\\python.exe\" -m app.generate_weekly_report" ^
        /sc weekly /d MON /st 08:00 ^
        /ru "%USERNAME%"
"""

import subprocess
import sys
from datetime import datetime
from pathlib import Path

from app.generators import report_docx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEEKLY_REPORTS_DIR = Path(__file__).resolve().parent / "reports" / "haftalik"


def main() -> None:
    limit_args = [sys.argv[1]] if len(sys.argv) > 1 else []

    print("1/2 Güncel veri Oracle'dan çekiliyor (python -m app.quality_analysis)...")
    result = subprocess.run(
        [sys.executable, "-m", "app.quality_analysis", *limit_args],
        cwd=PROJECT_ROOT,
    )
    if result.returncode != 0:
        print(
            "\nHATA: quality_analysis.py başarısız oldu (muhtemelen VPN bağlı değil "
            "veya Oracle'a ulaşılamadı). Rapor ÜRETİLMEDİ - eski veriyle yanıltıcı "
            "bir rapor oluşturulmadı."
        )
        sys.exit(1)

    print("\n2/2 Word raporu üretiliyor (deterministik, AI kullanılmadan)...")
    # Gec import: quality_analysis.py Oracle'a bagliyken app.webapp'i (Flask
    # app'i) import etmek gereksiz - sadece bu adimda, veri hazir oldugunda
    # ice aktarilir.
    from app.webapp import (
        build_summary_row,
        fetch_dashboard_stats,
        fetch_extremes,
        fetch_matgrp_breakdown,
        load_quality_summary,
    )

    stats = fetch_dashboard_stats()
    summary = load_quality_summary()
    worst = [build_summary_row(r) for r in fetch_extremes("ASC", limit=20)]
    matgrp_breakdown = fetch_matgrp_breakdown()
    executive_summary = report_docx.build_deterministic_summary(stats, summary)

    buffer = report_docx.build_quality_report(
        generated_at=datetime.now(),
        stats=stats,
        summary=summary,
        worst=worst,
        matgrp_breakdown=matgrp_breakdown,
        executive_summary_text=executive_summary,
        executive_summary_is_ai=False,
    )

    WEEKLY_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    filename = WEEKLY_REPORTS_DIR / f"malzeme_kalite_raporu_{datetime.now():%Y-%m-%d}.docx"
    filename.write_bytes(buffer.read())
    print(f"\nRapor kaydedildi: {filename}")


if __name__ == "__main__":
    main()
