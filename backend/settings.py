from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit

from backend.permissions import MAX_GENERATION_COUNT


ROOT = Path(__file__).resolve().parent.parent
PROFILE = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local/share"))) / "JDVisualV1"
DATA_DIR = Path(os.environ.get("JD_GENERATION_DATA", str(PROFILE / "generation")))


def server_mode() -> bool:
    mode = os.environ.get("JD_RUNTIME_MODE", "local")
    if mode not in ("local", "server"):
        raise ValueError("JD_RUNTIME_MODE must be local or server")
    return mode == "server"


def runtime_data_dir() -> Path:
    configured = os.environ.get("JD_GENERATION_DATA")
    if server_mode() and not configured:
        raise ValueError("Set JD_GENERATION_DATA to the shared protected data directory")
    directory = Path(configured).resolve() if configured else DATA_DIR.resolve()
    if directory.is_relative_to((ROOT / "frontend").resolve()):
        raise ValueError("JD_GENERATION_DATA must be outside static files")
    return directory


def generation_storage() -> str:
    return "private" if server_mode() or os.environ.get("MINIO_PRIVATE_BUCKET") else "public"


@dataclass(frozen=True)
class ProviderConfig:
    id: str
    name: str
    base_url: str
    adapter: str
    api_key_env: str
    credential_file: str = ""
    default_model: str = ""
    timeout_seconds: int = 300
    discover: bool = True
    models: tuple[str, ...] = ()
    sizes: tuple[str, ...] = ("1024x1024",)
    qualities: tuple[str, ...] = ("low",)
    operations: tuple[str, ...] = ("generate",)
    model_options: dict[str, dict] = field(default_factory=dict)
    terms_status: str = "unverified"
    pricing_status: str = "unknown"
    max_count: int = MAX_GENERATION_COUNT
    terms_valid_until: str = ""

    def effective_terms(self) -> str:
        if (self.terms_status == "verified" and self.terms_valid_until
                and datetime.fromisoformat(self.terms_valid_until) <= datetime.now(timezone.utc)):
            return "expired"
        return self.terms_status

    def credential_configured(self) -> bool:
        return bool(os.environ.get(self.api_key_env, "").strip() or (
            self.credential_file and os.name == "nt" and not server_mode()
            and (PROFILE / self.credential_file).is_file()
        ))

    def api_key(self) -> str:
        configured = os.environ.get(self.api_key_env)
        if configured and configured.strip():
            return configured.strip()
        if not self.credential_file:
            raise ValueError(f"请配置服务商 {self.id} 的密钥环境变量")
        if os.name != "nt" or server_mode():
            raise ValueError(f"请通过 {self.api_key_env} 提供服务端密钥")
        # 项目 Windows 凭据沿用本机 DPAPI，文件内容只可由原 Windows 用户解密。
        import win32crypt
        encrypted = (PROFILE / self.credential_file).read_bytes()
        return win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)[1].decode("utf-8")


def _labels(values, limit=50):
    return (isinstance(values, (list, tuple)) and bool(values)
            and all(isinstance(value, str) and value.strip() and len(value) <= limit for value in values)
            and len(set(values)) == len(values))


def _validate_options(config, name, options):
    dimensions = ("operations", "sizes", "qualities")
    if not isinstance(options, dict) or set(options) - {
        *dimensions, "max_count", "combinations", "verified_combinations", "manual_authorized",
    }:
        raise ValueError(f"模型 {name} 的能力配置无效")
    if "manual_authorized" in options and (
        type(options["manual_authorized"]) is not bool or name not in config.models or config.discover
    ):
        raise ValueError("手工授权仅适用于关闭发现并显式列出的模型")
    maximum = options.get("max_count", config.max_count)
    axes = [options.get(key, getattr(config, key)) for key in dimensions]
    if (not all(_labels(axis) for axis in axes) or not set(axes[0]) <= {"generate", "edit"}
            or type(maximum) is not int or not 1 <= maximum <= config.max_count):
        raise ValueError(f"模型 {name} 的操作、尺寸、质量或张数无效")
    allowed = {}
    fields = ("operation", "size", "quality")
    for kind, count_field in (("combinations", "max_count"), ("verified_combinations", "count")):
        rows = options.get(kind, [])
        if not isinstance(rows, list) or (kind in options and kind == "combinations" and not rows):
            raise ValueError(f"{kind} 无效")
        for row in rows:
            if (not isinstance(row, dict) or set(row) - {*fields, count_field}
                    or any(row.get(key) not in axis for key, axis in zip(fields, axes))):
                raise ValueError(f"{kind} 无效")
            key = tuple(row[field] for field in fields)
            count = row.get(count_field, maximum if count_field == "max_count" else None)
            if type(count) is not int or not 1 <= count <= maximum:
                raise ValueError(f"{kind} 张数无效")
            if kind == "combinations":
                if key in allowed:
                    raise ValueError("combinations 重复")
                allowed[key] = count
            elif allowed and count > allowed.get(key, 0):
                raise ValueError("verified_combinations 超出可用范围")


def load_providers() -> list[ProviderConfig]:
    path = Path(os.environ.get("JD_PROVIDER_CONFIG", str(ROOT / "config/providers.toml")))
    with path.open("rb") as source:
        document = tomllib.load(source)
    result = []
    for entry in document.get("providers", []):
        values = dict(entry)
        for field in ("models", "sizes", "qualities", "operations"):
            if field in values:
                if not isinstance(values[field], list):
                    raise ValueError(f"{field} 必须为列表")
                values[field] = tuple(values[field])
        config = ProviderConfig(**values)
        parsed = urlsplit(config.base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("服务商 base_url 必须是 HTTPS 地址且不含凭据和查询参数")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", config.id):
            raise ValueError("服务商 id 仅支持小写字母、数字、下划线和短横线")
        if Path(config.credential_file).name != config.credential_file and config.credential_file:
            raise ValueError("credential_file 只接受本机凭据文件名")
        if any(provider.id == config.id for provider in result):
            raise ValueError("服务商 id 重复")
        if not 10 <= config.timeout_seconds <= 1800:
            raise ValueError("timeout_seconds 必须在 10 到 1800 之间")
        if type(config.discover) is not bool or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config.api_key_env):
            raise ValueError("自动发现或密钥环境变量引用无效")
        if (not all(_labels(axis) for axis in (config.sizes, config.qualities, config.operations))
                or not set(config.operations) <= {"generate", "edit"}
                or type(config.max_count) is not int or not 1 <= config.max_count <= MAX_GENERATION_COUNT):
            raise ValueError("服务商需要配置尺寸、质量和操作能力")
        if config.terms_status not in ("unverified", "verified", "expired"):
            raise ValueError("terms_status 必须是 unverified、verified 或 expired")
        if config.pricing_status not in ("unknown", "verified", "expired"):
            raise ValueError("pricing_status 必须是 unknown、verified 或 expired")
        if config.terms_valid_until and datetime.fromisoformat(config.terms_valid_until).tzinfo is None:
            raise ValueError("条款有效期须包含时区")
        if config.models and not _labels(config.models, 200):
            raise ValueError("models 必须是唯一且非空的模型 ID")
        if not isinstance(config.model_options, dict):
            raise ValueError("model_options 必须为模型配置表")
        for name, options in config.model_options.items():
            if not name.strip() or len(name) > 200:
                raise ValueError("模型 ID 无效")
            _validate_options(config, name, options)
        result.append(config)
    if not result:
        raise ValueError("尚未配置生成服务商")
    return result
