# Hybrid PDF Plotter

开源的 **混合 PDF → 单线手写体 → GRBL Z 轴写字机器人** 完整工具链，提供 **Web 上位机工作台** 与 **CLI 命令行接口**，支持 A4 PDF 自动清洗转换、数学公式原位单线化、矢量流程图/表格与位图处理、画布自由拖拽排版、真实 G-code 反解析仿真预览以及 USB 串口直连发送。

---

## 核心特性

### 1. 混合 PDF 清洗与单线手写转换
- **三级字库手写引擎**：内置 374 套单线手写 `.tfont` 字库 + 符号兜底字库 + 系统字体缺字自动骨架化兜底，支持手写自然抖动、字距倍率、汉字最小步进调节与防溢出排版。
- **智能噪音清洗**：一键过滤虚线框、浅底纹、页眉页脚与留白占位符，完整保留表格边框、流程图连线与细线坐标轴（含裁剪组内纯水平/垂直细线）。
- **复杂数学公式原位单线化**：自动识别分式、求和（$\sum$）、积分（$\int$）、根号、矩阵与上下标公式块，在原位 220 DPI 整页一次渲染并按区域切片骨架化为单线矢量，精准不错位；简单行内数学则交给手写体 .tfont 绘制。
- **矢量与嵌入式位图处理**：支持矢量去重、共线合并、最近邻路径优化；嵌入式线稿自动骨架化，灰度图支持交叉排线。
- **纯手动文字编辑 & PDF 补字填空**：支持直接输入多段文字自动换行分页生成手写 G-code，也支持在 PDF 叠合图上点选坐标定点补字。

### 2. 画布交互自由排版与等比例缩放
- **矩形框直接拖拽编辑（无繁琐列表）**：PDF 导入后在预览画布上自动标注文本、公式、矢量图、图片矩形框，支持拖动框内调整位置、拖动四角手柄严格等比例缩放、方向键微调、`Delete` 隐藏/恢复，松手自动重绘当前页。
- **批量选择与批量放大**：支持空白处拉框批量多选、`Shift/Ctrl + 点击` 多选及一键「全选文字 / 全选全部」；多选后显示紫色联合外接大框，可拖角整体等比放大或使用工具栏 `−10% / +10% / +20% / +50%` 及自定义倍率批量缩放（支持「整体间距联动」防重叠）。
- **整页等比例缩放**：支持对整页内容按当前原点锚点无损等比缩放（`50% / 75% / 100% / 125% / 150%` 或任意百分比）并即时重算 G-code。
- **自定义背景套打参考**：支持导入作业纸 / 空白表单的图片或 PDF，支持 8 手柄自由平移与 X/Y 独立拉伸对齐，仅作屏幕叠加参考，绝不写入 G-code。

### 3. G-code 级反解析预览与实时写字追踪
- **真机级反解析仿真**：直接解析最终 `.gcode` 状态机并依据 Z 轴高度判断落笔，生成纸面成稿图、原 PDF 叠合图、刀路诊断图与单文件离线交互回放 HTML，漏抬笔拖线与越界风险一目了然。
- **实时写字进度 Canvas**：直连发送时实时同步笔尖位置与已写/正在写/未写笔画，直观追踪书写进度。

### 4. GRBL USB 串口直连与灵活机器映射
- **串口自动识别与仿真演练**：自动置顶 CH340 / CP210x / FTDI 等 USB 串口，内置 `mock:grbl` 无硬件仿真端口。
- **点动对零与自动设原点**：支持 XY/Z 点动、测试抬落笔、抬笔走文字紧致边框（`ink_bounds`）巡边、多页换纸暂停、暂停/继续/急停；**发送预览页前默认自动执行 `G92 X0 Y0 Z0`** 将当前笔尖位置设为起始原点。
- **完整坐标系与轴向映射**：支持四角原点（`top_left / top_right / bottom_left / bottom_right`）、**页面边界 (`page`) / 字边界 (`ink_bounds`)** 原点参照基准切换，以及 `flip_x` / `flip_y` / `swap_xy` 实时映射（点动、巡边、G-code、预览完全一致）并持久化保存。
- **无限制实时调速**：绘制速度、空跑速度、Z 轴速度、点动速度及实时倍率均不设上下限，运行中修改下一行即生效。

---

## 快速开始

### 环境要求
- Windows + Python 3.10（推荐直接使用项目独立虚拟环境 `.venv`）
- 首次部署安装依赖：
  ```powershell
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  ```

### 启动 Web 上位机工作台
- **方式一（推荐）**：直接双击根目录的 [`启动工作台.bat`](./启动工作台.bat)，自动激活 `.venv` 启动服务并打开浏览器。
- **方式二（命令行）**：
  ```powershell
  .venv\Scripts\python.exe run_web.py
  # 默认监听 http://127.0.0.1:8000
  ```

---

## CLI 命令行接口

所有核心能力均可通过 `cli.py` 一键调用（默认读取 `config/machine_profile.yaml` 中保存的机器配置）：

