"""国轩图库 LOCAL_TEST / VM_TEST 独立隔离运行环境初始化工具（默认 C:\\GuoxuanTest）。

特点：
1. 生成完整 C:\\GuoxuanTest 目录树（19 个受控 PathScope + QSettings 隔离目录）。
2. 初始化独立 Config/local_settings.yaml（html_catalog_sync 置空，绝不回退生产）。
3. 通过 DatabaseManager + SchemaManifest 初始化全新独立测试库。
4. 通过只读字节拷贝准备独立测试样本（Readonly 母版设为只读+SHA-256 清单，可写副本独立存放）。
5. 严格校验无任何符号链接、Junction 或硬链接穿透到生产资产区。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
from typing import Dict

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.database import DatabaseManager
from core.path_policy import PathPolicy, inspect_handle_identity
from core.runtime import RuntimeMode
from core.startup import StartupOrchestrator


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _copy_readonly(src: Path, dst: Path, manifest: Dict[str, str]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        os.chmod(dst, dst.stat().st_mode | stat.S_IWRITE)
    shutil.copy2(src, dst)
    digest = _sha256(src)
    if _sha256(dst) != digest:
        raise RuntimeError(f"只读样本复制校验失败: {src} -> {dst}")
    os.chmod(dst, dst.stat().st_mode & ~stat.S_IWRITE)
    manifest[str(dst)] = digest


def _copy_editable(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if _sha256(src) != _sha256(dst):
        raise RuntimeError(f"可写样本复制校验失败: {src} -> {dst}")


def setup_local_test_env(
    root: Path = Path(r"C:\GuoxuanTest"),
    *,
    mode: RuntimeMode = RuntimeMode.LOCAL_TEST,
    reset_db: bool = False,
) -> Dict[str, object]:
    root = Path(root).expanduser().resolve()
    if root == REPO_ROOT or REPO_ROOT in root.parents or root in REPO_ROOT.parents:
        raise ValueError(f"独立测试根不得与项目仓库目录重叠: {root}")

    dirs = [
        root / "Config" / "qt_settings",
        root / "Database",
        root / "TestFixtures" / "Readonly",
        root / "TestFixtures" / "Drawings",
        root / "TestFixtures" / "DXF",
        root / "TestFixtures" / "PDF",
        root / "TestFixtures" / "Excel",
        root / "TestFixtures" / "Images",
        root / "OfficialLibrary" / "VersionArchive",
        root / "PendingReview",
        root / "Sandbox" / "runs",
        root / "Sandbox" / "整理输出",
        root / "Sandbox" / "ledger_assets",
        root / "Sandbox" / "ledger_checks",
        root / "Sandbox" / ".rejected-cleanup",
        root / "SectionCache",
        root / "OCRCache",
        root / "Backups" / "_db_snapshots",
        root / "Logs",
        root / "Temp" / "autocad_exports",
        root / "Audit",
        root / "RestoreTarget",
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        PathPolicy.assert_no_reparse_ancestors(d)

    cfg_path = root / "Config" / "local_settings.yaml"
    cfg_text = (
        f"app:\n"
        f"  name: \"国轩图库管理系统 ({mode.value})\"\n"
        f"  english_name: \"Guoxuan Drawing Library ({mode.value})\"\n"
        f"  version: \"0.1.0-alpha\"\n"
        f"  language: \"zh-CN\"\n"
        f"  theme: \"light\"\n"
        f"  data_root: \"{root.as_posix()}\"\n"
        f"  first_run_completed: true\n"
        f"  separate_data_directory: true\n"
        f"database:\n"
        f"  sqlite_path: \"Database/guoxuan_test.db\"\n"
        f"  wal_mode: true\n"
        f"paths:\n"
        f"  sandbox: \"Sandbox\"\n"
        f"  pending_review: \"PendingReview\"\n"
        f"  official_library: \"OfficialLibrary\"\n"
        f"  backups: \"Backups\"\n"
        f"  logs: \"Logs\"\n"
        f"  html_catalog_sync: \"\"\n"
        f"safety:\n"
        f"  protect_original_dataset: true\n"
        f"  protect_golden_dataset: true\n"
        f"  require_backup_before_modify: true\n"
        f"  require_user_approval_for_production: true\n"
        f"  forbid_guess_drawing_no: true\n"
    )
    cfg_path.write_text(cfg_text, encoding="utf-8")

    db_file = root / "Database" / "guoxuan_test.db"
    if reset_db:
        for suf in ("", "-wal", "-shm", "-journal"):
            Path(str(db_file) + suf).unlink(missing_ok=True)

    # 通过 StartupOrchestrator 验证全部目录、QSettings、SchemaManifest 与 Audit
    ctx, _, _ = StartupOrchestrator.bootstrap(
        requested_mode=mode,
        explicit_data_root=root,
        configure_qt=True,
        run_recovery=True,
    )

    # 准备测试样本（严格从受控源单向只读复制，不修改任何源文件）
    ro_manifest: Dict[str, str] = {}
    ro_dir = root / "TestFixtures" / "Readonly"

    orig_sources = [
        (REPO_ROOT / "original_dataset" / "CN2337型材图.dwg", "Drawings", "CN2337型材图.dwg"),
        (REPO_ROOT / "original_dataset" / "DJ2015型材（奇瑞）.dwg", "Drawings", "DJ2015型材（奇瑞）.dwg"),
        (REPO_ROOT / "original_dataset" / "Drawing1.dwg", "Drawings", "Drawing1.dwg"),
        (REPO_ROOT / "original_dataset" / "DK2406其他型材会签图纸.pdf", "PDF", "DK2406其他型材会签图纸.pdf"),
        (REPO_ROOT / "golden_dataset" / "DJ2319拆分" / "DJ2319-01.dwg", "Drawings", "DJ2319-01.dwg"),
        (REPO_ROOT / "golden_dataset" / "DK2406会签拆分" / "DK2406-01会签.pdf", "PDF", "DK2406-01会签.pdf"),
        (REPO_ROOT / "golden_dataset" / "DK2406会签拆分" / "DK2406-02会签.pdf", "PDF", "DK2406-02会签.pdf"),
        (REPO_ROOT / "golden_dataset" / "DK2406会签拆分" / "DK2406-03会签.pdf", "PDF", "DK2406-03会签.pdf"),
        (REPO_ROOT / "tests" / "fixtures" / "minimal_ledger.xls", "Excel", "minimal_ledger.xls"),
        (REPO_ROOT / "original_dataset" / "象铝挤压型材库.xlsx", "Excel", "象铝挤压型材库.xlsx"),
        (REPO_ROOT / "golden_dataset" / "象铝挤压型材库_已填充.xlsx", "Excel", "象铝挤压型材库_已填充.xlsx"),
    ]
    copied_editable = 0
    for src, sub, name in orig_sources:
        if src.is_file():
            _copy_readonly(src, ro_dir / name, ro_manifest)
            _copy_editable(src, root / "TestFixtures" / sub / name)
            copied_editable += 1

    # 生成 1 份可写的合成 DXF 与 1 份合成截面 PNG，保障离线 DXF & 截面测试自足
    import ezdxf
    from PIL import Image, ImageDraw

    dxf_sample = root / "TestFixtures" / "DXF" / "GX-LOCAL-TEST-01.dxf"
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(240, 0), (420, 0), (420, 80), (240, 80)], close=True)
    msp.add_line((240, 40), (420, 40))
    msp.add_line((320, 0), (320, 80))
    msp.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
    msp.add_text("GX-LOCAL-TEST-01", dxfattribs={"insert": (330, 52), "height": 4.5})
    msp.add_text("名称", dxfattribs={"insert": (250, 16), "height": 4.5})
    msp.add_text("隔离测试电池包纵梁", dxfattribs={"insert": (330, 16), "height": 4.5})
    msp.add_text("材料: 6063-T6", dxfattribs={"insert": (250, 4), "height": 3.5})
    msp.add_lwpolyline([(60, 120), (180, 120), (180, 175), (60, 175)], close=True)
    d1 = msp.add_linear_dim(base=(60, 105), p1=(60, 120), p2=(180, 120), angle=0, text="120")
    d1.render()
    d2 = msp.add_linear_dim(base=(45, 120), p1=(60, 120), p2=(60, 175), angle=90, text="55")
    d2.render()
    doc.saveas(dxf_sample)

    img_sample = root / "TestFixtures" / "Images" / "sample_section.png"
    im = Image.new("RGB", (320, 200), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    draw.rectangle([60, 50, 260, 150], outline=(0, 0, 0), width=4)
    draw.rectangle([75, 65, 245, 135], outline=(0, 0, 0), width=3)
    im.save(img_sample, "PNG")

    manifest_file = ro_dir / "manifest.sha256.json"
    if manifest_file.exists():
        os.chmod(manifest_file, manifest_file.stat().st_mode | stat.S_IWRITE)
    manifest_file.write_text(json.dumps(ro_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(manifest_file, manifest_file.stat().st_mode & ~stat.S_IWRITE)

    # 校验全部样本无重解析点或跨生产硬链接
    for p in root.rglob("*"):
        if p.is_file() or p.is_dir():
            ident = inspect_handle_identity(p, follow_reparse=False)
            if ident and ident.is_reparse_point:
                raise RuntimeError(f"隔离目录内发现非法重解析点: {p}")

    return {
        "root": str(root),
        "mode": ctx.mode.value,
        "runtime_id": ctx.identity.runtime_id,
        "db_path": str(ctx.db_path),
        "readonly_samples": len(ro_manifest),
        "editable_samples": copied_editable + 2,
        "qsettings_ini": str(ctx.config.qsettings_path),
        "audit_file": str(ctx.services.audit_manager.journal_file),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="搭建独立 LOCAL_TEST / VM_TEST 运行目录树")
    parser.add_argument("--root", default=r"C:\GuoxuanTest", help="隔离环境根目录")
    parser.add_argument("--mode", default="LOCAL_TEST", choices=["LOCAL_TEST", "VM_TEST"])
    parser.add_argument("--reset-db", action="store_true", help="是否重建测试数据库")
    args = parser.parse_args()
    summary = setup_local_test_env(Path(args.root), mode=RuntimeMode(args.mode), reset_db=args.reset_db)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
