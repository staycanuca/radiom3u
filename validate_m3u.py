"""
Validate an M3U radio playlist: keep only the streams that actually play audio.

  python validate_m3u.py "Radio Browser - Romania.m3u"

Writes, next to the input file:
  <name>_validated.m3u   working stations, in the original order, without duplicate URLs
  <name>_status.json     per-URL result and failure reason (also usable by websites)

A stream counts as working only when it really sends audio: the first bytes are
downloaded and checked (status code, content type, audio signature). Also handled:
SHOUTcast v1 servers that answer "ICY 200 OK", HLS (.m3u8) playlists, .pls/.m3u
redirect playlists and "200 OK" HTML error pages.

Short outages and runner network hiccups do not drop a station: a station that worked
before stays in the validated list until it has failed GRACE_RUNS runs in a row.
If far too few streams work (a network problem on the runner, not the stations),
nothing is written and the script exits with an error.
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import re
import socket
import ssl
import sys
import time
from urllib.parse import urljoin, urlsplit

import requests
import urllib3

USER_AGENT = "VLC/3.0.20 LibVLC/3.0.20"  # many servers only send audio to real players
TIMEOUT = 10            # seconds per connect / per read
DEADLINE = 15           # seconds for one whole check
MIN_AUDIO_BYTES = 16 * 1024
WORKERS = 40
GRACE_RUNS = 3          # a station that worked is dropped after this many failed runs in a row
MIN_OK_RATIO = 0.35     # below this the runner's network is suspect: write nothing
MAX_HOPS = 4            # redirect playlists / HLS master -> media -> segment

PLAYLIST_TYPES = ("mpegurl", "scpls", "x-pls")
HTML_TYPES = ("text/html", "application/xhtml")

urllib3.disable_warnings()
session_headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "Icy-MetaData": "0"}


class Dead(Exception):
    """The stream does not work; the message is the reason."""


# ---------------------------------------------------------------------------
# Content sniffing
# ---------------------------------------------------------------------------

def looks_like_audio(data: bytes) -> bool:
    """Recognize common audio containers from their first bytes."""
    if not data:
        return False
    head = data[:4096]
    if head.startswith((b"ID3", b"OggS", b"fLaC", b"RIFF")) or head[:1] == b"\x47":
        return True
    # MPEG audio / AAC ADTS frame sync: 11 set bits, somewhere near the start.
    for i in range(min(len(head) - 1, 2048)):
        if head[i] == 0xFF and (head[i + 1] & 0xE0) == 0xE0:
            return True
    return False


def looks_like_html(data: bytes) -> bool:
    start = data[:512].lstrip().lower()
    return start.startswith((b"<!doctype", b"<html", b"<head", b"<?xml")) or b"<html" in start


def looks_like_playlist(data: bytes) -> bool:
    start = data[:64].lstrip().lower()
    return start.startswith((b"#extm3u", b"[playlist]")) or start.startswith((b"http://", b"https://"))


def playlist_targets(text: str, base_url: str):
    """Return (kind, urls) for an HLS / M3U / PLS playlist body."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if lines and lines[0].lower() == "[playlist]":
        urls = [l.split("=", 1)[1].strip() for l in lines if re.match(r"(?i)^file\d+=", l)]
        return "pls", [urljoin(base_url, u) for u in urls]
    is_hls = any(l.startswith(("#EXT-X-TARGETDURATION", "#EXT-X-STREAM-INF", "#EXT-X-MEDIA-SEQUENCE")) for l in lines)
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        variants = [lines[i + 1] for i, l in enumerate(lines[:-1]) if l.startswith("#EXT-X-STREAM-INF")]
        return "hls-master", [urljoin(base_url, u) for u in variants if not u.startswith("#")]
    urls = [urljoin(base_url, l) for l in lines if not l.startswith("#")]
    if is_hls:
        return "hls-media", urls[-1:]  # newest segment of a live playlist
    return "m3u", urls


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def read_some(chunks, limit, deadline):
    buf = bytearray()
    for chunk in chunks:
        if chunk:
            buf += chunk
        if len(buf) >= limit or time.monotonic() > deadline:
            break
    return bytes(buf)


