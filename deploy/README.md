# Üretim Dağıtımı (Linux Sunucu)

Geliştirme Windows'ta yapılıyor, uygulama Linux sunucuda yayına alınacak.
Bu klasördeki dosyalar, IT'nin sunucuyu kurarken kullanacağı şablonlardır.

## 1) Kod ve bağımlılıklar

```bash
git clone https://github.com/hperk48/canias-ai-assistant.git /opt/canias-ai-assistant
cd /opt/canias-ai-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`requirements.txt`'teki `gunicorn`, sadece Linux'ta kurulur (Windows geliştirme
ortamını etkilemez) — bu yüzden aynı `requirements.txt` iki ortamda da kullanılabilir.

## 2) `.env` dosyası

Gerçek Oracle bilgileri ve güvenlik bayraklarıyla `/opt/canias-ai-assistant/.env`
oluşturulmalı (`.env.example`'ı temel alın). **Özellikle:**

- `READ_ONLY=true` — ilk yayına almada mutlaka açık kalmalı.
- `ALLOW_LIVE_AI=false`, `ALLOW_WRITE_BACK=false` — yol haritasındaki Aşama 5'e
  kadar kapalı kalmalı (bkz. proje yol haritası).
- `OLLAMA_HOST` — Ollama'nın çalıştığı adres (aynı sunucuda veya erişilebilir
  bir iç ağ noktasında olmalı).

## 3) systemd servisi

```bash
sudo cp deploy/canias-ai-assistant.service /etc/systemd/system/
sudo nano /etc/systemd/system/canias-ai-assistant.service   # User/WorkingDirectory'yi kontrol et
sudo systemctl daemon-reload
sudo systemctl enable --now canias-ai-assistant
sudo systemctl status canias-ai-assistant
```

Servis `127.0.0.1:5000`'de dinler (dışarıya doğrudan açık değil) — önüne bir
ters proxy (nginx/Apache) koyup gerçek erişimi (Aşama 2 — Erişim Kontrolü)
oradan yönetmek önerilir.

## 4) Zamanlanmış analiz (Aşama 4)

Gece otomatik çalıştırma için crontab örneği:

```cron
0 2 * * * cd /opt/canias-ai-assistant && .venv/bin/python -m app.quality_analysis --delta >> /var/log/canias-ai-assistant/quality_analysis.log 2>&1
```

## 5) Güncelleme

```bash
cd /opt/canias-ai-assistant
git pull
.venv/bin/pip install -r requirements.txt
sudo systemctl restart canias-ai-assistant
```
