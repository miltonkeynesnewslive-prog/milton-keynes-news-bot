"""
Milton Keynes News Bot — Instagram auto-poster.

Fetches latest news from multiple MK feeds → generates caption with AI →
uses article image (og:image) if available, otherwise generates a branded
card → posts to Instagram. Triggered by cron-job.org via workflow_dispatch.
"""

import os
import re
import json
import time
import base64
from io import BytesIO
from datetime import datetime

import feedparser
import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance

# === CONFIGURATION ===
INSTAGRAM_ACCESS_TOKEN = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
INSTAGRAM_BUSINESS_ID = os.environ.get("INSTAGRAM_BUSINESS_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
GH_TOKEN = os.environ.get("APPROVAL_TOKEN")
GH_REPO = os.environ.get("GITHUB_REPOSITORY")

RSS_FEEDS = [
    "https://www.miltonkeynes.co.uk/news/rss",
    "https://www.milton-keynes.gov.uk/news/rss.xml",
    "https://news.google.com/rss/search?q=Thames+Valley+Police+Milton+Keynes&hl=en-GB&gl=GB&ceid=GB:en",
]

LOGO_URL = "https://raw.githubusercontent.com/miltonkeynesnewslive-prog/milton-keynes-news-bot/main/MK%20News%20Logo.png"
POSTED_FILE = "posted_history.json"

W, H = 1080, 1080  # square for Instagram image posts
RED = (204, 0, 0)
WHITE = (255, 255, 255)
CARD_FILE = "news_card.png"
HOSTED_PATH = "cards/latest.png"


# === Fonts ===
def _font(size, bold=True):
    for path in ("oswald.ttf", "Oswald.ttf"):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    base = "/usr/share/fonts/truetype/dejavu/"
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        return ImageFont.truetype(base + name, size)
    except Exception:
        return ImageFont.load_default()


def _wrap(draw, text, font, max_width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=font) <= max_width:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _vertical_gradient(size, top_rgba, bottom_rgba):
    w, h = size
    grad = Image.new("RGBA", (1, h))
    for y in range(h):
        t = y / max(h - 1, 1)
        grad.putpixel((0, y), tuple(int(top_rgba[i] + (bottom_rgba[i] - top_rgba[i]) * t) for i in range(4)))
    return grad.resize((w, h))


def _download_image(url):
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        if r.status_code == 200 and r.content:
            return Image.open(BytesIO(r.content)).convert("RGBA")
    except Exception as e:
        print(f"   ⚠️ image download failed: {e}")
    return None


# === GitHub helpers ===
def _gh_headers():
    return {"Authorization": f"token {GH_TOKEN}", "Accept": "application/vnd.github+json"}


def _gh_file_url(path):
    owner, repo = GH_REPO.split("/")
    return f"https://api.github.com/repos/{owner}/{repo}/contents/{path}"


# === Posted history (avoid duplicate posts) ===
def load_posted_history():
    """Load list of previously posted article titles from GitHub."""
    if not GH_TOKEN or not GH_REPO:
        return []
    try:
        r = requests.get(_gh_file_url(POSTED_FILE), headers=_gh_headers())
        if r.status_code == 200:
            content = base64.b64decode(r.json()["content"]).decode("utf-8")
            return json.loads(content)
    except Exception:
        pass
    return []


def save_posted_history(history, title):
    """Add title to posted history and save to GitHub."""
    if not GH_TOKEN or not GH_REPO:
        return
    history.append(title)
    history = history[-50:]  # keep last 50
    content = base64.b64encode(json.dumps(history, indent=2).encode()).decode()
    url = _gh_file_url(POSTED_FILE)
    sha = None
    try:
        r = requests.get(url, headers=_gh_headers())
        if r.status_code == 200:
            sha = r.json().get("sha")
    except Exception:
        pass
    payload = {"message": "Update posted history", "content": content, "branch": "main"}
    if sha:
        payload["sha"] = sha
    try:
        requests.put(url, headers=_gh_headers(), json=payload)
    except Exception as e:
        print(f"⚠️ Could not save posted history: {e}")


# === Helpers ===
def _clean_title(title):
    return re.sub(r"\s+-\s+[^-]+$", "", title or "").strip()


def _entry_time(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    try:
        return time.mktime(t) if t else 0
    except Exception:
        return 0


def _dedupe_key(title):
    words = re.findall(r"[a-z0-9]+", title.lower())
    return " ".join(words[:5])


def _resolve_url(url):
    """Follow redirects (especially Google News) to get the real article URL."""
    try:
        r = requests.head(url, allow_redirects=True, timeout=10,
                          headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        if r.url and r.url != url:
            return r.url
    except Exception:
        pass
    # Fallback: try GET with redirects
    try:
        r = requests.get(url, allow_redirects=True, timeout=10,
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                         stream=True)
        if r.url and r.url != url:
            r.close()
            return r.url
        r.close()
    except Exception:
        pass
    return url


# === STEP 1: Fetch the latest news from all feeds ===
def fetch_latest_news():
    print("📰 Fetching latest news from all MK feeds...")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    }
    posted = load_posted_history()
    posted_keys = [_dedupe_key(t) for t in posted]

    all_entries = []
    for url in RSS_FEEDS:
        try:
            resp = requests.get(url, headers=headers, timeout=30)
            feed = feedparser.parse(resp.content if resp.status_code == 200 else url)
            if feed.entries:
                print(f"   ✅ {len(feed.entries)} from {url[:50]}...")
                all_entries.extend(feed.entries)
        except Exception as e:
            print(f"   ⚠️ Feed failed: {url[:50]}... — {e}")

    if not all_entries:
        print("❌ No articles found from any feed.")
        return None

    # Sort by time, newest first
    all_entries.sort(key=_entry_time, reverse=True)

    # Pick the first article not already posted
    for entry in all_entries:
        title = _clean_title(entry.get("title", ""))
        if not title:
            continue
        key = _dedupe_key(title)
        if any(key == k or key in k or k in key for k in posted_keys):
            continue

        link = entry.get("link", "")
        # Resolve Google News redirects to the actual article URL
        if "news.google.com" in link:
            link = _resolve_url(link)

        print(f"✅ Selected: {title[:60]}...")
        return {
            "title": title,
            "content": re.sub(r"<[^>]+>", "", entry.get("summary", entry.get("description", "")))[:500],
            "link": link,
            "published": entry.get("published", ""),
            "_posted_history": posted,
        }

    print("⚠️ All recent articles already posted. Using latest anyway.")
    entry = all_entries[0]
    title = _clean_title(entry.get("title", ""))
    link = entry.get("link", "")
    if "news.google.com" in link:
        link = _resolve_url(link)
    return {
        "title": title,
        "content": re.sub(r"<[^>]+>", "", entry.get("summary", entry.get("description", "")))[:500],
        "link": link,
        "published": entry.get("published", ""),
        "_posted_history": posted,
    }


# === STEP 2: Generate headline and caption with AI ===
def generate_with_ai(article):
    print("🤖 Generating headline and caption with AI...")
    if not OPENAI_API_KEY:
        print("⚠️ No OpenAI API key found. Using fallback text.")
        return {
            "headline": article["title"][:60],
            "caption": f"{article['title']}\n\nRead more: {article['link']} #MiltonKeynesNews",
        }
    try:
        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": "gpt-4o-mini",
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a social media assistant for a Milton Keynes local news "
                            "Instagram account (@miltonkeynes_news). Create a short headline "
                            "(max 8 words) and an engaging Instagram caption (under 150 words) "
                            "with emojis and relevant hashtags like #MiltonKeynes #MKNews. "
                            "Format your response as: HEADLINE: ... CAPTION: ..."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Create content for this news article:\n"
                            f"Headline: {article['title']}\n"
                            f"Content: {article['content']}"
                        ),
                    },
                ],
            },
            timeout=30,
        )
        if response.status_code == 200:
            text = response.json()["choices"][0]["message"]["content"]
            headline = "MK News"
            caption = text
            if "HEADLINE:" in text and "CAPTION:" in text:
                parts = text.split("CAPTION:")
                headline = parts[0].replace("HEADLINE:", "").strip()[:60]
                caption = parts[1].strip()
            print("✅ AI generation complete.")
            return {"headline": headline, "caption": caption}
        else:
            print(f"⚠️ AI API error: {response.status_code}")
    except Exception as e:
        print(f"⚠️ AI generation failed: {e}")
    return {"headline": article["title"][:60], "caption": article["title"]}


