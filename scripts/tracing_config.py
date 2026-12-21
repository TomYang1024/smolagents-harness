"""在本机终端读取并校验 Langfuse 密钥对，避免在提示或错误中回显密钥。"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from base64 import b64encode
from getpass import getpass
from pathlib import Path


def _clean(value: str) -> str:
    """去掉粘贴值的首尾空白、可选变量名及成对引号，不执行输入的 Shell 文本。"""
    value = value.strip().removeprefix("export ").strip()
    value = re.sub(r"^(?:langfuse_)?(?:public|secret)[ _]key\s*[:=]\s*", "", value, flags=re.I)
    if len(value) >= 2 and value[0] in ("'", '"', "`") and value[0] == value[-1]:
        return value[1:-1].strip()
    return value


def parse_key(value: str, kind: str) -> str:
    """按 public 或 secret 校验前缀和字符集。无效时抛出不含原始值的 ValueError。"""
    prefix = {"public": "pk-lf-", "secret": "sk-lf-"}[kind]
    key = _clean(value)
    if not re.fullmatch(prefix + r"[A-Za-z0-9_-]+", key):
        hint = (
            "请复制完整值，不能使用掩码"
            if any(x in key for x in "…•*.")
            else "请检查前缀和输入内容"
        )
        raise ValueError(f"{kind.title()} Key 应以 {prefix} 开头，{hint}。原配置未修改。")
    return key


def configure(dest: Path, first: str, second: str) -> None:
    """根据前缀识别密钥顺序，校验两项后再原子替换 dest。

    文件保存的是可还原的 Basic 认证信息，应限制访问。格式校验失败时不写文件，
    通过格式校验也不能证明 Langfuse 已接受这对密钥。
    """
    if _clean(first).startswith("sk-lf-") and _clean(second).startswith("pk-lf-"):
        first, second = second, first
    public = parse_key(first, "public")
    secret = parse_key(second, "secret")
    encoded = b64encode((public + ":" + secret).encode()).decode()
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False, mode="w") as file:
        file.write("LANGFUSE_OTLP_AUTH=Basic " + encoded + "\n")
    os.replace(file.name, dest)


if __name__ == "__main__":
    if not sys.stdin.isatty():
        raise SystemExit("请在本地终端执行 configure")
    try:
        configure(
            Path(sys.argv[1]),
            getpass("Langfuse Public Key (pk-lf-, hidden): "),
            getpass("Langfuse Secret Key (sk-lf-, hidden): "),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