```powershell
# 1. PDF 转换为 SVG / G-code / 预览图 / 离线回放
.venv\Scripts\python.exe cli.py convert samples/demo_mixed_report.pdf --out output/demo

# 指定页码、字体、原点参照与整页等比缩放
.venv\Scripts\python.exe cli.py convert samples/taylor_formula_test.pdf --pages 1 --origin top_left --origin-ref ink_bounds --scale 1.0 --out output/taylor

# 2. 纯文本直接排版为手写 G-code
.venv\Scripts\python.exe cli.py text --text "工业机器人实验报告测试" --font-size 5.5 --out output/text_demo

# 3. 反解析任意现有 .gcode 生成预览
.venv\Scripts\python.exe cli.py preview output/demo/page_01.gcode

# 4. 生成 60×60 mm Z 轴抬落笔校准卡
.venv\Scripts\python.exe cli.py calibrate --out output/calibration

# 5. 查看字库清单与本机串口
.venv\Scripts\python.exe cli.py fonts
.venv\Scripts\python.exe cli.py ports

# 6. 串口直发（发送前默认自动 G92 X0 Y0 Z0 设原点，可用 --no-auto-zero 关闭）
.venv\Scripts\python.exe cli.py send output/taylor/page_01.gcode --port mock:grbl --yes
.venv\Scripts\python.exe cli.py send output/taylor/page_01.gcode --port COM9 --trace-border
```

---

## 写字机专用 PDF 生成提示词

为了用 AI 或排版脚本直接生成**大字号、满框密排、公式清晰、无浅灰底纹干扰**的高适配度 PDF，项目根目录已提供可直接复制复用的通用提示词文件：

- 📄 [`PDF生成提示词_写字机专用.txt`](./PDF生成提示词_写字机专用.txt)

---

## 机器配置与坐标系约定

机器默认参数保存在 [`config/machine_profile.yaml`](./config/machine_profile.yaml)（可在 Web 底部「机器设置」中点击保存写回）：

| 配置项 | 说明 |
| --- | --- |
| `travel.bed_width_mm` / `bed_height_mm` | 有效纸张幅面（默认 A4：`210 × 297 mm`） |
| `z_axis.z_up` / `z_down` / `z_speed` | 抬笔高度、落笔高度与 Z 轴速度（mm / mm/min） |
| `motion.feed_rate` / `rapid_rate` | 书写进给速度与抬笔空跑速度（无上下限限制） |
| `coordinate.page_origin` | 原点四角：`top_left` / `top_right` / `bottom_left` / `bottom_right` |
| `coordinate.origin_reference` | 原点参照基准：`page`（整张纸四角）或 `ink_bounds`（文字紧致外接框四角） |
| `coordinate.flip_x` / `flip_y` / `swap_xy` | 电机方向翻转与 X/Y 轴交换（点动与 G-code 统一映射） |
| `coordinate.content_scale` | 整页内容等比例缩放倍率（默认 `1.0`） |

---

## 目录结构

```text
hybrid_pdf_plotter/
├─ 启动工作台.bat                    # Windows 一键启动脚本
├─ run_web.py                       # Web 工作台启动入口
├─ cli.py                           # CLI 命令行主入口
├─ PDF生成提示词_写字机专用.txt      # 通用 A4 写字机报告/公式 PDF 生成提示词
├─ config/
│  ├─ machine_profile.yaml          # 写字机 Z 轴 / 速度 / 轴向 / 原点持久化配置
│  └─ pipeline_config.yaml          # 字库、过滤、公式识别、手写抖动与路径优化参数
├─ src/
│  ├─ models.py                     # 坐标变换、折线与配置数据模型
│  ├─ pdf_pipeline.py               # PDF 混合解析与逐元素缩放/平移管线
│  ├─ handwrite_engine.py           # 三级手写字库排版与自然抖动引擎
│  ├─ formula_engine.py             # 数学公式块识别与 220 DPI 整页单次渲染单线化
│  ├─ vector_raster_engine.py       # 矢量裁剪过滤、排线与位图矢量化
│  ├─ skeleton_utils.py             # 骨架追踪与 RDP 折线简化
│  ├─ path_optimizer.py             # 重线去重、路径排序与 SVG 导出
│  ├─ text_editor_pipeline.py       # 手动文字自动换行分页引擎
│  ├─ gcode_generator.py            # GRBL G-code 生成、软限位校验与统计
│  ├─ gcode_previewer.py            # G-code 反解析仿真与多视图预览生成
│  ├─ calibration_card.py           # 60×60 mm Z 轴校准卡生成
│  ├─ grbl_sender.py                # 线程安全 GRBL 串口通信 + mock:grbl 仿真
│  └─ web_app.py                    # FastAPI Web 上位机服务与前端工作台
├─ scripts/                         # 字库迁移、示例 PDF 与泰勒公式测试生成脚本
├─ samples/                         # 内置示例 PDF 与公式测试样例
├─ fonts_tfont/                     # 374 套单线手写 .tfont 字库
├─ fonts_fallback/                  # 默认符号兜底字库
└─ tests/                           # 全链路自动化测试（127 项）
```

---

## 自动化测试

```powershell
.venv\Scripts\python.exe -m pytest -q
```

---

## 真机安全提示

1. 首次连接真实 GRBL 写字机前，建议先用 `mock:grbl` 演练点动、巡边与发送流程，并关闭其他占用串口的软件。
2. 修改 `flip_x` / `flip_y` / `swap_xy` 后，请先用小步长点动（`1 mm`）确认运动方向，再点击「抬笔走框巡边」核对落笔边界。
3. 如遇异常，请立刻点击 Web 界面 **「■ 急停 (E-Stop)」** 或在 CLI 按 `Ctrl+C`，程序将下发 GRBL Soft Reset (`0x18`)、解锁并安全抬笔。