# === STEP 3: Get article image or generate branded card ===
def extract_article_image(article_url):
    """Pull the og:image or twitter:image from the news article page."""
    print(f"🖼️ Extracting image from article: {article_url[:80]}...")
    try:
        r = requests.get(article_url, timeout=15, allow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        })
        if r.status_code == 200:
            html = r.text
            for pattern in [
                r'<meta\s+(?:property|name)=["\']og:image["\']\s+content=["\']([^"\']+)["\']',
                r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\']og:image["\']',
                r'<meta\s+(?:property|name)=["\']twitter:image["\']\s+content=["\']([^"\']+)["\']',
                r'<meta\s+content=["\']([^"\']+)["\']\s+(?:property|name)=["\']twitter:image["\']',
            ]:
                m = re.search(pattern, html, re.IGNORECASE)
                if m:
                    img_url = m.group(1).strip()
                    if img_url.startswith("http"):
                        print(f"✅ Found article image: {img_url[:80]}...")
                        return img_url
            print("⚠️ No og:image found on article page.")
    except Exception as e:
        print(f"⚠️ Image extraction failed: {e}")
    return None


def generate_branded_card(headline):
    """Build a branded 1080x1080 news card:
    red gradient background, MK News logo badge, headline text, red footer bar.
    Returns local file path.
    """
    print("🖼️ Generating branded card (no article image)...")
    card = Image.new("RGB", (W, H), (17, 17, 17))

    # Red gradient background
    grad = _vertical_gradient((W, H), (204, 0, 0, 255), (20, 0, 0, 255)).convert("RGB")
    card.paste(grad, (0, 0))

    # Subtle dark overlay at bottom for text legibility
    rgba = card.convert("RGBA")
    rgba = Image.alpha_composite(
        rgba,
        _vertical_gradient((W, H), (0, 0, 0, 0), (0, 0, 0, 180)),
    )
    card = rgba.convert("RGB")

    # Logo badge (top-left)
    logo_img = _download_image(LOGO_URL)
    if logo_img is not None:
        logo_w = 160
        pad = 20
        ratio = logo_w / logo_img.width
        lh = int(logo_img.height * ratio)
        logo_r = logo_img.resize((logo_w, lh), Image.LANCZOS)
        bw, bh = logo_w + pad * 2, lh + pad * 2
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle([50, 50, 50 + bw, 50 + bh], radius=20, fill=WHITE)
        card.paste(logo_r, (50 + pad, 50 + pad), logo_r if logo_r.mode == "RGBA" else None)

    draw = ImageDraw.Draw(card)

    # Red accent bar above headline
    hfont = _font(64)
    lines = _wrap(draw, headline.upper(), hfont, W - 120)[:5]
    line_h = hfont.size + 10
    y = H - 180 - line_h * len(lines)
    draw.rounded_rectangle([55, y - 32, 55 + 100, y - 20], radius=5, fill=RED)

    # Headline text
    for ln in lines:
        draw.text((55, y), ln, font=hfont, fill=WHITE)
        y += line_h

    # Red footer bar
    draw.rectangle([0, H - 80, W, H], fill=RED)
    draw.text((55, H - 68), "@miltonkeynes_news", font=_font(36), fill=WHITE)

    card.save(CARD_FILE, "PNG")
    print("✅ Branded card generated.")
    return CARD_FILE


