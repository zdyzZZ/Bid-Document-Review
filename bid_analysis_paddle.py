"""
标书交叉审核工具 - 后端
功能：
  1. 上传多个 PDF/Word 标书，程序自动检测跨文件的身份证号和人名重复
  2. 自动对扫描件页面/嵌入图片做 OCR，提取其中的文字一并参与比对
  3. 发现重复后，仅将重复项的上下文片段发给 AI 分析围标串标风险
"""

import os
import re
import uuid
import glob
import json as _json
import time
import queue
import zipfile
import tempfile
import threading
import traceback
import subprocess
from datetime import datetime
from collections import defaultdict

import pymysql
import pdfplumber
import jieba.posseg as pseg
import requests as http_requests
from PIL import Image
from docx import Document as DocxDocument
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__)
app.config["UPLOAD_FOLDER"] = os.path.join(os.path.dirname(__file__), "uploads")
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500MB

# ─── MySQL 配置（部署前请按实际环境修改） ───
# TODO: 部署时请把以下连接信息替换为你自己的 MySQL 实例。
#       数据库不需要预先建好，程序会自动 CREATE DATABASE IF NOT EXISTS。
MYSQL_CONFIG = {
    "host": "127.0.0.1",             # ← MySQL 服务地址（本机部署一般为 127.0.0.1）
    "port": 3306,                     # ← MySQL 端口
    "user": "root",                   # ← 数据库用户名
    "password": "YOUR_DB_PASSWORD",   # ← 改成你的数据库密码
    "database": "cx",                 # ← 数据库名（不存在会自动创建）
    "charset": "utf8mb4",
}

# ─── AI 配置（写死在后端，前端不需要填） ───
# TODO: 部署时请填入你自己的大模型 API Key。
#       示例默认使用 Moonshot Kimi（OpenAI 兼容接口）；也可换成任何
#       OpenAI 兼容服务（DeepSeek / 通义千问 / OpenAI 等），
#       只需把 base_url 和 model 改成对应服务即可。
AI_CONFIG = {
    "api_key": "sk-XXXXXXXXXXXXXXXXXXXXXXXXXXXX",  # ← 你的 API Key
    "base_url": "https://api.moonshot.cn",          # ← 服务的 base_url
    "model": "kimi-k2-turbo-preview",               # ← 调用的模型名
}

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

# OCR 单文件最多处理多少页（防止超大扫描件拖死服务）
OCR_MAX_PAGES = 200
# PDF 转图片的超时（秒）
PDFTOPPM_TIMEOUT = 600


# ─── 数据库初始化 ───

def _get_conn():
    """获取一个 MySQL 连接"""
    return pymysql.connect(**MYSQL_CONFIG)


