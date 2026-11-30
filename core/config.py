"""系统配置管理模块。

负责加载 default_settings.yaml 与 local_settings.yaml，验证配置 schema，
并管理数据根目录与运行路径解析。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from pydantic import BaseModel, Field


def get_project_root() -> Path:
    """返回仓库根目录路径。"""
    return Path(__file__).resolve().parent.parent


class AppConfig(BaseModel):
    name: str = "国轩图库管理系统"
    english_name: str = "Guoxuan Drawing Library Management System"
    version: str = "0.1.0-alpha"
    language: str = "zh-CN"
    theme: str = "light"
    data_root: str = ""
    first_run_completed: bool = False
    separate_data_directory: bool = False


class DatabaseConfig(BaseModel):
    sqlite_path: str = "database/guoxuan_library.db"
    wal_mode: bool = True


class PathsConfig(BaseModel):
    original_dataset: str = "original_dataset"
    golden_dataset: str = "golden_dataset"
    sandbox: str = "sandbox"
    production: str = "production"
    backups: str = "backups"
    reports: str = "reports"
    logs: str = "logs"
    skills: str = "skills"
    pending_review: str = ""
    official_library: str = ""
    html_catalog_sync: str = ""


class AutoCADConfig(BaseModel):
    prefer_mode: str = "accoreconsole"
    accoreconsole_path: str = r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe"
    acad_exe_path: str = r"C:\Program Files\Autodesk\AutoCAD 2027\acad.exe"
    com_prog_id: str = "AutoCAD.Application.26"
    timeout_seconds: int = 60
    isolate_profile: bool = True


class ExcelConfig(BaseModel):
    prefer_mode: str = "com"
    com_prog_id: str = "Excel.Application"
    visible: bool = False
    display_alerts: bool = False


class AIConfig(BaseModel):
    provider: str = "deepseek"
    base_url: str = "https://api.deepseek.com"
    api_key_env: str = "DEEPSEEK_API_KEY"
    text_model: str = "deepseek-chat"
    reasoner_model: str = "deepseek-reasoner"
    vision_model: str = ""
    monthly_budget_usd: float = Field(default=10.0, gt=0.0)
    max_retries: int = Field(default=2, ge=0, le=3)
    timeout_seconds: int = Field(default=30, ge=5, le=120)
    prefer_deterministic_first: bool = True
    fallback_on_api_error: bool = True


class SafetyConfig(BaseModel):
    protect_original_dataset: bool = True
    protect_golden_dataset: bool = True
    require_backup_before_modify: bool = True
    require_user_approval_for_production: bool = True
    forbid_guess_drawing_no: bool = True


class Settings(BaseModel):
    app: AppConfig = Field(default_factory=AppConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    autocad: AutoCADConfig = Field(default_factory=AutoCADConfig)
    excel: ExcelConfig = Field(default_factory=ExcelConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


class ConfigManager:
    """项目配置加载、持久化与路径解析器。"""

    def __init__(
        self,
        project_root: Optional[Path] = None,
        default_config_path: Optional[Path] = None,
        local_config_path: Optional[Path] = None,
    ) -> None:
        self.project_root = Path(project_root) if project_root else get_project_root()
        self.default_config_path = (
            Path(default_config_path)
            if default_config_path
            else self.project_root / "config" / "default_settings.yaml"
        )
        self.local_config_path = (
            Path(local_config_path)
            if local_config_path
            else self.project_root / "config" / "local_settings.yaml"
        )
        self.explicit_data_root=os.environ.get('GDL_DATA_ROOT','').strip() if project_root is None else ''
        if local_config_path is None and self.explicit_data_root:
            self.local_config_path=Path(self.explicit_data_root)/'Config/local_settings.yaml'
        elif local_config_path is None and project_root is None and getattr(sys,'frozen',False) and not self.local_config_path.is_file():
            self.explicit_data_root=str(Path(os.environ.get('PROGRAMDATA','C:/ProgramData'))/'GuoxuanDrawingLibrary')
            self.local_config_path=Path(self.explicit_data_root)/'Config/local_settings.yaml'
        self.settings: Settings = self.load()

    def load(self) -> Settings:
        """读取默认配置并叠加本地配置，返回强类型 Settings 对象。"""
        data: Dict[str, Any] = {}
        if self.default_config_path.exists():
            with self.default_config_path.open("r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
                if isinstance(loaded, dict):
                    data = loaded
        if self.local_config_path.exists():
            with self.local_config_path.open("r", encoding="utf-8") as f:
                local_data = yaml.safe_load(f) or {}
                if isinstance(local_data, dict):
                    data = _deep_merge(data, local_data)
        self.settings = Settings.model_validate(data)
        from core.runtime_capabilities import discover_autocad
        self.autocad_discovery_sources: dict[str, str] = {}
        self.settings.autocad = discover_autocad(
            self.settings.autocad, source_out=self.autocad_discovery_sources,
        )
        return self.settings

    def save_local(self, settings: Optional[Settings] = None) -> Path:
        """将当前配置保存至 local_settings.yaml（不污染默认版本配置）。"""
        if settings is not None:
            self.settings = settings
        self.local_config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.settings.model_dump()
        with self.local_config_path.open("w", encoding="utf-8") as f:
            yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False)
        return self.local_config_path

    @property
    def data_root(self):
        if self.explicit_data_root:return Path(self.explicit_data_root).expanduser().resolve()
        if self.settings.app.separate_data_directory and self.settings.app.data_root:
            return Path(self.settings.app.data_root).expanduser().resolve()
        return self.project_root

    def resolve_path(self, raw_path: str | Path) -> Path:
        """将相对路径解析为基于项目根目录的绝对路径。"""
        p = Path(raw_path)
        if p.is_absolute():
            return p
        resource=str(raw_path) in {self.settings.paths.skills,self.settings.paths.golden_dataset}
        return ((self.project_root if resource else self.data_root) / p).resolve()

    def get_sqlite_path(self) -> Path:
        return self.resolve_path(self.settings.database.sqlite_path)

    def get_deepseek_api_key(self) -> str:
        """仅从环境变量读取 DeepSeek API Key，避免密钥落入配置文件。"""
        env_name = self.settings.ai.api_key_env
        return os.environ.get(env_name, "").strip()
