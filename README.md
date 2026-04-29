# 标书交叉审核工具 (Bid Cross-Audit Tool)

> 自动检测多份招投标文件中可能存在的 **围标 / 串标** 嫌疑：跨标书相同身份证号、相同人名，以及格式雷同（页眉/页脚/作者/样式表指纹）的"模板复用"线索；命中重复后再调用大模型对上下文做风险研判。

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/flask-2.3%2B-green.svg)](https://flask.palletsprojects.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

---

## 目录

- [项目亮点](#项目亮点)
- [两个版本怎么选](#两个版本怎么选)
- [系统要求](#系统要求)
- [一键安装部署](#一键安装部署)
- [必填配置](#必填配置)
- [启动 & 使用](#启动--使用)
- [核心检测能力](#核心检测能力)
- [项目结构](#项目结构)
- [API 接口](#api-接口)
- [常见问题](#常见问题)
- [License](#license)

---

## 项目亮点

- 📄 **多格式支持**：PDF / DOCX / DOC，单次最多 500MB 上传
- 🔍 **三种 OCR 模式**：`off` / `smart`（智能识别扫描页）/ `full`（全量 OCR）
- 🧬 **格式指纹比对**：从作者、页眉页脚、`styles.xml` 哈希、字体集合等多维证据判断"模板复用"，并给出加权风险得分
- 🆔 **身份证 + 人名跨文件交叉检测**：身份证用严格正则（含校验位/月份/日期范围），人名用 jieba 词性标注自动抽取
- 🤖 **AI 风险研判**：仅把命中重复的上下文发给大模型，对 token 消耗做了控制（脱敏 + 上下文裁剪）
- 📡 **SSE 实时进度推送**：前端实时显示当前文件、当前阶段、整体百分比
- 🗃 **审核日志落库**：每次审核与 AI 调用都写入 MySQL，便于后续审计与统计
- 🎨 **暗色科技感前端**：单页应用，纯原生 JS，零构建步骤

---

## 两个版本怎么选

项目提供两个等价后端，**逻辑完全相同**，只在 OCR 引擎上有差异：

|  | `bid_analysis_paddle.py` (PaddleOCR) | `bid_analysis_tesseract.py` (Tesseract) |
|---|---|---|
| **OCR 引擎** | 百度 PaddleOCR（深度学习模型） | Google Tesseract（传统 OCR） |
| **GPU 加速** | ✅ 支持（`use_gpu=True`） | ❌ 不支持（仅 CPU） |
| **中文识别准确率** | ⭐⭐⭐⭐⭐ 高（深度学习模型，对版式复杂的扫描件优势明显） | ⭐⭐⭐ 中（标准印刷体可用，复杂扫描件容易出错） |
| **文字方向自动检测** | ✅ `use_angle_cls=True`，自动处理旋转扫描件 | ❌ 需自己旋正图片 |
| **首次启动速度** | ⏳ 慢（首次加载 ~200MB 模型，2–5 秒） | ⚡ 快（无大模型加载） |
| **运行内存** | 高（深度学习推理） | 低 |
| **安装难度** | ⚠️ 较高：需匹配 CUDA / cuDNN（如要 GPU），`paddlepaddle-gpu` 包较重 | ✅ 简单：装好 Tesseract 二进制 + 中文语言包即可 |
| **额外二进制** | poppler-utils (`pdftoppm`) | poppler-utils + Tesseract OCR + `chi_sim` 语言包 |
| **代码细节** | 引擎延迟初始化 + 线程锁，多线程下只加载一次模型 | 图片预处理（灰度化 + 上采样到 ≥1000px 宽），改善小图识别 |
| **适合谁** | 有显卡、对识别率敏感（扫描件多、版式杂）、追求性能 | 想最快跑起来、纯 CPU 服务器、扫描件较少 |

> **简短建议**：有 GPU 或者扫描件比例高 → 选 Paddle；纯 CPU 服务器 / 小项目快速演示 → 选 Tesseract。
> 二者前端完全共用同一份 `index.html`，**任何时候只需启动一个**，端口都是 `5000`。

---

## 系统要求

- **Python** ≥ 3.10
- **MySQL** ≥ 5.7（程序启动时会自动 `CREATE DATABASE IF NOT EXISTS` 和建表）
- **poppler-utils**（提供 `pdftoppm`，PDF → 图片必备）
  - Windows: 下载 [poppler-windows](https://github.com/oschwartz10612/poppler-windows/releases) 并把 `bin/` 加入 PATH
  - macOS: `brew install poppler`
  - Ubuntu/Debian: `sudo apt install poppler-utils`
- **Tesseract 版额外需要**：
  - Windows: 装 [tesseract-ocr](https://github.com/UB-Mannheim/tesseract/wiki) 并勾选 *Chinese - Simplified*；不在 PATH 里就到 `bid_analysis_tesseract.py` 第 30 行手动指定路径
  - macOS: `brew install tesseract tesseract-lang`
  - Ubuntu/Debian: `sudo apt install tesseract-ocr tesseract-ocr-chi-sim`
- **Paddle 版可选**：CUDA 11.8 / 12.0 + 兼容 NVIDIA 显卡（≥4GB 显存）开启 GPU；没有 GPU 也能跑（自动回退到 CPU 模式）

---

## 一键安装部署

```bash
# 克隆
git clone https://github.com/<你的用户名>/bid-cross-audit.git
cd bid-cross-audit

# Linux / macOS：交互式选 Paddle / Tesseract
bash scripts/install.sh

# Windows
scripts\install.bat
```

或者非交互式：

```bash
bash scripts/install.sh paddle      # 直接装 Paddle 版
bash scripts/install.sh tesseract   # 直接装 Tesseract 版
```

脚本会自动：

1. 创建 `venv/` 虚拟环境
2. 升级 pip
3. 装好对应版本的 Python 依赖

完成后再装好系统二进制（poppler / tesseract，见上一节），就可以启动了。

---

## 必填配置

> ⚠️ 仓库里的 `MYSQL_CONFIG` 和 `AI_CONFIG` 都是占位值，**首次部署必须改**，否则数据库连不上、AI 分析会报"未配置 API Key"。

打开你要用的那个后端文件（`bid_analysis_paddle.py` 或 `bid_analysis_tesseract.py`），文件顶部就是配置区：

```python
MYSQL_CONFIG = {
    "host": "127.0.0.1",            # ← 改成你的 MySQL 地址
    "port": 3306,
    "user": "root",                 # ← 数据库用户
    "password": "YOUR_DB_PASSWORD", # ← 改成你的密码
    "database": "cx",               # ← 数据库名（不存在会自动建）
    "charset": "utf8mb4",
}

AI_CONFIG = {
    "api_key":  "sk-XXXXXXXXXXXXXXXXXXXXXXXXXXXX",  # ← 你的大模型 API Key
    "base_url": "https://api.moonshot.cn",          # 任何 OpenAI 兼容服务都行
    "model":    "kimi-k2-turbo-preview",            # 对应模型名
}
```

默认对接 [Moonshot Kimi](https://platform.moonshot.cn)，但任何 **OpenAI 兼容**的服务都能直接接入：

| 服务 | base_url | model 示例 |
|---|---|---|
| Moonshot Kimi | `https://api.moonshot.cn` | `kimi-k2-turbo-preview` |
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` |
| 阿里通义千问 | `https://dashscope.aliyuncs.com/compatible-mode` | `qwen-plus` |
| OpenAI | `https://api.openai.com` | `gpt-4o-mini` |

---

## 启动 & 使用

```bash
# Linux / macOS
bash scripts/run_paddle.sh        # 启动 Paddle 版
bash scripts/run_tesseract.sh     # 或启动 Tesseract 版

# Windows
scripts\run_paddle.bat
scripts\run_tesseract.bat
```

服务监听 `0.0.0.0:5000`，浏览器打开 [http://localhost:5000](http://localhost:5000) 即可使用。

操作流程：

1. 拖拽或选择 ≥ 2 个标书文件（PDF / DOCX / DOC）
2. 可选：手工指定要重点比对的人名（用逗号分隔）
3. 选择 OCR 模式（默认 `smart` 即可）
4. 点击"开始审核"→ 实时看进度
5. 拿到重复项后，可以一键交给 AI 做围标 / 串标风险研判

---

## 核心检测能力

### 1. 跨标书重复识别

- **身份证号**：严格正则（首位非 0、年份 19xx/20xx、月份 01–12、日期 01–31、最后一位数字或 X）
- **人名**：jieba 词性标注（`flag == "nr"`）+ 长度过滤（2–4 字）+ 地理后缀黑名单（省/市/区/县/镇/乡/村/街/路）
- 命中后保留 ±60 字符上下文供 AI 研判

### 2. 格式指纹比对（"同一模板换名"识别）

| 证据维度 | 权重 | 说明 |
|---|---|---|
| 页眉 / 页脚完全一致 | **高** | 排除空内容；命中后按相似度细分等级 |
| 作者 / 最后修改人 / 文档标题 | **高** | 自动跳过 `python-docx`/`Microsoft Word`/`Normal.dotm` 等默认值 |
| `styles.xml` 哈希一致 | **高 / 低** | >20KB（深度定制模板）算高权重；小样式表只算低权重 |
| 生成软件 / 模板 / PDF 生成器 | 中 | 仅在非默认值时算证据 |
| 字体使用集合 Jaccard ≥ 0.9 | 中 | 至少 4 种字体 |
| 页面尺寸 / 页边距 | 低 | A4 + 默认页边距太普遍，不能单独定罪 |

得分公式：必须命中 ≥ 1 项高权重才计分，高权重 70% + 中权重 30%，多个高权重再叠加 ＋10/＋5 分；最终分 ≥ 50 才视为可疑配对。

### 3. AI 智能研判

- 仅把"命中重复项的上下文"发给大模型（**不发整份标书**），既保护隐私也省 token
- 身份证号在送 prompt 前自动脱敏：`110101****1234`
- 让 AI 给出 **重复类型 / 涉及标书 / 风险等级 (🔴🟡🟢) / 角色推断 / 整改建议**
- 端到端耗时与 token 消耗会写入 `audit_log` 表

### 4. 实时进度（SSE）

文件级 + 子任务级双层进度条，包括：文本提取、OCR 渲染、OCR 识别、指纹提取、交叉比对、格式相似度比对。

---

## 项目结构

```
bid-cross-audit/
├── README.md                       # 你正在看的这个
├── LICENSE                         # MIT
├── .gitignore                      # 忽略 venv / uploads / .env / 缓存等
├── requirements-paddle.txt         # PaddleOCR 版依赖
├── requirements-tesseract.txt      # Tesseract 版依赖
│
├── bid_analysis_paddle.py          # Paddle 后端（GPU 加速）
├── bid_analysis_tesseract.py       # Tesseract 后端（轻量 CPU）
├── index.html                      # 单页前端（暗色 UI）
│
├── scripts/                        # 一键脚本
│   ├── install.sh / install.bat    # 装依赖
│   ├── run_paddle.sh / .bat        # 启动 Paddle 版
│   └── run_tesseract.sh / .bat     # 启动 Tesseract 版
│
└── docs/                           # 设计 / 演示资料
    └── architecture.md
```

> **注意**：`uploads/` 目录会在首次运行时自动创建，用于保存用户上传的标书。出于隐私与体积考虑，已加入 `.gitignore`，**绝不应**提交到 GitHub。

---

## API 接口

所有接口都是 JSON。

| Method | Path | 说明 |
|---|---|---|
| `GET`  | `/`                    | 返回前端 `index.html` |
| `POST` | `/api/check`           | 上传文件，立即返回 `{task_id}`，处理在后台 |
| `GET`  | `/api/progress/<id>`   | SSE 流，实时推送阶段、百分比和最终结果 |
| `POST` | `/api/ai-analyze`      | 把命中的重复项交给大模型研判 |
| `GET`  | `/api/logs?page=&size=`| 分页查询 `audit_log` 审核日志 |

`POST /api/check` form-data：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `files` | file × N | ✅ | 至少 2 个，PDF / DOCX / DOC |
| `names` | string | ✗ | 重点关注的人名，逗号 / 空格 / 换行分隔 |
| `ocr_mode` | string | ✗ | `off` / `smart`（默认）/ `full` |

---

## 常见问题

**Q: 启动报 `ImportError: paddleocr`?**
A: 你装的是 `requirements-tesseract.txt` 但启动了 Paddle 版后端。两个后端二选一，对应 `requirements-*.txt`。

**Q: PaddleOCR 提示找不到 GPU？**
A: 检查 `nvidia-smi` 是否能看到显卡；`paddlepaddle-gpu` 的版本号要匹配 CUDA 版本（见 `requirements-paddle.txt` 注释）。装错了 `paddlepaddle` 的 CPU 版本就会回退 CPU 模式。

**Q: Windows 下 Tesseract 报 `tesseract is not installed or it's not in your PATH`？**
A: 打开 `bid_analysis_tesseract.py` 第 30 行附近，取消注释 `pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'`。

**Q: PDF 转图片失败？**
A: 你没装 poppler。Windows 把 `pdftoppm.exe` 所在目录加到 PATH；Linux/Mac 用包管理器装 `poppler-utils` / `poppler`。

**Q: AI 分析提示"后端未配置 API Key"？**
A: 你没改 `bid_analysis_*.py` 顶部的 `AI_CONFIG.api_key`。

**Q: 上传文件大小受限？**
A: 默认上限 500MB（`MAX_CONTENT_LENGTH`），可在文件顶部修改。

---

## License

MIT — 详见 [LICENSE](LICENSE)。
