"""统一路径策略与 Win32 句柄身份验证模块（默认拒绝未知路径）。

设计要点：
1. 覆盖全部 19 个受控业务 PathScope 及 QSETTINGS 隔离配置路径。
2. 默认拒绝所有未登记白名单路径（Default-Deny）。
3. 在 Windows 上利用 CreateFile(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
   与 GetFileInformationByHandle 获取 Volume Serial Number、64 位 File ID、硬链接计数与重解析点属性，
   显式拦截 NTFS Junction、符号链接绕过及硬链接穿透。
4. 诚实边界：对于仅接受文件路径字符串的黑盒进程（Excel COM、AutoCAD、SQLite C 底层），
   无法消除校验与打开之间微秒级 OS 层 TOCTOU 窗口；应用层通过排他锁 + 隔离副本 + 操作前后
   FileIdentity/SHA-256 复核最小化风险，完整物理防御依赖 VM_TEST 账户/磁盘隔离。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import stat
from types import MappingProxyType
from typing import Iterable, Mapping, Optional

# Win32 标准标志位常量（实测 win32con 未暴露 FILE_FLAG_OPEN_REPARSE_POINT，故显式定义）
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


class PathSecurityError(PermissionError):
    """检测到符号链接、目录联接（Junction）、硬链接别名或越界路径访问时抛出。"""


class UnauthorizedPathError(PermissionError):
    """目标路径不在当前运行环境允许的白名单作用域内时抛出（默认拒绝）。"""


class PathScope(str, Enum):
    DATABASE = "database"
    WAL = "wal"
    SHM = "shm"
    OFFICIAL_LIBRARY = "official_library"
    PENDING_REVIEW = "pending_review"
    DRAWING_SOURCE = "drawing_source"
    DRAWING_OUTPUT = "drawing_output"
    SECTION_CACHE = "section_cache"
    OCR_CACHE = "ocr_cache"
    EXCEL_LEDGER = "excel_ledger"
    ADMISSION_JOURNAL = "admission_journal"
    REJECTED_CLEANUP = "rejected_cleanup"
    BACKUP = "backup"
    RESTORE = "restore"
    LOGS = "logs"
    TEMP = "temp"
    AUTOCAD_EXPORT = "autocad_export"
    HTML_SYNC = "html_sync"
    AUDIT = "audit"
    QSETTINGS = "qsettings"


class AccessMode(str, Enum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    EXECUTE = "execute"


@dataclass(frozen=True)
class FileIdentity:
    """文件或目录的底层卷与索引身份快照。"""

    volume_serial: int
    file_id: int
    link_count: int
    attributes: int
    size: int
    is_reparse_point: bool

    @property
    def disk_key(self) -> tuple[int, int]:
        return (self.volume_serial, self.file_id)


@dataclass(frozen=True)
class AuthorizedPath:
    """通过 PathPolicy 校验并绑定作用域与身份的授权路径。"""

    path: Path
    scope: PathScope
    access: AccessMode
    identity: Optional[FileIdentity] = None


def _normalize_casefold(path: Path) -> str:
    s = str(path.resolve(strict=False))
    return s.casefold() if os.name == "nt" else s


def inspect_handle_identity(path: Path, *, follow_reparse: bool = False) -> Optional[FileIdentity]:
    """通过 Win32 句柄查询 Volume Serial Number、64 位 File ID 与重解析点属性。

    若路径尚不存在返回 None；在非 Windows 环境回退 os.lstat。
    """
    p = Path(path)
    if not p.exists() and not p.is_symlink():
        # 对于悬空符号链接/Junction，仍尝试 lstat
        try:
            os.lstat(p)
        except OSError:
            return None

    if os.name != "nt":
        st = os.stat(p) if follow_reparse else os.lstat(p)
        return FileIdentity(
            volume_serial=int(st.st_dev),
            file_id=int(st.st_ino),
            link_count=int(st.st_nlink),
            attributes=0,
            size=int(st.st_size),
            is_reparse_point=stat.S_ISLNK(st.st_mode),
        )

    import pywintypes
    import win32file

    flags = _FILE_FLAG_BACKUP_SEMANTICS
    if not follow_reparse:
        flags |= _FILE_FLAG_OPEN_REPARSE_POINT

    try:
        handle = win32file.CreateFile(
            str(p),
            0,  # 仅查询元数据，不需要读写数据权限，不触发写锁冲突
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE,
            None,
            win32file.OPEN_EXISTING,
            flags,
            None,
        )
    except pywintypes.error:
        return None

    try:
        info = win32file.GetFileInformationByHandle(handle)
        attrs = int(info[0])
        vol_serial = int(info[4])
        size = (int(info[5]) << 32) | int(info[6])
        links = int(info[7])
        file_id = (int(info[8]) << 32) | int(info[9])
        return FileIdentity(
            volume_serial=vol_serial,
            file_id=file_id,
            link_count=links,
            attributes=attrs,
            size=size,
            is_reparse_point=bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT),
        )
    finally:
        win32file.CloseHandle(handle)


def collect_protected_identities(paths: Iterable[Path]) -> frozenset[tuple[int, int]]:
    """收集受保护关键文件/根目录的底层 (volume_serial, file_id) 集合，用于拦截硬链接别名穿透。"""
    identities: set[tuple[int, int]] = set()
    for item in paths:
        p = Path(item)
        if not p.exists():
            continue
        ident = inspect_handle_identity(p, follow_reparse=False)
        if ident is not None:
            identities.add(ident.disk_key)
    return frozenset(identities)


class PathPolicy:
    """统一默认拒绝路径策略引擎。"""

    def __init__(
        self,
        *,
        mode_name: str,
        allowed_roots: Mapping[PathScope, tuple[Path, ...]],
        readonly_roots: tuple[Path, ...] = (),
        denied_roots: tuple[Path, ...] = (),
        allow_html_sync: bool = False,
        protected_identities: frozenset[tuple[int, int]] = frozenset(),
        strict_unknown_deny: bool = True,
    ) -> None:
        self.mode_name = mode_name
        self.allowed_roots: Mapping[PathScope, tuple[Path, ...]] = MappingProxyType(
            {scope: tuple(Path(p).resolve(strict=False) for p in roots) for scope, roots in allowed_roots.items()}
        )
        self.readonly_roots: tuple[Path, ...] = tuple(Path(p).resolve(strict=False) for p in readonly_roots)
        self.denied_roots: tuple[Path, ...] = tuple(Path(p).resolve(strict=False) for p in denied_roots)
        self.allow_html_sync = bool(allow_html_sync)
        self.protected_identities = protected_identities
        self.strict_unknown_deny = bool(strict_unknown_deny)

    @staticmethod
    def assert_no_reparse_ancestors(target: Path) -> None:
        """从最浅层级到目标路径逐级检测符号链接与 NTFS 目录联接（Junction）。"""
        abs_raw = Path(os.path.abspath(str(target)))
        chain = list(reversed(abs_raw.parents)) + [abs_raw]
        for node in chain:
            if len(node.parts) <= 1:
                continue
            ident = inspect_handle_identity(node, follow_reparse=False)
            if ident is not None and ident.is_reparse_point:
                raise PathSecurityError(f"安全拦截：路径包含符号链接或目录联接 (Reparse Point) -> {node}")
            try:
                if node.is_symlink():
                    raise PathSecurityError(f"安全拦截：路径包含符号链接 -> {node}")
            except OSError:
                pass

    def _is_under_any(self, resolved: Path, roots: tuple[Path, ...]) -> bool:
        for root in roots:
            if resolved == root or resolved.is_relative_to(root):
                return True
        return False

    def authorize_runtime_scope_root(self, scope: PathScope, target_root: str | Path) -> Path:
        """仅在生产模式下允许运行时更新正式入库/待审目录授权，测试及受保护路径严格禁止。"""
        if self.mode_name != "PRODUCTION":
            raise PathSecurityError(f"安全拦截：当前模式 ({self.mode_name}) 禁止动态扩展目录作用域")
        if scope not in {PathScope.OFFICIAL_LIBRARY, PathScope.PENDING_REVIEW}:
            raise PathSecurityError(f"安全拦截：不允许运行时修改作用域 {scope.value}")

        resolved = Path(target_root).expanduser().resolve(strict=False)
        PathPolicy.assert_no_reparse_ancestors(resolved)
        if self._is_under_any(resolved, self.readonly_roots + self.denied_roots):
            raise UnauthorizedPathError(f"安全拦截：禁止将 {scope.value} 指向只读或受保护目录 -> {resolved}")

        current = self.allowed_roots.get(scope, ())
        updated = tuple(dict.fromkeys((*current, resolved)))
        self.allowed_roots = MappingProxyType({**self.allowed_roots, scope: updated})
        return resolved

    def assert_no_protected_hardlink(self, target: Path, *, access: AccessMode, scope: PathScope) -> Optional[FileIdentity]:
        """校验目标文件不存在指向受保护资产或高风险跨区硬链接。"""
        ident = inspect_handle_identity(target, follow_reparse=False)
        if ident is None:
            return None
        if ident.is_reparse_point:
            raise PathSecurityError(f"安全拦截：目标本身为重解析点/符号链接 -> {target}")
        if access in (AccessMode.WRITE, AccessMode.DELETE) and ident.link_count > 1:
            if ident.disk_key in self.protected_identities:
                raise PathSecurityError(f"安全拦截：目标通过硬链接绑定至受保护资产 (FileID={ident.file_id}) -> {target}")
            if scope in {
                PathScope.DATABASE,
                PathScope.WAL,
                PathScope.SHM,
                PathScope.EXCEL_LEDGER,
                PathScope.OFFICIAL_LIBRARY,
                PathScope.ADMISSION_JOURNAL,
                PathScope.AUDIT,
            }:
                raise PathSecurityError(
                    f"安全拦截：{scope.value} 域核心文件禁止存在多硬链接别名 (links={ident.link_count}) -> {target}"
                )
        return ident

    def assert_same_volume(self, src: Path, dst_parent: Path) -> None:
        """核验源路径与目标父目录位于同一文件系统卷（通过 Volume Serial Number）。"""
        src_id = inspect_handle_identity(src, follow_reparse=False)
        dst_id = inspect_handle_identity(dst_parent, follow_reparse=False)
        if src_id is not None and dst_id is not None:
            if src_id.volume_serial != dst_id.volume_serial:
                raise PathSecurityError(
                    f"同卷校验失败：源卷 {src_id.volume_serial:#x} != 目标卷 {dst_id.volume_serial:#x}"
                )
            return
        if src.resolve().stat().st_dev != dst_parent.resolve().stat().st_dev:
            raise PathSecurityError("同卷校验失败：源路径与目标目录跨越不同磁盘卷")

    @staticmethod
    def _is_trusted_windows_powershell(resolved: Path) -> bool:
        """仅允许 Windows 系统目录下的受信任 powershell.exe。"""
        import os

        if os.name != "nt":
            return False
        roots: list[str] = []
        for env_key in ("SystemRoot", "WINDIR"):
            value = (os.environ.get(env_key) or "").strip()
            if value and value not in roots:
                roots.append(value)
        if not roots:
            roots.append(r"C:\Windows")
        trusted_paths: set[str] = set()
        for root in roots:
            base = Path(root).resolve(strict=False)
            for sys_dir in ("System32", "SysWOW64"):
                trusted_paths.add(
                    str(base / sys_dir / "WindowsPowerShell" / "v1.0" / "powershell.exe").casefold()
                )
        return str(resolved).casefold() in trusted_paths

    def authorize(
        self,
        raw_path: str | Path,
        *,
        scope: PathScope,
        access: AccessMode,
        must_exist: bool = False,
    ) -> AuthorizedPath:
        """对任意路径执行规范化、重解析点检查、黑/白名单域校验与硬链接核验。"""
        raw_str = str(raw_path or "").strip()
        if not raw_str:
            raise UnauthorizedPathError(f"空路径被拒绝访问 scope={scope.value}")

        candidate = Path(raw_str).expanduser()
        self.assert_no_reparse_ancestors(candidate)
        resolved = candidate.resolve(strict=False)

        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"受控路径不存在: {resolved}")

        if scope == PathScope.HTML_SYNC and not self.allow_html_sync:
            raise UnauthorizedPathError(f"运行模式 {self.mode_name} 禁止访问或执行 HTML 同步模块: {resolved}")

        if self._is_under_any(resolved, self.denied_roots):
            raise PathSecurityError(f"安全拦截：路径位于当前模式 [{self.mode_name}] 绝对禁区 -> {resolved}")

        if access in (AccessMode.WRITE, AccessMode.DELETE, AccessMode.EXECUTE):
            if scope != PathScope.HTML_SYNC and self._is_under_any(resolved, self.readonly_roots):
                raise PathSecurityError(f"安全拦截：禁止对只读保护路径执行 {access.value} -> {resolved}")

        scope_roots = self.allowed_roots.get(scope, ())
        is_allowed_system_powershell = (
            scope == PathScope.HTML_SYNC
            and access == AccessMode.EXECUTE
            and self.allow_html_sync
            and self._is_trusted_windows_powershell(resolved)
        )
        if self.strict_unknown_deny and not (
            self._is_under_any(resolved, scope_roots) or is_allowed_system_powershell
        ):
            raise UnauthorizedPathError(
                f"默认拒绝未知路径：[{resolved}] 不属于 [{self.mode_name}] 允许的 {scope.value} 白名单"
            )

        ident = self.assert_no_protected_hardlink(resolved, access=access, scope=scope)
        return AuthorizedPath(path=resolved, scope=scope, access=access, identity=ident)
