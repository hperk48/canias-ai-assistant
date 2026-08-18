"""Toplu semantik dil tutarlılığı taraması.

Malzeme detay sayfasındaki "Dil Tutarlılığını Kontrol Et" AI aracının,
mevcut örneklemdeki (quality_analysis.py'nin işlediği tüm malzemeler)
TAMAMI için tek seferde/toplu çalıştırılmış hali - tek tek tıklamak yerine
projenin çıkış senaryosunu (TR/EN anlam uyuşmazlığı) sistematik olarak tarar.

MİMARİ NOT: quality_analysis.py'nin kendisi hiçbir AI çağrısı YAPMAZ (bkz. o
dosyanın docstring'i) - bu kuralı korumak için bu script BİLİNÇLİ OLARAK AYRI
tutulur. Sadece zaten hesaplanmış yerel SQLite dosyasını (mat_quality_scores.db)
okur, sonucu extras_json içine "language_consistency" anahtarı olarak yazar.
quality_analysis.py tekrar çalıştırılırsa (ensure_local_store DROP TABLE
yaptığı için) bu tarama sonuçları silinir - bu bilinçlidir: tarama, skorların
kaynağı değil, üstüne eklenen isteğe bağlı bir katmandır; skorlar yeniden
hesaplandığında tarama da yeniden çalıştırılmalıdır.

GÜVENLİK: ALLOW_LIVE_AI=false ise script hiçbir çağrı yapmadan çıkar (aynı
merkezi kapı, bkz. app/generators/live_ai.py) - gerçek malzeme açıklamaları
sadece bilerek/onayla yerel Ollama modeline gönderilir, hiçbir zaman internete
çıkmaz.

Çalıştırma:
    .venv\\Scripts\\python.exe -m app.ai_language_scan          # sadece taranmamışlar
    .venv\\Scripts\\python.exe -m app.ai_language_scan --force  # zaten taranmışları da tekrar tara
"""

import json
import sqlite3
import sys
from pathlib import Path

from app.config import settings
from app.generators import quality_prompts
from app.generators.live_ai import generate_explanation

QUALITY_DB_PATH = Path(__file__).resolve().parent / "reports" / "mat_quality_scores.db"


def _connection() -> sqlite3.Connection:
    conn = sqlite3.connect(QUALITY_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _fetch_candidates(conn: sqlite3.Connection) -> list[tuple[str, dict, str | None]]:
    """En az 2 dilde (STEXT dolu) açıklaması olan malzemeleri döner - tek dilde
    karşılaştırma yapılamayacağı için taramaya dahil edilmez."""
    rows = conn.execute("SELECT material, descriptions_json, extras_json FROM mat_quality_scores").fetchall()
    candidates = []
    for r in rows:
        try:
            descs = json.loads(r["descriptions_json"]) if r["descriptions_json"] else {}
        except (TypeError, ValueError):
            descs = {}
        populated = [lang for lang, entry in descs.items() if entry and entry.get("stext")]
        if len(populated) < 2:
            continue
        candidates.append((r["material"], descs, r["extras_json"]))
    return candidates


def _parse_result(text: str) -> dict:
    """AI'in DURUM/GEREKÇE formatlı yanıtından basit bir sözlük çıkarır -
    formata tam uymazsa (kucuk model her zaman birebir uymayabilir) ham metni
    GEREKÇE olarak, DURUM'u BILINMIYOR olarak saklar - sessizce atmaz."""
    upper = text.upper()
    if "TUTARSIZ" in upper:
        status = "TUTARSIZ"
    elif "TUTARLI" in upper:
        status = "TUTARLI"
    elif "DEĞERLENDİRİLEMEDİ" in upper or "DEGERLENDIRILEMEDI" in upper:
        status = "DEĞERLENDİRİLEMEDİ"
    else:
        status = "BİLİNMİYOR"
    return {"status": status, "reason": text.strip()}


def main() -> None:
    if not settings.allow_live_ai:
        print(
            "HATA: ALLOW_LIVE_AI=false. Bu script gerçek malzeme açıklamalarını yerel "
            "Ollama modeline gönderir; .env dosyasında bilerek/onayla ALLOW_LIVE_AI=true "
            "yapılmadan çalışmaz."
        )
        sys.exit(1)

    force = "--force" in sys.argv

    conn = _connection()
    candidates = _fetch_candidates(conn)
    print(f"{len(candidates)} malzeme, en az 2 dilde açıklaması olduğu için taranacak.\n")

    scanned = 0
    skipped = 0
    failed = 0
    tutarsiz_count = 0

    for material, descs, extras_raw in candidates:
        try:
            extras = json.loads(extras_raw) if extras_raw else {}
        except (TypeError, ValueError):
            extras = {}

        if not force and "language_consistency" in extras:
            skipped += 1
            continue

        prompt = quality_prompts.build_language_consistency_prompt(material, descs)
        try:
            text = generate_explanation(prompt)
        except Exception as exc:
            print(f"  [uyarı] {material}: başarısız - {exc}")
            failed += 1
            continue

        result = _parse_result(text)
        extras["language_consistency"] = result
        conn.execute(
            "UPDATE mat_quality_scores SET extras_json = ? WHERE material = ?",
            (json.dumps(extras, ensure_ascii=False, default=str), material),
        )
        conn.commit()
        scanned += 1
        if result["status"] == "TUTARSIZ":
            tutarsiz_count += 1
        print(f"  {material}: {result['status']}")

    conn.close()
    print(
        f"\nBitti. {scanned} malzeme tarandı, {skipped} zaten taranmış olduğu için "
        f"atlandı, {failed} başarısız oldu."
    )
    if tutarsiz_count:
        print(f"[UYARI] {tutarsiz_count} malzemede dil tutarsızlığı tespit edildi - dashboard'dan gözden geçirin.")


if __name__ == "__main__":
    main()
