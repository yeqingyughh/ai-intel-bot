#!/usr/bin/env python3
"""AI Intel Bot — AI 情报收集系统 — 仅 Python 标准库。

每天定时收集 AI 新闻 (RSS) / GitHub 热门 (Search API 未认证) /
限免与免费 API 福利 (Hacker News Algolia + RSS 关键词), SQLite 去重,
通过 Telegram 推送; 同时提供 HTTP /health 与状态页供云平台分配端口探活。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DB_PATH = DATA_DIR / "intel.db"

USER_AGENT = "ai-intel-bot/1.0 (+https://github.com/yeqingyughh/ai-intel-bot)"

# 2026-12-24 实测可拉取的公开 RSS (VentureBeat AI 返回 429, 已剔除)
RSS_FEEDS = [
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("Google AI", "https://blog.google/technology/ai/rss/"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
    ("MIT Tech Review AI", "https://www.technologyreview.com/topic/artificial-intelligence/feed/"),
    ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
    ("Ars Technica AI", "https://arstechnica.com/ai/feed/"),
]

GITHUB_TOPICS = ["llm", "ai-agent", "artificial-intelligence"]

HN_QUERIES = [
    "free credits AI",
    "free tier AI API",
    "free API credits",
    "no credit card AI",
    "free AI models API",
    "limited time free AI",
]

# 免费额度清单仓库: 监控新提交 (新增服务商/额度变更), 补 HN 福利源稀疏的问题。
# 只保留内容型提交, 跳过 chore/CI/赞助类噪音; URL 为 commit 链接, 天然去重。
WELFARE_REPOS = [
    "yanstd888/awesome-free-ai",
    "mnfst/awesome-free-llm-apis",
    "jiji262/awesome-free-ai-tokens",
]
WELFARE_COMMIT_SKIP = ("chore", "ci:", "[skip ci]", "sponsor", "typo",
                       "regenerate", "rebuild generated", "merge pull request",
                       "i18n", "readme", "docs:", "privacy")

# 福利关键词: 标题/摘要命中 -> 归入「限免与免费API」
WELFARE_KEYWORDS = [
    "free credits", "free credit", "free tier", "free api", "free trial",
    "no credit card", "limited time", "free for", "now free", "free plan",
    "credits for", "$0", "限免", "免费额度", "免费 api", "免费api",
    "免费试用", "免绑卡", "赠送额度", "免费模型",
]
# HN 结果相关性过滤: 标题须同时含福利词与 AI/API 相关词
WELFARE_TITLE_WORDS = ["free", "credits", "credit", "限免", "免费"]
RELEVANCE_WORDS = [
    "ai", "llm", "model", "models", "gpt", "agent", "inference",
    "gpu", "chatbot", "openai", "claude", "gemini", "tokens",
]

TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
                   "utm_content", "ref", "source", "fbclid", "gclid"}


# ---------------------------------------------------------------- 配置
def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


@dataclass
class Config:
    port: int = field(default_factory=lambda: env_int("PORT", 8080))
    daily_time: str = field(default_factory=lambda: os.environ.get("DAILY_TIME", "09:00").strip() or "09:00")
    tz_name: str = field(default_factory=lambda: os.environ.get("TZ_NAME", "Asia/Shanghai").strip() or "Asia/Shanghai")
    news_limit: int = field(default_factory=lambda: env_int("NEWS_LIMIT", 8))
    github_limit: int = field(default_factory=lambda: env_int("GITHUB_LIMIT", 8))
    welfare_limit: int = field(default_factory=lambda: env_int("WELFARE_LIMIT", 8))
    welfare_days: int = field(default_factory=lambda: env_int("WELFARE_DAYS", 30))
    http_timeout: int = field(default_factory=lambda: env_int("HTTP_TIMEOUT", 15))
    telegram_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", "").strip())

    @property
    def tz(self):
        try:
            return ZoneInfo(self.tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            logging.getLogger("intel").warning("时区 %s 不可用, 回退 Asia/Shanghai", self.tz_name)
            return ZoneInfo("Asia/Shanghai")

    def daily_hm(self) -> tuple[int, int]:
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", self.daily_time)
        if not m:
            logging.getLogger("intel").warning("DAILY_TIME=%r 格式错误, 回退 09:00", self.daily_time)
            return 9, 0
        return int(m.group(1)), int(m.group(2))


CFG = Config()


# ---------------------------------------------------------------- 日志
def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("intel")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)
    file_handler = RotatingFileHandler(LOG_DIR / "app.log", maxBytes=1_000_000,
                                       backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    return logger


log = setup_logging()


# ---------------------------------------------------------------- 数据模型
@dataclass
class Item:
    title: str
    url: str
    source: str
    category: str  # news / github / welfare
    summary: str = ""
    stars: int | None = None
    published: datetime | None = None

    @property
    def url_hash(self) -> str:
        return hashlib.sha256(normalize_url(self.url).encode()).hexdigest()

    @property
    def title_hash(self) -> str:
        return hashlib.sha256(normalize_title(self.title).encode()).hexdigest()


def normalize_url(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url.strip())
        qs = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
              if k.lower() not in TRACKING_PARAMS]
        return urllib.parse.urlunsplit(
            (p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/",
             urllib.parse.urlencode(qs), ""))
    except Exception:
        return url.strip().lower()


def normalize_title(title: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", title.lower()).strip()


# ---------------------------------------------------------------- HTTP
def http_get(url: str, timeout: int | None = None, retries: int = 3,
             headers: dict | None = None) -> bytes:
    """带重试退避的 GET; 全部失败抛最后一次异常。"""
    timeout = timeout or CFG.http_timeout
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(5_000_000)
        except Exception as exc:  # 单源失败由调用方隔离
            last_exc = exc
            wait = min(2 ** attempt, 10)
            log.warning("GET 失败 (%d/%d) %s: %s, %ds 后重试",
                        attempt, retries, url, exc, wait)
            if attempt < retries:
                time.sleep(wait)
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------- RSS
def _text(elem, *tags: str) -> str:
    # 按 local-name 匹配, 兼容 RSS 无命名空间与 Atom 默认命名空间
    wanted = {t.split(":")[-1] for t in tags}
    for child in elem:
        if child.tag.split("}")[-1] in wanted and child.text and child.text.strip():
            return child.text.strip()
    return ""


def _parse_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def strip_html(text: str, limit: int = 180) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def parse_feed(data: bytes, source: str) -> list[Item]:
    root = ET.fromstring(data)
    items: list[Item] = []
    # RSS 2.0
    for node in root.iter("item"):
        title = _text(node, "title")
        link = _text(node, "link")
        if not title or not link:
            continue
        items.append(Item(
            title=strip_html(title, 200), url=link, source=source,
            category="news",
            summary=strip_html(_text(node, "description")),
            published=_parse_date(_text(node, "pubDate")),
        ))
    # Atom (local-name 匹配, 忽略命名空间)
    for node in root.iter():
        if node.tag.split("}")[-1] != "entry":
            continue
        title = _text(node, "title")
        link = ""
        for link_el in node:
            if link_el.tag.split("}")[-1] != "link":
                continue
            if link_el.get("rel") in (None, "alternate"):
                link = link_el.get("href", "")
                break
        if not title or not link:
            continue
        items.append(Item(
            title=strip_html(title, 200), url=link, source=source,
            category="news",
            summary=strip_html(_text(node, "summary", "content")),
            published=_parse_date(_text(node, "published", "updated")),
        ))
    items.sort(key=lambda i: i.published or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return items


def is_welfare(item: Item) -> bool:
    haystack = f"{item.title} {item.summary}".lower()
    return any(kw in haystack for kw in WELFARE_KEYWORDS)


def collect_rss() -> tuple[list[Item], list[Item], dict]:
    """返回 (新闻, 福利命中, 各源条数)。单源失败不影响其他源。"""
    per_source: dict[str, int] = {}
    buckets: list[list[Item]] = []
    welfare: list[Item] = []
    for source, url in RSS_FEEDS:
        try:
            items = parse_feed(http_get(url), source)
            per_source[source] = len(items)
            log.info("RSS %s: %d 条", source, len(items))
            news_bucket = []
            for item in items[:15]:
                if is_welfare(item):
                    item.category = "welfare"
                    welfare.append(item)
                else:
                    news_bucket.append(item)
            buckets.append(news_bucket)
        except Exception as exc:
            per_source[source] = 0
            log.error("RSS %s 失败, 跳过: %s", source, exc)
    # 按来源轮询交错, 保证多样性而非被单源刷屏
    news: list[Item] = []
    idx = 0
    while any(idx < len(b) for b in buckets):
        for bucket in buckets:
            if idx < len(bucket):
                news.append(bucket[idx])
        idx += 1
    return news, welfare, per_source


# ---------------------------------------------------------------- GitHub
def collect_github() -> tuple[list[Item], dict]:
    """GitHub Search API 未认证: 近 7 天有更新的 AI 项目, 按 stars 排序。"""
    since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    merged: dict[str, Item] = {}
    per_query: dict[str, int] = {}
    for topic in GITHUB_TOPICS:
        q = f"topic:{topic} pushed:>{since} stars:>50"
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": q, "sort": "stars", "order": "desc", "per_page": 30})
        try:
            data = json.loads(http_get(
                url, headers={"Accept": "application/vnd.github+json"}))
            repos = data.get("items", [])
            per_query[topic] = len(repos)
            log.info("GitHub topic:%s: %d 条 (total=%s)", topic, len(repos),
                     data.get("total_count"))
            for repo in repos:
                full = repo.get("full_name", "")
                link = repo.get("html_url", "")
                if not full or not link or full in merged:
                    continue
                merged[full] = Item(
                    title=full, url=link, source="GitHub", category="github",
                    summary=strip_html(repo.get("description") or ""),
                    stars=repo.get("stargazers_count"),
                    published=_parse_date(repo.get("pushed_at", "")),
                )
        except Exception as exc:
            per_query[topic] = 0
            log.error("GitHub topic:%s 失败, 跳过: %s", topic, exc)
    items = sorted(merged.values(), key=lambda i: i.stars or 0, reverse=True)
    return items, per_query


# ---------------------------------------------------------------- HN 福利
def collect_hn_welfare() -> tuple[list[Item], dict]:
    """Hacker News Algolia 免 key 检索限免/免费额度, 标题相关性过滤。"""
    since_ts = int(time.time()) - CFG.welfare_days * 86400
    merged: dict[str, Item] = {}
    per_query: dict[str, int] = {}
    for query in HN_QUERIES:
        url = "https://hn.algolia.com/api/v1/search_by_date?" + urllib.parse.urlencode({
            "query": query, "tags": "story", "hitsPerPage": 50,
            "numericFilters": f"created_at_i>{since_ts}",
        })
        try:
            data = json.loads(http_get(url))
            hits = data.get("hits", [])
            kept = 0
            for hit in hits:
                title = (hit.get("title") or "").strip()
                link = hit.get("url") or (
                    f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                    if hit.get("objectID") else "")
                if not title or not link:
                    continue
                low = title.lower()
                if not any(w in low for w in WELFARE_TITLE_WORDS):
                    continue
                if not any(re.search(rf"\b{re.escape(w)}\b", low)
                           for w in RELEVANCE_WORDS):
                    continue
                if link in merged:
                    continue
                merged[link] = Item(
                    title=strip_html(title, 200), url=link,
                    source="Hacker News", category="welfare",
                    summary=f"HN points: {hit.get('points') or 0}",
                    published=datetime.fromtimestamp(
                        hit["created_at_i"], tz=timezone.utc)
                    if hit.get("created_at_i") else None,
                )
                kept += 1
            per_query[query] = kept
            log.info("HN %r: 命中 %d, 过滤后保留 %d", query, len(hits), kept)
        except Exception as exc:
            per_query[query] = 0
            log.error("HN %r 失败, 跳过: %s", query, exc)
    items = sorted(merged.values(),
                   key=lambda i: i.published or datetime.min.replace(tzinfo=timezone.utc),
                   reverse=True)
    return items, per_query


def collect_welfare_repos() -> tuple[list[Item], dict]:
    """监控免费额度清单仓库的新提交, 作为福利类补充源 (GitHub API 免 key)。"""
    since = datetime.now(timezone.utc) - timedelta(days=CFG.welfare_days)
    items: list[Item] = []
    per_repo: dict[str, int] = {}
    for repo in WELFARE_REPOS:
        url = f"https://api.github.com/repos/{repo}/commits?per_page=20"
        kept = 0
        try:
            commits = json.loads(http_get(url))
            for commit in commits:
                message = (commit.get("commit", {}).get("message") or "").strip()
                title_line = message.splitlines()[0].strip() if message else ""
                date_raw = commit.get("commit", {}).get("author", {}).get("date")
                link = commit.get("html_url") or ""
                if not title_line or not link or not date_raw:
                    continue
                low = title_line.lower()
                if any(skip in low for skip in WELFARE_COMMIT_SKIP):
                    continue
                published = datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
                if published < since:
                    continue
                items.append(Item(
                    title=strip_html(f"福利清单更新 {repo}: {title_line}", 200),
                    url=link, source="GitHub 福利清单", category="welfare",
                    summary="免费额度清单有更新, 点开看新增/变更的服务商与额度",
                    published=published,
                ))
                kept += 1
        except Exception as exc:
            log.error("福利清单 %s 失败, 跳过: %s", repo, exc)
        per_repo[repo] = kept
        log.info("福利清单 %s: 保留 %d 条新提交", repo, kept)
    items.sort(key=lambda i: i.published or datetime.min.replace(tzinfo=timezone.utc),
               reverse=True)
    return items, per_repo


# ---------------------------------------------------------------- 去重 DB
class SeenDB:
    def __init__(self, path: Path = DB_PATH):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.lock, self.conn:
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS seen (
                       url_hash TEXT PRIMARY KEY,
                       title_hash TEXT NOT NULL,
                       url TEXT, title TEXT, category TEXT,
                       first_seen TEXT NOT NULL)""")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_seen_title ON seen(title_hash)")

    def filter_new(self, items: list[Item]) -> tuple[list[Item], int]:
        """过滤已见 (URL 哈希或标题哈希命中) 与本批内部重复。"""
        new: list[Item] = []
        batch_urls: set[str] = set()
        batch_titles: set[str] = set()
        skipped = 0
        with self.lock:
            for item in items:
                if item.url_hash in batch_urls or item.title_hash in batch_titles:
                    skipped += 1
                    continue
                row = self.conn.execute(
                    "SELECT 1 FROM seen WHERE url_hash=? OR title_hash=? LIMIT 1",
                    (item.url_hash, item.title_hash)).fetchone()
                if row:
                    skipped += 1
                    continue
                batch_urls.add(item.url_hash)
                batch_titles.add(item.title_hash)
                new.append(item)
        return new, skipped

    def mark_seen(self, items: list[Item]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.lock, self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)",
                [(i.url_hash, i.title_hash, i.url, i.title, i.category, now)
                 for i in items])


