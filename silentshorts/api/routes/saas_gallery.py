"""Public SaaSShorts gallery and per-video HTML pages, split out of app.py.

Names shared with the rest of the API are read as ``core.NAME`` (core is
silentshorts.api.app) at call time, so app.py keeps one copy of the state
and tests that patch ``app_module.NAME`` reach this code too.
"""
import asyncio
import json
import re
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from silentshorts.api import app as core

router = APIRouter()


# The gallery and the per-video pages are rendered by this API service, but the
# app they advertise lives on www. A relative href on `api.` host resolves
# against `api.`, where `/` is not the app (it is a 404), so every link that
# crosses hosts is written absolute. `www.drunktrader.dev/gallery` and
# `/video/...` 301 to the api host (dashboard/nginx.conf), so the api host is
# the final domain for those two and the app host is final for everything else.
APP_HOST = "https://www.drunktrader.dev"
GALLERY_HOST = "https://api.drunktrader.dev"


def _json_ld(payload: dict) -> str:
    """Serialise a JSON-LD payload for an inline <script> block.

    `html.escape()` is the wrong tool here: inside JSON-LD it produces
    `&amp;quot;` and friends, which is still valid JSON *text* but no longer
    means what it said, so the crawler reads a literal entity instead of a
    quote. The right escaping for this context is JSON's own, plus `<>` and `&`
    as unicode escapes so a title can never close the script tag.
    """
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


# The gallery and per-video pages are user-generated output (scraped product
# pages, model-written scripts) on the API host. They stay crawlable so their
# links still count, but are kept out of the index: thin, near-duplicate UGC on
# a second host only dilutes the site's own pages.
UGC_ROBOTS = "noindex,follow"


def _ugc_html_response(html: str) -> HTMLResponse:
    return HTMLResponse(content=html, headers={"X-Robots-Tag": "noindex, follow"})


