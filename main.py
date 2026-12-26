"""
Teklp v2 — curated dev/AI finds for Soroush, replacing Zoomit news.

Sources (all keyless, work from GitHub Actions):
  - GitHub Search API: newly created, fast-rising repos in profile topics
  - Hacker News (Algolia API): only Show HN / GitHub-linked tool posts
  - Reddit r/LocalLLaMA (best-effort)
No Iranian sources at all (Soroush, 2026-12-26): .ir domains, Persian
script, and Iran/Persian-targeted projects are blocked before scoring.
dev.to articles, Hugging Face papers and Product Hunt launches were
removed: they produced generic news/articles, not saved-post material.

Pipeline: fetch -> dedupe vs history -> keyword prefilter -> Gemini batch
scoring against Soroush's saved-posts profile -> top items (max 2/run,
score >= 8) -> Persian post with image when available -> Telegram.
History is only written after a confirmed Telegram send (or a confirmed
rejection by scoring), and pushed once at the end with rebase retries.

Env: TELEGRAM_TOKEN, CHANNEL_ID, GEMINI_API_KEY (existing secrets).
Optional: TEKLP_DRY_RUN=1 (print instead of sending, no history write).
"""

import calendar
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    import google.generativeai as genai
except ImportError:  # pragma: no cover
    genai = None

DRY_RUN = os.environ.get("TEKLP_DRY_RUN", "").strip() in ("1", "true", "yes")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")  # optional, raises rate limit

HISTORY_FILE = "history.txt"
HISTORY_MAX_LINES = 3000
TELEGRAM_CAPTION_LIMIT = 1024
MAX_POSTS_PER_RUN = 2
SCORE_THRESHOLD = 8
MAX_CANDIDATES_TO_SCORE = 40
UA = {"User-Agent": "TeklpBot/2.0 (+https://github.com/Surush0098/Teklp)"}

# Soroush's saved-posts profile (from ~150 saved Telegram posts, Jun-Dec 2026).
# Jokes / VPN / circumvention posts were explicitly excluded by him.
PROFILE = """
علاقه‌مندی‌های صاحب کانال (از روی پست‌هایی که خودش ذخیره کرده):
- ایجنت‌های هوش مصنوعی و ابزارهای کدنویسی با AI: Claude Code, Codex, Cursor, Antigravity, Hermes, OpenCode و اسکیل‌ها (Skills)، پلاگین‌ها، MCP serverها و workflowهای ایجنت‌ها
- API رایگان یا ارزان مدل‌های زبانی و روترها (مثل Nvidia, Cloudflare Workers AI, 9Router, OmniRoute) و مدل‌های رایگان/متن‌باز جدید
- پروژه‌های متن‌باز کاربردی گیت‌هاب برای توسعه‌دهنده‌ها، مخصوصاً ابزارهایی که یک کار واقعی را ساده/خودکار می‌کنند
- مهارت‌های طراحی UI/UX برای ایجنت‌ها، کامپوننت‌های آماده، افکت‌های بصری وب (Liquid Glass، انیمیشن، Three.js) و دیزاین‌سیستم‌ها
- هوش مصنوعی لوکال: مدل‌های کوچک/آفلاین، Whisper، OCR، تولید عکس/ویدیو/صدای لوکال، ComfyUI
- ابزار ساخت بازی و وب‌اپ با AI، افزونه کروم، اتوماسیون، سلف‌هاست و هاست رایگان
- ترفندهای کم‌کردن مصرف توکن و هزینه ایجنت‌ها، حافظه ایجنت، مهندسی معکوس با AI

علاقه ندارد / رد کن (امتیاز حداکثر ۳):
- هر منبع، سایت، پروژه یا نویسنده ایرانی یا فارسی‌زبان و هر پروژه مخصوص ایران/فارسی؛ صاحب کانال صریحاً هیچ منبع ایرانی نمی‌خواهد
- خبر عمومی تکنولوژی، گوشی، خودرو، سیاست، سرگرمی، جوک، VPN و دور زدن فیلترینگ
- مقاله علمی/پژوهشی (paper، بنچمارک دانشگاهی)، مقاله وبلاگی و آموزشی عمومی، آموزش قدم‌به‌قدم (tutorial)
- جیل‌بریک و دور زدن محدودیت مدل‌ها (jailbreak، system prompt لیک‌شده)
- معرفی محصول استارتاپی عمومی و لانچ‌های Product Hunt، معرفی تبلیغاتی بدون ابزار/لینک قابل استفاده، دوره پولی، خبر جذب سرمایه
فقط چیزی امتیاز بالا می‌گیرد که همین امروز بتواند نصب/تست/استفاده کند: اسکیل یا MCP یا پلاگین ایجنت، API رایگان، ریپوی متن‌باز کاربردی، کامپوننت/اسکیل طراحی UI، مدل یا ابزار لوکال، ابزار ساخت بازی.
"""