# ---------------------------------------------------------------- 消息
CATEGORY_TITLES = {
    "news": "📰 AI 新闻",
    "github": "🐙 GitHub 热门 (近7天更新)",
    "welfare": "🎁 限免与免费 API",
}


def build_message(groups: dict[str, list[Item]], when: datetime) -> str:
    lines = [f"<b>🤖 AI 情报日报 · {when.strftime('%Y-%m-%d %H:%M')}</b>"]
    for cat in ("news", "github", "welfare"):
        items = groups.get(cat, [])
        lines.append(f"\n<b>{CATEGORY_TITLES[cat]}</b>")
        if not items:
            lines.append("（今日无新增）")
            continue
        for n, item in enumerate(items, 1):
            title = html.escape(item.title)
            url = html.escape(item.url, quote=True)
            extra = f" ⭐{item.stars:,}" if item.stars is not None else ""
            lines.append(
                f'{n}. <a href="{url}">{title}</a>{extra}'
                f" <i>[{html.escape(item.source)}]</i>")
            if item.summary and cat != "welfare":
                lines.append(f"   {html.escape(item.summary[:120])}")
    lines.append("\n⚠️ 福利信息来自公开检索, 领取前请到官方页核实额度与期限。")
    return "\n".join(lines)


def split_message(text: str, limit: int = 3800) -> list[str]:
    """按行分段, 每段 < Telegram 4096 上限。"""
    chunks, current = [], ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit and current:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def send_telegram(text: str) -> bool:
    if not CFG.telegram_token or not CFG.telegram_chat_id:
        log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 未配置, 无法推送")
        return False
    url = f"https://api.telegram.org/bot{CFG.telegram_token}/sendMessage"
    for chunk in split_message(text):
        payload = json.dumps({
            "chat_id": CFG.telegram_chat_id, "text": chunk,
            "parse_mode": "HTML", "disable_web_page_preview": True,
        }).encode()
        last_exc = None
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(
                    url, data=payload,
                    headers={"Content-Type": "application/json",
                             "User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=CFG.http_timeout) as resp:
                    body = json.loads(resp.read())
                if not body.get("ok"):
                    raise RuntimeError(f"Telegram 返回非 ok: {body}")
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                log.warning("Telegram 发送失败 (%d/3): %s", attempt, exc)
                time.sleep(min(2 ** attempt, 10))
        if last_exc is not None:
            log.error("Telegram 发送最终失败: %s", last_exc)
            return False
    log.info("Telegram 推送成功 (%d 段)", len(split_message(text)))
    return True


def save_outbox(text: str) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CFG.tz).strftime("%Y%m%d_%H%M%S")
    path = DATA_DIR / f"outbox_{stamp}.txt"
    path.write_text(text, encoding="utf-8")
    log.info("消息已存入 %s", path)
    return path


# ---------------------------------------------------------------- 收集主流程
STATE = {"status": "starting", "last_run": None, "next_run": None,
         "last_counts": {}, "started_at": datetime.now(timezone.utc).isoformat()}
_state_lock = threading.Lock()


def set_state(**kwargs) -> None:
    with _state_lock:
        STATE.update(kwargs)


def run_collection(dry_run: bool = False) -> dict:
    """收集 -> 去重 -> 限量 -> 推送/落盘。返回统计 dict。"""
    started = datetime.now(CFG.tz)
    log.info("=== 开始收集 (dry_run=%s) ===", dry_run)
    set_state(status="collecting")
    stats: dict = {"sources": {}, "filtered_duplicates": 0}
    try:
        news, rss_welfare, rss_stats = collect_rss()
        github, gh_stats = collect_github()
        hn_welfare, hn_stats = collect_hn_welfare()
        repo_welfare, repo_stats = collect_welfare_repos()
        stats["sources"] = {"rss": rss_stats, "github": gh_stats,
                            "hn": hn_stats, "welfare_repos": repo_stats}
        welfare = hn_welfare + repo_welfare + rss_welfare

        db = SeenDB()
        groups: dict[str, list[Item]] = {}
        limits = {"news": CFG.news_limit, "github": CFG.github_limit,
                  "welfare": CFG.welfare_limit}
        for cat, pool in (("news", news), ("github", github), ("welfare", welfare)):
            fresh, skipped = db.filter_new(pool)
            stats["filtered_duplicates"] += skipped
            groups[cat] = fresh[:limits[cat]]
            log.info("%s: 候选 %d, 去重过滤 %d, 本次推送 %d",
                     cat, len(pool), skipped, len(groups[cat]))
        stats["counts"] = {k: len(v) for k, v in groups.items()}
        stats["titles"] = {k: [i.title for i in v] for k, v in groups.items()}

        message = build_message(groups, started)
        all_items = [i for v in groups.values() for i in v]
        if dry_run:
            print(message)
            save_outbox(message)
            db.mark_seen(all_items)  # 预览也记已见, 避免重复预览; 删 data/intel.db 可重置
            stats["delivery"] = "dry-run (打印+outbox, 未发 Telegram)"
        elif not CFG.telegram_token or not CFG.telegram_chat_id:
            log.warning("Telegram 未配置: 消息存 outbox, 不崩溃。配置 env 后自动推送。")
            save_outbox(message)
            db.mark_seen(all_items)
            stats["delivery"] = "outbox (Telegram 未配置)"
        elif send_telegram(message):
            db.mark_seen(all_items)
            stats["delivery"] = "telegram"
        else:
            save_outbox(message)
            stats["delivery"] = "outbox (Telegram 发送失败, 未标记已见, 下次重试)"
        set_state(status="idle", last_run=started.isoformat(),
                  last_counts=stats["counts"])
        log.info("=== 收集完成: %s, 投递=%s ===", stats["counts"], stats["delivery"])
        return stats
    except Exception:
        log.exception("收集任务异常 (已捕获, 进程继续运行)")
        set_state(status="error", last_run=started.isoformat())
        raise


# ---------------------------------------------------------------- 调度 + HTTP
def next_run_after(now: datetime) -> datetime:
    hour, minute = CFG.daily_hm()
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 降噪: 不打 access log
        pass

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            with _state_lock:
                state = dict(STATE)
            if self.path.startswith("/health"):
                body = json.dumps({
                    "status": state["status"], "ok": True,
                    "last_run": state["last_run"], "next_run": state["next_run"],
                    "last_counts": state["last_counts"],
                    "started_at": state["started_at"],
                    "daily_time": CFG.daily_time, "tz": CFG.tz_name,
                    "telegram_configured": bool(
                        CFG.telegram_token and CFG.telegram_chat_id),
                }, ensure_ascii=False).encode()
                self._send(200, body, "application/json; charset=utf-8")
            else:
                page = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>AI Intel Bot</title></head><body>
<h1>🤖 AI Intel Bot — AI 情报收集系统</h1>
<p>状态: {html.escape(str(state['status']))}</p>
<p>上次运行: {html.escape(str(state['last_run']))}</p>
<p>下次运行: {html.escape(str(state['next_run']))} ({html.escape(CFG.tz_name)} {html.escape(CFG.daily_time)})</p>
<p>上次条数: {html.escape(json.dumps(state['last_counts'], ensure_ascii=False))}</p>
<p>健康检查: <a href="/health">/health</a></p>
</body></html>"""
                self._send(200, page.encode(), "text/html; charset=utf-8")
        else:
            self._send(404, b'{"error":"not found"}', "application/json")

    def _send(self, code: int, body: bytes, content_type: str):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve_forever() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", CFG.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="http").start()
    log.info("HTTP 服务监听 0.0.0.0:%d (/health, /)", CFG.port)
    if not CFG.telegram_token or not CFG.telegram_chat_id:
        log.warning("Telegram 未配置 (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID), "
                    "每日消息将存 data/outbox_*.txt")
    set_state(status="idle")
    while True:
        now = datetime.now(CFG.tz)
        nxt = next_run_after(now)
        set_state(next_run=nxt.isoformat())
        wait = (nxt - now).total_seconds()
        log.info("下次收集: %s (%.0f 秒后)", nxt.isoformat(), wait)
        # 分段睡眠, 便于信号处理与时钟变化
        while wait > 0:
            time.sleep(min(wait, 60))
            wait = (nxt - datetime.now(CFG.tz)).total_seconds()
        try:
            run_collection(dry_run=False)
        except Exception:
            log.exception("定时收集失败, 等待下一周期 (进程不退出)")


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Intel Bot — AI 情报收集系统")
    parser.add_argument("--once", action="store_true", help="立即收集一次后退出")
    parser.add_argument("--dry-run", action="store_true",
                        help="不发 Telegram, 打印并存 outbox 预览 (implies --once)")
    parser.add_argument("--test-telegram", action="store_true",
                        help="发送一条 Telegram 测试消息后退出")
    args = parser.parse_args()

    if args.test_telegram:
        if not CFG.telegram_token or not CFG.telegram_chat_id:
            log.error("未配置 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, 无法测试")
            return 2
        ok = send_telegram("✅ AI Intel Bot系统测试消息: Telegram 配置正常。")
        print("Telegram 测试:", "成功" if ok else "失败")
        return 0 if ok else 1

    if args.once or args.dry_run:
        try:
            stats = run_collection(dry_run=args.dry_run)
        except Exception:
            return 1
        print(json.dumps({k: stats[k] for k in
                          ("counts", "filtered_duplicates", "delivery", "sources")},
                         ensure_ascii=False, indent=2))
        return 0

    try:
        serve_forever()
    except KeyboardInterrupt:
        log.info("收到中断, 退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
