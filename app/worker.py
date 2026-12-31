"""Cloud worker entry point. No production .env, no inherited gateway settings."""

import os
import re
import secrets
from pathlib import Path
from .config import Config
from .main import create_app
from .cloud_store import Store


def build():
    root = Path(os.environ["HC_ROOT"])
    seller = os.environ.get("HC_SELLER", "")
    if seller and (
        not re.fullmatch("[1-9][0-9]{3,30}", seller)
        or not re.fullmatch(
            r"(?:[1-9][0-9]{3,30}|standalone)", os.environ.get("HC_RESERVED", "")
        )
        or seller == os.environ["HC_RESERVED"]
        or os.environ.get("HC_ALLOW_LIVE") != "confirmed"
    ):
        raise ValueError("必须单独授权内测卖家并排除生产卖家")
    store = Store(root, os.environ["HC_SLOT"], os.environ["HC_CONTROL"], seller)
    cfg = Config(
        secrets.token_urlsafe(40),
        root,
        mock=not seller,
        data_key=os.environ["HC_DATA_KEY"],
    )
    return create_app(cfg, store=store)
