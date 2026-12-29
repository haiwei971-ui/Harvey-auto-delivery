"""Start a new, loopback-only Harvey demo. Never upgrade an existing instance."""

import base64
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "-f", "docker-compose.yml"]


def run(args, *, env=None):
    return subprocess.run(
        args, check=True, cwd=ROOT, env=env, capture_output=True, text=True
    ).stdout


def initialize():
    target = ROOT / ".env"
    if os.path.lexists(target) or (ROOT / "data").exists():
        raise SystemExit("已有配置或数据，未做改动。查看 README 的升级说明。")
    if any(
        os.environ.get(k)
        for k in (
            "ADMIN_TOKEN",
            "COMPOSE_FILE",
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_ENV_FILES",
        )
    ):
        raise SystemExit("检测到外部令牌或 Compose 配置。请在干净的终端中首次安装。")
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in (
        "ADMIN_TOKEN=",
        "DATA_KEY=",
        "MOCK_MODE=true",
        "XIANYU_GATEWAY=",
        "GATEWAY_TOKEN=",
    ):
        if [
            s for s in template.splitlines() if s.startswith(line.split("=")[0] + "=")
        ] != [line]:
            raise SystemExit("配置示例已被修改，请使用原版 .env.example。")
    try:
        # Resolve Compose's actual project and volume names without creating files.
        config = json.loads(
            run(
                COMPOSE
                + [
                    "--env-file",
                    os.devnull,
                    "config",
                    "--format",
                    "json",
                    "--no-env-resolution",
                ],
                env={**os.environ, "ADMIN_TOKEN": "dry-run"},
            )
        )
        volume = config["volumes"]["delivery-data"]["name"]
        project = config["name"]
        volumes = run(["docker", "volume", "ls", "--format", "{{.Name}}"])
        containers = run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        )
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError):
        raise SystemExit(
            "无法完成预检，请检查 docker info 和 docker compose version，使用新版 Compose v2。"
        ) from None
    if volume in volumes.splitlines() or containers.strip():
        raise SystemExit(
            "发现同名数据卷或容器。请先找回原 .env，未创建密钥或启动服务。"
        )
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    settings = template.replace(
        "ADMIN_TOKEN=\n", f"ADMIN_TOKEN={secrets.token_hex(32)}\n"
    ).replace("DATA_KEY=\n", f"DATA_KEY={key}\n")
    with os.fdopen(
        os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
        "w",
        encoding="utf-8",
    ) as dst:
        dst.write(settings)


def show_token():
    if not sys.stdout.isatty():
        raise SystemExit("请在私密交互终端中查看令牌，不要重定向或录屏。")
    path = ROOT / ".env"
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise SystemExit("请确认 .env 存在且仅属主可读写（chmod 600 .env）。")
    tokens = re.findall(
        r"^ADMIN_TOKEN=([0-9a-f]{64})$", path.read_text(encoding="utf-8"), re.MULTILINE
    )
    if len(tokens) != 1:
        raise SystemExit("未找到快速安装生成的唯一令牌，请检查原配置。")
    print(tokens[0])


def main(args):
    if args == ["token"]:
        return show_token()
    if args:
        raise SystemExit(
            "首次安装请运行 python3 quickstart.py，查看登录令牌请加 token。"
        )
    initialize()
    print("已生成私有 .env，请单独保管。正在启动模拟环境…", flush=True)
    try:
        subprocess.run(
            COMPOSE + ["up", "-d", "--build", "--wait", "--wait-timeout", "180"],
            cwd=ROOT,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        raise SystemExit(
            "服务尚未就绪，配置已保留。请运行 docker compose ps，按 README 排查后重试启动。"
        ) from None
    print("Harvey 模拟环境已就绪 · 本机 http://127.0.0.1:8000")
    print(
        "远程部署请先按 README 建立 SSH 隧道。登录令牌请在私密终端运行 python3 quickstart.py token 查看。"
    )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except OSError:
        raise SystemExit(
            "读取或写入失败，请检查项目目录权限和磁盘空间。未覆盖已有文件。"
        ) from None
