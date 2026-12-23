from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit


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

    def api_key(self) -> str:
        configured = os.environ.get(self.api_key_env)
        if configured:
            return configured.strip()
        if not self.credential_file:
            raise ValueError(f"请配置服务商 {self.id} 的密钥环境变量")
        if os.name != "nt" or server_mode():
            raise ValueError(f"请通过 {self.api_key_env} 提供服务端密钥")
        # 项目 Windows 凭据沿用本机 DPAPI，文件内容只可由原 Windows 用户解密。
        import win32crypt
        encrypted = (PROFILE / self.credential_file).read_bytes()
        return win32crypt.CryptUnprotectData(encrypted, None, None, None, 0)[1].decode("utf-8")


def load_providers() -> list[ProviderConfig]:
    path = Path(os.environ.get("JD_PROVIDER_CONFIG", str(ROOT / "config/providers.toml")))
    with path.open("rb") as source:
        document = tomllib.load(source)
    result = []
    for entry in document.get("providers", []):
        values = dict(entry)
        for field in ("models", "sizes", "qualities", "operations"):
            if field in values:
                values[field] = tuple(values[field])
        config = ProviderConfig(**values)
        parsed = urlsplit(config.base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("服务商 base_url 必须是 HTTPS 地址且不含凭据和查询参数")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", config.id):
            raise ValueError("服务商 id 仅支持小写字母、数字、下划线和短横线")
        if Path(config.credential_file).name != config.credential_file and config.credential_file:
            raise ValueError("credential_file 只接受本机凭据文件名")
        if any(provider.id == config.id for provider in result):
            raise ValueError("服务商 id 重复")
        if not 10 <= config.timeout_seconds <= 1800:
            raise ValueError("timeout_seconds 必须在 10 到 1800 之间")
        if not config.sizes or not config.qualities or not config.operations:
            raise ValueError("服务商需要配置尺寸、质量和操作能力")
        result.append(config)
    if not result:
        raise ValueError("尚未配置生成服务商")
    return result
