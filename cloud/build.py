"""Build the pinned Cloud beta from source without Git, credentials or Docker."""

import ast
import hashlib
import io
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "cloud/SHA256SUMS"
def release():
    tree = ast.parse((ROOT / "app/__init__.py").read_text(encoding="utf-8"))
    fields = {n.targets[0].id: ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)}
    version, build = fields["VERSION"], fields["BUILD"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(
        re.escape(version) + r"(?:-(?:beta|rc)\.[1-9]\d*)?", build
    ):
        raise SystemExit("版本格式错误")
    contract = f'"version":"{version}","build":"{build}"'
    if contract not in (ROOT / "deploy/healthcheck.sh").read_text():
        raise SystemExit("健康探针与应用构建不一致")
    return build


OUTPUT = ROOT / f"Harvey-Cloud-{release()}.zip"
TOP = {
    ".dockerignore",
    ".gitignore",
    "Dockerfile",
    "LICENSE",
    "README.md",
    "__main__.py",
    "cloud.sh",
    "compose.https.yml",
    "compose.vps.yml",
    "requirements.txt",
}
FOLDERS = ("app", "deploy", "docs", "tests", "web")


def sources():
    paths = set(TOP)
    for folder in FOLDERS:
        parent = ROOT / folder
        if parent.is_symlink() or not parent.is_dir():
            raise SystemExit(f"缺少源码目录或目录异常 {folder}")
        for path in parent.rglob("*"):
            relative = path.relative_to(ROOT)
            if path.is_symlink():
                raise SystemExit(f"禁止打包符号链接 {relative}")
            if "__pycache__" in relative.parts or path.is_dir():
                continue
            if not path.is_file() or not re.fullmatch(
                r"[A-Za-z0-9_./-]+", relative.as_posix()
            ):
                raise SystemExit(f"文件异常 {relative}")
            paths.add(relative.as_posix())
    data = {}
    for name in sorted(paths):
        path = ROOT / name
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"文件缺失或异常 {name}")
        data[name] = path.read_bytes()
    sums = "".join(
        f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in data.items()
    ).encode()
    if sums != MANIFEST.read_bytes():
        raise SystemExit("Cloud 源码与审核清单不一致，请检查新增、删除或修改的文件")
    data["SHA256SUMS"] = sums
    return data


def build():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in sources().items():
            entry = zipfile.ZipInfo(name, (2026, 12, 31, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            entry.create_system = 3
            archive.writestr(
                entry, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9
            )
    blob = buffer.getvalue()
    if OUTPUT.is_symlink() or (OUTPUT.exists() and OUTPUT.read_bytes() != blob):
        raise SystemExit(f"{OUTPUT.name} 已存在且内容不同，请先移走旧包")
    if not OUTPUT.exists():
        with OUTPUT.open("xb") as output:
            output.write(blob)
    print(f"{hashlib.sha256(blob).hexdigest()}  {OUTPUT.name}")


if __name__ == "__main__":
    build()