KEYWORDS = [
    "ai agent", "claude code", "codex", "cursor", "antigravity", "mcp",
    "agent skill", "skills for", "llm api", "free api", "api router",
    "open source", "open-source", "self-host", "local llm", "ollama",
    "whisper", "comfyui", "ui component", "design system", "three.js",
    "chrome extension", "game engine", "game dev", "developer tool",
    "coding agent", "token", "rag", "embedding", "voice cloning",
    "text-to-speech", "image generation", "video generation", "automation",
    "workflow", "cli tool", "browser agent", "computer use", "fine-tun",
]

# Hard block: no Iranian sources/projects at all (Soroush, 2026-12-26).
IRANIAN_DOMAINS = (
    "zoomit.ir", "digiato.com", "aparat.com", "virgool.io", "cafebazaar.ir",
    "myket.ir", "snapp.ir", "divar.ir", "torob.com", "kavenegar.com",
)
IRANIAN_MARKERS = (
    "iran", "iranian", "persian", "farsi", "tehran", "ایران", "فارسی",
    "تهران", "شمسی", "جلالی",
)
PERSIAN_SCRIPT = re.compile(r"[\u0600-\u06FF]")


def is_iranian(item):
    url = (item.get("url") or "").lower()
    host = re.sub(r"^https?://", "", url).split("/")[0]
    if host.endswith(".ir") or any(host == d or host.endswith("." + d)
                                   for d in IRANIAN_DOMAINS):
        return True
    hay = f"{item['title']} {item['desc']} {item.get('extra', '')}".lower()
    if ".ir/" in hay or ".ir " in hay or hay.rstrip().endswith(".ir"):
        return True
    if PERSIAN_SCRIPT.search(hay):
        return True
    return any(re.search(rf"\b{m}\b", hay) if m.isascii() else m in hay
               for m in IRANIAN_MARKERS)

model = None
if genai is not None and GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel("gemini-3.5-flash-lite")

_last_gemini_call = 0.0


def gemini(prompt):
    """One Gemini call with pacing + 429 backoff. Returns text or None."""
    global _last_gemini_call
    if model is None:
        print("Gemini not configured (missing GEMINI_API_KEY).")
        return None
    for attempt, wait in enumerate([0, 15, 30, 60]):
        if wait:
            time.sleep(wait)
        gap = 6.5 - (time.time() - _last_gemini_call)
        if gap > 0:
            time.sleep(gap)
        try:
            _last_gemini_call = time.time()
            return model.generate_content(prompt).text
        except Exception as e:
            msg = str(e)
            print(f"Gemini error (attempt {attempt + 1}): {msg[:200]}")
            if "429" not in msg and "RESOURCE_EXHAUSTED" not in msg:
                return None
    return None


# ---------------------------------------------------------------- sources

def _get(url, **kw):
    kw.setdefault("timeout", 30)
    headers = dict(UA)
    headers.update(kw.pop("headers", {}))
    resp = requests.get(url, headers=headers, **kw)
    resp.raise_for_status()
    return resp


def _clean(text, limit=600):
    if not text:
        return ""
    text = BeautifulSoup(str(text), "html.parser").get_text(" ")
    return re.sub(r"\s+", " ", text).strip()[:limit]


