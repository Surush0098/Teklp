import feedparser
import google.generativeai as genai
import requests
import time
import subprocess
from datetime import datetime, timedelta, timezone
import calendar
import os
from bs4 import BeautifulSoup

# دریافت کلیدها
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

# منبع: زومیت
RSS_URLS = [
    "https://www.zoomit.ir/feed/",
]

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel('gemini-3.5-flash-lite')

HISTORY_FILE = "history.txt"
HISTORY_MAX_LINES = 2000
TELEGRAM_CAPTION_LIMIT = 1024


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f.readlines() if line.strip()]


def commit_history():
    """هیستوری را یک بار در پایان اجرا ذخیره می‌کند و نتیجه‌ی push را بررسی می‌کند."""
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
            # اگر اجرای دیگری جلو افتاده، روی آن rebase کن و دوباره تلاش کن
            git("pull", "--rebase")
        print("WARNING: history could not be pushed; posts may repeat next run.")
    except Exception as e:
        print(f"History commit error: {e}")


def check_is_duplicate_topic(new_title, history_lines):
    recent_titles = [line.split("|")[1] for line in history_lines[-50:] if len(line.split("|")) > 1]
    if not recent_titles:
        return False

    prompt = f"""
    لیست تیترهای اخیر: {recent_titles}
    تیتر جدید: '{new_title}'
    آیا این تیتر جدید دقیقاً همان خبری است که قبلاً فرستادیم؟ (حتی اگر کلماتش کمی فرق دارد).
    فقط بنویس: YES یا NO
    """
    try:
        res = model.generate_content(prompt).text.strip().upper()
        time.sleep(2)
        return "YES" in res
    except Exception as e:
        print(f"Duplicate-check error: {e}")
        return False


def _post_to_telegram(method, data):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
    try:
        resp = requests.post(url, data=data, timeout=30)
        if resp.ok:
            return True
        print(f"Telegram {method} rejected ({resp.status_code}): {resp.text[:300]}")
        return False
    except Exception as e:
        print(f"Send Error: {e}")
        return False


def send_to_telegram(message, image_url=None):
    """True فقط وقتی تلگرام پیام را واقعاً قبول کرده باشد."""
    # کپشن عکس حداکثر ۱۰۲۴ کاراکتر است؛ متن بلند را به‌صورت پیام متنی بفرست
    if image_url and len(message) <= TELEGRAM_CAPTION_LIMIT:
        if _post_to_telegram("sendPhoto", {
            "chat_id": CHANNEL_ID, "photo": image_url,
            "caption": message, "parse_mode": "Markdown",
        }):
            return True
        # اگر Markdown یا عکس مشکل داشت، بدون قالب‌بندی دوباره تلاش کن
        if _post_to_telegram("sendPhoto", {
            "chat_id": CHANNEL_ID, "photo": image_url, "caption": message,
        }):
            return True

    # پیام متنی تلگرام حداکثر ۴۰۹۶ کاراکتر است
    text = message if len(message) <= 4096 else message[:4093] + "..."
    if _post_to_telegram("sendMessage", {
        "chat_id": CHANNEL_ID, "text": text, "parse_mode": "Markdown",
    }):
        return True
    return _post_to_telegram("sendMessage", {
        "chat_id": CHANNEL_ID, "text": text,
    })


def extract_image(entry):
    try:
        if 'media_content' in entry:
            return entry.media_content[0]['url']
        if 'links' in entry:
            for l in entry.links:
                if l.type.startswith('image/'):
                    return l.href
        if 'summary' in entry:
            soup = BeautifulSoup(entry.summary, 'html.parser')
            img = soup.find('img')
            if img:
                return img['src']
    except Exception:
        pass
    return None


def summarize_with_ai(title, content):
    prompt = f"""
    تو سردبیر ارشد یک کانال تکنولوژی فارسی هستی.
    تیتر خبر: {title}
    متن خبر: {content}

    وظایف تو:
    1. **خلاصه سازی دقیق:** متن را تحلیل کن و نکات جذاب، اعداد و ارقام مهم و جزئیات فنی را بیرون بکش.
    2. **طول متن:** دستت باز است. متن باید "کامل و پرمحتوا" باشد (بین 5 تا 11 خط). اگر خبر مهمی است، تا 11 خط بنویس تا حق مطلب ادا شود. اگر خبر کوتاه است، همان 5 خط کافیست.
    3. **لحن:** حرفه‌ای، روان و ژورنالیستی (نه خشک، نه لودگی). از ایموجی‌های مرتبط استفاده کن.
    4. **پاورقی هوشمند (بسیار مهم):**
       - اگر در متن اسم شرکت، استارتاپ، تکنولوژی خاص یا فردی آمده که "گمنام" است (۹۰٪ مخاطبان عام نمی‌شناسند) و در متن توضیحی ندارد:
       - در انتهای پیام یک خط با علامت 💡 اضافه کن و خیلی کوتاه و مفید (نصف خط) آن را معرفی کن.
       - مثال: "💡 آنتروپیک: استارتاپ هوش مصنوعی رقیب OpenAI."
       - اگر همه چیز معروف بود (مثل اپل، سامسونگ، ایلان ماسک)، این بخش را کلاً ننویس.

    5. **قالب بندی:**
       - هیچ لینکی در متن نگذار.
       - در خط آخر فقط بنویس: 🆔 @Teklp
    """
    try:
        response = model.generate_content(prompt).text
        time.sleep(4)
        return response
    except Exception as e:
        print(f"Summarize error: {e}")
        return None


def check_feeds():
    history_lines = load_history()
    history_links = {line.split("|")[0] for line in history_lines}
    new_lines = []

    def remember(link, title):
        line = f"{link}|{title}"
        history_lines.append(line)
        history_links.add(link)
        new_lines.append(line)

    # تایم 150 دقیقه برای اطمینان کامل
    time_threshold = datetime.now(timezone.utc) - timedelta(minutes=150)

    for url in RSS_URLS:
        try:
            resp = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries:
                if hasattr(entry, 'published_parsed') and entry.published_parsed:
                    pub_date = datetime.fromtimestamp(
                        calendar.timegm(entry.published_parsed), tz=timezone.utc)

                    if pub_date > time_threshold:
                        if entry.link in history_links:
                            continue

                        if check_is_duplicate_topic(entry.title, history_lines):
                            remember(entry.link, entry.title)
                            continue

                        summary = summarize_with_ai(entry.title, getattr(entry, "summary", ""))

                        if summary:
                            final_text = f"🔥 **{entry.title}**\n\n{summary}"
                            if send_to_telegram(final_text, extract_image(entry)):
                                remember(entry.link, entry.title)
                            else:
                                # ارسال ناموفق بود؛ در هیستوری ذخیره نکن تا اجرای بعدی دوباره تلاش کند
                                print(f"Will retry next run: {entry.title}")
                            time.sleep(5)
        except Exception as e:
            print(f"Feed Error: {e}")

    if new_lines:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            for line in new_lines:
                f.write(line + "\n")
        commit_history()


if __name__ == "__main__":
    check_feeds()