@router.get("/gallery", response_class=HTMLResponse)
async def gallery_html_page():
    """SEO gallery page with all generated UGC videos."""
    import html as html_mod
    loop = asyncio.get_running_loop()
    videos = await loop.run_in_executor(None, core.list_video_gallery, 100)

    cards_html = ""
    ld_items = []
    for i, v in enumerate(videos):
        # Two versions of the same string on purpose: the HTML one is escaped
        # for markup, the JSON-LD one is serialised as JSON. Escaping once and
        # reusing the result in both places is what produced `&amp;amp;`.
        raw_title = v.get("title", "Untitled")
        title = html_mod.escape(raw_title)
        video_url = html_mod.escape(_http_url_or_empty(v.get("video_url", "")))
        actor_url = html_mod.escape(_http_url_or_empty(v.get("actor_url", "")))
        video_id = html_mod.escape(str(v.get("video_id", "")))
        duration = v.get("duration", 0)
        mode = v.get("video_mode", "")
        product = html_mod.escape(v.get("product_name", ""))
        caption = html_mod.escape(v.get("caption", "")[:120])

        mode_badge = '<span style="background:#22c55e;color:#000;padding:2px 8px;border-radius:9999px;font-size:10px;font-weight:700">LOW COST</span>' if mode == "lowcost" else '<span style="background:#8b5cf6;color:#fff;padding:2px 8px;border-radius:9999px;font-size:10px;font-weight:700">PREMIUM</span>'

        cards_html += f'''
        <a href="/video/{video_id}" style="text-decoration:none;color:inherit">
          <div style="background:#18181b;border-radius:16px;overflow:hidden;border:1px solid #27272a;transition:transform 0.2s" onmouseover="this.style.transform='scale(1.02)'" onmouseout="this.style.transform='scale(1)'">
            <div style="position:relative;aspect-ratio:9/16;background:#000">
              <video src="{video_url}" poster="{actor_url}" muted playsinline preload="metadata"
                     onmouseenter="this.play()" onmouseleave="this.pause();this.currentTime=0"
                     style="width:100%;height:100%;object-fit:cover"></video>
              <div style="position:absolute;top:8px;right:8px">{mode_badge}</div>
            </div>
            <div style="padding:12px">
              <h2 style="font-size:14px;font-weight:600;margin:0 0 4px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{title}</h2>
              <p style="font-size:11px;color:#71717a;margin:0">{duration:.0f}s · {product}</p>
            </div>
          </div>
        </a>'''

        ld_items.append(
            {
                "@type": "ListItem",
                "position": i + 1,
                # The apex 301s to www, which 301s to here: name the host the
                # page is actually served from.
                "url": f"{GALLERY_HOST}/video/{video_id}",
                "name": raw_title,
            }
        )

    ld_json = _json_ld(
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "AI UGC Video Gallery",
            "mainEntity": {
                "@type": "ItemList",
                "numberOfItems": len(videos),
                "itemListElement": ld_items,
            },
        }
    )

    return _ugc_html_response(f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI UGC Video Gallery | SilentShorts</title>
<meta name="description" content="Browse {len(videos)} AI-generated UGC marketing videos. Create viral TikTok and Instagram Reels for your SaaS product.">
<meta name="robots" content="{UGC_ROBOTS}">
<link rel="canonical" href="{GALLERY_HOST}/gallery">
<meta property="og:title" content="AI UGC Video Gallery | SilentShorts">
<meta property="og:type" content="website">
<meta property="og:description" content="Browse AI-generated UGC marketing videos for SaaS products.">
<script type="application/ld+json">{ld_json}</script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#0a0a0c;color:#e4e4e7;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:20px;padding:20px;max-width:1400px;margin:0 auto}}
nav{{padding:20px 40px;border-bottom:1px solid #27272a;display:flex;align-items:center;justify-content:space-between}}
h1{{font-size:28px;font-weight:700;padding:40px 20px 0;text-align:center}}
.subtitle{{text-align:center;color:#71717a;font-size:14px;padding:8px 20px 20px}}
.cta{{display:inline-block;background:#8b5cf6;color:#fff;padding:10px 24px;border-radius:12px;text-decoration:none;font-weight:600;font-size:14px}}
</style>
</head>
<body>
<nav><strong style="font-size:18px">SilentShorts</strong><a href="{APP_HOST}/" class="cta">Create Your Video</a></nav>
<h1>AI-Generated UGC Videos</h1>
<p class="subtitle">{len(videos)} videos generated · Low Cost & Premium modes</p>
<div class="grid">{cards_html}</div>
<div style="text-align:center;padding:40px"><a href="{APP_HOST}/" class="cta">Create Your Own UGC Video</a></div>
</body></html>''')


def _http_url_or_empty(value) -> str:
    """``value`` if it is an http(s) URL, else "" (no javascript:/data:)."""
    value = str(value or "").strip()
    return value if re.match(r"(?i)^https?://", value) else ""


@router.get("/video/{video_id}", response_class=HTMLResponse)
async def video_html_page(video_id: str):
    """SEO individual video page with og:video meta tags."""
    import html as html_mod
    loop = asyncio.get_running_loop()
    videos = await loop.run_in_executor(None, core.list_video_gallery, 200)
    meta = next((v for v in videos if v.get("video_id") == video_id), None)
    if not meta:
        raise HTTPException(status_code=404, detail="Video not found")

    # Raw values feed the JSON-LD (serialised as JSON by _json_ld) while the
    # escaped ones feed the markup; they are not interchangeable.
    raw_title = meta.get("title", "Untitled")
    raw_caption = meta.get("caption", "")
    title = html_mod.escape(raw_title)
    caption = html_mod.escape(raw_caption)
    narration = html_mod.escape(meta.get("full_narration", ""))
    # Everything below lands in markup, generated from user input (product
    # page scrape, Gemini output): escape it all, and only let http(s) URLs
    # into src/href/content so a javascript: URL cannot ride along either.
    raw_video_url = _http_url_or_empty(meta.get("video_url", ""))
    raw_actor_url = _http_url_or_empty(meta.get("actor_url", ""))
    video_url = html_mod.escape(raw_video_url)
    actor_url = html_mod.escape(raw_actor_url)
    duration = meta.get("duration", 0)
    mode = meta.get("video_mode", "")
    product = html_mod.escape(meta.get("product_name", ""))
    product_url = html_mod.escape(_http_url_or_empty(meta.get("product_url", "")))
    raw_language = str(meta.get("language", "en") or "en")
    language = raw_language if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", raw_language) else "en"
    hashtags = html_mod.escape(" ".join(str(h) for h in (meta.get("hashtags") or [])))
    cost = meta.get("cost_estimate", {}).get("total", 0)
    created = meta.get("created_at", "")
    actor_desc = html_mod.escape(meta.get("actor_description", ""))

    ld_json = _json_ld(
        {
            "@context": "https://schema.org",
            "@type": "VideoObject",
            "name": raw_title,
            "description": raw_caption,
            "thumbnailUrl": raw_actor_url,
            "contentUrl": raw_video_url,
            "uploadDate": created,
            "duration": f"PT{int(duration)}S",
            "width": 1080,
            "height": 1920,
            "inLanguage": language,
        }
    )

    mode_label = "Low Cost" if mode == "lowcost" else "Premium"

    return _ugc_html_response(f'''<!DOCTYPE html>
<html lang="{language}">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} - AI UGC Video | SilentShorts</title>
<meta name="description" content="{caption} {hashtags}">
<meta name="robots" content="{UGC_ROBOTS}">
<link rel="canonical" href="{GALLERY_HOST}/video/{video_id}">
<meta property="og:type" content="video.other">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{caption}">
<meta property="og:video" content="{video_url}">
<meta property="og:video:type" content="video/mp4">
<meta property="og:video:width" content="1080">
<meta property="og:video:height" content="1920">
<meta property="og:image" content="{actor_url}">
<meta name="twitter:card" content="player">
<meta name="twitter:title" content="{title}">
<meta name="twitter:image" content="{actor_url}">
<script type="application/ld+json">{ld_json}</script>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#0a0a0c;color:#e4e4e7;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
nav{{padding:20px 40px;border-bottom:1px solid #27272a;display:flex;align-items:center;gap:16px}}
nav a{{color:#a1a1aa;text-decoration:none;font-size:14px}}
.container{{max-width:1000px;margin:0 auto;padding:40px 20px;display:grid;grid-template-columns:1fr 1fr;gap:40px}}
@media(max-width:768px){{.container{{grid-template-columns:1fr}}}}
video{{width:100%;border-radius:16px;background:#000}}
h1{{font-size:22px;font-weight:700;margin-bottom:8px}}
.meta{{color:#71717a;font-size:13px;margin-bottom:20px}}
.section{{margin-bottom:20px}}
.section h2{{font-size:13px;color:#71717a;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px}}
.section p{{font-size:14px;line-height:1.6}}
.badge{{display:inline-block;padding:3px 10px;border-radius:9999px;font-size:11px;font-weight:700}}
.cta{{display:inline-block;background:#8b5cf6;color:#fff;padding:10px 24px;border-radius:12px;text-decoration:none;font-weight:600;font-size:14px;margin-top:20px}}
</style>
</head>
<body>
<nav><strong>SilentShorts</strong><a href="{GALLERY_HOST}/gallery">Gallery</a><span style="color:#3f3f46">›</span><span style="color:#e4e4e7;font-size:14px">{title}</span></nav>
<div class="container">
<div><video src="{video_url}" poster="{actor_url}" controls autoplay playsinline style="aspect-ratio:9/16;object-fit:cover"></video></div>
<div>
<h1>{title}</h1>
<p class="meta">{duration:.0f}s · {mode_label} · ${cost:.2f} · {product}</p>
<div class="section"><h2>Caption</h2><p>{caption}</p><p style="color:#8b5cf6;margin-top:4px">{hashtags}</p></div>
<div class="section"><h2>Script</h2><p>{narration}</p></div>
<div class="section"><h2>Actor</h2><p>{actor_desc}</p></div>
{f'<div class="section"><h2>Product</h2><p><a href="{product_url}" style="color:#8b5cf6" target="_blank">{product}</a></p></div>' if product_url else ''}
<a href="{GALLERY_HOST}/gallery">← Back to Gallery</a>
<br><a href="{APP_HOST}/" class="cta">Create Your Own</a>
</div>
</div>
</body></html>''')
