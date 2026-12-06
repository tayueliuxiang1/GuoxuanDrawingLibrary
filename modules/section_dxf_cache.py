"""Verified local DWG export reuse for the section review worker."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import platform
import shutil
import threading
import time
import zipfile

from core.hashing import sha256_file
from modules.autocad_bridge import DIMENSION_EXPORT_VERSION

MAX_ARTIFACT_BYTES = 128 * 2**20
MAX_CACHE_BYTES = 512 * 2**20
TTL_SECONDS = 30 * 86400
LOCK_STRIPES = 32


@lru_cache(maxsize=12)
def _console_version(path, stat_stamp):
    del stat_stamp
    if os.name != "nt":
        return None
    import win32api
    import pywintypes

    try:
        info = win32api.GetFileVersionInfo(path, "\\")
    except pywintypes.error:
        return None
    high,low = info["FileVersionMS"],info["FileVersionLS"]
    return ".".join(str(value) for value in (high>>16, high&65535, low>>16, low&65535))


def cache_identity(source_sha256, runner):
    import ezdxf
    from modules import autocad_bridge, profile_dimensions

    try:
        console = Path(runner.config.accoreconsole_path).resolve(strict=True)
        stat = console.stat()
        stamp = (stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
        version = _console_version(str(console),stamp)
        if not version:
            return None
        return dict(schema=1,source_sha256=source_sha256,console=str(console),console_version=version,
                    console_stamp=list(stamp),host=platform.node(),isolate_profile=runner.config.isolate_profile,
                    export_parameters_version=DIMENSION_EXPORT_VERSION,
                    exporter_sha256=sha256_file(autocad_bridge.__file__),
                    parser_sha256=sha256_file(profile_dimensions.__file__),ezdxf_version=ezdxf.__version__)
    except (OSError,RuntimeError,KeyError,ImportError):
        return None


_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.Lock:
    # Windows 文件锁按进程持有，不能串行化同进程内的线程；补一把进程内锁。
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(str(path.resolve()), threading.Lock())


@contextmanager
def _lock(path, timeout):
    if path.is_symlink():
        raise OSError("Invalid DXF cache lock")
    with _thread_lock(path), path.open("a+b") as fd:
        deadline = time.monotonic()+timeout
        while True:
            fd.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic()>=deadline:
                    raise TimeoutError("DXF cache lock timed out")
                time.sleep(.075)
        try:
            yield
        finally:
            fd.seek(0)
            if os.name == "nt":
                msvcrt.locking(fd.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(fd,fcntl.LOCK_UN)


def _valid_provenance(meta, identity):
    return (
        isinstance(meta, dict)
        and meta.get("kind") == "DWG_EXPORT"
        and meta.get("dwg_sha256") == identity["source_sha256"]
        and bool(meta.get("autocad_version"))
        and meta.get("export_parameters_version") == identity["export_parameters_version"]
        and meta.get("entity_identity") == "DXF_HANDLE"
    )


def _load(entry, identity, dxf):
    if entry.is_symlink():
        return None
    try:
        if time.time()-entry.stat().st_mtime>TTL_SECONDS:
            return None
        with zipfile.ZipFile(entry) as packed:
            if sorted(packed.namelist()) != ["export.dxf","manifest.json"]:
                return None
            if (packed.getinfo("manifest.json").file_size>16384
                    or not 0<packed.getinfo("export.dxf").file_size<=MAX_ARTIFACT_BYTES):
                return None
            manifest = json.loads(packed.read("manifest.json"))
            meta = manifest["provenance"]
            if manifest["identity"]!=identity or not _valid_provenance(meta,identity):
                return None
            with packed.open("export.dxf") as data, dxf.open("wb") as out:
                shutil.copyfileobj(data,out)
        if sha256_file(dxf)==meta.get("dxf_sha256"):
            return meta
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, EOFError, zipfile.BadZipFile):
        pass
    return None


def _publish(entry, identity, provenance, dxf, temporary):
    if not _valid_provenance(provenance,identity) or dxf.stat().st_size>MAX_ARTIFACT_BYTES:
        return
    with temporary.open("xb") as stream:
        with zipfile.ZipFile(stream,"w") as packed:
            packed.writestr("manifest.json",json.dumps(dict(identity=identity,provenance=provenance)))
            packed.write(dxf,"export.dxf")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary,entry)


def _prune(root, current):
    kept = []
    now = time.time()
    for path in root.glob("*.zip"):
        if path.is_symlink() or len(path.stem)!=64 or any(c not in "0123456789abcdef" for c in path.stem):
            continue
        try:
            stat = path.stat()
            if now-stat.st_mtime>TTL_SECONDS and path!=current:
                path.unlink(missing_ok=True)
            else:
                kept.append((stat.st_mtime,stat.st_size,path))
        except OSError:
            continue
    total = sum(size for _,size,_ in kept)
    for _,size,path in sorted(kept):
        if total<=MAX_CACHE_BYTES:
            break
        if path==current:
            continue
        try:
            path.unlink(missing_ok=True)
            total -= size
        except OSError:
            pass


def can_reuse_native_document(doc):
    """Use only self-contained DXFs. External assets cannot share a cache key."""
    if any(block.block.dxf.get("flags",0)&(4|8|16|32) for block in doc.blocks):
        return False
    return not any(entity.dxftype() in {"IMAGE","IMAGEDEF","PDFUNDERLAY","DWFUNDERLAY","DGNUNDERLAY",
                                        "OLE2FRAME","ACAD_PROXY_ENTITY","POINTCLOUD","POINTCLOUDEX"}
                   for entity in doc.entitydb.values())


def read_native_dwg(source, expected, runner, workspace, guard, collect):
    """Export without touching source, and return the existing collector contract."""
    import ezdxf

    identity = cache_identity(expected,runner)
    with TemporaryDirectory(prefix="sec_",dir=workspace) as directory, ExitStack() as stack:
        temp = Path(directory)
        dxf = temp/"output.dxf"
        entry = None
        if identity:
            key = sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
            cache = workspace/".section_dxf_cache"
            try:
                guard.assert_writable(cache,operation="section_dimension_cache")
                if cache.is_symlink():
                    raise OSError("Invalid DXF cache directory")
                cache.mkdir(exist_ok=True)
                stripe = int(key[:2],16)%LOCK_STRIPES
                stack.enter_context(_lock(cache/f"stripe_{stripe}.lock",min(runner.config.timeout_seconds or 60,120)+5))
                entry = cache/(key+".zip")
            except OSError:
                pass

        if entry:
            provenance = _load(entry,identity,dxf)
            if provenance:
                try:
                    value, self_contained = collect(dxf, provenance)
                except (OSError, ValueError, ezdxf.DXFError):
                    pass
                else:
                    if value[1] is None and self_contained:
                        return value if sha256_file(source) == expected else ([], "STALE_EVIDENCE")

        dxf.unlink(missing_ok=True)

        copy = temp/"input.dwg"
        shutil.copyfile(source,copy)
        if sha256_file(copy)!=expected:
            return [],"STALE_EVIDENCE"
        result = runner.inspect_and_export_dxf(copy,dxf,record_dimension_provenance=True)
        provenance = result.dimension_export_provenance
        if not result.ok or not provenance or provenance.get("dwg_sha256")!=expected:
            return [],"SOURCE_PARSE_FAILED"
        value, self_contained = collect(dxf,provenance)
        if sha256_file(source)!=expected:
            return [],"STALE_EVIDENCE"
        if (entry and value[1] is None and self_contained and not result.xrefs
                and identity==cache_identity(expected,runner)):
            with suppress(OSError):
                _publish(entry,identity,provenance,dxf,temp/"publish.tmp")
                _prune(entry.parent,entry)
        return value

