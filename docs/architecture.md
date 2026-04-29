# 系统架构

```
┌──────────────────┐     POST /api/check        ┌─────────────────────────┐
│                  │ ────────────────────────►  │                         │
│   index.html     │                            │   Flask Backend (5000)  │
│   (Single Page)  │ ◄──── SSE /api/progress ── │                         │
│                  │                            │   bid_analysis_*.py     │
│                  │ ────── /api/ai-analyze ──► │                         │
└──────────────────┘                            └────────────┬────────────┘
                                                             │
                          ┌──────────────────────────────────┼──────────────────────┐
                          │                                  │                      │
                          ▼                                  ▼                      ▼
              ┌───────────────────────┐       ┌────────────────────────┐  ┌────────────────────┐
              │ pdfplumber / docx     │       │  PaddleOCR / Tesseract │  │  OpenAI-Compatible │
              │  文本与表格抽取       │       │  扫描页 / 嵌入图片 OCR │  │      LLM (Kimi /   │
              │                       │       │                        │  │  DeepSeek / 通义)  │
              └───────────────────────┘       └────────────────────────┘  └────────────────────┘
                          │
                          ▼
              ┌───────────────────────┐       ┌────────────────────────┐
              │  jieba 词性标注       │       │  zip + xml + hash 提取  │
              │   人名抽取            │       │  Word/PDF 格式指纹      │
              └───────────────────────┘       └────────────────────────┘
                          │                                │
                          └────────────────┬───────────────┘
                                           ▼
                          ┌────────────────────────────────────┐
                          │  跨文件交叉比对 + 格式相似度比对     │
                          │  - 身份证号 / 人名重复匹配           │
                          │  - 7 维加权指纹比对（必须命中高权重）│
                          └────────────────┬───────────────────┘
                                           │
                                           ▼
                          ┌────────────────────────────────────┐
                          │  审核日志写入 MySQL (audit_log)    │
                          └────────────────────────────────────┘
```

## 关键设计点

### 1. 任务异步化 + SSE

`POST /api/check` 立即返回 `task_id`，真正的处理放到后台 `threading.Thread` 里跑。前端开 `EventSource('/api/progress/<task_id>')`，后端用 `queue.Queue` 把 `progress` / `done` 事件推给 SSE 流。

为什么不直接长连接：标书 OCR 单文件可能跑 1–10 分钟，如果走同步 HTTP，反向代理（Nginx 默认 60s）会先超时断开。

### 2. OCR 模式三档

- `off`：完全不做 OCR，仅文本提取（最快）
- `smart`（默认）：先用 pdfplumber 提取，文字 < 50 字符的页面判为扫描页再 OCR（覆盖混合型 PDF）
- `full`：所有页面都强制 OCR（最准但最慢，扫描件优先）

### 3. PaddleOCR 单例 + 锁

PaddleOCR 模型加载约 200MB / 2–5 秒。多线程并发请求时，用 `threading.Lock` + 双重检查锁定保证只加载一次：

```python
_ocr_engine = None
_ocr_lock = threading.Lock()

def _get_ocr_engine():
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                _ocr_engine = PaddleOCR(...)
    return _ocr_engine
```

### 4. 格式指纹的"反默认值"机制

格式比对最容易翻车的地方是：两个标书都用同一版 Office 模板生成，所有"默认值"都一样（作者 = "User"、styles.xml 哈希相同、A4 默认页边距），看起来像串标但其实只是巧合。

解决：

- 维护一个 `DEFAULT_VALUES` 黑名单（`python-docx` / `Microsoft Word` / `Normal.dotm` / `User` / `Admin` / 空字符串等）
- 高权重证据（页眉/页脚一致、作者一致、styles 哈希）必须 **是非默认值** 才计分
- styles.xml 哈希一致还要看体积：> 20KB 才算"深度定制模板"，否则只给低权重

### 5. AI 调用做了上下文裁剪

只把命中的"重复项 + 上下文（前后 60 字符）"发给 LLM，不发整份标书：

- 隐私：标书往往涉及身份证、企业资质等敏感信息
- 成本：典型情况下 prompt 长度从几十万 token 降到几千 token
- 输出：要求结构化的 5 段式（重复类型 / 涉及标书 / 风险等级 / 问题分析 / 整改建议）

### 6. 数据库 schema 兼容性

`_init_db()` 不仅 `CREATE TABLE IF NOT EXISTS`，还会逐个 `ALTER TABLE ADD COLUMN`（异常忽略）补齐新字段，老用户升级时不用手工迁移。

## 文件目录约定

`send_from_directory(".", "index.html")` 用相对路径，所以：

- 启动命令必须从仓库根目录执行（`scripts/run_*.sh` / `.bat` 已经处理过，自动 `cd`）
- `uploads/` 由 Flask 在 `app.py` 同目录下自动创建
- `__pycache__/`、`uploads/`、`venv/` 都已在 `.gitignore`
