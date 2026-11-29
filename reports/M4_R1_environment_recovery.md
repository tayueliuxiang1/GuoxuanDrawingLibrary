# M4-R1 环境恢复报告

## 结论

**M3 OCR 环境未丢失，已在项目 `.venv` 中完整保留并验证可复现。** 上一轮 M4 的 20 项 OCR 失败根因是**执行测试时使用了全局 Python 3.14.6（rapidocr-onnxruntime 1.2.3 / PP-OCRv3）而非项目 `.venv`**，并非环境被破坏或包从软件源消失。未对 OCR 模型做任何未经验证的修改，未降级 RapidOCR。

## 1. 核查过程与证据

### 1.1 交付记录与版本记录

- `sandbox/section_upgrade_m3/summary.md` 第 27 行：Python 3.14.6、ezdxf 1.4.5、RapidOCR 1.4.4、ONNX Runtime 1.31.1、三份模型哈希匹配。
- `sandbox/section_upgrade_m3/ocr_runtime.json`：`rapidocr-onnxruntime=1.4.4`、`onnxruntime=1.31.1`，OCR 模型为 PP-OCRv4。
- `sandbox/section_upgrade_m3/end.json`：7 项 owned 源码/测试文件哈希与当前工作区逐项一致，说明 M3 交付后源码未被改动。

### 1.2 关键发现：项目内 `.venv`

| 检查项 | 全局 Python（M4 误用） | 项目 `.venv`（M3 实际环境） |
|---|---|---|
| Python | 3.14.6 | 3.14.6（同一解释器构建） |
| `rapidocr-onnxruntime` | **1.2.3** | **1.4.4** |
| `onnxruntime` | **1.32.0** | **1.31.1** |
| `ezdxf` | 1.4.4 | **1.4.5** |
| OCR 模型 | PP-OCRv3（det `3439588c…` / rec `897a3ede…`） | PP-OCRv4（det `d2a7720d…` / rec `48fc40f2…`） |
| 安装器 | pip | **uv 0.12.2**（`INSTALLER` 文件内容为 `uv`） |

`.venv/Lib/site-packages/rapidocr_onnxruntime/models/` 中三份模型 SHA-256 与 `ocr_runtime.json` **逐字节一致**：

| 模型 | SHA-256 | 与 M3 一致 |
|---|---|---|
| `ch_PP-OCRv4_det_infer.onnx` | `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9` | 是 |
| `ch_PP-OCRv4_rec_infer.onnx` | `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b` | 是 |
| `ch_ppocr_mobile_v2.0_cls_infer.onnx` | `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c` | 是 |

### 1.3 RapidOCR 1.4.4 的真实来源

此前「1.4.4 在默认源不可获取」的判断**不准确**，需更正：

- 1.4.4 的 METADATA 声明 `Requires-Python: >=3.6,<3.13`。普通 `pip index versions` / `pip install` 在 Python 3.14 下会**忽略**所有 1.3.x/1.4.x 版本（日志明确列出 `1.4.4 Requires-Python >=3.6,<3.13` 被忽略），因此看起来「不可获取」。
- uv 缓存 `C:\Users\Administrator\AppData\Local\uv\cache\wheels-v6\pypi\rapidocr-onnxruntime\1.4.4-py3-none-any.msgpack` 记录了 PyPI 直链：
  `https://files.pythonhosted.org/packages/ba/12/1e5497183bdbe782dbb91bad1d0d2297dba4d2831b2652657f7517bfc6df/rapidocr_onnxruntime-1.4.4-py3-none-any.whl`
  记录 SHA-256 `971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf`。
- 用 `python -m pip download --no-deps --only-binary=:all: --python-version 3.12 --dest sandbox/m4_r1_work rapidocr-onnxruntime==1.4.4` 成功下载，**实测 SHA-256 与 uv 记录完全一致**。
- `WHEEL` 元数据：`Wheel-Version 1.0 / Generator bdist_wheel 0.45.1 / Tag py3-none-any`。这是官方 PyPI 构建版本，非本地私建包。

**结论**：M3 的 1.4.4 来自 PyPI 官方 wheel，由 uv 安装到 Python 3.14.6 环境；`Requires-Python <3.13` 与实际可运行性不一致，但 wheel 为纯 Python 且在 3.14.6 上实测工作正常。

### 1.4 RapidOCR 实际调用接口

`modules/ocr_engine.py` 通过 `from rapidocr_onnxruntime import RapidOCR` 构造引擎，调用 `engine(arr, use_cls=use_angle_cls)`。该接口在 1.4.4 与 1.2.3 上均存在，但随包分发的默认模型不同（PP-OCRv4 vs PP-OCRv3），导致置信度与识别结果差异；缓存身份包含包版本与引擎实例，避免跨版本错误复用。

## 2. 可复现环境建立与验证

在隔离目录 `sandbox/m4_r1_work/verify_venv` 从零复现：

```powershell
# 1) 下载并校验 wheel
python -m pip download --no-deps --only-binary=:all: --python-version 3.12 --dest sandbox/m4_r1_work rapidocr-onnxruntime==1.4.4
# 实测 sha256: 971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf

# 2) 建 venv 并安装 wheel（uv 直接安装本地 wheel，绕过 Requires-Python 元数据限制）
uv venv --python "C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe" sandbox/m4_r1_work/verify_venv
uv pip install --python sandbox/m4_r1_work/verify_venv/Scripts/python.exe sandbox/m4_r1_work/rapidocr_onnxruntime-1.4.4-py3-none-any.whl
uv pip install --python sandbox/m4_r1_work/verify_venv/Scripts/python.exe onnxruntime==1.31.1

# 3) 安装其余锁定依赖
uv pip install --python sandbox/m4_r1_work/verify_venv/Scripts/python.exe -r requirements.lock.txt
```

复现结果：`rapidocr-onnxruntime 1.4.4`、`onnxruntime 1.31.1`，三份 PP-OCRv4 模型哈希与 M3 完全一致。**环境恢复成功**。

## 3. 修复验证

用 `.venv` 复测上一轮 20 项 OCR 失败的代表用例：

- `test_pdf_section_stamp_overlap_rotated_height_and_stamp_kept`：**PASS**
- `test_recover_height_from_rotated_recovers_and_respects_guard`：**PASS**

完整回归结果见 `M4_R1_full_regression.md`。

## 4. 未采用的方案

- 未将 RapidOCR 降级到 1.2.3（明令禁止）。
- 未替换或修改任何 `.onnx` 模型文件。
- 未修改 `governance/policy.yaml`、`baseline_state.json`、生产库/WAL/SHM、原始图纸、历史 PNG/事务 JSON。
- 未执行正式封版或 rebaseline。