def fetch_github():
    """New repos (last 14 days) rising fast in profile topics."""
    since = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    queries = [
        f"topic:ai-agent fork:false created:>{since} stars:>30",
        f"topic:mcp fork:false created:>{since} stars:>30",
        f"(claude-code OR codex OR cursor) (skill OR plugin OR mcp) fork:false created:>{since} stars:>30",
        f"(free llm api OR api router) fork:false created:>{since} stars:>30",
        f"topic:ui-components fork:false created:>{since} stars:>30",
        f"(local llm OR ollama OR whisper OR comfyui) fork:false created:>{since} stars:>50",
        f"(game engine OR three.js) fork:false created:>{since} stars:>50",
    ]
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    items = []
    for q in queries:
        try:
            data = _get(
                "https://api.github.com/search/repositories",
                params={"q": q, "sort": "stars", "order": "desc", "per_page": 10},
                headers=headers,
            ).json()
            for r in data.get("items", []):
                items.append({
                    "title": r["full_name"],
                    "url": r["html_url"],
                    "desc": _clean(r.get("description")),
                    "image": f"https://opengraph.githubassets.com/1/{r['full_name']}",
                    "source": "GitHub",
                    "popularity": r.get("stargazers_count", 0),
                    "extra": f"{r.get('stargazers_count', 0)} stars, "
                             f"language={r.get('language')}, topics={','.join(r.get('topics') or [])}, homepage={r.get('homepage') or ''}",
                })
            time.sleep(2)  # unauthenticated search API: 10 req/min
        except Exception as e:
            print(f"GitHub fetch error ({q}): {e}")
    return items


def fetch_hackernews():
    items = []
    since = int((datetime.now(timezone.utc) - timedelta(days=3)).timestamp())
    for q in ["Show HN AI agent", "Claude Code", "MCP server", "Show HN open source"]:
        try:
            data = _get(
                "https://hn.algolia.com/api/v1/search_by_date",
                params={"query": q, "tags": "story",
                        "numericFilters": f"created_at_i>{since},points>50",
                        "hitsPerPage": 10},
            ).json()
            for h in data.get("hits", []):
                if not h.get("url"):
                    continue
                # News articles slipped through before: only tool posts.
                if "github.com" not in h["url"] and not h.get("title", "").startswith("Show HN"):
                    continue
                items.append({
                    "title": h.get("title", ""),
                    "url": h["url"],
                    "desc": _clean(h.get("story_text")),
                    "image": None,
                    "source": "Hacker News",
                    "popularity": h.get("points", 0),
                    "extra": f"{h.get('points', 0)} points, {h.get('num_comments', 0)} comments",
                })
        except Exception as e:
            print(f"HN fetch error ({q}): {e}")
    return items





def fetch_reddit():
    """Best-effort: Reddit often blocks datacenter IPs; failure is fine."""
    items = []
    for sub in ["LocalLLaMA"]:
        try:
            resp = _get(f"https://www.reddit.com/r/{sub}/top.rss?t=day",
                        timeout=20)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:10]:
                items.append({
                    "title": e.title,
                    "url": e.link,
                    "desc": _clean(getattr(e, "summary", "")),
                    "image": None,
                    "source": f"Reddit r/{sub}",
                    "popularity": 0,
                    "extra": "",
                })
        except Exception as e:
            print(f"Reddit fetch error ({sub}): {e}")
    return items


FETCHERS = [fetch_github, fetch_hackernews, fetch_reddit]

# ---------------------------------------------------------------- history

def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def commit_history():
    try:
        lines = load_history()[-HISTORY_MAX_LINES:]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

        def git(*args):
            return subprocess.run(["git", *args], capture_output=True, text=True)

        git("config", "--global", "user.name", "News Bot")
        git("config", "--global", "user.email", "bot@noreply.github.com")
        git("add", HISTORY_FILE)
        if git("diff", "--cached", "--quiet").returncode == 0:
            print("History unchanged; nothing to commit.")
            return
        git("commit", "-m", "Update history")
        for attempt in range(3):
            push = git("push")
            if push.returncode == 0:
                print("History pushed.")
                return
            print(f"Push failed (attempt {attempt + 1}): {push.stderr.strip()}")
            git("pull", "--rebase")
        print("WARNING: history could not be pushed; posts may repeat next run.")
    except Exception as e:
        print(f"History commit error: {e}")

# ---------------------------------------------------------------- telegram

def _post_telegram(method, data):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    try:
        resp = requests.post(url, data=data, timeout=30)
        if resp.ok:
            return True
        print(f"Telegram {method} rejected ({resp.status_code}): {resp.text[:300]}")
        return False
    except Exception as e:
        print(f"Send error: {e}")
        return False


