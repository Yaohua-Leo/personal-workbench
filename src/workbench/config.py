"""Configuration loader for the local AI workbench."""

from __future__ import annotations

from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Application settings loaded from `.env` and environment variables."""

    model_config = SettingsConfigDict(
        env_file=_project_root() / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    project_root: Path = Field(default_factory=_project_root)

    # Storage paths (relative paths resolve against project_root)
    workbench_db_path: Path = Path("data/workbench.db")
    wechat_digest_dir: Path = Path("output/wechat_digests")
    creator_report_dir: Path = Path("output/creator_reports")

    # OpenAI-compatible LLM settings
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    # Retry policy for transient LLM failures (timeouts, connection errors, 429, 5xx).
    llm_max_retries: int = 3
    llm_retry_base_seconds: float = 1.5
    llm_retry_max_seconds: float = 30.0
    llm_timeout_seconds: float = 90.0

    # WeChat monitoring settings
    wechat_listen_chats: str = ""
    wechat_poll_seconds: float = 3.0
    wechat_my_names: str = ""

    # MediaCrawler integration
    mediacrawler_dir: Path = Path("external/MediaCrawler")
    mediacrawler_sqlite_path: Path = Path("external/MediaCrawler/database/sqlite_tables.db")

    # RSS & Video transcription settings (Phase 3)
    rsshub_base_url: str = "http://127.0.0.1:1200"
    wewe_rss_base_url: str = "http://127.0.0.1:4000"
    audio_cache_dir: Path = Path("data/audio_cache")
    whisper_model_size: str = "small"
    whisper_device: str = "auto"

    # Web dashboard settings (Phase 4)
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8765
    # Binding to a non-loopback address (e.g. 0.0.0.0) is refused unless explicitly opted in.
    dashboard_allow_remote: bool = False
    # Extra Host names / IPs accepted when remote access is opted in (comma separated, e.g. "192.168.1.20").
    dashboard_allowed_hosts: str = ""

    # Logging (rotating UTF-8 file under output/logs) and background-job history
    log_dir: Path = Path("output/logs")
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 5
    job_history_limit: int = 200

    def resolve_path(self, path: Path) -> Path:
        """Resolve a possibly relative path against the project root."""
        return path if path.is_absolute() else (self.project_root / path).resolve()

    @property
    def db_file(self) -> Path:
        return self.resolve_path(self.workbench_db_path)

    @property
    def digest_dir(self) -> Path:
        return self.resolve_path(self.wechat_digest_dir)

    @property
    def report_dir(self) -> Path:
        return self.resolve_path(self.creator_report_dir)

    @property
    def mediacrawler_root(self) -> Path:
        return self.resolve_path(self.mediacrawler_dir)

    @property
    def mediacrawler_db_file(self) -> Path:
        return self.resolve_path(self.mediacrawler_sqlite_path)

    @property
    def log_path(self) -> Path:
        return self.resolve_path(self.log_dir)

    @property
    def lock_dir(self) -> Path:
        return self.db_file.parent / "locks"

    @property
    def audio_cache_path(self) -> Path:
        return self.resolve_path(self.audio_cache_dir)

    @property
    def listen_chat_list(self) -> list[str]:
        return [item.strip() for item in self.wechat_listen_chats.split(",") if item.strip()]

    @property
    def dashboard_allowed_host_list(self) -> list[str]:
        return [item.strip() for item in self.dashboard_allowed_hosts.split(",") if item.strip()]

    @property
    def my_name_list(self) -> list[str]:
        return [item.strip() for item in self.wechat_my_names.split(",") if item.strip()]


def load_settings() -> Settings:
    """Create a Settings instance with `.env` loaded."""
    return Settings()


def update_env_file(env_path: Path, updates: dict[str, str]) -> Path:
    """Update or append specific keys in a `.env` file while preserving comments and other secrets."""
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    remaining = {k: str(v).replace("\r", "").replace("\n", "") for k, v in updates.items()}
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _ = line.split("=", 1)
        clean_key = key.strip()
        if clean_key in remaining:
            new_lines.append(f"{clean_key}={remaining.pop(clean_key)}")
        else:
            new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
    return env_path
