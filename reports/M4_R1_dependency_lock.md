# M4-R1 依赖锁定报告

## 1. 新增/修改文件与哈希

| 文件 | 操作 | 修改前 SHA-256 | 修改后 SHA-256 |
|---|---|---|---|
| `requirements.lock.txt` | 新增 | 不存在 | `9b25d9a8fe96a75454e32beddfbcf10eeabf64558132ab7172f1025a49ab0304` |
| `requirements.txt` | 增加 3 行说明性注释（无版本变更） | `4172dec6543baedd4b0253ca467ead28d5c52cb18cbc27dcb2b9ffd27afaabf6` | `1164b5efbc783d5fd97a71970ef0e1582e44d640b195132450c2fccf898cfc83` |
| `pyproject.toml` | **未修改** | `b8bd50a126c28a571ed3f11efb1ce21286f3b2f55490606169bca812a30bd716` | 不变 |

> 实测哈希见本报告第 5 节“落地哈希”。

## 2. 锁定范围

`requirements.lock.txt` 锁定 M3 实际通过的 **67 个包**（来自 `.venv` 的 `pip freeze`，Python 3.14.6），关键版本：

- Python 3.14.6
- `rapidocr-onnxruntime==1.4.4`（PyPI 官方 wheel，sha256 `971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf`）
- `onnxruntime==1.31.1`
- `ezdxf==1.4.5`
- `PySide6==6.12.0`、`pymupdf==2.1`、`pytest==9.2.0`
- `xlwings==0.37.12`（M3 记录但原依赖清单未声明，本次补入锁定文件）

## 3. 模型哈希锁定

| 模型文件 | SHA-256 |
|---|---|
| `ch_PP-OCRv4_det_infer.onnx` | `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9` |
| `ch_PP-OCRv4_rec_infer.onnx` | `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b` |
| `ch_ppocr_mobile_v2.0_cls_infer.onnx` | `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c` |

三份哈希均已在 `.venv` 与从零复现的 `verify_venv` 中实测一致。

## 4. 可复现安装命令

```powershell
python -m pip download --no-deps --only-binary=:all: --python-version 3.12 --dest <wheels> rapidocr-onnxruntime==1.4.4
# 校验 wheel sha256 == 971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf

uv venv --python <Python 3.14.6> <venv>
uv pip install --python <venv>/Scripts/python.exe <wheels>/rapidocr_onnxruntime-1.4.4-py3-none-any.whl
uv pip install --python <venv>/Scripts/python.exe -r requirements.lock.txt
```

**为何不能直接 `pip install -r requirements.txt`**：`rapidocr-onnxruntime 1.4.4` 的 METADATA 声明 `Requires-Python <3.13`，而项目 `requires-python >=3.14`；标准 pip 解析器在 3.14 下跳过 1.4.4，只能选到 1.2.3（行为不同、模型不同）。通过 `--python-version 3.12` 下载 wheel 并用 uv 直接安装本地 wheel 可绕过该元数据限制，已在隔离环境验证。

**未修改 `pyproject.toml` 的原因**：`requires-python >=3.14,<3.15` 是项目真实运行前提，改成 `<3.13` 会破坏其他依赖；保留声明并以锁定文件 + 明确安装步骤解决不可满足问题，比擅自降低 Python 版本更安全。

## 5. 落地哈希

- `requirements.lock.txt` SHA-256：`9b25d9a8fe96a75454e32beddfbcf10eeabf64558132ab7172f1025a49ab0304`
- `requirements.txt` SHA-256：`1164b5efbc783d5fd97a71970ef0e1582e44d640b195132450c2fccf898cfc83`
- `pyproject.toml` SHA-256：`b8bd50a126c28a571ed3f11efb1ce21286f3b2f55490606169bca812a30bd716`（未修改）

可复现安装已在 `sandbox/m4_r1_work/verify_venv` 实测成功：版本与三份模型哈希均与 `.venv`（M3 环境）一致。