def send_to_telegram(message, image_url=None, video_url=None):
    """True only when Telegram actually accepted the message."""
    if DRY_RUN:
        print(f"[dry-run] would send (image={image_url}, video={video_url}):\n{message}\n---")
        return True
    if video_url and len(message) <= TELEGRAM_CAPTION_LIMIT:
        if _post_telegram("sendVideo", {"chat_id": CHANNEL_ID, "video": video_url,
                                        "caption": message, "parse_mode": "Markdown"}):
            return True
    if image_url and len(message) <= TELEGRAM_CAPTION_LIMIT:
        if _post_telegram("sendPhoto", {"chat_id": CHANNEL_ID, "photo": image_url,
                                        "caption": message, "parse_mode": "Markdown"}):
            return True
        if _post_telegram("sendPhoto", {"chat_id": CHANNEL_ID, "photo": image_url,
                                        "caption": message}):
            return True
    text = message if len(message) <= 4096 else message[:4093] + "..."
    if _post_telegram("sendMessage", {"chat_id": CHANNEL_ID, "text": text,
                                      "parse_mode": "Markdown"}):
        return True
    return _post_telegram("sendMessage", {"chat_id": CHANNEL_ID, "text": text})

# ---------------------------------------------------------------- scoring

def keyword_hits(item):
    hay = f"{item['title']} {item['desc']} {item['extra']}".lower().replace("-", " ")
    return sum(1 for k in KEYWORDS if k.replace("-", " ") in hay)


def score_batch(items):
    """Returns {index: score} or None if scoring failed (retry next run)."""
    listing = "\n".join(
        f"{i}. [{it['source']}] {it['title']} — {it['desc'][:220]} ({it['extra']})"
        for i, it in enumerate(items)
    )
    prompt = f"""
تو سردبیر کانال فارسی Teklp هستی و باید از بین گزینه‌های زیر فقط آن‌هایی را انتخاب کنی که واقعاً به سلیقه صاحب کانال می‌خورند.

{PROFILE}

معیار امتیاز ۰ تا ۱۰ (مطلق، نه نسبی بین گزینه‌ها):
- ۹-۱۰: دقیقاً جنس پست‌های ذخیره‌شده‌اش؛ مثل اسکیل/MCP جدید برای Claude Code یا Codex، API رایگان مدل‌ها، روتر API، ابزار متن‌باز کاربردی که همین امروز تست می‌کند
- ۸: مرتبط و کاربردی، ارزش یک پست را دارد؛ مثل کامپوننت UI آماده، مدل لوکال جدید، ابزار ساخت بازی
- ۵-۷: نیمه‌مرتبط، تکراری یا معمولی؛ پست نمی‌شود
- زیر ۵: نامرتبط، تبلیغاتی، خبر، مقاله، آموزش عمومی یا بدون خروجی قابل استفاده
- حداکثر ۳: منبع/پروژه ایرانی یا فارسی، مقاله علمی، جیل‌بریک، لانچ استارتاپی عمومی
خیلی سخت‌گیر باش؛ در یک اجرای معمولی حداکثر یکی دو گزینه باید به ۸ برسند و بیشتر گزینه‌ها زیر ۸ می‌گیرند. محبوبیت (ستاره/امتیاز) به‌تنهایی کافی نیست. اگر شک داری، امتیاز پایین‌تر بده.

گزینه‌ها:
{listing}

فقط یک JSON معتبر برگردان، بدون هیچ متن اضافه:
[{{"i": 0, "score": 8}}, ...]
برای همه گزینه‌ها امتیاز بده.
"""
    text = gemini(prompt)
    if not text:
        return None
    try:
        match = re.search(r"\[.*\]", text, re.S)
        scores = {}
        for row in json.loads(match.group(0)):
            scores[int(row["i"])] = float(row["score"])
        return scores
    except Exception as e:
        print(f"Score parse error: {e}")
        return None


