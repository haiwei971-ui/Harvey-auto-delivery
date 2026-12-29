"""Process configuration. Editable preferences live in Account."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    admin_token: str = field(repr=False)
    data_dir: Path
    mock: bool = True
    heartbeat_seconds: int = 30
    gateway: str = ""
    gateway_token: str = field(default="", repr=False)
    data_key: str = field(default="", repr=False)

    disk_warn_mb: int = 512
    rss_growth_mb: int = 128

    @property
    def direct(self):
        return not self.mock and not (self.gateway or self.gateway_token)

    @classmethod
    def load(cls):
        load_dotenv(interpolate=False)
        mode = os.getenv("MOCK_MODE", "true").lower()
        if mode not in {"true", "false"}:
            raise ValueError("MOCK_MODE 必须为 true 或 false")
        return cls(
            os.getenv("ADMIN_TOKEN", ""),
            Path(os.getenv("DATA_DIR") or "./data"),
            mode == "true",
            int(os.getenv("HEARTBEAT_SECONDS", "30")),
            os.getenv("XIANYU_GATEWAY", "").rstrip("/"),
            os.getenv("GATEWAY_TOKEN", ""),
            os.getenv("DATA_KEY", ""),
            int(os.getenv("DISK_WARN_MB", "512")),
            int(os.getenv("RSS_GROWTH_MB", "128")),
        )

    def __post_init__(self):
        if not (
            24 <= len(self.admin_token) <= 256
            and self.admin_token.isascii()
            and self.admin_token.isprintable()
            and " " not in self.admin_token
        ):
            raise ValueError(
                "请设置 ADMIN_TOKEN，使用 24–256 位不含空格的随机 ASCII 字符"
            )
        if not 5 <= self.heartbeat_seconds <= 600:
            raise ValueError("HEARTBEAT_SECONDS 超出范围")
        if (
            not 1 <= self.disk_warn_mb <= 10_000_000
            or not 1 <= self.rss_growth_mb <= 1_000_000
        ):
            raise ValueError("资源预警阈值无效")
        if self.gateway:
            url = urlsplit(self.gateway)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or "\\" in self.gateway
            ):
                raise ValueError("XIANYU_GATEWAY 仅支持受信任的 HTTPS 基础地址")
