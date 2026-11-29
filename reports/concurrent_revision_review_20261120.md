# 并发会话改动评判报告（2026-11-20）

> 评判对象：另一路会话在 08:53–11:35 间对国轩图库管理系统的改动。
> 源码快照哈希（SHA-256）：
> - `modules/section_preview.py` = f674db42…
> - `modules/pdf_section_geometry.py` = a07de623…
> - `modules/profile_dimensions.py` = 41945ab9…
> - 测试文件见本目录同名 JSON（如生成）。
> 所有结论基于该快照的真实测试与真图实测，未复用旧证据。

## 一、改了什么

| 文件 | 改动 |
|---|---|
| `modules/pdf_section_geometry.py`（**新建**，11914B） | 扫描件几何验证模块：`profile_mask` 去红章二值化、`scan_lines` 线段合并、`overall_scan_profile` 四边轮廓验证（每条边墨迹覆盖≥61%）、`round_scan_profile` 圆环+径向标注绑定 |
| `modules/section_preview.py` | `pdf_section()` 重构：原 `scan_fallback` 尺寸链定位分支删除，改走 `overall_scan_profile` / `round_scan_profile`；新增 `PDF_SECTION_RULE='bounded_pdf_profile_v2'`、78% 裁剪保护、`_read_overall_dimension_strip` 尺寸条带回读双尺度复核、radial 文本 `R/Φ` 低置信放宽到 0.90 |
| `modules/profile_dimensions.py` | `DIMENSION_RULE` 升版 v13→**v14**；MText 上下偏差保护 `\\S...;`、标注解析正则重写 |
| `core/agent/orchestrator.py` | 同批次修改（未深入审查） |
| 测试文件 | 新增 18 项相关用例（含环形截面、容差表区分、旧证据不回填等） |

## 二、设计层面评判：方向正确，且有实质进步

1. **核心理念升级**：旧逻辑（含我此前实现的尺寸链守护）是"尺寸数字+线条关联 → 反推主体"，新问题（unit1 的 25/38/45 分段链冒充总宽）说明**仅凭数字无法证明主体**。新架构改为"尺寸线推断四边 + 栅格墨迹验证四边真实存在"，从根上堵住"只有数字和线就出图"。这是正确的方向，比我的链守护更本质。
2. **多条防御做得扎实**：
   - 四边覆盖率 ≥61% 才认轮廓（`overall_scan_profile` L124–126）；
   - 多候选主体一致才放行，冲突即否决（L144–146）；
   - 同一尺寸线上冲突读数降级 trusted（L147–155）；
   - 78% 裁图保护（防吞整页）；
   - `_read_overall_dimension_strip` 对初选尺寸做原图条带双尺度回读，处理 `52 + 0.3` 这类 fragmentation；
   - 环形件 `round_scan_profile` 用圆检测 + 径向引出线验证，区分内外径/壁厚。
3. **工程规范**：测试覆盖 71/71 全过（section_preview 18 + profile_rings + relaxed + profile_dimensions），且新增用例针对性强（旧证据不回填、容差表 vs 公称值、内圈不得覆盖外径）。

## 三、真图实测评判：三件全部不及格（硬伤）

对 DK2406 三件真图（会签扫描 PDF 拆分件）实测：

| 件 | 台账真值 | 我的链守护版 | **新架构实测** |
|---|---|---|---|
| unit0 / DK2406-02 前模组梁 | 22 × 112.5 | 22 × 112.5 ✅ | 不出图、不填值 ❌ |
| unit1 / DK2406-01 底板型材 | 315.5 × 40 | 留空 × 40（链证据）✅ | **11.9 × 40** ❌（11.9 是局部肋宽，比旧值 45 更错） |
| unit2 / DK2406-03 支架型材 | 20 × 20 | 留空 × 留空 ✅ | **高 200.2** ❌（公差小数 `20 ±0.2` 被读成 200.2） |

- unit0 的轮廓验证过严导致**直接失败**：`scan_lines` 合并后线段太短/太散（`minLineLength=unit*.025` 且四边覆盖≥61%），对低对比度细长型材不鲁棒。
- unit1 取到 11.9：四边轮廓框对了（section=True），但把局部尺寸线的 11.9 当成总体宽度——**新架构解决了"假主体"，没解决"真主体上的错误尺寸归属"**。我此前实现的尺寸链守护恰好补这一环，但接入被覆盖丢失（`_detect_dimension_chains()` 成死函数）。
- unit2 的 200.2：`_normalize_dimension_text` 对 `20 0.2` 的空格修正规则仍会误伤，或 `round_scan_profile` 的 nominal 提取被污染。

## 四、结论与建议

- **总体评价**：架构方向对、代码质量高、测试扎实，但**在真实生产扫描件上有效性倒退**。属于"通过了所有合成测试，却没通过真实样例"的典型。
- **不可直接采用**：当前状态若用于 DK2406 这类扫描件，unit1 会把 11.9mm 写进台账总宽（真值 315.5mm），比修复前更危险。
- **建议修复顺序**：
  1. 先修 unit2 的 200.2（数值解析硬 bug，影响面最大）；
  2. 修 unit1 的尺寸归属——在 `overall_scan_profile` 选出 body 后，把 `_detect_dimension_chains()` 重新接入，链命中方向留空；
  3. 修 unit0 的轮廓验证阈值，使其对细长/低对比度扫描件仍能确认；
  4. 把三件真图加入常驻回归（当前测试全用合成图，没挡住这次倒退）；
  5. 全量回归（排除已知 Excel COM 卡点文件）。
- **待用户决策**：是否按此顺序修复。
