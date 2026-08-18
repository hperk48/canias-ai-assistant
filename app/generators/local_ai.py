"""Yerel/self-hosted Ollama modeliyle raw-call katmani.

GUVENLIK/GIZLILIK: prompt ve yanit hicbir zaman internete/ucuncu taraf bir
sunucuya CIKMAZ - sadece bu makinedeki (veya sirket agindaki) Ollama surecine,
localhost/iç ag uzerinden gider. Bu proje bulut AI saglayicisi kullanmaz;
app/generators/live_ai.py (canli AI ozellikleri) ve app/generators/mock_rules.py
(mock veri kural uretimi) TEK AI katmani olarak bu fonksiyonu kullanir.
"""

import json
import urllib.error
import urllib.request

from app.config import settings


def call_ollama_raw(prompt: str, json_mode: bool) -> str:
    """Ollama'nin /api/generate endpoint'ine tek bir (stream'siz) istek atar.
    Ollama calismiyorsa veya model indirilmemisse aciklayici bir RuntimeError
    firlatir - caller (webapp.py) bunu diger saglayici hatalari gibi yakalayip
    kullaniciya gosterebilir."""
    url = f"{settings.ollama_host.rstrip('/')}/api/generate"
    payload: dict = {
        "model": settings.ollama_model,
        "prompt": prompt,
        "stream": False,
    }
    if json_mode:
        payload["format"] = "json"

    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        # Ilk cagri modeli bellege yukler (soguk baslangic, birkac dakika surebilir);
        # sonraki cagrilar model bellekte kaldigi surece cok daha hizlidir (bkz.
        # test: soguk >120s, sicak ~14s). Bu yuzden Gemini'nin retry+timeout'undan
        # (birkac saniye) cok daha uzun bir tek-seferlik zaman asimi kullanilir.
        with urllib.request.urlopen(request, timeout=300) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise RuntimeError(
            f"Yerel Ollama sunucusuna ulaşılamadı ({settings.ollama_host}). "
            "Ollama çalışıyor mu? ('ollama serve') Model indirilmiş mi? "
            f"('ollama pull {settings.ollama_model}') Hata: {exc}"
        ) from exc

    text = (body.get("response") or "").strip()
    if not text:
        raise RuntimeError(f"Ollama ({settings.ollama_model}) boş yanıt döndü.")
    return text