def _init_db():
    """创建数据库和审核日志表（如不存在）"""
    cfg = {k: v for k, v in MYSQL_CONFIG.items() if k != "database"}
    try:
        conn = pymysql.connect(**cfg)
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{MYSQL_CONFIG['database']}` "
                f"DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.close()
    except Exception as e:
        print(f"[DB] 创建数据库失败: {e}")

    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id                      INT AUTO_INCREMENT PRIMARY KEY,
                    task_id                 VARCHAR(64) COMMENT '任务ID，用于关联AI分析',
                    request_ip              VARCHAR(64) COMMENT '客户端IP',
                    request_time            DATETIME COMMENT '请求时间',
                    file_names              TEXT COMMENT '上传文件名（逗号分隔）',
                    file_count              INT COMMENT '文件数量',
                    ocr_mode                VARCHAR(20) COMMENT 'OCR模式：off/smart/full',
                    used_ai                 TINYINT DEFAULT 0 COMMENT '是否使用AI：0否1是',
                    ai_model                VARCHAR(100) COMMENT 'AI模型名称',
                    duplicate_count         INT COMMENT '跨标书重复项数',
                    format_suspicion_count  INT COMMENT '格式雷同嫌疑对数',
                    duration_seconds        DECIMAL(10,2) COMMENT '审核处理耗时（秒）',
                    ai_duration_seconds     DECIMAL(10,2) COMMENT 'AI分析耗时（秒）',
                    status                  VARCHAR(20) DEFAULT 'success' COMMENT '状态：success/error',
                    error_msg               TEXT COMMENT '错误信息',
                    INDEX idx_task_id (task_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
            # 兼容旧表：如果表已存在但缺少新字段，自动加上
            for col, definition in [
                ("task_id", "VARCHAR(64) COMMENT '任务ID' AFTER id"),
                ("ai_duration_seconds", "DECIMAL(10,2) COMMENT 'AI分析耗时（秒）' AFTER duration_seconds"),
            ]:
                try:
                    cur.execute(f"ALTER TABLE audit_log ADD COLUMN {col} {definition}")
                except Exception:
                    pass  # 列已存在，忽略
        conn.commit()
        conn.close()
        print("[DB] MySQL 初始化成功")
    except Exception as e:
        print(f"[DB] 建表失败: {e}")


_init_db()


def _log_request(task_id="", ip="", file_names="", ocr_mode="",
                 duplicate_count=0, format_suspicion_count=0,
                 duration=0, status="success", error_msg=""):
    """插入一条审核日志"""
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO audit_log
                (task_id, request_ip, request_time, file_names, file_count,
                 ocr_mode, duplicate_count, format_suspicion_count,
                 duration_seconds, status, error_msg)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                task_id,
                ip,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                file_names,
                len(file_names.split(", ")) if file_names else 0,
                ocr_mode,
                duplicate_count,
                format_suspicion_count,
                round(duration, 2),
                status,
                error_msg[:2000] if error_msg else "",
            ))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[DB] 写入日志失败: {e}")


def _update_ai_status(task_id, ai_model="", ai_duration=0,
                       status="success", error_msg=""):
    """AI 分析完成后，更新对应审核记录的 AI 相关字段"""
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE audit_log
                SET used_ai = 1,
                    ai_model = %s,
                    ai_duration_seconds = %s,
                    status = CASE WHEN %s = 'error' THEN 'ai_error' ELSE status END,
                    error_msg = CASE WHEN %s = 'error' THEN %s ELSE error_msg END
                WHERE task_id = %s
                ORDER BY id DESC
                LIMIT 1
            """, (
                ai_model,
                round(ai_duration, 2),
                status, status, error_msg[:2000] if error_msg else "",
                task_id,
            ))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[DB] 更新AI状态失败: {e}")


# ─── 全局错误处理：API 路径下保证返回 JSON ───

@app.route("/favicon.ico")
def favicon():
    # 返回空图标，避免浏览器 404 报错
    return "", 204


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "接口不存在"}), 404
    return "页面不存在", 404


@app.errorhandler(413)
def too_large(e):
    return jsonify({
        "error": f"文件过大，单次请求上限 {app.config['MAX_CONTENT_LENGTH'] // (1024*1024)}MB"
    }), 413


@app.errorhandler(500)
def server_error(e):
    traceback.print_exc()
    return jsonify({"error": f"服务器内部错误: {str(e)}"}), 500


@app.errorhandler(Exception)
def handle_exception(e):
    # 只拦截 API 路径的异常返回 JSON
    if request.path.startswith("/api/"):
        traceback.print_exc()
        return jsonify({"error": f"{type(e).__name__}: {str(e)}"}), 500
    # 非 API 路径：404 之类的直接返回简单文本，不再 raise 刷屏
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e.get_body(), e.code
    traceback.print_exc()
    return "服务器内部错误", 500


# ─── 正则 ───
ID_CARD_RE = re.compile(
    r"(?<!\d)"
    r"[1-9]\d{5}"
    r"(?:19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])"
    r"\d{3}[\dXx]"
    r"(?!\d)"
)


# ─── 人名提取（jieba 词性标注） ───

def auto_extract_names(pages: list[dict]) -> set[str]:
    _geo_suffixes = ("省", "市", "区", "县", "镇", "乡", "村", "街", "路")
    candidates = set()
    for p in pages:
        for word, flag in pseg.cut(p["text"]):
            if flag == "nr" and 2 <= len(word) <= 4:
                if not re.match(r"^[\u4e00-\u9fa5]{2,4}$", word):
                    continue
                if word[-1] in _geo_suffixes:
                    continue
                candidates.add(word)
    return candidates


# ─── 格式指纹提取（用于检测不同公司使用相同模板的串标嫌疑） ───

def extract_docx_fingerprint(file_path: str) -> dict:
    """
    提取 Word 文档的格式指纹。
    包含：元数据、字体/字号分布、页眉页脚、页面设置等。
    """
    fp = {
        "type": "docx",
        "metadata": {},
        "headers": [],
        "footers": [],
        "fonts": {},          # {字体名: 出现次数}
        "font_sizes": {},     # {字号: 出现次数}
        "page_setup": {},
        "style_count": 0,
        "default_font": None,
        "default_size": None,
    }

    try:
        doc = DocxDocument(file_path)

        # 1. 核心元数据（作者、最后修改人、生成软件等）
        cp = doc.core_properties
        fp["metadata"] = {
            "author": cp.author or "",
            "last_modified_by": cp.last_modified_by or "",
            "title": cp.title or "",
            "subject": cp.subject or "",
        }

        # 2. 段落字体/字号统计
        font_counter = defaultdict(int)
        size_counter = defaultdict(int)
        for para in doc.paragraphs:
            for run in para.runs:
                font_name = run.font.name
                font_size = run.font.size
                if font_name:
                    font_counter[font_name] += 1
                if font_size:
                    size_counter[str(font_size.pt)] += 1

        fp["fonts"] = dict(font_counter)
        fp["font_sizes"] = dict(size_counter)

        # 3. 页眉页脚内容
        for section in doc.sections:
            # 页眉
            if section.header:
                header_text = " ".join(
                    p.text.strip() for p in section.header.paragraphs if p.text.strip()
                )
                if header_text:
                    fp["headers"].append(header_text)
            # 页脚
            if section.footer:
                footer_text = " ".join(
                    p.text.strip() for p in section.footer.paragraphs if p.text.strip()
                )
                if footer_text:
                    fp["footers"].append(footer_text)

            # 页面设置
            if not fp["page_setup"]:
                try:
                    fp["page_setup"] = {
                        "page_width": round(section.page_width.cm, 2) if section.page_width else None,
                        "page_height": round(section.page_height.cm, 2) if section.page_height else None,
                        "left_margin": round(section.left_margin.cm, 2) if section.left_margin else None,
                        "right_margin": round(section.right_margin.cm, 2) if section.right_margin else None,
                        "top_margin": round(section.top_margin.cm, 2) if section.top_margin else None,
                        "bottom_margin": round(section.bottom_margin.cm, 2) if section.bottom_margin else None,
                    }
                except Exception:
                    pass

        # 4. 样式数量
        fp["style_count"] = len(doc.styles)

        # 5. 从 docx 压缩包里读更深的元数据
        with zipfile.ZipFile(file_path, "r") as z:
            # app.xml：生成文档的应用程序
            if "docProps/app.xml" in z.namelist():
                app_xml = z.read("docProps/app.xml").decode("utf-8", errors="ignore")
                app_match = re.search(r"<Application>([^<]+)</Application>", app_xml)
                if app_match:
                    fp["metadata"]["application"] = app_match.group(1)
                ver_match = re.search(r"<AppVersion>([^<]+)</AppVersion>", app_xml)
                if ver_match:
                    fp["metadata"]["app_version"] = ver_match.group(1)
                template_match = re.search(r"<Template>([^<]+)</Template>", app_xml)
                if template_match:
                    fp["metadata"]["template"] = template_match.group(1)

            # core.xml：创建时间、修改时间
            if "docProps/core.xml" in z.namelist():
                core_xml = z.read("docProps/core.xml").decode("utf-8", errors="ignore")
                created_match = re.search(r'<dcterms:created[^>]*>([^<]+)</dcterms:created>', core_xml)
                if created_match:
                    fp["metadata"]["created"] = created_match.group(1)

            # styles.xml：样式表指纹（模板的特征）
            if "word/styles.xml" in z.namelist():
                styles_xml = z.read("word/styles.xml")
                # 用简单的哈希作为样式表指纹
                import hashlib
                fp["styles_hash"] = hashlib.md5(styles_xml).hexdigest()[:16]
                fp["styles_size"] = len(styles_xml)

        # 推算默认字体/字号（用最常用的）
        if font_counter:
            fp["default_font"] = max(font_counter, key=font_counter.get)
        if size_counter:
            fp["default_size"] = max(size_counter, key=size_counter.get)

    except Exception as e:
        print(f"[Fingerprint] docx 提取失败: {e}")

    return fp


def extract_pdf_fingerprint(file_path: str) -> dict:
    """
    提取 PDF 的格式指纹。
    PDF 信息没 Word 那么丰富，主要是元数据 + 页面尺寸 + 字体集合。
    """
    fp = {
        "type": "pdf",
        "metadata": {},
        "headers": [],
        "footers": [],
        "fonts": {},
        "font_sizes": {},
        "page_setup": {},
    }

    try:
        with pdfplumber.open(file_path) as pdf:
            # 元数据
            meta = pdf.metadata or {}
            fp["metadata"] = {
                "author": meta.get("Author", "") or "",
                "creator": meta.get("Creator", "") or "",
                "producer": meta.get("Producer", "") or "",
                "title": meta.get("Title", "") or "",
                "subject": meta.get("Subject", "") or "",
                "created": str(meta.get("CreationDate", "")),
                "modified": str(meta.get("ModDate", "")),
            }

            # 首页尺寸作为页面设置
            if pdf.pages:
                first = pdf.pages[0]
                fp["page_setup"] = {
                    "page_width": round(first.width / 28.35, 2),   # pt → cm
                    "page_height": round(first.height / 28.35, 2),
                }

            # 字体和字号（采样前 5 页，省时间）
            font_counter = defaultdict(int)
            size_counter = defaultdict(int)
            for page in pdf.pages[:5]:
                try:
                    for char in page.chars:
                        fn = char.get("fontname", "")
                        fs = char.get("size", 0)
                        if fn:
                            # 去掉字体前缀（如 ABCDEF+SimSun → SimSun）
                            clean_fn = re.sub(r"^[A-Z]{6}\+", "", fn)
                            font_counter[clean_fn] += 1
                        if fs:
                            size_counter[str(round(fs, 1))] += 1
                except Exception:
                    pass

            fp["fonts"] = dict(font_counter)
            fp["font_sizes"] = dict(size_counter)

            # 页眉页脚：取前 3 页的顶部和底部文字
            header_candidates = []
            footer_candidates = []
            for page in pdf.pages[:3]:
                try:
                    # 顶部 10% 区域的文字作为页眉候选
                    h_bbox = (0, 0, page.width, page.height * 0.1)
                    header_text = page.within_bbox(h_bbox).extract_text() or ""
                    if header_text.strip():
                        header_candidates.append(header_text.strip())
                    # 底部 10% 区域作为页脚
                    f_bbox = (0, page.height * 0.9, page.width, page.height)
                    footer_text = page.within_bbox(f_bbox).extract_text() or ""
                    if footer_text.strip():
                        footer_candidates.append(footer_text.strip())
                except Exception:
                    pass
            fp["headers"] = header_candidates
            fp["footers"] = footer_candidates

    except Exception as e:
        print(f"[Fingerprint] pdf 提取失败: {e}")

    return fp


def extract_fingerprint(file_path: str) -> dict:
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".pdf":
        return extract_pdf_fingerprint(file_path)
    elif ext in (".docx", ".doc"):
        return extract_docx_fingerprint(file_path)
    return {"type": "unknown"}


# ─── 指纹相似度比对 ───

def _jaccard(a: dict, b: dict) -> float:
    """对两个 {key: count} 字典计算 Jaccard 相似度（基于 key 集合）"""
    sa, sb = set(a.keys()), set(b.keys())
    if not sa and not sb:
        return 0.0
    inter = sa & sb
    union = sa | sb
    return len(inter) / len(union) if union else 0.0


def _text_similarity(a: str, b: str) -> float:
    """简单的文本相似度（基于字符集合的 Jaccard）"""
    if not a or not b:
        return 0.0
    sa = set(a)
    sb = set(b)
    inter = sa & sb
    union = sa | sb
    return len(inter) / len(union) if union else 0.0


def compare_fingerprints(fp1: dict, fp2: dict) -> dict:
    """
    比对两个文档的格式指纹，返回相似度详情。
    评分原则：
      - 高权重证据（页眉/页脚内容一致、styles.xml 哈希一致、非默认作者名相同）
        才能得到高分
      - 默认值（python-docx、Normal.dotm 等通用值）忽略不计
      - 两个文件都是同类型软件生成不算串标证据
    """
    matches = []
    high_scores = []    # 高权重证据得分
    medium_scores = []  # 中权重证据得分

    # 默认值黑名单（这些值相同不能作为证据）
    DEFAULT_VALUES = {
        "python-docx", "Microsoft Office Word", "Microsoft Word",
        "Normal.dotm", "Normal.dot", "Normal",
        "Microsoft Macintosh Word", "WPS Office",
        "", "Unknown", "User", "Admin",
    }

    def is_meaningful(v: str) -> bool:
        """判断一个元数据值是否有辨识度（非默认值）"""
        if not v or not v.strip():
            return False
        return v.strip() not in DEFAULT_VALUES

    # 1. 页眉完全一致（高权重证据）
    headers1 = " ".join(fp1.get("headers", []))
    headers2 = " ".join(fp2.get("headers", []))
    if headers1 and headers2:
        if headers1 == headers2:
            matches.append({
                "type": "页眉完全一致",
                "detail": headers1[:80] + ("…" if len(headers1) > 80 else ""),
                "weight": "高",
            })
            high_scores.append(100)
        else:
            sim = _text_similarity(headers1, headers2)
            if sim > 0.7:
                matches.append({
                    "type": "页眉高度相似",
                    "detail": f"相似度 {int(sim*100)}%",
                    "weight": "中",
                })
                medium_scores.append(sim * 80)

    # 2. 页脚一致（高权重）
    footers1 = " ".join(fp1.get("footers", []))
    footers2 = " ".join(fp2.get("footers", []))
    if footers1 and footers2:
        if footers1 == footers2:
            matches.append({
                "type": "页脚完全一致",
                "detail": footers1[:80] + ("…" if len(footers1) > 80 else ""),
                "weight": "高",
            })
            high_scores.append(100)
        else:
            sim = _text_similarity(footers1, footers2)
            if sim > 0.7:
                matches.append({
                    "type": "页脚高度相似",
                    "detail": f"相似度 {int(sim*100)}%",
                    "weight": "中",
                })
                medium_scores.append(sim * 80)

    # 3. 作者/最后修改人完全一致（必须是有意义的值，非默认）
    m1 = fp1.get("metadata", {})
    m2 = fp2.get("metadata", {})

    for key, label in [("author", "文档作者"), ("last_modified_by", "最后修改人"),
                       ("title", "文档标题")]:
        v1 = (m1.get(key) or "").strip()
        v2 = (m2.get(key) or "").strip()
        if is_meaningful(v1) and v1 == v2:
            matches.append({
                "type": f"{label}相同",
                "detail": v1,
                "weight": "高",
            })
            high_scores.append(100)

    # 4. 生成软件/版本/模板：只在有辨识度（非默认值）时才算证据
    for key, label in [("application", "生成软件"), ("template", "模板文件"),
                       ("producer", "PDF 生成器")]:
        v1 = (m1.get(key) or "").strip()
        v2 = (m2.get(key) or "").strip()
        if is_meaningful(v1) and v1 == v2:
            matches.append({
                "type": f"{label}相同（非默认值）",
                "detail": v1,
                "weight": "中",
            })
            medium_scores.append(60)

    # 5. styles.xml 哈希一致（高权重证据——Word 样式表指纹）
    # 注意：如果两个都是用 python-docx 生成的空白模板，哈希必然一样，所以需要
    # 结合其他证据判断。单独 styles 一致只给中权重。
    s1 = fp1.get("styles_hash")
    s2 = fp2.get("styles_hash")
    if s1 and s2 and s1 == s2:
        # 只有样式表体积足够大（说明有实际定制）才算高权重
        size1 = fp1.get("styles_size", 0)
        if size1 > 20000:  # >20KB 的 styles.xml 说明是经过大量编辑的
            matches.append({
                "type": "Word 样式表完全相同",
                "detail": f"styles.xml 指纹一致（{size1} 字节）",
                "weight": "高",
            })
            high_scores.append(100)
        else:
            matches.append({
                "type": "Word 基础样式表相同",
                "detail": "样式表较小，可能是默认模板",
                "weight": "低",
            })

    # 6. 页面设置一致（中权重）
    ps1 = fp1.get("page_setup", {})
    ps2 = fp2.get("page_setup", {})
    if ps1 and ps2:
        same_keys = [k for k in ps1 if k in ps2 and ps1[k] == ps2[k] and ps1[k] is not None]
        if len(same_keys) >= 4:
            # A4 + 默认页边距全国 99% 的 Word 文档都一样，不能作为强证据
            matches.append({
                "type": "页面设置完全一致",
                "detail": f"{len(same_keys)} 项参数相同（尺寸、页边距等）",
                "weight": "低",
            })

    # 7. 字体集合相似度（中权重）
    font_sim = _jaccard(fp1.get("fonts", {}), fp2.get("fonts", {}))
    if font_sim > 0.9 and len(fp1.get("fonts", {})) >= 4:
        matches.append({
            "type": "字体使用组合高度相似",
            "detail": f"字体集合 Jaccard 相似度 {int(font_sim*100)}%（{len(fp1['fonts'])} 种字体）",
            "weight": "中",
        })
        medium_scores.append(font_sim * 70)

    # ─── 综合评分 ───
    # 评分原则：至少要命中 1 项高权重证据，才会给出风险得分
    if not high_scores:
        # 没有高权重证据，直接返回低分（即使中权重证据多）
        total = 0
        if medium_scores:
            total = min(40, sum(medium_scores) / len(medium_scores) * 0.5)
    else:
        # 命中高权重证据后，计算综合分数
        high_avg = sum(high_scores) / len(high_scores)
        med_avg = sum(medium_scores) / len(medium_scores) if medium_scores else 0
        # 高权重占 70%，中权重占 30%
        total = high_avg * 0.7 + med_avg * 0.3
        # 多个高权重证据额外加分
        if len(high_scores) >= 2:
            total = min(100, total + 10)
        if len(high_scores) >= 3:
            total = min(100, total + 5)

    return {
        "score": round(total, 1),
        "matches": matches,
    }


def check_format_similarity(file_fingerprints: list[dict],
                             threshold: float = 50) -> list[dict]:
    """
    对所有文件两两比对格式相似度，返回相似度超阈值的配对。
    """
    suspicions = []
    n = len(file_fingerprints)
    for i in range(n):
        for j in range(i + 1, n):
            a = file_fingerprints[i]
            b = file_fingerprints[j]
            if "fingerprint" not in a or "fingerprint" not in b:
                continue
            cmp = compare_fingerprints(a["fingerprint"], b["fingerprint"])
            if cmp["score"] >= threshold:
                suspicions.append({
                    "file_a": a["file_name"],
                    "file_b": b["file_name"],
                    "score": cmp["score"],
                    "matches": cmp["matches"],
                })
    # 按得分降序
    suspicions.sort(key=lambda x: x["score"], reverse=True)
    return suspicions


# ─── OCR 处理（PaddleOCR GPU 加速） ───

# 延迟初始化 PaddleOCR 引擎（第一次调用时加载模型）
_ocr_engine = None
_ocr_lock = threading.Lock()


def _get_ocr_engine():
    """懒加载 PaddleOCR，只初始化一次，线程安全"""
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                from paddleocr import PaddleOCR
                print("[OCR] 初始化 PaddleOCR (GPU)...")
                _ocr_engine = PaddleOCR(
                    use_angle_cls=True,  # 自动检测文字方向
                    lang="ch",           # 中文+英文
                    use_gpu=True,        # GPU 加速
                    show_log=False,      # 不刷日志
                )
                print("[OCR] PaddleOCR 初始化完成")
    return _ocr_engine


def ocr_image(image_path: str) -> str:
    """对单张图片做 OCR，返回识别文本"""
    try:
        engine = _get_ocr_engine()
        result = engine.ocr(image_path, cls=True)
        if not result or not result[0]:
            return ""
        # PaddleOCR 3.5 返回格式: [[line_info, ...], ...]
        # line_info: [bbox, (text, confidence)]
        lines = []
        for page_result in result:
            if not page_result:
                continue
            for line_info in page_result:
                if line_info and len(line_info) >= 2:
                    text_info = line_info[1]
                    if isinstance(text_info, (list, tuple)) and len(text_info) >= 1:
                        lines.append(str(text_info[0]))
                    elif isinstance(text_info, str):
                        lines.append(text_info)
        return "\n".join(lines)
    except Exception as e:
        print(f"[OCR] 单图失败: {e}")
        return ""


def ocr_pdf_pages(pdf_path: str, page_nums: list[int] = None,
                   progress_cb=None) -> dict:
    """
    将 PDF 指定页（或全部页）渲染为图片做 OCR。
    page_nums=None 时处理全部，否则只处理指定页码列表。
    progress_cb(stage, current, total, msg) 可选进度回调
    返回 {页码: ocr文本}
    """
    ocr_results = {}
    with tempfile.TemporaryDirectory() as tmpdir:
        # 只渲染需要的页（节省时间）
        if page_nums:
            pages_to_process = page_nums[:OCR_MAX_PAGES]
            total = len(pages_to_process)
            for idx, pn in enumerate(pages_to_process, 1):
                # 渲染前推送进度
                if progress_cb:
                    progress_cb("ocr", idx, total,
                                f"渲染第 {pn} 页图像… ({idx}/{total})")
                try:
                    subprocess.run(
                        ["pdftoppm", "-jpeg", "-r", "150",
                         "-f", str(pn), "-l", str(pn),
                         pdf_path, f"{tmpdir}/page"],
                        capture_output=True, timeout=120,
                    )
                    # 渲染完推送进度
                    if progress_cb:
                        progress_cb("ocr", idx, total,
                                    f"识别第 {pn} 页文字… ({idx}/{total})")
                    # 渲染完立即 OCR
                    img_pattern = f"{tmpdir}/page-*{pn}.jpg"
                    matching = sorted(glob.glob(img_pattern))
                    for img_path in matching:
                        if str(pn) in os.path.basename(img_path):
                            text = ocr_image(img_path)
                            if text:
                                ocr_results[pn] = text
                            break
                    if progress_cb:
                        progress_cb("ocr", idx, total,
                                    f"OCR 第 {pn} 页完成 ({idx}/{total})")
                except subprocess.TimeoutExpired:
                    print(f"[OCR] 页 {pn} 渲染超时，跳过")
                    continue
                except Exception as e:
                    print(f"[OCR] 页 {pn} 失败: {e}")
                    continue
            return ocr_results
        else:
            try:
                subprocess.run(
                    ["pdftoppm", "-jpeg", "-r", "150", pdf_path, f"{tmpdir}/page"],
                    capture_output=True, timeout=PDFTOPPM_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                print("[OCR] 整文件渲染超时")

        # 对生成的图片做 OCR
        img_files = sorted(glob.glob(f"{tmpdir}/page-*.jpg"))[:OCR_MAX_PAGES]
        total = len(img_files)
        for idx, img_path in enumerate(img_files, 1):
            base = os.path.basename(img_path)
            m = re.search(r"page-0*(\d+)\.jpg", base)
            if not m:
                continue
            page_num = int(m.group(1))
            text = ocr_image(img_path)
            if text:
                ocr_results[page_num] = text
            if progress_cb:
                progress_cb("ocr", idx, total, f"OCR {idx}/{total}")
    return ocr_results


def ocr_docx_images(docx_path: str) -> str:
    """提取 Word 文档中嵌入的图片做 OCR"""
    ocr_texts = []
    try:
        with zipfile.ZipFile(docx_path, "r") as z:
            image_files = [
                n for n in z.namelist()
                if n.startswith("word/media/")
                and n.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".tiff"))
            ]
            with tempfile.TemporaryDirectory() as tmpdir:
                for idx, img_name in enumerate(image_files):
                    if idx >= OCR_MAX_PAGES:
                        break
                    img_data = z.read(img_name)
                    ext = os.path.splitext(img_name)[1]
                    img_path = os.path.join(tmpdir, f"img_{idx}{ext}")
                    with open(img_path, "wb") as f:
                        f.write(img_data)
                    text = ocr_image(img_path)
                    if text and len(text) > 5:
                        ocr_texts.append(text)
    except Exception as e:
        print(f"[OCR] docx 图片提取失败: {e}")
    return "\n".join(ocr_texts)


# ─── 文档处理 ───

SUPPORTED_EXT = (".pdf", ".docx", ".doc")


def extract_text_from_pdf(file_path: str, ocr_mode: str = "smart",
                           progress_cb=None) -> list[dict]:
    """
    提取 PDF 文本。
      ocr_mode = 'off'    → 不做 OCR
      ocr_mode = 'smart'  → 自动检测扫描页（文字极少的）做 OCR
      ocr_mode = 'full'   → 所有页强制 OCR（最彻底，耗时最长）
    progress_cb(stage, current, total, msg) 可选进度回调
    """
    def _report(stage, cur, total, msg=""):
        if progress_cb:
            progress_cb(stage, cur, total, msg)

    pages = []
    try:
        with pdfplumber.open(file_path) as pdf:
            total_pages = len(pdf.pages)
            for i, page in enumerate(pdf.pages, 1):
                text = page.extract_text() or ""
                pages.append({"page": i, "text": text})
                if i % 5 == 0 or i == total_pages:
                    _report("extract", i, total_pages, f"提取文本 {i}/{total_pages}")
    except Exception as e:
        print(f"[PDF] pdfplumber 解析失败: {e}")
        pages = []

    if ocr_mode == "off":
        return pages or [{"page": 1, "text": ""}]

    # 判定哪些页需要 OCR
    if ocr_mode == "full":
        # 全量：所有页都 OCR
        scan_page_nums = [p["page"] for p in pages] if pages else None
    else:
        # smart：文字少于 50 字符的页判为扫描件（阈值放宽，覆盖混合型 PDF）
        scan_page_nums = [p["page"] for p in pages if len(p["text"].strip()) < 50]

    # 如果 pdfplumber 完全没读出页，退化为整文件 OCR
    if not pages:
        _report("ocr", 0, 0, "文档无可提取文字，启动整文件 OCR")
        ocr_results = ocr_pdf_pages(file_path, page_nums=None, progress_cb=progress_cb)
        return [
            {"page": pn, "text": "[OCR识别]\n" + txt, "ocr": True}
            for pn, txt in sorted(ocr_results.items())
        ] or [{"page": 1, "text": ""}]

    if scan_page_nums:
        _report("ocr", 0, len(scan_page_nums),
                f"检测到 {len(scan_page_nums)} 页需 OCR（共 {len(pages)} 页）")
        ocr_results = ocr_pdf_pages(file_path, page_nums=scan_page_nums,
                                     progress_cb=progress_cb)
        for p in pages:
            ocr_text = ocr_results.get(p["page"], "")
            if ocr_text:
                if p["text"].strip():
                    p["text"] = p["text"] + "\n[OCR识别]\n" + ocr_text
                else:
                    p["text"] = "[OCR识别]\n" + ocr_text
                p["ocr"] = True

    return pages


def extract_text_from_docx(file_path: str, ocr_mode: str = "smart",
                            progress_cb=None) -> list[dict]:
    doc = DocxDocument(file_path)
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]

    for table in doc.tables:
        for row in table.rows:
            row_text = " ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
            if row_text:
                paragraphs.append(row_text)

    ocr_marker = False
    if ocr_mode != "off":
        if progress_cb:
            progress_cb("ocr", 0, 0, "提取嵌入图片中…")
        ocr_text = ocr_docx_images(file_path)
        if ocr_text:
            paragraphs.append("[OCR识别-嵌入图片]")
            paragraphs.append(ocr_text)
            ocr_marker = True

    if not paragraphs:
        return [{"page": 1, "text": ""}]

    chunk_size = 50
    pages = []
    for i in range(0, len(paragraphs), chunk_size):
        chunk = paragraphs[i:i + chunk_size]
        page_data = {"page": i // chunk_size + 1, "text": "\n".join(chunk)}
        if ocr_marker and "[OCR识别" in page_data["text"]:
            page_data["ocr"] = True
        pages.append(page_data)
    return pages


def extract_text(file_path: str, ocr_mode: str = "smart",
                  progress_cb=None) -> list[dict]:
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".pdf":
        return extract_text_from_pdf(file_path, ocr_mode, progress_cb)
    elif ext in (".docx", ".doc"):
        return extract_text_from_docx(file_path, ocr_mode, progress_cb)
    else:
        raise ValueError(f"不支持的文件格式: {ext}")


# ─── 匹配与交叉比对 ───

def find_id_cards(pages: list[dict]) -> list[dict]:
    results = []
    for p in pages:
        for m in ID_CARD_RE.finditer(p["text"]):
            start = max(0, m.start() - 60)
            end = min(len(p["text"]), m.end() + 60)
            ctx = p["text"][start:end].replace("\n", " ").strip()
            results.append({
                "value": m.group(),
                "page": p["page"],
                "context": f"…{ctx}…",
            })
    return results


def find_names(pages: list[dict], name_set: set[str]) -> list[dict]:
    results = []
    if not name_set:
        return results
    for p in pages:
        for name in name_set:
            idx = 0
            while True:
                idx = p["text"].find(name, idx)
                if idx == -1:
                    break
                start = max(0, idx - 50)
                end = min(len(p["text"]), idx + len(name) + 50)
                ctx = p["text"][start:end].replace("\n", " ").strip()
                results.append({
                    "value": name,
                    "page": p["page"],
                    "context": f"…{ctx}…",
                })
                idx += len(name)
    return results


def cross_check(file_results: list[dict]) -> dict:
    value_map = defaultdict(list)
    for fr in file_results:
        seen_in_file = set()
        for item_type in ("id_cards", "names"):
            for item in fr.get(item_type, []):
                key = item["value"].upper()
                file_key = (key, fr["file_name"])
                if file_key not in seen_in_file:
                    seen_in_file.add(file_key)
                    value_map[key].append({
                        **item,
                        "file_name": fr["file_name"],
                        "type": "身份证号" if item_type == "id_cards" else "姓名",
                    })
    duplicates = {}
    for key, items in value_map.items():
        unique_files = {it["file_name"] for it in items}
        if len(unique_files) >= 2:
            duplicates[key] = items
    return duplicates


# ─── AI 分析 ───

def build_ai_prompt(duplicates: dict) -> str:
    sections = []
    for value, items in duplicates.items():
        is_id = bool(re.match(r"^\d{17}[\dXx]$", value, re.I))
        label = "身份证号" if is_id else "姓名"
        display = value[:6] + "****" + value[-4:] if is_id else value
        lines = [f"【{label}】{display}"]
        for it in items:
            lines.append(
                f"  ▸ 标书「{it['file_name']}」第{it['page']}页\n"
                f"    上下文: {it['context']}"
            )
        sections.append("\n".join(lines))

    dup_text = "\n\n".join(sections)

    return f"""你是一位资深的招投标审核专家。以下是通过程序自动检测发现的"跨标书重复人员信息"。
同一个人（相同身份证号或姓名）出现在不同投标单位的标书中，可能构成围标、串标嫌疑。

请逐项分析每一条重复记录，给出：

1. **重复类型**（身份证号重复 / 姓名重复）
2. **涉及标书**（列出具体文件名）
3. **风险等级**（🔴高风险 / 🟡中风险 / 🟢低风险）
   - 高风险：同一身份证号出现在不同投标单位，明确的围标串标嫌疑
   - 中风险：同一姓名出现在不同单位且上下文角色不同
   - 低风险：常见姓名巧合、或同一人在同一单位不同角色
4. **具体问题**（根据上下文片段说明此人在各标书中担任什么角色）
5. **整改建议**（应如何处理，是否需要废标、要求澄清等）

最后给出一个**总体结论**和**处理优先级排序**。

---
检测到的跨标书重复信息（共 {len(duplicates)} 项）：

{dup_text}"""


def call_ai_analysis(duplicates: dict, api_key: str,
                     base_url: str, model: str) -> dict:
    prompt = build_ai_prompt(duplicates)
    prompt_chars = len(prompt)
    est_tokens = int(prompt_chars / 1.5)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    payload = {
        "model": model,
        "max_tokens": 2000,
        "messages": [{"role": "user", "content": prompt}],
    }

    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    resp = http_requests.post(url, headers=headers, json=payload, timeout=120)

    if resp.status_code != 200:
        try:
            err_msg = resp.json().get("error", {}).get("message", resp.text[:300])
        except Exception:
            err_msg = resp.text[:300]
        raise Exception(f"API 返回 {resp.status_code}: {err_msg}")

    data = resp.json()
    choices = data.get("choices", [])
    analysis = choices[0].get("message", {}).get("content", "") if choices else "AI 未返回有效内容"

    usage = data.get("usage", {})
    return {
        "analysis": analysis,
        "prompt_chars": prompt_chars,
        "est_input_tokens": est_tokens,
        "actual_input_tokens": usage.get("prompt_tokens"),
        "actual_output_tokens": usage.get("completion_tokens"),
    }


# ─── 任务管理（支持进度推送） ───

# 任务存储：{task_id: {"queue": Queue, "result": dict|None, "error": str|None, "done": bool}}
_tasks = {}
_tasks_lock = threading.Lock()


def _new_task():
    tid = uuid.uuid4().hex
    with _tasks_lock:
        _tasks[tid] = {
            "queue": queue.Queue(maxsize=500),
            "result": None,
            "error": None,
            "done": False,
            "created": time.time(),
        }
    return tid


def _push_event(task_id, event_type, data):
    with _tasks_lock:
        t = _tasks.get(task_id)
    if not t:
        return
    try:
        t["queue"].put_nowait({"type": event_type, "data": data})
    except queue.Full:
        pass  # 丢弃旧事件


def _finish_task(task_id, result=None, error=None):
    with _tasks_lock:
        t = _tasks.get(task_id)
    if not t:
        return
    t["result"] = result
    t["error"] = error
    t["done"] = True
    # 把 result 直接放进 done 事件，避免前后端顺序问题
    try:
        t["queue"].put_nowait({
            "type": "done",
            "data": {"error": error, "result": result},
        })
    except queue.Full:
        pass


def _cleanup_old_tasks():
    """清理 1 小时前的任务"""
    now = time.time()
    with _tasks_lock:
        old = [tid for tid, t in _tasks.items() if now - t["created"] > 3600]
        for tid in old:
            del _tasks[tid]


# ─── 核心处理函数（后台线程里运行） ───

def _do_check(task_id, saved_files, user_names, ocr_mode, request_ip=""):
    """后台线程：处理所有文件并推送进度"""
    start_time = time.time()
    file_names_str = ", ".join(name for name, _ in saved_files)
    try:
        file_results = []
        all_auto_names = set()
        total_ocr_pages = 0
        total_files = len(saved_files)

        for file_idx, (orig_name, save_path) in enumerate(saved_files, 1):
            _push_event(task_id, "progress", {
                "stage": "file",
                "msg": f"处理文件 {file_idx}/{total_files}: {orig_name}",
                "file_index": file_idx,
                "total_files": total_files,
                "current_file": orig_name,
                "percent": int((file_idx - 1) / total_files * 100),
            })

            def cb(stage, cur, total, msg):
                payload = {
                    "stage": stage,
                    "msg": f"[{orig_name}] {msg}",
                    "file_index": file_idx,
                    "total_files": total_files,
                    "current_file": orig_name,
                    "sub_current": cur,
                    "sub_total": total,
                }
                if total > 0:
                    file_done_pct = (file_idx - 1) / total_files * 100
                    file_width = 100 / total_files
                    payload["percent"] = int(file_done_pct + file_width * cur / total)
                _push_event(task_id, "progress", payload)

            try:
                pages = extract_text(save_path, ocr_mode=ocr_mode, progress_cb=cb)
                id_cards = find_id_cards(pages)
                auto_names = auto_extract_names(pages)
                all_auto_names.update(auto_names)

                file_ocr_pages = sum(1 for p in pages if p.get("ocr"))
                total_ocr_pages += file_ocr_pages

                # 提取格式指纹（用于串标格式比对）
                _push_event(task_id, "progress", {
                    "stage": "fingerprint",
                    "msg": f"[{orig_name}] 提取格式指纹…",
                    "file_index": file_idx,
                    "total_files": total_files,
                    "current_file": orig_name,
                })
                fingerprint = extract_fingerprint(save_path)

                file_results.append({
                    "file_name": orig_name,
                    "id_cards": id_cards,
                    "names": [],
                    "pages": pages,
                    "id_count": len(id_cards),
                    "page_count": len(pages),
                    "ocr_pages": file_ocr_pages,
                    "fingerprint": fingerprint,
                })
            except Exception as e:
                traceback.print_exc()
                file_results.append({
                    "file_name": orig_name,
                    "id_cards": [], "names": [], "pages": [],
                    "error": str(e),
                })

        _push_event(task_id, "progress", {
            "stage": "matching",
            "msg": "交叉比对中（含格式相似度分析）…",
            "percent": 95,
        })

        all_names = user_names | all_auto_names
        for fr in file_results:
            if "error" not in fr:
                fr["names"] = find_names(fr["pages"], all_names)
                fr["name_count"] = len(fr["names"])
            fr.pop("pages", None)

        duplicates = cross_check(file_results)

        # 格式相似度比对
        format_suspicions = check_format_similarity(
            [fr for fr in file_results if "fingerprint" in fr],
            threshold=50,
        )

        summary = [{
            "file_name": fr["file_name"],
            "id_count": fr.get("id_count", 0),
            "name_count": fr.get("name_count", 0),
            "page_count": fr.get("page_count", 0),
            "ocr_pages": fr.get("ocr_pages", 0),
            "error": fr.get("error"),
        } for fr in file_results]

        result = {
            "task_id": task_id,
            "files": summary,
            "duplicates": duplicates,
            "duplicate_count": len(duplicates),
            "auto_names_found": len(all_auto_names),
            "ocr_mode": ocr_mode,
            "total_ocr_pages": total_ocr_pages,
            "format_suspicions": format_suspicions,
            "format_suspicion_count": len(format_suspicions),
        }

        _push_event(task_id, "progress", {
            "stage": "complete", "msg": "完成！", "percent": 100,
        })
        _finish_task(task_id, result=result)

        # 记录成功日志
        _log_request(
            task_id=task_id,
            ip=request_ip,
            file_names=file_names_str,
            ocr_mode=ocr_mode,
            duplicate_count=len(duplicates),
            format_suspicion_count=len(format_suspicions),
            duration=time.time() - start_time,
        )

    except Exception as e:
        traceback.print_exc()
        _finish_task(task_id, error=str(e))

        # 记录失败日志
        _log_request(
            task_id=task_id,
            ip=request_ip,
            file_names=file_names_str,
            ocr_mode=ocr_mode,
            duration=time.time() - start_time,
            status="error",
            error_msg=str(e),
        )


# ─── API Routes ───

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/check", methods=["POST"])
def check():
    """提交分析任务，立即返回 task_id。实际处理在后台线程进行。"""
    _cleanup_old_tasks()

    files = request.files.getlist("files")
    names_input = request.form.get("names", "").strip()
    ocr_mode = request.form.get("ocr_mode", "smart").strip().lower()
    if ocr_mode not in ("off", "smart", "full"):
        ocr_mode = "smart"

    if len(files) < 2:
        return jsonify({"error": "请至少上传 2 个文件"}), 400

    user_names = set()
    if names_input:
        user_names = {
            n.strip() for n in re.split(r"[,，\s\n]+", names_input)
            if len(n.strip()) >= 2
        }

    # 保存文件并收集路径
    saved_files = []
    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in SUPPORTED_EXT:
            continue
        safe_name = f"{uuid.uuid4().hex[:8]}_{f.filename}"
        save_path = os.path.join(app.config["UPLOAD_FOLDER"], safe_name)
        f.save(save_path)
        saved_files.append((f.filename, save_path))

    if len(saved_files) < 2:
        return jsonify({"error": "有效文件数不足 2 个"}), 400

    task_id = _new_task()

    # 获取客户端 IP（支持反向代理的 X-Forwarded-For）
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    if client_ip and "," in client_ip:
        client_ip = client_ip.split(",")[0].strip()

    # 后台线程处理
    th = threading.Thread(
        target=_do_check,
        args=(task_id, saved_files, user_names, ocr_mode, client_ip),
        daemon=True,
    )
    th.start()

    return jsonify({"task_id": task_id})


@app.route("/api/progress/<task_id>")
def progress_stream(task_id):
    """SSE 进度推送"""
    with _tasks_lock:
        t = _tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404

    from flask import Response, stream_with_context

    def generate():
        q = t["queue"]
        # 若已完成直接推送最终结果（一次性塞进 done 事件）
        if t["done"]:
            yield f"data: {_json.dumps({'type': 'done', 'data': {'error': t['error'], 'result': t['result']}}, ensure_ascii=False)}\n\n"
            return

        while True:
            try:
                event = q.get(timeout=10)
            except queue.Empty:
                # 每 10 秒发一次心跳（用 data 格式，能触发前端 onmessage 重置超时）
                yield f"data: {_json.dumps({'type': 'heartbeat'})}\n\n"
                continue

            yield f"data: {_json.dumps(event, ensure_ascii=False)}\n\n"

            if event["type"] == "done":
                break

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 关键：nginx/反代不要缓冲
            "Connection": "keep-alive",
        },
    )


@app.route("/api/ai-analyze", methods=["POST"])
def ai_analyze():
    data = request.get_json()
    if not data:
        return jsonify({"error": "请求体为空"}), 400

    duplicates = data.get("duplicates", {})
    ai_task_id = data.get("task_id", "").strip()

    if not duplicates:
        return jsonify({"error": "没有重复项需要分析"}), 400

    # 从后端配置读取，不再从前端传入
    api_key = AI_CONFIG["api_key"]
    base_url = AI_CONFIG["base_url"]
    model = AI_CONFIG["model"]

    if not api_key:
        return jsonify({"error": "后端未配置 API Key，请在 app.py 的 AI_CONFIG 中设置"}), 500

    start_time = time.time()

    try:
        result = call_ai_analysis(duplicates, api_key, base_url, model)

        if ai_task_id:
            _update_ai_status(
                task_id=ai_task_id,
                ai_model=model,
                ai_duration=time.time() - start_time,
            )

        return jsonify(result)
    except Exception as e:
        traceback.print_exc()

        if ai_task_id:
            _update_ai_status(
                task_id=ai_task_id,
                ai_model=model,
                ai_duration=time.time() - start_time,
                status="error",
                error_msg=str(e),
            )

        return jsonify({"error": str(e)}), 500


# ─── 日志查询接口（可选） ───

@app.route("/api/logs")
def get_logs():
    """查询审核日志，支持分页"""
    page = request.args.get("page", 1, type=int)
    size = request.args.get("size", 20, type=int)
    size = min(size, 100)
    offset = (page - 1) * size

    try:
        conn = _get_conn()
        with conn.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM audit_log")
            total = cur.fetchone()["cnt"]

            cur.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT %s OFFSET %s",
                (size, offset)
            )
            rows = cur.fetchall()
        conn.close()

        # datetime 转字符串（JSON 不能直接序列化 datetime）
        for row in rows:
            if row.get("request_time") and hasattr(row["request_time"], "strftime"):
                row["request_time"] = row["request_time"].strftime("%Y-%m-%d %H:%M:%S")

        return jsonify({
            "total": total,
            "page": page,
            "size": size,
            "logs": rows,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)