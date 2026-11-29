"""有界文件指纹 LRU，仅用于只读显示；事务提交仍使用完整 SHA-256 校验。"""
from collections import OrderedDict
from pathlib import Path
import threading
from core.hashing import sha256_file

_HASHES=OrderedDict()
_LOCK=threading.RLock()
MAX_ENTRIES=256


def file_signature(path):
    path=Path(path).resolve();info=path.stat()
    return (str(path),info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_ino)


def display_sha256(path):
    key=file_signature(path)
    with _LOCK:
        if key in _HASHES:
            _HASHES.move_to_end(key);return _HASHES[key]
    digest=sha256_file(path)
    if file_signature(path)!=key:raise ValueError('读取期间文件发生变化')
    with _LOCK:
        _HASHES[key]=digest
        while len(_HASHES)>MAX_ENTRIES:_HASHES.popitem(last=False)
    return digest
