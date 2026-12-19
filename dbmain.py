"""
Builds "<country>.m3u" from Radio Garden: every place in the country, every channel,
with the final stream URL behind Radio Garden's redirect.

Optimized version:
- places and stream redirects are fetched in parallel (bounded, polite worker counts)
- one shared HTTP session (connection reuse) with automatic retries on 429 / 5xx
- channels listed in several sections are resolved only once
- a partial Radio Garden outage cannot shrink the playlist: if far fewer stations
  come back than the current file has, the file is left as it is
"""
import concurrent.futures
import logging
import os
import sys
import threading
import time
from urllib.parse import quote_plus, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --- CONFIGURATION ---
TARGET_COUNTRY = os.getenv("TARGET_COUNTRY", "Romania")
OUTPUT_FILE = f"{TARGET_COUNTRY}.m3u"
API = "https://radio.garden/api/ara/content"
PLACE_WORKERS = 8        # parallel place-page requests
RESOLVE_WORKERS = 16     # parallel stream-redirect requests
MIN_KEEP_RATIO = 0.6     # refuse to overwrite if fewer than 60% of the current stations come back
LOGO_DEV_TOKEN = os.getenv("LOGO_DEV_TOKEN", "pk_b0RiC-anSWOcvgBmS9Qy7Q")
GENERIC_DOMAINS = ("facebook.com", "instagram.com", "twitter.com", "youtube.com", "t.co", "goo.gl")
HEADERS = {
    "Accept": "*/*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
}

_local = threading.local()


def session():
    """One pooled session per worker thread, retrying rate limits and server errors."""
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        retry = Retry(total=4, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET", "HEAD"), respect_retry_after_header=True,
                      raise_on_status=False)
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _local.session = s
    return s


def get_places(country):
    resp = session().get(f"{API}/places", timeout=30)
    resp.raise_for_status()
    places = resp.json().get("data", {}).get("list", [])
    return [p for p in places if p.get("country") == country]


def fetch_channels(place):
    """Channel pages listed for one place: [(channel_id, page_dict, place_title)]."""
    place_id, place_name = place.get("id"), place.get("title", "")
    try:
        resp = session().get(f"{API}/page/{place_id}/channels", timeout=20)
        if resp.status_code != 200:
            logging.warning(f"{place_name}: HTTP {resp.status_code}")
            return place_name, None
        found = []
        for section in resp.json().get("data", {}).get("content", []):
            for item in section.get("items", []):
                page = item.get("page", {})
                if page.get("type") == "channel":
                    channel_id = page.get("url", "").strip("/").split("/")[-1]
                    if channel_id:
                        found.append((channel_id, page, place_name))
        return place_name, found
    except (requests.RequestException, ValueError) as e:
        logging.warning(f"{place_name}: {e}")
        return place_name, None


def resolve_stream(channel_id):
    """Final stream URL behind Radio Garden's listen redirect (falls back to the listen URL)."""
    listen = f"{API}/listen/{channel_id}/channel.mp3"
    try:
        resp = session().head(listen, allow_redirects=False, timeout=15)
        if resp.is_redirect and resp.headers.get("location"):
            return resp.headers["location"]
        logging.warning(f"{channel_id}: HTTP {resp.status_code}, keeping the Radio Garden URL")
    except requests.RequestException as e:
        logging.warning(f"{channel_id}: {e.__class__.__name__}, keeping the Radio Garden URL")
    return listen


def logo_for(website, title):
    try:
        domain = urlparse(website or "").netloc.lower()
        if domain.startswith("www."):
            domain = domain[4:]
        if domain and not any(g in domain for g in GENERIC_DOMAINS):
            return f"https://img.logo.dev/{domain}?token={LOGO_DEV_TOKEN}"
    except ValueError:
        pass
    return f"https://ui-avatars.com/api/?name={quote_plus(title)}&background=random&color=fff&size=128"


def clean(text):
    # Line breaks or double quotes would break the #EXTINF line.
    return " ".join(str(text or "").split()).replace('"', "'")


def count_existing(path):
    try:
        with open(path, encoding="utf-8") as f:
            return sum(1 for line in f if line.startswith("#EXTINF"))
    except OSError:
        return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    started = time.time()
    logging.info(f"Radio Garden scan for {TARGET_COUNTRY}")

    places = get_places(TARGET_COUNTRY)
    logging.info(f"{len(places)} places")
    if not places:
        sys.exit("No places found: Radio Garden may be down. Playlist left unchanged.")

    channels, failed_places = {}, 0
    with concurrent.futures.ThreadPoolExecutor(PLACE_WORKERS) as pool:
        for i, (place_name, found) in enumerate(pool.map(fetch_channels, places), 1):
            if found is None:
                failed_places += 1
                continue
            for channel_id, page, place_title in found:
                channels.setdefault(channel_id, (page, place_title))
            if i % 25 == 0 or i == len(places):
                logging.info(f"places {i}/{len(places)}, channels so far: {len(channels)}")
    logging.info(f"{len(channels)} unique channels ({failed_places} places failed)")

    ids = list(channels)
    with concurrent.futures.ThreadPoolExecutor(RESOLVE_WORKERS) as pool:
        streams = dict(zip(ids, pool.map(resolve_stream, ids)))

    unique = {}
    for channel_id in ids:
        page, _place = channels[channel_id]
        title = clean(page.get("title")) or "Unknown Station"
        url = streams[channel_id]
        unique.setdefault((title, url), {
            "title": title,
            "url": url,
            "logo": logo_for(page.get("website", ""), title),
            "group": clean(page.get("country", {}).get("title")) or TARGET_COUNTRY,
        })
    stations = sorted(unique.values(), key=lambda s: s["title"])  # same order as before

    existing = count_existing(OUTPUT_FILE)
    if existing and len(stations) < existing * MIN_KEEP_RATIO:
        sys.exit(f"Only {len(stations)} stations found (current playlist has {existing}): "
                 f"looks like a partial Radio Garden outage. Playlist left unchanged.")

    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for s in stations:
            f.write(f'#EXTINF:-1 group-title="{s["group"]}" tvg-logo="{s["logo"]}",{s["title"]}\n')
            f.write(s["url"] + "\n")
    logging.info(f"Saved {len(stations)} stations to {OUTPUT_FILE} in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
