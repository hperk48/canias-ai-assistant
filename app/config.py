from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    oracle_host: str = ""
    oracle_port: int = 1521
    oracle_service_name: str = ""
    oracle_user: str = ""
    oracle_password: str = ""

    read_only: bool = True

    # Bu proje hicbir bulut AI saglayicisi (Gemini vb.) kullanmaz - hem mock veri
    # kural uretimi (app/generators/mock_rules.py) hem de canli/gercek veri
    # analizleri (app/generators/live_ai.py) yerel/self-hosted Ollama uzerinden
    # calisir. Veri hicbir zaman internete/ucuncu taraf sunucuya cikmaz, sadece
    # bu makinedeki (veya sirket agindaki) Ollama surecine gider.
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"

    # Canli/kullanici tetikli AI ozellikleri (AI ile Acikla, Dogal dilde ara, AI
    # Rapor Ozeti, Genel Sorgu Asistani) varsayilan olarak KAPALI - bunlar gercek
    # malzeme aciklamalarini/skorlarini veya arama sorgunuzu yerel Ollama modeline
    # gonderir. Yerel oldugu icin veri makineden cikmaz, ama yine de gercek sirket
    # verisiyle calisirken bilerek/onayla True yapilmalidir.
    allow_live_ai: bool = False

    # Maker-checker (insan-in-the-loop) AI ceviri onay/yazma akisinin AYRI
    # guvenlik kapisi: IASMATX'e gercekten INSERT/UPDATE yapabilmek icin
    # read_only=False YETMEZ, bu bayrak da ayrica True olmalidir - iki
    # bagimsiz "evet" gerekir. AI (maker) hicbir zaman otonom yazmaz; kullanici
    # (checker) taslagi gozden gecirip onaylamadan bu kapidan gecilemez.
    # Varsayilan KAPALI - sadece bilerek/onayla acilmalidir.
    allow_write_back: bool = False

    @property
    def oracle_dsn(self) -> str:
        return f"{self.oracle_host}:{self.oracle_port}/{self.oracle_service_name}"


settings = Settings()
