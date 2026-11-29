"""AutoCAD 2027 自动化核心桥接器。

核心技术结论（基于 AutoCAD 2027 中文版实测）：
1. 批处理与 DWG 转换/拆图首选 accoreconsole.exe + 核心 AutoLISP 文件交换。
2. 所有命令必须采用下划线全球命令名（_.SAVEAS, _.DXFOUT, _.-WBLOCK, _.LAYOUT, _.QUIT）。
3. accoreconsole 内部不提供 acad2027doc.lsp 的 (layoutlist)，必须使用 (dictsearch (namedobjdict) "ACAD_LAYOUT")。
4. ModelSpace 多图框拆分采用 Python(ezdxf) 精确计算句柄 + AutoLISP (handent) + _.-WBLOCK，彻底避开 ZOOM 视口裁剪漏选问题。
5. 借助纯 ASCII 临时中转工作目录支持任意含中文、空格或括号的原始 DWG 路径，并保证原文件只读不锁定。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.config import AutoCADConfig

logger = logging.getLogger("guoxuan.cad")

_DEFAULT_A3_LANDSCAPE = "ISO full bleed A3 (420.00 x 297.00 毫米)"
_DEFAULT_A3_PORTRAIT = "ISO full bleed A3 (297.00 x 420.00 毫米)"
_A3_PAPER_CACHE: Dict[str, Tuple[str, str]] = {}
_A3_CACHE_LOCK = threading.Lock()
# 调用方未显式指定超时时的安全上限：防止外部 AcCoreConsole 异常时无限期挂死
_AC_CORE_DEFAULT_TIMEOUT_CAP_SECONDS = 120
DIMENSION_EXPORT_VERSION = "DXFOUT_DECIMAL_16_V1"


@dataclass
class AcCoreResult:
    returncode: int
    stdout_preview: str
    output_files: List[str]
    timed_out: bool = False


@dataclass
class DwgDiagnostic:
    ok: bool
    acad_version: str = ""
    codepage: str = ""
    layouts: List[str] = field(default_factory=list)
    xrefs: List[Dict[str, str]] = field(default_factory=list)
    styles: List[Dict[str, str]] = field(default_factory=list)
    dxf_exported: bool = False
    error_message: str = ""
    stdout_preview: str = ""
    dimension_export_provenance: Optional[Dict[str, str]] = None


def is_valid_dwg_header(dwg_path: str | Path) -> Tuple[bool, str]:
    """校验文件是否具备合法 AutoCAD DWG 文件头魔数 (AC10xx) 与最小长度。"""
    p = Path(dwg_path)
    if not p.is_file():
        return False, "文件不存在"
    size = p.stat().st_size
    if size < 512:
        return False, f"文件过小 ({size} bytes)"
    with p.open("rb") as f:
        magic = f.read(6)
    try:
        header = magic.decode("ascii")
    except UnicodeDecodeError:
        return False, "文件头非有效 DWG 魔数"
    if not header.startswith("AC10"):
        return False, f"非 AutoCAD DWG 魔数: {header!r}"
    return True, header


def _terminate_process_tree(proc: "subprocess.Popen[bytes]", *, grace_seconds: float = 3.0) -> None:
    """强制终止 accoreconsole 及其派生子进程，并在 Windows 上释放其占用的文件句柄。

    accoreconsole.exe 会派生子核心进程；只 kill 直接子进程会留下孤儿进程继续占用
    staged_in.dwg，导致后续单图与临时目录清理一起卡死。
    """
    if proc is None:
        return
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=max(5.0, grace_seconds + 2.0),
                check=False,
                # 超时强杀同样隐藏控制台，避免界面处理期间闪出黑窗
                creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
            )
        except Exception:
            pass
    for killer in (proc.kill, proc.terminate):
        try:
            killer()
            break
        except Exception:
            continue
    try:
        proc.wait(timeout=grace_seconds)
    except Exception:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def _rmtree_with_retry(path: Path, *, attempts: int = 3, delay: float = 0.3) -> None:
    """删除临时目录；Windows 上子进程刚被强杀时句柄释放有延迟，需短暂重试。"""
    for i in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except Exception:
            if i == attempts - 1:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(delay)


class AcCoreConsoleRunner:
    """AutoCAD 2027 无界面核心控制台安全执行器。"""

    def __init__(self, config: AutoCADConfig, *, base_temp_dir: Optional[str | Path] = None) -> None:
        self.config = config
        self.base_temp_dir = Path(base_temp_dir).resolve() if base_temp_dir is not None else None
        self.last_split_diagnostics: Dict[str, Dict[str, Any]] = {}

    def _mk_temp_dir(self, prefix: str) -> Path:
        base = self.base_temp_dir
        if base is None:
            env_dir = os.environ.get("GDL_AUTOCAD_EXPORT_DIR", "").strip()
            if env_dir:
                base = Path(env_dir).resolve()
        if base is not None:
            base.mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
        return Path(tempfile.mkdtemp(prefix=prefix))

    def is_available(self) -> bool:
        return Path(self.config.accoreconsole_path).is_file()

    def run_script(
        self,
        script_lines: List[str],
        *,
        input_dwg: Optional[str | Path] = None,
        timeout_seconds: Optional[int] = None,
        work_dir: Optional[Path] = None,
        stdout_tail_chars: int = 2000,
    ) -> AcCoreResult:
        """在纯 ASCII 隔离工作目录安全执行 AutoCAD Script (.scr)。"""
        exe = Path(self.config.accoreconsole_path)
        if not exe.is_file():
            raise FileNotFoundError(f"未找到 accoreconsole.exe: {exe}")

        timeout = timeout_seconds or min(
            self.config.timeout_seconds or _AC_CORE_DEFAULT_TIMEOUT_CAP_SECONDS,
            _AC_CORE_DEFAULT_TIMEOUT_CAP_SECONDS,
        )
        own_tmp = work_dir is None
        tmp_dir = work_dir or self._mk_temp_dir(prefix="gdl_accore_")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            scr_path = tmp_dir / "job.scr"
            lines = list(script_lines)
            if not any("QUIT" in ln.upper() for ln in lines):
                lines.append("_.QUIT _Y")
            # 使用 Windows 本地代码页 (mbcs/CP936) 以支持含中文的布局名，同时兼顾纯 ASCII 脚本
            scr_path.write_text("\n".join(lines) + "\n", encoding="mbcs", errors="replace")

            cmd: List[str] = [str(exe)]
            if input_dwg is not None:
                dwg_p = Path(input_dwg).resolve()
                if not dwg_p.is_file():
                    raise FileNotFoundError(f"输入 DWG 不存在: {dwg_p}")
                # 只读与特殊中文路径安全策略：复制为纯 ASCII 短文件名 staged_in.dwg
                staged_dwg = tmp_dir / "staged_in.dwg"
                shutil.copy2(dwg_p, staged_dwg)
                cmd.extend(["/i", str(staged_dwg)])

            cmd.extend(["/s", str(scr_path)])
            if self.config.isolate_profile:
                cmd.extend(["/isolate", "gdl_runner", str(tmp_dir)])

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(tmp_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    # GUI 程序启动 accoreconsole 时必须隐藏控制台窗口：
                    # CREATE_NO_WINDOW 阻止弹出 cmd 黑窗；CREATE_NEW_PROCESS_GROUP
                    # 保留进程组语义，配合 _terminate_process_tree 整树回收。
                    creationflags=(
                        (
                            subprocess.CREATE_NEW_PROCESS_GROUP
                            | subprocess.CREATE_NO_WINDOW
                        )
                        if os.name == "nt"
                        else 0
                    ),
                )
            except FileNotFoundError:
                raise
            except OSError as exc:
                return AcCoreResult(
                    returncode=-1,
                    stdout_preview=f"AcCoreConsole 启动失败: {exc}",
                    output_files=[],
                    timed_out=False,
                )

            # 单图硬超时熔断：超时即强杀整个进程树并回收管道，保证单张坏图不会拖死整批队列。
            try:
                raw, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(proc)
                try:
                    raw, _ = proc.communicate(timeout=5)
                except Exception:
                    raw = b""
                return AcCoreResult(
                    returncode=-1,
                    stdout_preview=(
                        f"AcCoreConsole 单图硬超时（>{timeout}s）已熔断，并已强制清理子进程树"
                    ),
                    output_files=[],
                    timed_out=True,
                )

            raw = raw or b""
            if b"\x00" in raw[:400]:
                text = raw.decode("utf-16-le", errors="ignore")
            else:
                text = raw.decode("gbk", errors="replace")
            non_empty = "\n".join(line for line in text.splitlines() if line.strip())
            preview = non_empty[-stdout_tail_chars:] if stdout_tail_chars > 0 else non_empty
            return AcCoreResult(
                returncode=proc.returncode,
                stdout_preview=preview,
                output_files=[str(p) for p in tmp_dir.iterdir() if p.is_file()],
                timed_out=False,
            )
        finally:
            if own_tmp:
                _rmtree_with_retry(tmp_dir)

    def inspect_and_export_dxf(
        self,
        input_dwg: str | Path,
        out_dxf_path: str | Path,
        *,
        timeout_seconds: Optional[int] = None,
        record_dimension_provenance: bool = False,
    ) -> DwgDiagnostic:
        """探测 DWG 元数据（版本、布局、XREF、字体样式）并导出 R2018 DXF。"""
        header_ok, header_info = is_valid_dwg_header(input_dwg)
        if not header_ok:
            return DwgDiagnostic(ok=False, error_message=f"DWG 文件头校验失败: {header_info}")

        from core.hashing import sha256_file

        input_sha = sha256_file(input_dwg) if record_dimension_provenance else None
        tmp_dir = self._mk_temp_dir(prefix="gdl_dwg_insp_")
        try:
            diag_file = tmp_dir / "diag.txt"
            local_dxf = tmp_dir / "exported.dxf"
            diag_posix = diag_file.as_posix()
            dxf_posix = local_dxf.as_posix()

            lines = [
                '(defun gdl_layouts (/ d res) (setq d (dictsearch (namedobjdict) "ACAD_LAYOUT")) (foreach x d (if (= (car x) 3) (setq res (append res (list (cdr x)))))) res)',
                f'(setq gdl_f (open "{diag_posix}" "w"))',
                '(write-line (strcat "ACADVER=" (getvar "ACADVER")) gdl_f)',
                '(write-line (strcat "DWGCODEPAGE=" (getvar "DWGCODEPAGE")) gdl_f)',
                '(foreach lay (gdl_layouts) (write-line (strcat "LAYOUT=" lay) gdl_f))',
                # 检查外部参照 XREF (BLOCK 表 flags bit 4)
                '(setq blk (tblnext "BLOCK" T))',
                '(while blk (if (= (logand 4 (cdr (assoc 70 blk))) 4) (write-line (strcat "XREF=" (cdr (assoc 2 blk)) "|" (if (assoc 1 blk) (cdr (assoc 1 blk)) "")) gdl_f)) (setq blk (tblnext "BLOCK")))',
                # 检查文字样式字体
                '(setq st (tblnext "STYLE" T))',
                '(while st (write-line (strcat "STYLE=" (cdr (assoc 2 st)) "|" (if (assoc 3 st) (cdr (assoc 3 st)) "")) gdl_f) (setq st (tblnext "STYLE")))',
                '(close gdl_f)',
                f'_.DXFOUT "{dxf_posix}" 16',
                '_.QUIT _Y',
            ]
            res = self.run_script(
                lines,
                input_dwg=input_dwg,
                timeout_seconds=timeout_seconds,
                work_dir=tmp_dir,
            )
            if res.timed_out or res.returncode != 0 or not local_dxf.is_file():
                return DwgDiagnostic(
                    ok=False,
                    error_message="AutoCAD 无法正常打开或导出 DXF（可能文件损坏或版本不兼容或内部异常）",
                    stdout_preview=res.stdout_preview,
                )

            Path(out_dxf_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_dxf, out_dxf_path)

            diag = DwgDiagnostic(
                ok=True,
                dxf_exported=True,
                stdout_preview=res.stdout_preview,
            )
            if diag_file.is_file():
                for raw_ln in diag_file.read_text(encoding="gbk", errors="replace").splitlines():
                    if raw_ln.startswith("ACADVER="):
                        diag.acad_version = raw_ln.split("=", 1)[1].strip()
                    elif raw_ln.startswith("DWGCODEPAGE="):
                        diag.codepage = raw_ln.split("=", 1)[1].strip()
                    elif raw_ln.startswith("LAYOUT="):
                        diag.layouts.append(raw_ln.split("=", 1)[1].strip())
                    elif raw_ln.startswith("XREF="):
                        name, _, xpath = raw_ln.split("=", 1)[1].partition("|")
                        diag.xrefs.append(
                            {
                                "name": name,
                                "path": xpath,
                                "exists": str(Path(xpath).is_file()) if xpath else "False",
                            }
                        )
                    elif raw_ln.startswith("STYLE="):
                        sname, _, font = raw_ln.split("=", 1)[1].partition("|")
                        diag.styles.append({"name": sname, "font": font})
            if input_sha is not None:
                if sha256_file(input_dwg) != input_sha:
                    return DwgDiagnostic(ok=False, error_message="DWG 文件在尺寸证据导出期间发生变化")
                diag.dimension_export_provenance = {
                    "kind": "DWG_EXPORT",
                    "dwg_sha256": input_sha,
                    "dxf_sha256": sha256_file(out_dxf_path),
                    "autocad_version": diag.acad_version,
                    "export_parameters_version": DIMENSION_EXPORT_VERSION,
                    "entity_identity": "DXF_HANDLE",
                }
            return diag
        finally:
            _rmtree_with_retry(tmp_dir)

    def split_dwg_by_handle_sets(
        self,
        input_dwg: str | Path,
        jobs: List[Tuple[str, List[str]]],
        *,
        timeout_seconds: Optional[int] = None,
        frame_boxes: Optional[List[Optional[Tuple[float, float, float, float]]]] = None,
        out_diagnostics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, bool]:
        """在单次 AcCoreConsole 会话内按实体句柄集合 _.-WBLOCK 无损导出多张独立 DWG。

        frame_boxes 与 jobs 一一对应，给出每个图框的 (x1, y1, x2, y2)。
        Python 侧 safe_entity_bbox 对 REGION(面域) 算不出包围盒，面域不会进入
        handles；因此在 AutoCAD 侧用图框交叉窗口补选面域句柄，避免轮廓丢失。
        面域按句柄原样导出，不 EXPLODE、不改变句柄、不改变图纸语义。
        每次 WBLOCK 后追加 _.OOPS 恢复内存图纸实体，并使用图框左下角作为写块基点。
        """
        if not jobs:
            return {}

        tmp_dir = self._mk_temp_dir(prefix="gdl_dwg_wb_")
        results: Dict[str, bool] = {}
        job_diagnostics: Dict[str, Dict[str, Any]] = {}
        try:
            lines: List[str] = [
                '(if (/= (strcase (getvar "CTAB")) "MODEL") (setvar "CTAB" "Model"))',
                '(if (= (getvar "WORLDUCS") 0) (command "_.UCS" "_W"))',
            ]
            region_report = tmp_dir / 'regions_unassigned.txt'
            staged_map: List[Tuple[Path, Path]] = []
            for idx, (final_out, handles) in enumerate(jobs):
                local_out = tmp_dir / f"part_{idx}.dwg"
                staged_map.append((local_out, Path(final_out)))
                if not handles:
                    results[str(final_out)] = False
                    job_diagnostics[str(final_out)] = {
                        "job_index": idx,
                        "target_file": str(final_out),
                        "handles_count": 0,
                        "reason": "empty_selection",
                        "error": "实体句柄列表为空 (empty handles)",
                    }
                    continue
                lines.append("(setq gdl_ss (ssadd))")
                # 分组写 handle，防止单行 LISP 过长
                for i in range(0, len(handles), 25):
                    chunk = " ".join(f'"{h}"' for h in handles[i : i + 25])
                    lines.append(
                        f'(foreach h (list {chunk}) (if (setq e (handent h)) (ssadd e gdl_ss)))'
                    )
                # 面域补选：Python 算不出 REGION 的 bbox，用 AutoCAD 交叉窗口按图框范围补进来
                box = frame_boxes[idx] if frame_boxes and idx < len(frame_boxes) else None
                if box is not None:
                    x1, y1, x2, y2 = (float(v) for v in box)
                    polygon = f'(list (list {x1} {y1}) (list {x2} {y1}) (list {x2} {y2}) (list {x1} {y2}))'
                    lines.append('(setq gdl_region_filter \'((0 . "REGION")))')
                    lines.append(f'(setq gdl_reg (ssget "_CP" {polygon} gdl_region_filter))')
                    if len(jobs) > 1:
                        lines.extend([
                            f'(setq gdl_inside (ssget "_WP" {polygon} gdl_region_filter))',
                            f'(if gdl_reg (progn (setq gdl_i 0 gdl_file (open "{region_report.as_posix()}" "a")) '
                            '(while (< gdl_i (sslength gdl_reg)) (setq e (ssname gdl_reg gdl_i)) '
                            f'(if (and gdl_file (not (and gdl_inside (ssmemb e gdl_inside)))) '
                            f'(write-line (strcat "{idx} " (cdr (assoc 5 (entget e)))) gdl_file)) '
                            '(setq gdl_i (1+ gdl_i))) (if gdl_file (close gdl_file))))',
                            '(setq gdl_reg gdl_inside)',
                        ])
                    lines.extend(
                        [
                            '(if gdl_reg (progn (setq gdl_i 0) '
                            '(while (< gdl_i (sslength gdl_reg)) '
                            '(ssadd (ssname gdl_reg gdl_i) gdl_ss) '
                            '(setq gdl_i (1+ gdl_i)))))',
                        ]
                    )
                base_pt = (
                    f"(list {float(box[0])} {float(box[1])} 0.0)"
                    if box is not None
                    else "'(0 0 0)"
                )
                lines.append(
                    f'(if (> (sslength gdl_ss) 0) (progn (command "_.-WBLOCK" "{local_out.as_posix()}" "" {base_pt} gdl_ss "") (command "_.OOPS")))'
                )
            lines.append("_.QUIT _Y")

            res = self.run_script(
                lines,
                input_dwg=input_dwg,
                timeout_seconds=timeout_seconds or max(60, 15 * len(jobs)),
                work_dir=tmp_dir,
            )

            res_timed_out = bool(getattr(res, "timed_out", False))
            res_returncode = int(getattr(res, "returncode", 0))
            res_stdout = str(getattr(res, "stdout_preview", "") or "")

            ambiguous_regions: Dict[int, List[str]] = {}
            if region_report.is_file():
                for row in region_report.read_text(encoding='ascii').splitlines():
                    index, handle = row.split(maxsplit=1)
                    ambiguous_regions.setdefault(int(index), []).append(handle)

            for idx, (local_out, final_out) in enumerate(staged_map):
                final_str = str(final_out)
                handles = jobs[idx][1] if idx < len(jobs) else []
                diag: Dict[str, Any] = {
                    "job_index": idx,
                    "target_file": final_str,
                    "handles_count": len(handles),
                    "returncode": res_returncode,
                    "timed_out": res_timed_out,
                }
                if idx in ambiguous_regions:
                    diag['ambiguous_region_handles'] = ambiguous_regions[idx]
                if not handles:
                    diag["reason"] = "empty_selection"
                    diag["error"] = "实体句柄列表为空 (empty handles)"
                    logger.warning(
                        "split_dwg_by_handle_sets job failed [empty_selection]: %s",
                        final_str,
                        extra={"diag": diag},
                    )
                    results[final_str] = False
                    job_diagnostics[final_str] = diag
                    continue

                if res_timed_out:
                    diag["reason"] = "accore_timeout"
                    diag["error"] = f"AcCoreConsole 执行超时 (> {timeout_seconds or max(60, 15 * len(jobs))}s)"
                    diag["stdout_tail"] = res_stdout[-500:] if res_stdout else ""
                    logger.warning(
                        "split_dwg_by_handle_sets job failed [accore_timeout]: %s (tail: %s)",
                        final_str,
                        diag["stdout_tail"],
                        extra={"diag": diag},
                    )
                    results[final_str] = False
                    job_diagnostics[final_str] = diag
                    continue

                if not local_out.is_file():
                    diag["reason"] = "file_not_created"
                    diag["error"] = "WBLOCK 未生成目标文件 (file not created)"
                    diag["stdout_tail"] = res_stdout[-500:] if res_stdout else ""
                    logger.warning(
                        "split_dwg_by_handle_sets job failed [file_not_created]: %s (rc=%d, tail: %s)",
                        final_str,
                        res_returncode,
                        diag["stdout_tail"],
                        extra={"diag": diag},
                    )
                    results[final_str] = False
                    job_diagnostics[final_str] = diag
                    continue

                ok_hdr, hdr_info = is_valid_dwg_header(local_out)
                if ok_hdr:
                    final_out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(local_out, final_out)
                    results[final_str] = True
                    diag["reason"] = "ok"
                    job_diagnostics[final_str] = diag
                else:
                    diag["reason"] = "header_invalid"
                    diag["error"] = f"DWG 文件头校验失败: {hdr_info}"
                    diag["stdout_tail"] = res_stdout[-500:] if res_stdout else ""
                    logger.warning(
                        "split_dwg_by_handle_sets job failed [header_invalid]: %s (info: %s, tail: %s)",
                        final_str,
                        hdr_info,
                        diag["stdout_tail"],
                        extra={"diag": diag},
                    )
                    results[final_str] = False
                    job_diagnostics[final_str] = diag

            self.last_split_diagnostics = job_diagnostics
            if out_diagnostics is not None:
                out_diagnostics.update(job_diagnostics)
            return results
        finally:
            _rmtree_with_retry(tmp_dir)

    def split_dwg_by_layout(
        self,
        input_dwg: str | Path,
        target_layout: str,
        out_dwg_path: str | Path,
        *,
        timeout_seconds: Optional[int] = None,
    ) -> bool:
        """保留指定 Layout 与 ModelSpace 底图、删除其余 Layout 后保存独立 DWG。"""
        tmp_dir = self._mk_temp_dir(prefix="gdl_dwg_lay_")
        try:
            local_out = tmp_dir / "layout_out.dwg"
            safe_lay = target_layout.replace('"', '\\"')
            lines = [
                '(defun gdl_layouts (/ d res) (setq d (dictsearch (namedobjdict) "ACAD_LAYOUT")) (foreach x d (if (= (car x) 3) (setq res (append res (list (cdr x)))))) res)',
                f'(setvar "CTAB" "{safe_lay}")',
                f'(foreach lay (gdl_layouts) (if (and (/= lay "Model") (/= lay "{safe_lay}")) (command "_.LAYOUT" "_D" lay)))',
                f'(command "_.SAVEAS" "2018" "{local_out.as_posix()}")',
                "_.QUIT _Y",
            ]
            self.run_script(
                lines,
                input_dwg=input_dwg,
                timeout_seconds=timeout_seconds,
                work_dir=tmp_dir,
            )
            ok_hdr, _ = is_valid_dwg_header(local_out) if local_out.is_file() else (False, "")
            if ok_hdr:
                Path(out_dwg_path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(local_out, out_dwg_path)
                return True
            return False
        finally:
            _rmtree_with_retry(tmp_dir)

    def _get_a3_paper_names(self, sample_dwg: Path) -> Tuple[str, str]:
        """探测并缓存当前 AutoCAD DWG To PDF.pc3 驱动支持的 A3 横向/竖向纸张精确名称。"""
        cache_key = str(Path(self.config.accoreconsole_path).resolve())
        with _A3_CACHE_LOCK:
            cached = _A3_PAPER_CACHE.get(cache_key)
        if cached is not None:
            return cached

        land = _DEFAULT_A3_LANDSCAPE
        port = _DEFAULT_A3_PORTRAIT
        try:
            res = self.run_script(
                [
                    "_.-PLOT",
                    "_Yes",
                    "Model",
                    "DWG To PDF.pc3",
                    "?",
                    "",
                    "_No",
                    "_.QUIT _Y",
                ],
                input_dwg=sample_dwg,
                timeout_seconds=min(35, self.config.timeout_seconds),
                stdout_tail_chars=0,
            )
            names = re.findall(r'"([^"]*A3[^"]*)"', res.stdout_preview)
            if names:
                def _pick(w_str: str, h_str: str, fallback: str) -> str:
                    for tier in ("full bleed", "expand", "iso"):
                        for n in names:
                            low = n.lower()
                            if tier in low and w_str in n and h_str in n:
                                if n.index(w_str) < n.index(h_str):
                                    return n
                    return fallback

                land = _pick("420", "297", land)
                port = _pick("297", "420", port)
        except Exception:
            pass

        with _A3_CACHE_LOCK:
            _A3_PAPER_CACHE[cache_key] = (land, port)
        return land, port

    @staticmethod
    def _is_rendered_pixmap_blank(pix) -> bool:
        """检查光栅化后的预览像素是否为空白纯底图。"""
        samples = getattr(pix, "samples", None)
        n = int(getattr(pix, "n", 0) or 0)
        w = int(getattr(pix, "width", 0) or 0)
        h = int(getattr(pix, "height", 0) or 0)
        if not samples or n < 3 or w <= 0 or h <= 0:
            return True
        arr = np.frombuffer(samples, dtype=np.uint8)
        expected = w * h * n
        if arr.size < expected:
            return True
        rgb = arr[:expected].reshape((h, w, n))[:, :, :3]
        bg = rgb[0, 0].astype(np.int16)
        diff = np.max(np.abs(rgb.astype(np.int16) - bg), axis=2)
        non_bg = int(np.count_nonzero(diff >= 12))
        return non_bg < 16

    def render_dwg_preview(
        self,
        input_dwg: str | Path,
        out_png_path: str | Path,
        *,
        layout_name: str = "Model",
        clip_bbox: Optional[Tuple[float, float, float, float]] = None,
        title_roi: Optional[List[float]] = None,
        long_edge_px: int = 2000,
        timeout_seconds: Optional[int] = None,
        _allow_extents_retry: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """通过 AutoCAD 2027 原生 _.-PLOT 输出 PDF 并光栅化为保真静态预览 PNG。"""
        if not self.is_available():
            return None
        ok_hdr, _ = is_valid_dwg_header(input_dwg)
        if not ok_hdr:
            return None

        dwg_p = Path(input_dwg).resolve()
        paper_land, paper_port = self._get_a3_paper_names(dwg_p)

        tmp_dir = self._mk_temp_dir(prefix="gdl_dwg_plot_")
        try:
            pdf_out = tmp_dir / "preview.pdf"
            meta_out = tmp_dir / "plot_meta.txt"
            safe_tab = layout_name.replace('"', '\\"')
            safe_pl = paper_land.replace('"', '\\"')
            safe_pp = paper_port.replace('"', '\\"')

            has_clip = bool(
                clip_bbox is not None
                and len(clip_bbox) == 4
                and clip_bbox[2] > clip_bbox[0]
                and clip_bbox[3] > clip_bbox[1]
            )
            cx1, cy1, cx2, cy2 = clip_bbox if has_clip else (0.0, 0.0, 0.0, 0.0)

            lisp = f'''
(defun gdl_layouts (/ d res)
  (setq d (dictsearch (namedobjdict) "ACAD_LAYOUT"))
  (foreach x d (if (= (car x) 3) (setq res (append res (list (cdr x))))))
  res
)
(setvar "BACKGROUNDPLOT" 0)
(setvar "CMDDIA" 0)
(setvar "FILEDIA" 0)
(setq gdl_tab "{safe_tab}")
(if (not (member gdl_tab (gdl_layouts))) (setq gdl_tab (getvar "CTAB")))
(setvar "CTAB" gdl_tab)
(if (and (/= (strcase (getvar "CTAB")) "MODEL") (> (getvar "CVPORT") 1)) (command "_.PSPACE"))
(if (and (= (strcase (getvar "CTAB")) "MODEL") (= (getvar "WORLDUCS") 0)) (command "_.UCS" "_W"))
(command "_.ZOOM" "_E")
(setq gdl_emin (getvar "EXTMIN"))
(setq gdl_emax (getvar "EXTMAX"))
(setq gdl_ext_ok (and gdl_emin gdl_emax (< (car gdl_emin) (car gdl_emax)) (< (cadr gdl_emin) (cadr gdl_emax)) (< (- (car gdl_emax) (car gdl_emin)) 1e12) (< (- (cadr gdl_emax) (cadr gdl_emin)) 1e12)))
(setq gdl_has_clip {"T" if has_clip else "nil"})
(setq gdl_cx1 {cx1:.6f} gdl_cy1 {cy1:.6f} gdl_cx2 {cx2:.6f} gdl_cy2 {cy2:.6f})
(setq gdl_use_win nil)
(setq gdl_clip_shifted nil)
(if gdl_has_clip
  (progn
    (setq gdl_cw (max 1e-3 (- gdl_cx2 gdl_cx1)))
    (setq gdl_ch (max 1e-3 (- gdl_cy2 gdl_cy1)))
    (setq gdl_ext_inside
      (and gdl_ext_ok
           (>= (car gdl_emin) (- gdl_cx1 (* 0.25 gdl_cw)))
           (<= (car gdl_emax) (+ gdl_cx2 (* 0.25 gdl_cw)))
           (>= (cadr gdl_emin) (- gdl_cy1 (* 0.25 gdl_ch)))
           (<= (cadr gdl_emax) (+ gdl_cy2 (* 0.25 gdl_ch)))))
    (setq gdl_ext_overlaps
      (and gdl_ext_ok
           (<= (car gdl_emin) (+ gdl_cx2 (* 0.15 gdl_cw)))
           (>= (car gdl_emax) (- gdl_cx1 (* 0.15 gdl_cw)))
           (<= (cadr gdl_emin) (+ gdl_cy2 (* 0.15 gdl_ch)))
           (>= (cadr gdl_emax) (- gdl_cy1 (* 0.15 gdl_ch)))))
    (cond
      (gdl_ext_inside
        (setq gdl_bx1 (min gdl_cx1 (car gdl_emin)))
        (setq gdl_by1 (min gdl_cy1 (cadr gdl_emin)))
        (setq gdl_bx2 (max gdl_cx2 (car gdl_emax)))
        (setq gdl_by2 (max gdl_cy2 (cadr gdl_emax))))
      (gdl_ext_overlaps
        (setq gdl_bx1 gdl_cx1 gdl_by1 gdl_cy1 gdl_bx2 gdl_cx2 gdl_by2 gdl_cy2))
      (gdl_ext_ok
        (setq gdl_bx1 (car gdl_emin) gdl_by1 (cadr gdl_emin) gdl_bx2 (car gdl_emax) gdl_by2 (cadr gdl_emax))
        (setq gdl_clip_shifted T))
      (T
        (setq gdl_bx1 gdl_cx1 gdl_by1 gdl_cy1 gdl_bx2 gdl_cx2 gdl_by2 gdl_cy2))
    )
    (setq gdl_pad 0.04)
    (setq gdl_use_win T)
  )
  (if gdl_ext_ok
    (progn
      (setq gdl_bx1 (car gdl_emin) gdl_by1 (cadr gdl_emin) gdl_bx2 (car gdl_emax) gdl_by2 (cadr gdl_emax))
      (setq gdl_pad 0.05)
      (setq gdl_use_win T)
    )
  )
)
(if gdl_use_win
  (progn
    (setq gdl_bw (max 1e-3 (- gdl_bx2 gdl_bx1)))
    (setq gdl_bh (max 1e-3 (- gdl_by2 gdl_by1)))
    (setq gdl_wx1 (- gdl_bx1 (* gdl_bw gdl_pad)))
    (setq gdl_wy1 (- gdl_by1 (* gdl_bh gdl_pad)))
    (setq gdl_wx2 (+ gdl_bx2 (* gdl_bw gdl_pad)))
    (setq gdl_wy2 (+ gdl_by2 (* gdl_bh gdl_pad)))
    (setq gdl_is_land (>= (- gdl_wx2 gdl_wx1) (- gdl_wy2 gdl_wy1)))
  )
  (setq gdl_is_land T)
)
(setq gdl_paper (if gdl_is_land "{safe_pl}" "{safe_pp}"))
(setq gdl_orient (if gdl_is_land "_Landscape" "_Portrait"))
(setq gdl_ctb (if (= (getvar "PSTYLEMODE") 1) "monochrome.ctb" "monochrome.stb"))
(setq gdl_mf (open "{meta_out.as_posix()}" "w"))
(write-line (strcat "CTAB=" (getvar "CTAB")) gdl_mf)
(write-line (strcat "USE_WIN=" (if gdl_use_win "1" "0")) gdl_mf)
(write-line (strcat "CLIP_SHIFTED=" (if gdl_clip_shifted "1" "0")) gdl_mf)
(if gdl_ext_ok
  (write-line (strcat "EXT=" (rtos (car gdl_emin) 2 6) "," (rtos (cadr gdl_emin) 2 6) "," (rtos (car gdl_emax) 2 6) "," (rtos (cadr gdl_emax) 2 6)) gdl_mf)
)
(if gdl_use_win
  (write-line (strcat "WIN=" (rtos gdl_wx1 2 6) "," (rtos gdl_wy1 2 6) "," (rtos gdl_wx2 2 6) "," (rtos gdl_wy2 2 6)) gdl_mf)
)
(close gdl_mf)
(if (= (strcase (getvar "CTAB")) "MODEL")
  (if gdl_use_win
    (command "_.-PLOT" "_Yes" (getvar "CTAB") "DWG To PDF.pc3" gdl_paper "_Millimeters" gdl_orient "_No" "_Window" (list gdl_wx1 gdl_wy1) (list gdl_wx2 gdl_wy2) "_Fit" "_Center" "_Yes" gdl_ctb "_Yes" "_A" "{pdf_out.as_posix()}" "_No" "_Yes")
    (command "_.-PLOT" "_Yes" (getvar "CTAB") "DWG To PDF.pc3" gdl_paper "_Millimeters" gdl_orient "_No" "_Extents" "_Fit" "_Center" "_Yes" gdl_ctb "_Yes" "_A" "{pdf_out.as_posix()}" "_No" "_Yes")
  )
  (if gdl_use_win
    (command "_.-PLOT" "_Yes" (getvar "CTAB") "DWG To PDF.pc3" gdl_paper "_Millimeters" gdl_orient "_No" "_Window" (list gdl_wx1 gdl_wy1) (list gdl_wx2 gdl_wy2) "_Fit" "_Center" "_Yes" gdl_ctb "_Yes" "_No" "_No" "_No" "{pdf_out.as_posix()}" "_No" "_Yes")
    (command "_.-PLOT" "_Yes" (getvar "CTAB") "DWG To PDF.pc3" gdl_paper "_Millimeters" gdl_orient "_No" "_Extents" "_Fit" "_Center" "_Yes" gdl_ctb "_Yes" "_No" "_No" "_No" "{pdf_out.as_posix()}" "_No" "_Yes")
  )
)
(command "_.QUIT" "_Y")
'''
            lines = [ln.strip() for ln in lisp.splitlines() if ln.strip()]
            res = self.run_script(
                lines,
                input_dwg=dwg_p,
                timeout_seconds=timeout_seconds or self.config.timeout_seconds,
                work_dir=tmp_dir,
            )
            if res.timed_out or not pdf_out.is_file() or pdf_out.stat().st_size < 100:
                return None

            import pymupdf

            pdoc = pymupdf.open(str(pdf_out))
            try:
                if len(pdoc) == 0:
                    return None
                page = pdoc[0]
                pw_pt = float(page.rect.width)
                ph_pt = float(page.rect.height)
                if pw_pt <= 0 or ph_pt <= 0:
                    return None
                scale_px = max(0.5, float(long_edge_px) / max(pw_pt, ph_pt))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale_px, scale_px), alpha=False)
                if self._is_rendered_pixmap_blank(pix):
                    if has_clip and _allow_extents_retry:
                        return self.render_dwg_preview(
                            dwg_p,
                            out_png_path,
                            layout_name=layout_name,
                            clip_bbox=None,
                            title_roi=None,
                            long_edge_px=long_edge_px,
                            timeout_seconds=timeout_seconds,
                            _allow_extents_retry=False,
                        )
                    return None
                out_p = Path(out_png_path)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                pix.save(str(out_p))
                png_w, png_h = int(pix.width), int(pix.height)
            finally:
                pdoc.close()

            win_bounds: Optional[Tuple[float, float, float, float]] = None
            ext_bounds: Optional[Tuple[float, float, float, float]] = None
            clip_shifted = False
            if meta_out.is_file():
                for raw_ln in meta_out.read_text(encoding="gbk", errors="replace").splitlines():
                    if raw_ln.startswith("CLIP_SHIFTED="):
                        clip_shifted = raw_ln.split("=", 1)[1].strip() == "1"
                    elif raw_ln.startswith("EXT="):
                        parts = raw_ln.split("=", 1)[1].split(",")
                        if len(parts) == 4:
                            try:
                                ex1, ey1, ex2, ey2 = (float(v) for v in parts)
                                if ex2 > ex1 and ey2 > ey1:
                                    ext_bounds = (ex1, ey1, ex2, ey2)
                            except ValueError:
                                ext_bounds = None
                    elif raw_ln.startswith("WIN="):
                        parts = raw_ln.split("=", 1)[1].split(",")
                        if len(parts) == 4:
                            try:
                                wx1, wy1, wx2, wy2 = (float(v) for v in parts)
                                if wx2 > wx1 and wy2 > wy1:
                                    win_bounds = (wx1, wy1, wx2, wy2)
                            except ValueError:
                                win_bounds = None

            frame_norm_bbox: Optional[List[float]] = None
            title_norm_bbox: Optional[List[float]] = None
            if win_bounds is not None:
                wx1, wy1, wx2, wy2 = win_bounds
                win_w = max(1e-6, wx2 - wx1)
                win_h = max(1e-6, wy2 - wy1)
                fit_s = min(pw_pt / win_w, ph_pt / win_h)
                off_x = (pw_pt - win_w * fit_s) / 2.0
                off_y = (ph_pt - win_h * fit_s) / 2.0

                def _to_norm(rx1: float, ry1: float, rx2: float, ry2: float) -> List[float]:
                    nx1 = (off_x + (rx1 - wx1) * fit_s) / pw_pt
                    nx2 = (off_x + (rx2 - wx1) * fit_s) / pw_pt
                    ny1 = 1.0 - (off_y + (ry2 - wy1) * fit_s) / ph_pt
                    ny2 = 1.0 - (off_y + (ry1 - wy1) * fit_s) / ph_pt
                    return [
                        round(max(0.0, min(1.0, min(nx1, nx2))), 5),
                        round(max(0.0, min(1.0, min(ny1, ny2))), 5),
                        round(max(0.0, min(1.0, max(nx1, nx2))), 5),
                        round(max(0.0, min(1.0, max(ny1, ny2))), 5),
                    ]

                if has_clip:
                    if clip_shifted and ext_bounds is not None:
                        ex1, ey1, ex2, ey2 = ext_bounds
                        cw = max(1e-6, cx2 - cx1)
                        ch = max(1e-6, cy2 - cy1)
                        ew = ex2 - ex1
                        eh = ey2 - ey1
                        if 0.6 <= (ew / cw) <= 1.65 and 0.6 <= (eh / ch) <= 1.65:
                            dx = ((ex1 + ex2) - (cx1 + cx2)) * 0.5
                            dy = ((ey1 + ey2) - (cy1 + cy2)) * 0.5
                            frame_norm_bbox = _to_norm(cx1 + dx, cy1 + dy, cx2 + dx, cy2 + dy)
                            if title_roi and len(title_roi) == 4:
                                title_norm_bbox = _to_norm(
                                    float(title_roi[0]) + dx,
                                    float(title_roi[1]) + dy,
                                    float(title_roi[2]) + dx,
                                    float(title_roi[3]) + dy,
                                )
                        else:
                            frame_norm_bbox = _to_norm(ex1, ey1, ex2, ey2)
                    else:
                        frame_norm_bbox = _to_norm(cx1, cy1, cx2, cy2)
                        if title_roi and len(title_roi) == 4:
                            title_norm_bbox = _to_norm(
                                float(title_roi[0]),
                                float(title_roi[1]),
                                float(title_roi[2]),
                                float(title_roi[3]),
                            )
                elif title_roi and len(title_roi) == 4 and not clip_shifted:
                    title_norm_bbox = _to_norm(
                        float(title_roi[0]),
                        float(title_roi[1]),
                        float(title_roi[2]),
                        float(title_roi[3]),
                    )

            return {
                "preview_size": [png_w, png_h],
                "frame_norm_bbox": frame_norm_bbox,
                "title_norm_bbox": title_norm_bbox,
                "render_engine": "autocad_plot_pdf",
            }
        finally:
            _rmtree_with_retry(tmp_dir)

    def _batch_plot_lisp_lines(
        self,
        *,
        job: Dict[str, Any],
        paper_land: str,
        paper_port: str,
        pdf_out: Path,
        meta_out: Path,
    ) -> Tuple[List[str], bool]:
        """生成单个预览任务的 PLOT LISP 行，参数与 render_dwg_preview 完全一致。"""
        layout_name = str(job.get("layout_name") or "Model")
        clip_bbox = job.get("clip_bbox")
        title_roi = job.get("title_roi")
        has_clip = bool(
            clip_bbox is not None
            and len(clip_bbox) == 4
            and clip_bbox[2] > clip_bbox[0]
            and clip_bbox[3] > clip_bbox[1]
        )
        cx1, cy1, cx2, cy2 = clip_bbox if has_clip else (0.0, 0.0, 0.0, 0.0)
        safe_tab = layout_name.replace('"', '\\"')
        safe_pl = paper_land.replace('"', '\\"')
        safe_pp = paper_port.replace('"', '\\"')

        lisp = f'''
(defun gdl_layouts (/ d res)
  (setq d (dictsearch (namedobjdict) "ACAD_LAYOUT"))
  (foreach x d (if (= (car x) 3) (setq res (append res (list (cdr x))))))
  res
)
(setvar "BACKGROUNDPLOT" 0)
(setvar "CMDDIA" 0)
(setvar "FILEDIA" 0)
(setq gdl_tab "{safe_tab}")
(if (not (member gdl_tab (gdl_layouts))) (setq gdl_tab (getvar "CTAB")))
(setvar "CTAB" gdl_tab)
(if (and (/= (strcase (getvar "CTAB")) "MODEL") (> (getvar "CVPORT") 1)) (command "_.PSPACE"))
(if (and (= (strcase (getvar "CTAB")) "MODEL") (= (getvar "WORLDUCS") 0)) (command "_.UCS" "_W"))
(command "_.ZOOM" "_E")
(setq gdl_emin (getvar "EXTMIN"))
(setq gdl_emax (getvar "EXTMAX"))
(setq gdl_ext_ok (and gdl_emin gdl_emax (< (car gdl_emin) (car gdl_emax)) (< (cadr gdl_emin) (cadr gdl_emax)) (< (- (car gdl_emax) (car gdl_emin)) 1e12) (< (- (cadr gdl_emax) (cadr gdl_emin)) 1e12)))
(setq gdl_has_clip {"T" if has_clip else "nil"})
(setq gdl_cx1 {cx1:.6f} gdl_cy1 {cy1:.6f} gdl_cx2 {cx2:.6f} gdl_cy2 {cy2:.6f})
(setq gdl_use_win nil)
(setq gdl_clip_shifted nil)
(if gdl_has_clip
  (progn
    (setq gdl_cw (max 1e-3 (- gdl_cx2 gdl_cx1)))
    (setq gdl_ch (max 1e-3 (- gdl_cy2 gdl_cy1)))
    (setq gdl_ext_inside
      (and gdl_ext_ok
           (>= (car gdl_emin) (- gdl_cx1 (* 0.25 gdl_cw)))
           (<= (car gdl_emax) (+ gdl_cx2 (* 0.25 gdl_cw)))
           (>= (cadr gdl_emin) (- gdl_cy1 (* 0.25 gdl_ch)))
           (<= (cadr gdl_emax) (+ gdl_cy2 (* 0.25 gdl_ch)))))
    (setq gdl_ext_overlaps
      (and gdl_ext_ok
           (<= (car gdl_emin) (+ gdl_cx2 (* 0.15 gdl_cw)))
           (>= (car gdl_emax) (- gdl_cx1 (* 0.15 gdl_cw)))
           (<= (cadr gdl_emin) (+ gdl_cy2 (* 0.15 gdl_ch)))
           (>= (cadr gdl_emax) (- gdl_cy1 (* 0.15 gdl_ch)))))
    (cond
      (gdl_ext_inside
        (setq gdl_bx1 (min gdl_cx1 (car gdl_emin)))
        (setq gdl_by1 (min gdl_cy1 (cadr gdl_emin)))
        (setq gdl_bx2 (max gdl_cx2 (car gdl_emax)))
        (setq gdl_by2 (max gdl_cy2 (cadr gdl_emax))))
      (gdl_ext_overlaps
        (setq gdl_bx1 gdl_cx1 gdl_by1 gdl_cy1 gdl_bx2 gdl_cx2 gdl_by2 gdl_cy2))
      (gdl_ext_ok
        (setq gdl_bx1 (car gdl_emin) gdl_by1 (cadr gdl_emin) gdl_bx2 (car gdl_emax) gdl_by2 (cadr gdl_emax))
        (setq gdl_clip_shifted T))
      (T
        (setq gdl_bx1 gdl_cx1 gdl_by1 gdl_cy1 gdl_bx2 gdl_cx2 gdl_by2 gdl_cy2))
    )
    (setq gdl_pad 0.04)
    (setq gdl_use_win T)
  )
  (if gdl_ext_ok
    (progn
      (setq gdl_bx1 (car gdl_emin) gdl_by1 (cadr gdl_emin) gdl_bx2 (car gdl_emax) gdl_by2 (cadr gdl_emax))
      (setq gdl_pad 0.05)
      (setq gdl_use_win T)
    )
  )
)
(if gdl_use_win
  (progn
    (setq gdl_bw (max 1e-3 (- gdl_bx2 gdl_bx1)))
    (setq gdl_bh (max 1e-3 (- gdl_by2 gdl_by1)))
    (setq gdl_wx1 (- gdl_bx1 (* gdl_bw gdl_pad)))
    (setq gdl_wy1 (- gdl_by1 (* gdl_bh gdl_pad)))
    (setq gdl_wx2 (+ gdl_bx2 (* gdl_bw gdl_pad)))
    (setq gdl_wy2 (+ gdl_by2 (* gdl_bh gdl_pad)))
    (setq gdl_is_land (>= (- gdl_wx2 gdl_wx1) (- gdl_wy2 gdl_wy1)))
  )
  (setq gdl_is_land T)
)
(setq gdl_paper (if gdl_is_land "{safe_pl}" "{safe_pp}"))
(setq gdl_orient (if gdl_is_land "_Landscape" "_Portrait"))
(setq gdl_ctb (if (= (getvar "PSTYLEMODE") 1) "monochrome.ctb" "monochrome.stb"))
(setq gdl_mf (open "{meta_out.as_posix()}" "w"))
(write-line (strcat "CTAB=" (getvar "CTAB")) gdl_mf)
(write-line (strcat "USE_WIN=" (if gdl_use_win "1" "0")) gdl_mf)
(write-line (strcat "CLIP_SHIFTED=" (if gdl_clip_shifted "1" "0")) gdl_mf)
(if gdl_ext_ok
  (write-line (strcat "EXT=" (rtos (car gdl_emin) 2 6) "," (rtos (cadr gdl_emin) 2 6) "," (rtos (car gdl_emax) 2 6) "," (rtos (cadr gdl_emax) 2 6)) gdl_mf)
)
(if gdl_use_win
  (write-line (strcat "WIN=" (rtos gdl_wx1 2 6) "," (rtos gdl_wy1 2 6) "," (rtos gdl_wx2 2 6) "," (rtos gdl_wy2 2 6)) gdl_mf)
)
(close gdl_mf)
(setq gdl_model (= (strcase (getvar "CTAB")) "MODEL"))
(setq gdl_area (if gdl_use_win
  (list "_Window" (list gdl_wx1 gdl_wy1) (list gdl_wx2 gdl_wy2))
  (list "_Extents")
))
(setq gdl_plot_args (append
  (list "_.-PLOT" "_Yes" (getvar "CTAB") "DWG To PDF.pc3" gdl_paper "_Millimeters" gdl_orient "_No")
  gdl_area
  (list "_Fit" "_Center" "_Yes" gdl_ctb)
  (if gdl_model (list "_Yes" "_A") (list "_No" "_No" "_No"))
  (list "{pdf_out.as_posix()}" "_No" "_Yes")
))
(apply 'command gdl_plot_args)
'''
        return [ln.strip() for ln in lisp.splitlines() if ln.strip()], has_clip

    def _rasterize_batch_pdf(
        self,
        *,
        pdf_out: Path,
        meta_out: Path,
        out_png_path: str | Path,
        clip_bbox: Optional[Tuple[float, float, float, float]],
        title_roi: Optional[List[float]],
        long_edge_px: int,
    ) -> Optional[Dict[str, Any]]:
        """把一次 PLOT 产出的 PDF 栅格化为 PNG；参数与单图渲染一致。"""
        import pymupdf

        if not pdf_out.is_file() or pdf_out.stat().st_size < 100:
            return None
        pdoc = pymupdf.open(str(pdf_out))
        try:
            if len(pdoc) == 0:
                return None
            page = pdoc[0]
            pw_pt = float(page.rect.width)
            ph_pt = float(page.rect.height)
            if pw_pt <= 0 or ph_pt <= 0:
                return None
            scale_px = max(0.5, float(long_edge_px) / max(pw_pt, ph_pt))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale_px, scale_px), alpha=False)
            if self._is_rendered_pixmap_blank(pix):
                return None
            out_p = Path(out_png_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            pix.save(str(out_p))
            png_w, png_h = int(pix.width), int(pix.height)
        finally:
            pdoc.close()

        win_bounds: Optional[Tuple[float, float, float, float]] = None
        ext_bounds: Optional[Tuple[float, float, float, float]] = None
        clip_shifted = False
        if meta_out.is_file():
            for raw_ln in meta_out.read_text(encoding="gbk", errors="replace").splitlines():
                if raw_ln.startswith("CLIP_SHIFTED="):
                    clip_shifted = raw_ln.split("=", 1)[1].strip() == "1"
                elif raw_ln.startswith("EXT="):
                    parts = raw_ln.split("=", 1)[1].split(",")
                    if len(parts) == 4:
                        try:
                            ex1, ey1, ex2, ey2 = (float(v) for v in parts)
                            if ex2 > ex1 and ey2 > ey1:
                                ext_bounds = (ex1, ey1, ex2, ey2)
                        except ValueError:
                            ext_bounds = None
                elif raw_ln.startswith("WIN="):
                    parts = raw_ln.split("=", 1)[1].split(",")
                    if len(parts) == 4:
                        try:
                            wx1, wy1, wx2, wy2 = (float(v) for v in parts)
                            if wx2 > wx1 and wy2 > wy1:
                                win_bounds = (wx1, wy1, wx2, wy2)
                        except ValueError:
                            win_bounds = None

        frame_norm_bbox: Optional[List[float]] = None
        title_norm_bbox: Optional[List[float]] = None
        if win_bounds is not None:
            wx1, wy1, wx2, wy2 = win_bounds
            win_w = max(1e-6, wx2 - wx1)
            win_h = max(1e-6, wy2 - wy1)
            fit_s = min(pw_pt / win_w, ph_pt / win_h)
            off_x = (pw_pt - win_w * fit_s) / 2.0
            off_y = (ph_pt - win_h * fit_s) / 2.0

            def _to_norm(rx1: float, ry1: float, rx2: float, ry2: float) -> List[float]:
                nx1 = (off_x + (rx1 - wx1) * fit_s) / pw_pt
                nx2 = (off_x + (rx2 - wx1) * fit_s) / pw_pt
                ny1 = 1.0 - (off_y + (ry2 - wy1) * fit_s) / ph_pt
                ny2 = 1.0 - (off_y + (ry1 - wy1) * fit_s) / ph_pt
                return [
                    round(max(0.0, min(1.0, min(nx1, nx2))), 5),
                    round(max(0.0, min(1.0, min(ny1, ny2))), 5),
                    round(max(0.0, min(1.0, max(nx1, nx2))), 5),
                    round(max(0.0, min(1.0, max(ny1, ny2))), 5),
                ]

            has_clip = bool(
                clip_bbox is not None
                and len(clip_bbox) == 4
                and clip_bbox[2] > clip_bbox[0]
                and clip_bbox[3] > clip_bbox[1]
            )
            if has_clip:
                cx1, cy1, cx2, cy2 = clip_bbox
                if clip_shifted and ext_bounds is not None:
                    ex1, ey1, ex2, ey2 = ext_bounds
                    cw = max(1e-6, cx2 - cx1)
                    ch = max(1e-6, cy2 - cy1)
                    ew = ex2 - ex1
                    eh = ey2 - ey1
                    if 0.6 <= (ew / cw) <= 1.65 and 0.6 <= (eh / ch) <= 1.65:
                        dx = ((ex1 + ex2) - (cx1 + cx2)) * 0.5
                        dy = ((ey1 + ey2) - (cy1 + cy2)) * 0.5
                        frame_norm_bbox = _to_norm(cx1 + dx, cy1 + dy, cx2 + dx, cy2 + dy)
                        if title_roi and len(title_roi) == 4:
                            title_norm_bbox = _to_norm(
                                float(title_roi[0]) + dx, float(title_roi[1]) + dy,
                                float(title_roi[2]) + dx, float(title_roi[3]) + dy,
                            )
                    else:
                        frame_norm_bbox = _to_norm(ex1, ey1, ex2, ey2)
                else:
                    frame_norm_bbox = _to_norm(cx1, cy1, cx2, cy2)
                    if title_roi and len(title_roi) == 4:
                        title_norm_bbox = _to_norm(
                            float(title_roi[0]), float(title_roi[1]),
                            float(title_roi[2]), float(title_roi[3]),
                        )
            elif title_roi and len(title_roi) == 4 and not clip_shifted:
                title_norm_bbox = _to_norm(
                    float(title_roi[0]), float(title_roi[1]),
                    float(title_roi[2]), float(title_roi[3]),
                )

        return {
            "preview_size": [png_w, png_h],
            "frame_norm_bbox": frame_norm_bbox,
            "title_norm_bbox": title_norm_bbox,
            "render_engine": "autocad_plot_pdf",
        }

    def render_dwg_previews_batch(
        self,
        src_dwg: str | Path,
        jobs: List[Dict[str, Any]],
        *,
        long_edge_px: int = 2000,
        timeout_seconds: Optional[int] = None,
    ) -> Dict[str, Optional[Dict[str, Any]]]:
        """在同一次 AcCoreConsole 会话内批量渲染多个拆分 DWG 的主预览。

        每个 job 仍使用自己的 out_dwg 与 render_dwg_preview 完全相同的 PLOT 参数，
        仅把多个文档放进同一会话（依次打开）以消除重复冷启动。任一 job 未产出
        PDF 时，仅对该失败项回退单图渲染，稳定性不倒退。
        """
        results: Dict[str, Optional[Dict[str, Any]]] = {}
        if not jobs or not self.is_available():
            return results

        # 只有带有效 clip_bbox 的 job 能在源 DWG 上按图框窗口 PLOT；
        # 无 clip 的 job 不能和别的图框共用源 DWG 全图，交给单图兜底。
        valid: List[Tuple[str, Dict[str, Any]]] = []
        fallback: List[Tuple[str, Dict[str, Any]]] = []
        for job in jobs:
            key = str(job.get("thumb_png"))
            out_dwg = job.get("out_dwg")
            clip = job.get("clip_bbox")
            has_clip = bool(
                clip is not None and len(clip) == 4
                and clip[2] > clip[0] and clip[3] > clip[1]
            )
            if out_dwg is None or not Path(out_dwg).is_file():
                results[key] = None
            elif not has_clip:
                fallback.append((key, job))
            else:
                valid.append((key, job))
        for key, _ in fallback:
            results[key] = None
        if not valid:
            for key, job in fallback:
                try:
                    results[key] = self.render_dwg_preview(
                        job["out_dwg"], job["thumb_png"],
                        layout_name=str(job.get("layout_name") or "Model"),
                        clip_bbox=job.get("clip_bbox"), title_roi=job.get("title_roi"),
                    )
                except Exception:
                    results[key] = None
            return results

        sample = Path(src_dwg) if Path(src_dwg).is_file() else Path(valid[0][1]["out_dwg"])
        paper_land, paper_port = self._get_a3_paper_names(sample)
        tmp_dir = self._mk_temp_dir(prefix="gdl_dwg_plot_batch_")
        try:
            # 同一次会话只打开源 DWG，按各 job 的 clip_bbox 依次 PLOT；不在会话中
            # _.OPEN 切换文档（accoreconsole 会在 OPEN 后中断后续脚本导致批量失败）。
            # 源 DWG 与拆分件共享同一 Model 空间坐标系，clip window 一致即几何一致。
            lines: List[str] = []
            for idx, (_, job) in enumerate(valid):
                job_lines, _ = self._batch_plot_lisp_lines(
                    job=job,
                    paper_land=paper_land,
                    paper_port=paper_port,
                    pdf_out=tmp_dir / f"preview_{idx}.pdf",
                    meta_out=tmp_dir / f"plot_meta_{idx}.txt",
                )
                lines.extend(job_lines)
            lines.append("_.QUIT _Y")

            res = self.run_script(
                lines,
                input_dwg=sample,
                timeout_seconds=timeout_seconds or max(120, 18 * len(valid)),
                work_dir=tmp_dir,
            )
            if getattr(res, "timed_out", False):
                for key, _ in valid:
                    results[key] = None
            else:
                for idx, (key, job) in enumerate(valid):
                    results[key] = self._rasterize_batch_pdf(
                        pdf_out=tmp_dir / f"preview_{idx}.pdf",
                        meta_out=tmp_dir / f"plot_meta_{idx}.txt",
                        out_png_path=job["thumb_png"],
                        clip_bbox=job.get("clip_bbox"),
                        title_roi=job.get("title_roi"),
                        long_edge_px=long_edge_px,
                    )
        finally:
            _rmtree_with_retry(tmp_dir)

        for key, job in valid:
            if results.get(key) is None:
                try:
                    results[key] = self.render_dwg_preview(
                        job["out_dwg"],
                        job["thumb_png"],
                        layout_name=str(job.get("layout_name") or "Model"),
                        clip_bbox=job.get("clip_bbox"),
                        title_roi=job.get("title_roi"),
                    )
                except Exception:
                    results[key] = None
        return results
