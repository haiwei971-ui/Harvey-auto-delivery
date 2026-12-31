"""Generate private per-service settings once. Writes into an empty private directory."""

import base64
import os
import secrets
from pathlib import Path


def generate(folder):
    root = Path(folder)
    root.mkdir(exist_ok=True, mode=0o700)
    if any(root.iterdir()):
        raise SystemExit("配置目录已存在。请保留原密钥，禁止重新初始化。")
    os.umask(0o077)
    ops = {"HC_OPERATOR": secrets.token_urlsafe(42)}
    for i in range(1, 6):
        slot = f"HC0{i}"
        key = secrets.token_hex(32)
        ops["CONTROL_" + slot] = key
        (root / (slot + ".env")).write_text(
            f"HC_SLOT={slot}\nHC_CONTROL={key}\nHC_DATA_KEY={base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()}\n"
        )
    (root / "ops.env").write_text("".join(f"{k}={v}\n" for k, v in ops.items()))


if __name__ == "__main__":
    generate(".hc")