def host_card_image(local_path):
    """Upload the generated card to the GitHub repo so Instagram can fetch it via URL."""
    if not GH_TOKEN or not GH_REPO:
        print("❌ Cannot host card: APPROVAL_TOKEN or GITHUB_REPOSITORY missing.")
        return None
    print("⬆️ Uploading card image to GitHub for hosting...")
    api_url = _gh_file_url(HOSTED_PATH)

    # Check if file exists (need sha to update)
    sha = None
    r = requests.get(api_url, headers=_gh_headers())
    if r.status_code == 200:
        sha = r.json().get("sha")

    with open(local_path, "rb") as f:
        content = base64.b64encode(f.read()).decode("utf-8")

    payload = {"message": "Update news card image", "content": content, "branch": "main"}
    if sha:
        payload["sha"] = sha

    r = requests.put(api_url, headers=_gh_headers(), json=payload)
    if r.status_code not in (200, 201):
        print(f"❌ Card upload failed ({r.status_code}): {r.text[:200]}")
        return None

    # Use raw.githubusercontent URL (publicly accessible) with cache-bust
    url = f"https://raw.githubusercontent.com/{GH_REPO}/main/{HOSTED_PATH}?t={int(time.time())}"
    print(f"✅ Card hosted: {url[:80]}...")
    return url


