"""환경 설정 및 경로 로더.

법률자문 AI 봇의 설정·토큰·DB와 완전히 분리된 NEWSLETTER_* 접두사를 사용한다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


def now_kst() -> datetime:
    return datetime.now(KST)


def now_kst_iso() -> str:
    return now_kst().isoformat(timespec="seconds")


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for token in (raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            result.add(int(token))
        except ValueError:
            continue
    return result


def _parse_str_set(raw: str) -> set[str]:
    return {t.strip() for t in (raw or "").split(",") if t.strip()}


def _parse_bool(raw: str, default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_dotenv(env_path: Path) -> None:
    """외부 패키지 없이 .env 파일을 안전하게 로드한다."""
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class AppConfig:
    base_dir: Path
    env: str = "test"
    db_path: Path = field(default_factory=lambda: Path("data/runtime/newsletter.db"))
    output_dir: Path = field(default_factory=lambda: Path("output"))
    backup_dir: Path = field(default_factory=lambda: Path("backups"))
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    source_registry_path: Path = field(default_factory=lambda: Path("config/source_registry.json"))
    taxonomy_path: Path = field(default_factory=lambda: Path("config/taxonomy.json"))
    org_name: str = "전국대학노동조합 국공립대본부"
    target_audience: str = "국공립대본부 소속 지부장(비공개)"
    publish_time_kst: str = "08:30"
    overlap_minutes: int = 60
    primary_editor_ids: set[int] = field(default_factory=lambda: {100001})
    deputy_editor_ids: set[int] = field(default_factory=lambda: {100002})
    tg_bot_token: str = ""
    tg_allowed_channel_ids: set[str] = field(default_factory=lambda: {"-1000000000001"})
    tg_dry_run: bool = True
    auto_publish: bool = False
    assembly_bill_api_key: str = ""
    llm_provider: str = "none"
    llm_api_key: str = ""
    llm_light_model: str = "gemini-2.5-flash-lite"
    llm_high_model: str = "gemini-2.5-pro"
    daily_budget_krw: float = 1500.0
    web_base_url: str = ""
    web_public_mode: bool = False

    @property
    def all_editor_ids(self) -> set[int]:
        return self.primary_editor_ids | self.deputy_editor_ids

    def editor_role(self, editor_id: int) -> str | None:
        if editor_id in self.primary_editor_ids:
            return "primary_editor"
        if editor_id in self.deputy_editor_ids:
            return "deputy_editor"
        return None

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "AppConfig":
        root = (base_dir or Path(__file__).resolve().parents[2]).resolve()
        load_dotenv(root / ".env")

        def _rel(env_key: str, default: str) -> Path:
            raw = os.environ.get(env_key, default)
            p = Path(raw)
            return p if p.is_absolute() else (root / p).resolve()

        return cls(
            base_dir=root,
            env=os.environ.get("NEWSLETTER_ENV", "test"),
            db_path=_rel("NEWSLETTER_DB_PATH", "data/runtime/newsletter.db"),
            output_dir=_rel("NEWSLETTER_OUTPUT_DIR", "output"),
            backup_dir=_rel("NEWSLETTER_BACKUP_DIR", "backups"),
            log_dir=_rel("NEWSLETTER_LOG_DIR", "logs"),
            source_registry_path=(root / "config/source_registry.json").resolve(),
            taxonomy_path=(root / "config/taxonomy.json").resolve(),
            org_name=os.environ.get("NEWSLETTER_ORG_NAME", "전국대학노동조합 국공립대본부"),
            target_audience=os.environ.get("NEWSLETTER_TARGET_AUDIENCE", "국공립대본부 소속 지부장(비공개)"),
            publish_time_kst=os.environ.get("NEWSLETTER_PUBLISH_TIME_KST", "08:30"),
            overlap_minutes=int(os.environ.get("NEWSLETTER_OVERLAP_MINUTES", "60")),
            primary_editor_ids=_parse_int_set(os.environ.get("NEWSLETTER_PRIMARY_EDITOR_IDS", "100001")),
            deputy_editor_ids=_parse_int_set(os.environ.get("NEWSLETTER_DEPUTY_EDITOR_IDS", "100002")),
            tg_bot_token=os.environ.get("NEWSLETTER_TG_BOT_TOKEN", ""),
            tg_allowed_channel_ids=_parse_str_set(
                os.environ.get("NEWSLETTER_TG_ALLOWED_CHANNEL_IDS", "-1000000000001")
            ),
            tg_dry_run=_parse_bool(os.environ.get("NEWSLETTER_TG_DRY_RUN", "true"), default=True),
            auto_publish=_parse_bool(os.environ.get("NEWSLETTER_AUTO_PUBLISH", "false"), default=False),
            assembly_bill_api_key=os.environ.get("ASSEMBLY_BILL_API_KEY", ""),
            llm_provider=os.environ.get("NEWSLETTER_LLM_PROVIDER", "none"),
            llm_api_key=os.environ.get("NEWSLETTER_LLM_API_KEY", ""),
            llm_light_model=os.environ.get("NEWSLETTER_LLM_LIGHT_MODEL", "gemini-2.5-flash-lite"),
            llm_high_model=os.environ.get("NEWSLETTER_LLM_HIGH_MODEL", "gemini-2.5-pro"),
            daily_budget_krw=float(os.environ.get("NEWSLETTER_DAILY_BUDGET_KRW", "1500")),
            web_base_url=os.environ.get("NEWSLETTER_WEB_BASE_URL", ""),
            web_public_mode=_parse_bool(os.environ.get("NEWSLETTER_WEB_PUBLIC_MODE", "false"), default=False),
        )
