"""
Milton Keynes News Bot — Instagram auto-poster.

Simple flow: fetch latest news → generate caption with AI → extract article
image (og:image) → post to Instagram. Triggered by cron-job.org via
workflow_dispatch.
"""

import os
import re
import json
import time
from datetime import datetime

import feedparser
import requests

# === CONFIGURATION ===
INSTAGRAM_ACCESS_TOKEN = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
INSTAGRAM_BUSINESS_ID = os.environ.get("INSTAGRAM_BUSINESS_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
RSS_FEED_URL = "https://www.miltonkeynes.co.uk/rss"


# === STEP 1: Fetch the latest news ===
def fetch_latest_news():
    print("📰 Fetching latest news from Milton Keynes Citizen...")
    try:
        feed = feedparser.parse(RSS_FEED_URL)
        if not feed.entries:
            print("❌ No articles found.")
            return None
        latest = feed.entries[0]
        print(f"✅ Found: {latest.title}")
        return {
            "title": latest.title,
            "content": latest.get("summary", latest.get("description", "")),
            "link": latest.link,
            "published": latest.get("published", ""),
        }
    except Exception as e:
        print(f"❌ Error fetching news: {e}")
        return None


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


# === STEP 3: Extract article image (og:image) or fall back to placeholder ===
def extract_article_image(article_url):
    """Pull the og:image or twitter:image from the news article page."""
    print(f"🖼️ Extracting image from article: {article_url[:80]}...")
    try:
        r = requests.get(article_url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (compatible; MKNewsBot/1.0)"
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


def create_placeholder_image(headline):
    """Fallback: branded placeholder via placehold.co."""
    formatted_text = f"MK NEWS | {headline}"
    encoded_text = requests.utils.quote(formatted_text)
    image_url = f"https://placehold.co/1080x1080/cc0000/ffffff?text={encoded_text}"
    print("🖼️ Using placeholder image (no article image found)")
    return image_url


def get_image_url(article, headline):
    """Get the best available image URL for the post."""
    img = extract_article_image(article["link"])
    if img:
        return img
    return create_placeholder_image(headline)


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

    ai_content = generate_with_ai(article)
    headline = ai_content["headline"]
    caption = ai_content["caption"]
    print(f"📝 Headline: {headline}")

    image_url = get_image_url(article, headline)
    full_caption = f"{caption}\n\nRead more: {article['link']}"

    post_to_instagram(image_url, full_caption)


if __name__ == "__main__":
    main()
