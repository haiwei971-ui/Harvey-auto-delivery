"""Build Harvey Cloud 0.2.1 in a temporary tree. No network or VPS required."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OUTPUT = ROOT / "Harvey-Cloud-0.2.1-beta.1.zip"
PATCHES = (
    (HERE / "v0.2.0.patch", "4f03a80e68e4c7e4ee39de60a4f79cd9979be95e7bae6a7e645bbf5565aa89c9"),
    (HERE / "v0.2.1.patch", "18dff6ea9547b3f79afeb97760745f3a13b99605ccdd71858820ba348c783dc4"),
)
TREE_SHA256 = "58af5780416bd5cd675b3f58e4b98aa8e94f7000b90f3afd3994d65af53218aa"
FILES = """.dockerignore
.gitignore
Dockerfile
LICENSE
README.md
__main__.py
app/__init__.py
app/acceptance.py
app/aftercare.py
app/analytics.py
app/backup_store.py
app/backups.py
app/cloud_store.py
app/cloud_watch.py
app/config.py
app/database.py
app/delivery_service.py
app/diagnostics.py
app/edge.py
app/goofish_client.py
app/goofish_transport.py
app/main.py
app/monitor.py
app/notifier.py
app/reconciliation.py
app/recovery.py
app/security.py
app/sold_orders.py
app/terms.py
app/worker.py
app/xianyu_client.py
cloud.sh
compose.https.yml
compose.vps.yml
deploy/__init__.py
deploy/generate.py
deploy/manager.py
deploy/tunnel.py
deploy/upgrade.py
deploy/vps/Caddyfile
deploy/vps/location.conf
docs/customer.md
docs/operations.md
docs/verification.md
requirements.txt
tests/cloud_processes.py
tests/cloud_soak.py
tests/cloud_ui.py
tests/fixtures/synthetic-sales.json
tests/realtime.py
tests/soak.py
tests/test_021.py
tests/test_business.py
tests/test_cloud.py
tests/test_delivery.py
tests/test_goofish.py
tests/test_install.py
tests/test_operations.py
tests/test_recovery.py
tests/test_release_guards.py
tests/test_sold_snapshots.py
tests/test_tls_recovery.py
tests/test_tunnel.py
tests/test_upgrade021.py
web/app.js
web/cloud.css
web/harvey-f92c5692.webp
web/harvey-h-v1.png
web/index.html
web/ops.css
web/ops.html
web/ops.js
web/styles.css""".splitlines()
BASE = """.dockerignore
.gitignore
Dockerfile
LICENSE
app/__init__.py
app/acceptance.py
app/aftercare.py
app/analytics.py
app/backup_store.py
app/backups.py
app/config.py
app/database.py
app/delivery_service.py
app/diagnostics.py
app/goofish_client.py
app/goofish_transport.py
app/main.py
app/monitor.py
app/notifier.py
app/reconciliation.py
app/recovery.py
app/security.py
app/sold_orders.py
app/terms.py
app/xianyu_client.py
requirements.txt
tests/fixtures/synthetic-sales.json
tests/realtime.py
tests/soak.py
tests/test_business.py
tests/test_delivery.py
tests/test_goofish.py
tests/test_operations.py
tests/test_recovery.py
tests/test_release_guards.py
tests/test_sold_snapshots.py
tests/test_tls_recovery.py
web/app.js
web/index.html
web/styles.css""".splitlines()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build():
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)
        for name in BASE:
            dest = src / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((ROOT / name).read_bytes().replace(b"\r\n", b"\n"))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for path, expected in PATCHES:
            patch = path.read_bytes().replace(b"\r\n", b"\n").rstrip(b"\n") + b"\n"
            if digest(patch) != expected:
                raise SystemExit(f"{path.name} 校验失败，请使用相同版本的原始文件。")
            subprocess.run(
                ["git", "apply", "--binary", "--whitespace=nowarn", "-"],
                input=patch,
                cwd=src,
                env=env,
                check=True,
            )
        data = {name: (src / name).read_bytes() for name in FILES}
        sums = "".join(f"{digest(b)}  {n}\n" for n, b in data.items()).encode()
        if digest(sums) != TREE_SHA256:
            raise SystemExit("源码校验失败。请使用与内测版本对应的完整仓库。")
        data["SHA256SUMS"] = sums
        dest = src / OUTPUT.name
        with zipfile.ZipFile(dest, "w") as archive:
            for name, body in data.items():
                entry = zipfile.ZipInfo(name, (2026, 12, 31, 0, 0, 0))
                entry.external_attr = 0o100644 << 16
                entry.create_system = 3
                archive.writestr(
                    entry, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
                )
        blob = dest.read_bytes()
        if OUTPUT.exists() and OUTPUT.read_bytes() != blob:
            raise SystemExit(
                f"{OUTPUT.name} 已存在且内容不同，请先将旧包移至其他目录。"
            )
        if not OUTPUT.exists():
            with OUTPUT.open("xb") as output:
                output.write(blob)
        print(f"{OUTPUT.name}  {digest(blob)}")


if __name__ == "__main__":
    build()