def write_post(item):
    prompt = f"""
تو سردبیر کانال فارسی Teklp هستی. بر اساس اطلاعات زیر یک پست تلگرامی فارسی بنویس، به سبک پست‌های معرفی ابزار که صاحب کانال ذخیره می‌کند: مستقیم، کاربردی، بدون اغراق تبلیغاتی.

{PROFILE}

عنوان: {item['title']}
منبع: {item['source']} ({item['extra']})
توضیح منبع: {item['desc']}
لینک: {item['url']}

قالب دقیق:
خط اول: عنوان کوتاه و جذاب فارسی به‌صورت **بولد** (اسم ابزار/پروژه را به انگلیسی نگه دار)
خط خالی
۲ تا ۴ پاراگراف کوتاه فارسی: این چیست، چه مشکلی را حل می‌کند، چرا برای یک توسعه‌دهنده/سازنده ایرانی که با ایجنت‌های AI کار می‌کند جالب است، و اگر رایگان/متن‌باز/لوکال است حتماً بگو. فقط بر اساس اطلاعات داده‌شده بنویس و عدد یا قابلیت اختراع نکن.
خط خالی
لینک را عیناً در یک خط جدا بگذار: {item['url']}
خط آخر: 🆔 @Teklp

قوانین: هیچ پاراگرافی را با ایموجی شروع نکن (تراز راست‌به‌چپ را خراب می‌کند). هشتگ نگذار. لینک دیگری نگذار.
"""
    text = gemini(prompt)
    return text.strip() if text else None

# ---------------------------------------------------------------- main

def main():
    if not DRY_RUN and not (TELEGRAM_TOKEN and CHANNEL_ID):
        raise SystemExit("TELEGRAM_TOKEN / CHANNEL_ID missing")
    if model is None and not DRY_RUN:
        raise SystemExit("GEMINI_API_KEY missing or invalid setup")

    history_lines = load_history()
    history_links = {line.split("|")[0] for line in history_lines}
    new_lines = []

    def remember(item):
        line = f"{item['url']}|{item['title']}"
        history_lines.append(line)
        history_links.add(item["url"])
        new_lines.append(line)

    candidates, seen_urls, seen_titles = [], set(), set()
    for fetcher in FETCHERS:
        for item in fetcher():
            url = (item.get("url") or "").strip()
            title_key = re.sub(r"\W+", " ", item["title"].lower()).strip()
            if not url or not item["title"]:
                continue
            if url in history_links or url in seen_urls or title_key in seen_titles:
                continue
            seen_urls.add(url)
            seen_titles.add(title_key)
            item["url"] = url
            candidates.append(item)
    print(f"Candidates after dedupe: {len(candidates)}")

    # Hard block Iranian sources/projects before any scoring.
    before = len(candidates)
    candidates = [c for c in candidates if not is_iranian(c)]
    if before != len(candidates):
        print(f"Blocked {before - len(candidates)} Iranian-source items.")
    # Cheap prefilter, then cap what Gemini has to score.
    candidates = [c for c in candidates if keyword_hits(c) >= 2]
    candidates.sort(key=lambda c: (keyword_hits(c), c["popularity"]), reverse=True)
    candidates = candidates[:MAX_CANDIDATES_TO_SCORE]
    print(f"Candidates to score: {len(candidates)}")
    if not candidates:
        return

    scores = score_batch(candidates)
    if scores is None:
        # Do not mark anything as seen: retry next run instead of losing items.
        print("Scoring failed; nothing marked, will retry next run.")
        return

    ranked = sorted(
        ((scores.get(i, 0), item) for i, item in enumerate(candidates)),
        key=lambda pair: pair[0], reverse=True,
    )
    for score, item in ranked:
        print(f"  {score:.0f}  [{item['source']}] {item['title'][:80]}")

    posted = 0
    for score, item in ranked:
        if score < SCORE_THRESHOLD:
            remember(item)  # judged and rejected: don't rescore forever
            continue
        if posted >= MAX_POSTS_PER_RUN:
            continue  # leave unmarked so a later run can still post it
        post = write_post(item)
        if not post:
            print(f"Post generation failed, will retry: {item['title']}")
            continue
        video = item["url"] if item["url"].lower().endswith((".mp4", ".mov")) else None
        if send_to_telegram(post, image_url=item.get("image"), video_url=video):
            remember(item)
            posted += 1
            print(f"Posted ({score:.0f}): {item['title']}")
        else:
            print(f"Send failed, will retry next run: {item['title']}")
        time.sleep(3)

    print(f"Done. Posted {posted}, marked {len(new_lines)} items.")
    if new_lines and not DRY_RUN:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            for line in new_lines:
                f.write(line + "\n")
        commit_history()


if __name__ == "__main__":
    main()
