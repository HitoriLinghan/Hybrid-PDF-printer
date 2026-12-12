# 更新日志 (CHANGELOG)

本项目所有重要版本与 GitHub 提交变更记录均汇总于此。
仓库地址：[HitoriLinghan/Hybrid-PDF-printer](https://github.com/HitoriLinghan/Hybrid-PDF-printer)

---

## [v1.1] - 2026-12-13

对比：`v1.0...v1.1` → [查看完整差异](https://github.com/HitoriLinghan/Hybrid-PDF-printer/compare/v1.0...v1.1)

### 新功能与核心升级（[`bc88e9d`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/bc88e9d)）
- **Word `.docx` 原生兼容**：
  - 新增 `src/docx_converter.py`，采用多后端自动回退策略（LibreOffice → Windows Word/WPS COM → 零外部依赖的内置 OOXML → PyMuPDF A4 渲染器，自动中文字体子集化）。
  - 保留标题层级、段落排版、表格网格与实线边框、OMML 数学公式与嵌入图片，完整打通 CLI（`cli.py convert report.docx`）、`pdf_pipeline` 与 Web 上位机上传。
  - 新增 23 项专项测试（`tests/test_docx_support.py`）。
- **「原样直打（不换字体）」模式**：
  - Web 顶部工具栏新增 **「原样直打（不换字体）」** 按钮（`#tbDirectPrint`），CLI 新增 `--direct-print` / `--no-font-render`，API 新增 `direct_print` 字段。
  - 跳过 `.tfont` 手写字库替换，直接对 PDF / DOCX 原文档字形做单次整页光栅化与单线骨架追踪，同时保留表格矢量去重、嵌入图描边、首屏懒解析与框选拖拽编辑。
  - 新增 14 项专项测试（`tests/test_direct_print.py`）。
- **公式笔画连贯化与曲线平滑**：
  - 升级 `src/skeleton_utils.py` 与 `src/formula_engine.py`：新增 1px 细线断口定向桥接、骨架毛刺修剪（`prune_skeleton_spurs`）、切线连续跨节点接续（`chain_smooth_paths` + 残留短枝折叠）及端点固定平滑（`smooth_polyline`），并同步惠及「原样直打」模式。
  - 实测三份公式 PDF 抬笔次数下降 **30%~42%**，`<1.5mm` 碎线减少 **77%~95%**，单笔中位长度提升 **1.8~2.6 倍**。
  - 新增 16 项专项测试（`tests/test_formula_continuity.py`）。
- **常用前 100 字库网格填满拉伸**：
  - 新增 `scripts/stretch_top_fonts.py`，按覆盖率评分选取前 100 套 `.tfont` 字库，将汉字中位宽高均匀拉满至标准格子的 **90% × 90%**（同时保护 `一`、`丨`、标点与字母的自然比例），已覆盖更新至 `fonts_tfont/`。
- **COM9 实机高速甜点配置**：
  - 同步优化 `config/machine_profile.yaml` 为实机验证不丢步且无拖尾的高速参数（`feed_rate=10000`、`rapid_rate=18000`、`z_speed=15000`、`dwell_down=0.015s`、`dwell_up=0.04s`）。

### 渲染修复与解析性能优化（[`648ef12`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/648ef12) · 2026-12-12）
- **修复 XeLaTeX 中文+行内公式字体重叠 Bug**：
  - `src/formula_engine.py` 引入中文正文硬屏障、受限 ASCII 生长、TeX 符号字高修正与安全外扩钳位，彻底消除跨段落巨型公式框；
  - `_render_region()` 新增像素级非公式文本屏蔽掩膜，从根源杜绝中文被手写层与公式层双重描边（12 页全页实测 0 重叠）。
- **公式与字库解析提速**：
  - 公式默认渲染 DPI 调整为 `220 dpi` 并改为**整页合并区域单次光栅化 + NumPy 切片**；中文正文行上的简单行内表达式自动分流给 `.tfont` 手写层（12 页公式耗时提速 **1.79×**）；
  - `src/handwrite_engine.py` 新增线程安全的进程级 `.tfont` / 光栅兜底字库缓存（热初始化提速 **3.8×**），并自动映射缺失的 Unicode 减号 `−`（U+2212）。
- **多页并行与 Web 首屏懒解析**：
  - `src/pdf_pipeline.py` 新增多进程/多线程并行转换（12 页整本转换提速 **3.53×**），CLI 新增 `--workers`；
  - Web 上位机新增 `lazy_pages` 首屏优先解析（第 1 页 **~1.1s 秒开**，其余页后台并发预解析，点击任意页即时优先解析），新增 `/api/job/{job_id}/ensure_page/{page_number}` 与 `/api/job/{job_id}/pages_status`。
  - 新增 21 项专项回归测试（`test_formula_overlap_fix.py`、`test_perf_formula_and_font_cache.py`、`test_perf_parallel_and_lazy.py`）。

### Web 控制台界面全面重做（PR [#1](https://github.com/HitoriLinghan/Hybrid-PDF-printer/pull/1) · PR [#2](https://github.com/HitoriLinghan/Hybrid-PDF-printer/pull/2) · 2026-12-10 · by `CreationTV`）
- **PR #1**（[`c85135d`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/c85135d) / [`c773abe`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/c773abe)）：重做 Web 控制台界面，支持 1280×800 一屏完成「导入 → 生成 → 设备操作」。
- **PR #2**（[`b79ef74`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/b79ef74)，含 12 个精细迭代提交）：
  - [`3b9327b`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/3b9327b)：A4 预览主栏、常驻实时进度条、调速浮层、十字点动键盘；
  - [`a88ac8f`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/a88ac8f) · [`9bfde48`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/9bfde48)：设备页四栏等宽布局（调速常驻发送控制右侧），修复 28 项截断、重叠与深色对比问题；
  - [`c5bb96a`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/c5bb96a) · [`678b769`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/678b769) · [`d72f0bc`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/d72f0bc)：仿真参数收进侧边栏、页签条自动换行、笔与原点命令并入串口连接列、窄屏适配；
  - [`24e8aa9`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/24e8aa9) · [`80ac72a`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/80ac72a) · [`17fd4ed`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/17fd4ed)：左栏合并为「转换设置 / 预览与信息」两父级，改整页滚动消除内滚裁切与统计卡叠压；
  - [`51330b6`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/51330b6)：修复复选框文字压盖，预览画布新增滚轮缩放与双击复位；
  - [`81282ee`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/81282ee) · [`1a9d38e`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/1a9d38e)：模式切换条吸顶固定，PDF / 手动输入整段互斥切换，左栏滚动时右侧预览保持可见。

---

## [v1.0] - 2026-12-09

- 首个完整里程碑版本（[`e5f0137`](https://github.com/HitoriLinghan/Hybrid-PDF-printer/commit/e5f0137)）：
  - 完整 CLI + FastAPI Web 上位机，支持 A4 PDF 混合解析（374 套 `.tfont` 单线手写字库、公式原位单线化、矢量重线去重与表格细线保留、位图线稿/阴影矢量化）；
  - 画布直接框选拖拽缩放、批量选择/放大、自定义背景图拉伸、手动文字排版与原位补字；
  - GRBL Z 轴步进写字机真机串口发送（`mock:grbl` 仿真、轴向翻转/交换、四角原点与文字边界原点、抬笔走框巡边、发前自动 XYZ 归零、无上限实时调速、实时字迹回显与一键急停）。
