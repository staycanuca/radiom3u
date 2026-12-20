"""Romanian streams from junguler's collection (github.com/junguler/m3u-radio-music-playlists).

junguler scrapes ~70 radio directories into playlists by country, language and genre.
This script takes the Romanian ones:
  +checked+/r/romania.m3u    stations listed under the country Romania
  +checked+/r/romanian.m3u   stations in the Romanian language (also Moldova, diaspora)
  m3u-rest-api ro.json       his curated, checked "ro" list
merges them (first source wins for a stream URL), tidies the names and writes
"junguler - Romania.m3u". validate_m3u.py then keeps only the streams that play.

His playlists carry no logos; the app takes logos from the other sources when a
station is in several of them.
"""
import json
import logging
import os
import re
import sys
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

OUTPUT_FILE = "junguler - Romania.m3u"
RAW = "https://raw.githubusercontent.com/junguler/m3u-radio-music-playlists/main/%2Bchecked%2B/r/"
SOURCES = [
    ("m3u", RAW + "romania.m3u"),
    ("json", "https://junguler.github.io/m3u-rest-api/api/playlists/ro.json"),
    ("m3u", RAW + "romanian.m3u"),
]
MIN_STATIONS = 300       # fewer means a broken download: keep the current playlist
MIN_KEEP_RATIO = 0.6     # refuse to overwrite if fewer than 60% of the current stations come back
HEADERS = {"User-Agent": "radiom3u-playlist-builder/1.0 (+https://github.com/staycanuca/radiom3u)"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def session():
    s = requests.Session()
    retry = Retry(total=4, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers.update(HEADERS)
    return s


def parse_m3u(text):
    """[(name, url)] from an #EXTINF playlist."""
    out, name = [], ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            name = line.split(",", 1)[1].strip() if "," in line else ""
        elif line and not line.startswith("#"):
            out.append((name, line))
            name = ""
    return out


def clean_name(name, url):
    """'Capital FM - Manele - 128 - Romania - manele - petrecere' -> 'Capital FM'.
    One ' - ' is kept ('Deep House Radio - Bucharest Romania'); two or more mean a
    list of tags glued to the name."""
    name = re.sub(r"\s+", " ", (name or "").replace('"', "'")).strip()
    parts = name.split(" - ")
    if len(parts) >= 3:
        name = parts[0].strip()
    if not name:
        name = re.sub(r"^https?://", "", url).split("/")[0]
    return name[:120]


def url_key(url):
    """Same stream, different spelling: case of the host, trailing ';' or '/'."""
    u = url.strip()
    m = re.match(r"^(https?://)([^/?#]+)(.*)$", u, re.I)
    if m:
        u = m.group(1).lower() + m.group(2).lower() + m.group(3)
    return re.sub(r"[/;]+$", "", u)


def main():
    started = time.time()
    s = session()
    seen, stations = set(), []
    for kind, src in SOURCES:
        try:
            r = s.get(src, timeout=60)
            r.raise_for_status()
        except requests.RequestException as e:
            sys.exit(f"Could not download {src}: {e}. Playlist left unchanged.")
        entries = ([(i.get("name", ""), i.get("url", "")) for i in r.json().get("items", [])]
                   if kind == "json" else parse_m3u(r.text))
        added = 0
        for name, url in entries:
            url = (url or "").strip()
            if not re.match(r"^https?://", url, re.I):
                continue
            key = url_key(url)
            if key in seen:
                continue
            seen.add(key)
            stations.append((clean_name(name, url), url))
            added += 1
        logging.info(f"{src.rsplit('/', 1)[-1]}: {len(entries)} entries, {added} new")

    existing = 0
    if os.path.exists(OUTPUT_FILE):
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            existing = sum(1 for line in f if line.startswith("#EXTINF"))
    if len(stations) < MIN_STATIONS or (existing and len(stations) < existing * MIN_KEEP_RATIO):
        sys.exit(f"Only {len(stations)} stations (current playlist has {existing}): "
                 f"looks like a broken download. Playlist left unchanged.")

    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for name, url in stations:
            f.write(f'#EXTINF:-1 group-title="Romania" tvg-logo="",{name}\n{url}\n')
    logging.info(f"Saved {len(stations)} stations to {OUTPUT_FILE} in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
