"""
Milton Keynes News Bot — Instagram auto-poster.

Two-step flow (no Pipedream needed):
  1. Scheduled run (APPROVE != yes): fetch news, generate caption, extract article
     image, save draft to repo, email preview → exit.
  2. Manual run (APPROVE == yes): load draft, post to Instagram, clean up.

Trigger step 2 from GitHub Actions UI (Run workflow → approve: yes) or via
cron-job.org with the approve=yes dispatch payload.
"""

import os
import re
import json
import time
import base64
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

import feedparser
import requests

# === CONFIGURATION ===
INSTAGRAM_ACCESS_TOKEN = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
INSTAGRAM_BUSINESS_ID = os.environ.get("INSTAGRAM_BUSINESS_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
EMAIL_SENDER = os.environ.get("EMAIL_SENDER")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
EMAIL_RECEIVER = os.environ.get("EMAIL_RECEIVER")
RSS_FEED_URL = "https://www.miltonkeynes.co.uk/rss"

# === GITHUB CONFIGURATION ===
GITHUB_TOKEN = os.environ.get("APPROVAL_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY")
DRAFT_FILE = "news_draft.json"


# ---------- GitHub helpers ----------
def _gh_headers():
    return {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}


def _gh_read_file(filename):
    """Read a file from the repo via GitHub API. Returns (content_str, sha) or (None, None)."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return None, None
    try:
        owner, repo = GITHUB_REPO.split("/")
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
        r = requests.get(url, headers=_gh_headers())
        if r.status_code == 200:
            d = r.json()
            content = base64.b64decode(d["content"]).decode()
            return content, d["sha"]
    except Exception as e:
        print(f"⚠️ GitHub read {filename} failed: {e}")
    return None, None


def _gh_write_file(filename, content_str, sha=None, message="Update file"):
    """Write/create a file in the repo via GitHub API."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return False
    try:
        owner, repo = GITHUB_REPO.split("/")
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
        payload = {
            "message": message,
            "content": base64.b64encode(content_str.encode()).decode(),
        }
        if sha:
            payload["sha"] = sha
        r = requests.put(url, headers=_gh_headers(), json=payload)
        return r.status_code in (200, 201)
    except Exception as e:
        print(f"⚠️ GitHub write {filename} failed: {e}")
    return False


def _gh_delete_file(filename, sha, message="Delete file"):
    """Delete a file from the repo."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return False
    try:
        owner, repo = GITHUB_REPO.split("/")
        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{filename}"
        r = requests.delete(url, headers=_gh_headers(), json={"message": message, "sha": sha})
        return r.status_code == 200
    except Exception as e:
        print(f"⚠️ GitHub delete {filename} failed: {e}")
    return False


# ---------- Draft save / load ----------
def save_draft(draft_data):
    """Save the generated post draft to the repo as JSON."""
    content, sha = _gh_read_file(DRAFT_FILE)
    return _gh_write_file(DRAFT_FILE, json.dumps(draft_data, indent=2), sha=sha,
                          message="Save news draft for approval")


def load_draft():
    """Load the pending draft from the repo. Returns (dict, sha) or (None, None)."""
    content, sha = _gh_read_file(DRAFT_FILE)
    if content:
        try:
            return json.loads(content), sha
        except json.JSONDecodeError:
            print("⚠️ Draft file is not valid JSON.")
    return None, None


def delete_draft(sha):
    """Remove the draft file after posting."""
    _gh_delete_file(DRAFT_FILE, sha, message="Draft posted — clean up")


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
    """Try to pull the og:image or twitter:image from the news article page."""
    print(f"🖼️ Extracting image from article: {article_url[:80]}...")
    try:
        r = requests.get(article_url, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (compatible; MKNewsBot/1.0)"
        })
        if r.status_code == 200:
            html = r.text
            # Try og:image first, then twitter:image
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
    """Fallback: generate a simple branded placeholder via placehold.co."""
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
        # Step 1: Create media container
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

        # Step 2: Wait for processing
        print("⏳ Waiting 10 seconds for Instagram to process...")
        time.sleep(10)

        # Step 3: Publish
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


# === STEP 5: Send preview email ===
def send_preview_email(headline, caption, link, image_url):
    """Send the draft preview. User approves by re-running workflow with approve=yes."""
    if not EMAIL_SENDER or not EMAIL_PASSWORD:
        print("❌ Email credentials missing. Skipping notification.")
        return False

    actions_url = ""
    if GITHUB_REPO:
        actions_url = f"https://github.com/{GITHUB_REPO}/actions"

    body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; max-width: 600px;">
        <h2 style="color: #cc0000;">📰 MK News Draft Ready</h2>
        <p><strong>Headline:</strong> {headline}</p>
        <p><strong>Caption:</strong><br>{caption}</p>
        <p><strong>Article:</strong> <a href="{link}">{link}</a></p>
        <p><strong>Image preview:</strong><br>
            <img src="{image_url}" style="max-width:400px; border-radius:8px;" alt="Post image">
        </p>
        <hr>
        <h3>✅ To Approve &amp; Publish:</h3>
        <p>
            <a href="{actions_url}" style="display:inline-block;background:#cc0000;
               color:white;padding:12px 24px;text-decoration:none;border-radius:5px;
               font-weight:bold;">
               Open GitHub Actions
            </a>
        </p>
        <p>Click <strong>"Run workflow"</strong> → set approve to <strong>"yes"</strong>
           → click <strong>"Run workflow"</strong>.</p>
        <p>Or trigger from cron-job.org with <code>"approve": "yes"</code>.</p>
        <p><small>The draft is saved and will be used on the next approved run.</small></p>
    </body>
    </html>
    """

    msg = MIMEMultipart()
    msg["From"] = EMAIL_SENDER
    msg["To"] = EMAIL_RECEIVER
    msg["Subject"] = f"📰 MK News Ready: {headline[:40]}..."
    msg.attach(MIMEText(body, "html"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.send_message(msg)
        print("✅ Preview email sent!")
        return True
    except Exception as e:
        print(f"❌ Failed to send email: {e}")
        return False


# === MAIN ===
def main():
    print("🚀 Starting Milton Keynes News Bot...")
    print(f"⏰ Run at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    if os.environ.get("APPROVE") == "yes":
        # ---- APPROVE MODE: load saved draft and post ----
        print("✅ Approval received! Loading draft...")
        draft, sha = load_draft()
        if not draft:
            print("❌ No draft found. Run the workflow without approval first to generate one.")
            return

        print(f"📝 Posting: {draft['headline']}")
        image_url = draft["image_url"]
        full_caption = f"{draft['caption']}\n\nRead more: {draft['article_link']}"

        if post_to_instagram(image_url, full_caption):
            print("🧹 Cleaning up draft...")
            delete_draft(sha)
            print("✅ Done! Post published and draft removed.")
        else:
            print("❌ Post failed. Draft kept for retry — run with approve=yes again.")
    else:
        # ---- DRAFT MODE: generate content, save, notify ----
        print("📋 Draft mode — generating content for approval...")

        article = fetch_latest_news()
        if not article:
            print("❌ No article found. Exiting.")
            return

        ai_content = generate_with_ai(article)
        headline = ai_content["headline"]
        caption = ai_content["caption"]
        print(f"📝 Headline: {headline}")

        image_url = get_image_url(article, headline)

        # Save draft to repo
        draft_data = {
            "headline": headline,
            "caption": caption,
            "image_url": image_url,
            "article_link": article["link"],
            "article_title": article["title"],
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        if save_draft(draft_data):
            print("✅ Draft saved to repo.")
        else:
            print("⚠️ Could not save draft to repo — check APPROVAL_TOKEN.")

        # Send preview email
        send_preview_email(headline, caption, article["link"], image_url)
        print("📧 Check your email for the preview. Approve when ready.")


if __name__ == "__main__":
    main()
