"""文件与目录 SHA-256 校验工具模块。

所有原始资料导入、修改前备份、正式发布和回滚验证均必须依赖本模块提供确定性指纹。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Dict

CHUNK_SIZE = 1024 * 1024  # 1 MiB 分块读取，兼容大型工程 DWG/PDF 文件


def sha256_bytes(data: bytes) -> str:
    """计算字节串的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str, encoding: str = "utf-8") -> str:
    """计算文本的 SHA-256 十六进制摘要。"""
    return sha256_bytes(text.encode(encoding))


def sha256_file(file_path: str | Path) -> str:
    """流式计算本地文件的 SHA-256 十六进制摘要。"""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"无法计算 SHA-256，文件不存在: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def hash_directory(dir_path: str | Path) -> Dict[str, str]:
    """扫描目录并生成 {相对正斜杠路径: sha256} 确定性清单。"""
    root = Path(dir_path)
    if not root.is_dir():
        raise NotADirectoryError(f"无法扫描目录哈希，目录不存在: {root}")
    manifest: Dict[str, str] = {}
    for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = file_path.relative_to(root).as_posix()
        manifest[rel] = sha256_file(file_path)
    return manifest
