# M4-04 异机部署测试

## 结论

**BLOCKED_NO_SECOND_MACHINE** — 本次仅能访问当前开发机（`WIN-8U4GEJA5DT2`），未提供干净 Windows 电脑或隔离 Windows 虚拟机。未在第二台机器上安装、启动或运行任何业务验证，不伪造异机结果。

此外发现**依赖声明不可满足**，即使在第二台机器上也无法按现有清单完成一致部署（见第 4 节）。

## 1. 当前机器环境（仅作基线记录，不等同异机验证）

| 项目 | 实测 |
|---|---|
| OS | Windows 11 10.0.26200（platform.platform: `Windows-11-10.0.26200-SP0`） |
| Python | 3.14.6，`C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe` |
| pytest | 9.2.0 |
| PySide6 | 6.12.0 |
| ezdxf | 1.4.4 |
| rapidocr-onnxruntime | 1.2.3 |
| onnxruntime | 1.32.0 |
| PyMuPDF | 2.1 |
| pywin32 | 312（M3 记录，本次未重新核验） |
| AutoCAD | 2027（`C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe`，配置存在；M4-3 实测冷启动导出成功） |
| Excel COM | M3 记录已注册；本次未做干净机验证 |

## 2. 未验证项目（全部 NOT RUN）

1. 安装包能否在干净 Windows 上运行 — NOT RUN
2. 程序能否正常启动 — NOT RUN
3. 数据库能否初始化 — NOT RUN
4. OCR 模型能否加载 — NOT RUN（仅当前机已验证）
5. 模型资源路径是否正确 — NOT RUN
6. DWG 导出能力 — NOT RUN（仅当前机已验证）
7. DXF 解析 — NOT RUN（仅当前机已验证）
8. PDF 解析 — NOT RUN（仅当前机已验证）
9. 缓存目录权限 — NOT RUN
10. 图片路径 — NOT RUN
11. Excel 输出 — NOT RUN（隔离测试通过，不等于异机）
12. 审核页面 — NOT RUN（当前机 GUI 测试 73/73 通过）
13. 草稿保存 — NOT RUN
14. 正式入库隔离测试 — NOT RUN

## 3. AutoCAD 环境分支

- 当前机 AutoCAD 2027 `accoreconsole.exe` 存在，M4-3 隔离压力测试实际完成 1 次冷导出与派生缓存回读。
- 兼容版本检测、其他 AutoCAD 版本、异常退出、未安装 AutoCAD 时的提示与降级行为：**NOT RUN**。
- 不得将当前机 DWG 能力等同于异机完整 DWG 功能通过。

## 4. 部署阻塞：依赖声明不可满足

`pyproject.toml` 与 `requirements.txt` 声明 `rapidocr-onnxruntime>=1.4.4`，`onnxruntime` 随 M3 记录为 1.31.1。当前默认 pip 源实测：

- `rapidocr-onnxruntime` 可获取最高版本为 **1.2.3**，1.4.4 在索引中不存在。
- 已安装 rapidocr-onnxruntime **1.2.3** / onnxruntime **1.32.0**。
- OCR 模型由 M3 记录的 PP-OCRv4（det `d2a7720d…` / rec `48fc40f2…`）变为当前 PP-OCRv3（det `3439588c…` / rec `897a3ede…`），仅分类模型哈希一致。

影响：干净机器按现有 `requirements.txt` 安装时，无法得到 M3 验证过的 OCR 版本与模型组合；OCR 置信度与识别结果可能在异机进一步漂移。此问题须在封版前解决（固定可获取版本、随包分发模型或更新声明并重新验证）。

## 5. 需要的输入（方可解除 BLOCKED）

1. 一台干净 Windows 机器或隔离虚拟机，记录 OS / CPU / 内存 / 磁盘。
2. 可重复执行的安装包与依赖离线包（含与声明一致的 OCR 模型）。
3. 在该机器上执行第 2 节 14 项验证并留截图与日志。

## 6. 判定

| 项目 | 判定 |
|---|---|
| 异机部署 | **未验证** |
| 安装包 | 未验证 |
| 干净环境依赖可满足性 | **未通过**（版本不可获取） |
| AutoCAD 多版本/缺失分支 | 未验证 |
| 当前机基础能力 | 部分已验证（见 M4-01 / M4-03） |

**M4-04 状态：BLOCKED_NO_SECOND_MACHINE + 依赖不可满足**。满足第 5 节输入后须重新执行完整异机验证。
