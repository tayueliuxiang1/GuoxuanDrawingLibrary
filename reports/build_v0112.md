# v0.1.12 构建报告：WPS 私有图片流闸门误拦

## 症状

测试机覆盖安装 v0.1.11 后入库，2 组全部失败：

```
#1：总账旧图片索引或工作表变化，禁止写回
#2：总账旧图片索引或工作表变化，禁止写回
ADMISSION_FINISHED: 已入库 0 份，失败/跳过 2 组
```

## 取证（只读，证据包 `GDL_evidence.zip`）

| 项 | 值 |
|---|---|
| 安装目录 | `C:\Users\chaochao\Documents\GuoxuanDrawingLibrary`（13:00 更新，v0.1.11） |
| 总账 | `C:\Users\chaochao\Desktop\新建文件夹\淮北象铝铝挤压型材库-20261029.xls` |
| 总账 SHA-256 | `92296679…4250`，与日志 `workbook_sha256` 一致 |
| 工作表 / 行数 / 图片数 | 1 张（Sheet1）/ 588 行 / **0 张图片** |
| 私有流 | `ETExtData` 674 B、`Workbook` 53951 B（`snapshot()` 只保留 ET 两类） |
| Office | **只有 WPS（et.exe 12.1.0.28043），没有 Excel.exe** |
| 日志 | `gdl_app.log` 0 字节，事件实际写 `gdl_events.jsonl` |

## 根因

`modules/ledger_admission.py` 写回后要比对总账私有图片流，原实现是一句合并判断：

```python
if streams != after_streams or [s[0] for s in before] != [s[0] for s in after]:
    raise ValueError("总账旧图片索引或工作表变化，禁止写回")
```

这道闸门的本意是拦「Excel 存盘抹掉 WPS 内嵌图片」。但入库是在**事务副本**（`.guoxuan-ledger-<plan_id>/prepared.xls`）
上做的，测试机只装 WPS，向一张本来没有图片的总账插入第一张截面图时，WPS 会**新建**
自己的私有图片流（`ETCellImageData`/`ETExtData`）——键值对因此变化，被当成"图片被抹掉"而整批拒绝。

顺带澄清一个此前的误判：**原总账哈希不变不是"写了一半又被回滚"**，而是设计如此——
`prepare()` 先把 `target` 复制成 `before.xls`/`prepared.xls`，所有编辑只在副本上做，
校验通过才替换原文件。失败时原文件从来没被碰过。

另有一条辅助证据：用同一份文件在**装了真 Excel** 的本机复现「插图后存盘」，
`ETExtData` 前后都是 674 B、逐字节相同——说明流变化是 WPS 特有的行为，与我们的插图代码无关。

## 修复

`Classify_stream_change()` 把判定拆开，规则收紧到"只拦真正的数据丢失"：

| 情况 | 处理 |
|---|---|
| 私有流无变化 | 放行 |
| 原有私有流消失 | 拒绝（真丢了内嵌图） |
| 本次没动图片却出现流变化 | 拒绝 |
| 插图后新增/改写私有流 | 放行，差异写入回执 `section_stream_change` |

同时把合并报错拆成两条，各带前后实际内容：
`总账工作表名单变化，禁止写回（原 [...] → 现 [...]）` /
`总账私有图片流变化，禁止写回（旧 ETExtData=674B；新 …）`。

## 验证

| 项 | 结果 |
|---|---|
| 新增单测 `tests/unit/test_ledger_stream_guard.py` | 5 通过（无变化/插图新增/未动图变化/丢流/空流首次新建） |
| 全量单测 | 501 通过、2 跳过、1 失败——失败项 `test_section_dxf_cache.py::test_concurrent_reads_share_one_export`（exports=3≠1）在**未改动的 HEAD `21a721b`** 上同样失败，属既有问题，与本次改动无关 |
| 主程序构建 | `dist/GuoxuanDrawingLibrary_v124`，484 MB，`INFO: Build complete!` |
| OCR 三模型 | 3/3 与 `requirements.lock.txt` 逐字节一致 |
| 图标 | 7/7 字节匹配 |
| 安装包 | `installer/GuoxuanDrawingLibrary_Setup_v0.1.12.exe`，197,377,696 B |
| SHA-256 | `7eeb58df6049b280b968491e1d9addd109b0bcbeeb34430f7f63dae340e13bf4` |
| `Compressing.*guoxuan_library.db` | 1 |

## 体积说明（与 v0.1.11 报告衔接）

v124 为 484 MB、v123 为 475.6 MB，差 8.4 MB，来自 `libssl-3-x64.dll` / `libcrypto-3-x64.dll`
（6.52 MB）以及少量转发 DLL 的取舍。本轮复扫确认：v124 里这两个 DLL **仍然没有任何模块引用**
（全树扫描只命中它自身），属孤儿文件；带不带取决于构建所用的虚拟环境，不影响功能。

## 未验证（下次真机复测要确认的）

- 只装 WPS 的机器上，插图入库能否真正通过（本修复的依据是取证推断，未在 WPS 环境实测）。
- 若仍失败，新提示会明确是"工作表名单变化"还是"私有图片流变化"，并列出前后流列表，可直接定位。