def get_image_url(article, headline):
    """Get the best available image URL for the post.
    Priority: 1) og:image from article  2) branded card generated with Pillow
    """
    # 1. Try extracting the actual article image
    img = extract_article_image(article["link"])
    if img:
        return img

    # 2. Generate branded card and host it on GitHub
    card_path = generate_branded_card(headline)
    hosted_url = host_card_image(card_path)
    if hosted_url:
        return hosted_url

    # 3. Ultimate fallback
    print("⚠️ Could not host card image. Using simple placeholder.")
    formatted_text = f"MK NEWS | {headline}"
    encoded_text = requests.utils.quote(formatted_text)
    return f"https://placehold.co/1080x1080/cc0000/ffffff?text={encoded_text}"


# === STEP 4: Post to Instagram ===
def post_to_instagram(image_url, caption):
    print("📸 Posting to Instagram...")
    if not INSTAGRAM_ACCESS_TOKEN or not INSTAGRAM_BUSINESS_ID:
        print("❌ Instagram credentials missing!")
        return False

    try:
        upload_url = f"https://graph.facebook.com/v21.0/{INSTAGRAM_BUSINESS_ID}/media"
        data = {
            "access_token": INSTAGRAM_ACCESS_TOKEN,
            "image_url": image_url,
            "caption": caption,
        }
        print("📤 Creating media container...")
        response = requests.post(upload_url, data=data)

        if response.status_code != 200:
            print(f"❌ Upload failed: {response.text}")
            return False

        creation_id = response.json().get("id")
        if not creation_id:
            print(f"❌ No creation ID: {response.json()}")
            return False

        print(f"✅ Media container created: {creation_id}")
        print("⏳ Waiting 10 seconds for Instagram to process...")
        time.sleep(10)

        print("📤 Publishing...")
        publish_url = f"https://graph.facebook.com/v21.0/{INSTAGRAM_BUSINESS_ID}/media_publish"
        pub_resp = requests.post(publish_url, data={
            "access_token": INSTAGRAM_ACCESS_TOKEN,
            "creation_id": creation_id,
        })

        if pub_resp.status_code == 200:
            print("✅ Post published successfully!")
            return True
        else:
            print(f"❌ Publish failed: {pub_resp.text}")
            return False

    except Exception as e:
        print(f"❌ Posting error: {e}")
        return False


# === MAIN ===
def main():
    print("🚀 Starting Milton Keynes News Bot...")
    print(f"⏰ Run at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    article = fetch_latest_news()
    if not article:
        print("❌ No article found. Exiting.")
        return

    posted_history = article.pop("_posted_history", [])

    ai_content = generate_with_ai(article)
    headline = ai_content["headline"]
    caption = ai_content["caption"]
    print(f"📝 Headline: {headline}")

    image_url = get_image_url(article, headline)
    full_caption = f"{caption}\n\nRead more: {article['link']}"

    success = post_to_instagram(image_url, full_caption)
    if success:
        save_posted_history(posted_history, article["title"])


if __name__ == "__main__":
    main()