def fetch_requests(url, limit, deadline):
    """GET with requests. Returns (status, content_type, first_bytes, final_url)."""
    with requests.get(url, headers=session_headers, stream=True, timeout=(TIMEOUT, TIMEOUT),
                      allow_redirects=True, verify=True) as r:
        ctype = r.headers.get("Content-Type", "").lower()
        if r.status_code >= 400:
            return r.status_code, ctype, b"", r.url
        data = read_some(r.raw.stream(4096, decode_content=False), limit, deadline)
        return r.status_code, ctype, data, r.url


def relaxed_ssl_context():
    """Accepts old ciphers and certificate problems: used only to see whether audio flows."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    ctx.minimum_version = ssl.TLSVersion.TLSv1
    return ctx


def fetch_raw(url, limit, deadline, hops=0, insecure=False):
    """Minimal HTTP/1.0 client: SHOUTcast v1 servers that reply "ICY 200 OK", and TLS retries."""
    parts = urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    sock = socket.create_connection((host, port), timeout=TIMEOUT)
    try:
        if parts.scheme == "https":
            ctx = relaxed_ssl_context() if insecure else ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        req = (f"GET {path} HTTP/1.0\r\nHost: {parts.netloc}\r\nUser-Agent: {USER_AGENT}\r\n"
               f"Accept: */*\r\nIcy-MetaData: 0\r\nConnection: close\r\n\r\n")
        sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf and b"\n\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk or len(buf) > 65536:
                break
            buf += chunk
        sep = b"\r\n\r\n" if b"\r\n\r\n" in buf else b"\n\n"
        head, _, body = buf.partition(sep)
        lines = head.decode("latin-1").splitlines()
        if not lines:
            raise Dead("Empty response")
        m = re.match(r"^(?:ICY|HTTP/\d(?:\.\d)?)\s+(\d{3})", lines[0])
        if not m:
            raise Dead("Not an HTTP/ICY server")
        status = int(m.group(1))
        headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
        if status in (301, 302, 303, 307, 308) and headers.get("location") and hops < MAX_HOPS:
            return fetch_raw(urljoin(url, headers["location"]), limit, deadline, hops + 1, insecure)
        ctype = headers.get("content-type", "").lower()
        data = bytearray(body)
        while len(data) < limit and time.monotonic() < deadline:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
        return status, ctype, bytes(data[:limit]), url
    finally:
        sock.close()


class SSLWarning(Exception):
    """Audio flows, but only with relaxed TLS checks (old server, bad or expired certificate)."""
    def __init__(self, result, problem):
        super().__init__(problem)
        self.result, self.problem = result, problem


def ssl_problem(text):
    t = text.lower()
    if "expired" in t:
        return "certificate expired"
    if "hostname" in t or "mismatch" in t:
        return "certificate for another domain"
    if "self-signed" in t or "self signed" in t:
        return "self-signed certificate"
    if "unable to get local issuer" in t:
        return "incomplete certificate chain"
    return "outdated TLS setup"


def fetch(url, limit, deadline):
    try:
        return fetch_requests(url, limit, deadline)
    except requests.exceptions.SSLError as e:
        problem = ssl_problem(repr(e))
        try:
            result = fetch_raw(url, limit, deadline, insecure=True)
        except Exception:
            raise Dead(f"SSL: {problem}")
        raise SSLWarning(result, problem)
    except requests.exceptions.ConnectionError as e:
        text = repr(e)
        if "BadStatusLine" in text or "ICY" in text or "RemoteDisconnected" in text:
            return fetch_raw(url, limit, deadline)  # SHOUTcast v1 / HTTP 0.9 style server
        if "NameResolutionError" in text or "getaddrinfo" in text or "Name or service" in text:
            raise Dead("DNS: domain not found")
        if "refused" in text.lower():
            raise Dead("Connection refused")
        if "timed out" in text.lower():
            raise Dead("Timeout")
        raise Dead("Connection error")
    except requests.exceptions.Timeout:
        raise Dead("Timeout")
    except requests.exceptions.InvalidURL:
        raise Dead("Invalid URL")
    except requests.exceptions.RequestException as e:
        raise Dead(type(e).__name__)


# ---------------------------------------------------------------------------
# Checking one stream
# ---------------------------------------------------------------------------

def check(url, hops=0, deadline=None):
    """Return a short description of the working stream, or raise Dead(reason)."""
    deadline = deadline or (time.monotonic() + DEADLINE)
    if not re.match(r"(?i)^https?://", url):
        raise Dead("Not an http(s) URL")
    is_playlist_url = bool(re.search(r"(?i)\.(m3u8?|pls)(\?|$)", urlsplit(url).path + "?"))
    limit = 65536 if is_playlist_url else MIN_AUDIO_BYTES
    ssl_note = None
    try:
        try:
            status, ctype, data, final_url = fetch(url, limit, deadline)
        except SSLWarning as w:
            (status, ctype, data, final_url), ssl_note = w.result, w.problem
    except (socket.timeout, TimeoutError):
        raise Dead("Timeout")
    except ssl.SSLError as e:
        raise Dead(f"SSL: {ssl_problem(str(e))}")
    except OSError as e:
        raise Dead(f"Network error ({e.__class__.__name__})")

    result = classify(url, hops, deadline, status, ctype, data, final_url, is_playlist_url)
    return f"{result} [SSL: {ssl_note}]" if ssl_note and "[SSL" not in result else result


def classify(url, hops, deadline, status, ctype, data, final_url, is_playlist_url):
    if status >= 400:
        raise Dead(f"HTTP {status}")
    if status >= 300:
        raise Dead(f"Redirect loop (HTTP {status})")

    # Playlist (HLS / M3U / PLS): follow it to the real stream.
    if any(t in ctype for t in PLAYLIST_TYPES) or is_playlist_url or looks_like_playlist(data):
        if looks_like_audio(data) and not looks_like_playlist(data):
            return "Audio"
        if hops >= MAX_HOPS:
            raise Dead("Too many nested playlists")
        kind, targets = playlist_targets(data.decode("utf-8", "replace"), final_url)
        if not targets:
            raise Dead("Empty playlist")
        last = None
        for target in targets[:3]:
            try:
                check(target, hops + 1, deadline)
                return "HLS" if kind.startswith("hls") or (".m3u8" in url.lower()) else f"Playlist ({kind})"
            except Dead as e:
                last = e
        raise Dead(f"Playlist entries dead ({last})")

    if any(t in ctype for t in HTML_TYPES) or looks_like_html(data):
        raise Dead("HTML page instead of audio")
    if hops > 0 and len(data) > 0 and (looks_like_audio(data) or "mp2t" in ctype or "audio" in ctype):
        return "Audio"  # HLS segment: a short file, no need for MIN_AUDIO_BYTES
    if len(data) < MIN_AUDIO_BYTES:
        raise Dead("No audio data" if not data else f"Stream stalled ({len(data)} bytes)")
    if "audio" in ctype or "ogg" in ctype or "aac" in ctype or "mpeg" in ctype or looks_like_audio(data):
        return "Audio"
    raise Dead(f"Not audio ({ctype or 'no content type'})")


def check_safe(url):
    try:
        return True, check(url)
    except Dead as e:
        return False, str(e)
    except Exception as e:  # never let one odd server stop the whole run
        return False, f"Error ({e.__class__.__name__})"


# ---------------------------------------------------------------------------
# M3U handling
# ---------------------------------------------------------------------------

def parse_m3u(path):
    entries, current = [], {}
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.upper().startswith("#EXTM3U"):
                continue
            if line.startswith("#EXTINF"):
                current = {"extinf": line, "tags": []}
            elif line.startswith("#"):
                current.setdefault("tags", []).append(line)
            elif "extinf" in current:
                current["url"] = line
                entries.append(current)
                current = {}
    return entries


def entry_name(extinf):
    after_attrs = extinf.rfind('"')
    comma = extinf.find(",", after_attrs if after_attrs >= 0 else 0)
    return extinf[comma + 1:].strip() if comma >= 0 else ""


def run_checks(urls, workers):
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(check_safe, u): u for u in urls}
        for i, fut in enumerate(concurrent.futures.as_completed(futures), 1):
            results[futures[fut]] = fut.result()
            if i % 100 == 0 or i == len(urls):
                print(f"  {i}/{len(urls)} checked")
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("playlist")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--grace", type=int, default=GRACE_RUNS)
    ap.add_argument("--min-ok-ratio", type=float, default=MIN_OK_RATIO)
    args = ap.parse_args()

    base = os.path.splitext(args.playlist)[0]
    out_m3u, out_status = f"{base}_validated.m3u", f"{base}_status.json"
    today = datetime.date.today().isoformat()

    entries = parse_m3u(args.playlist)
    if not entries:
        sys.exit(f"No stations found in {args.playlist}")
    seen, unique = set(), []
    for e in entries:
        key = e["url"].strip()
        if key not in seen:
            seen.add(key)
            unique.append(e)
    print(f"{args.playlist}: {len(entries)} entries, {len(unique)} unique URLs")

    previous = {}
    if os.path.exists(out_status):
        try:
            with open(out_status, encoding="utf-8") as f:
                previous = json.load(f).get("stations", {})
        except (OSError, ValueError):
            previous = {}

    started = time.time()
    urls = [e["url"] for e in unique]
    results = run_checks(urls, args.workers)
    # Second, slower pass for network-type failures: they are often just a slow server.
    retry = [u for u, (ok, why) in results.items()
             if not ok and why.startswith(("Timeout", "Connection", "Network", "Stream stalled", "No audio"))]
    if retry:
        print(f"Retrying {len(retry)} slow/unreachable streams...")
        global TIMEOUT, DEADLINE
        TIMEOUT, DEADLINE = 20, 30
        for u, res in run_checks(retry, max(5, args.workers // 4)).items():
            if res[0]:
                results[u] = res

    ok_now = sum(1 for ok, _ in results.values() if ok)
    ratio = ok_now / len(unique)
    if ratio < args.min_ok_ratio:
        sys.exit(f"Only {ok_now}/{len(unique)} streams work ({ratio:.0%}): this looks like a network "
                 f"problem on this machine, not the stations. Nothing was written.")

    stations, kept, grace_kept, reasons = {}, [], 0, {}
    for e in unique:
        url = e["url"]
        ok, why = results[url]
        prev = previous.get(url, {})
        rec = {"name": entry_name(e["extinf"])}
        if ok:
            kind, _, note = why.partition(" [SSL: ")
            rec.update(ok=True, type=kind, ok_since=prev.get("ok_since") if prev.get("ok") else today)
            if note:
                rec["ssl_warning"] = note.rstrip("]")  # plays in VLC/apps; browsers may refuse it
            kept.append(e)
        else:
            streak = (prev.get("fail_streak", 0) if not prev.get("ok", False) else 0) + 1
            rec.update(ok=False, reason=why, fail_streak=streak,
                       failing_since=prev.get("failing_since") if not prev.get("ok", True) and prev.get("failing_since") else today)
            reasons[why] = reasons.get(why, 0) + 1
            worked_before = bool(prev.get("ok_since") or prev.get("worked_before"))
            if worked_before:
                rec["worked_before"] = True
            if worked_before and streak < args.grace:
                rec["kept_by_grace"] = True
                kept.append(e)
                grace_kept += 1
        stations[url] = rec

    with open(out_m3u, "w", encoding="utf-8", newline="\n") as f:
        f.write("#EXTM3U\n")
        for e in kept:
            f.write(e["extinf"] + "\n")
            for tag in e.get("tags", []):
                f.write(tag + "\n")
            f.write(e["url"] + "\n")
    with open(out_status, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"source": os.path.basename(args.playlist), "checked": today,
                   "total": len(unique), "working": ok_now, "stations": stations},
                  f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")

    summary = [
        f"### {os.path.basename(args.playlist)}",
        f"- Entries: {len(entries)} ({len(entries) - len(unique)} duplicate URLs removed)",
        f"- Working now: **{ok_now}** / {len(unique)} ({ratio:.0%})",
        f"- Working only with relaxed TLS checks (`ssl_warning`): {sum(1 for r in stations.values() if r.get('ssl_warning'))}",
        f"- Kept despite a failure today (worked recently, grace {args.grace} runs): {grace_kept}",
        f"- In `{os.path.basename(out_m3u)}`: **{len(kept)}**",
        f"- Took {time.time() - started:.0f}s",
        "",
        "| Failure reason | Streams |", "|---|---|",
    ] + [f"| {r} | {n} |" for r, n in sorted(reasons.items(), key=lambda x: -x[1])]
    print("\n".join(summary))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(summary) + "\n\n")


if __name__ == "__main__":
    main()
