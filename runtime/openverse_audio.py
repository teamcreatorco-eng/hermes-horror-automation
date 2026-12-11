"""Openverse (WordPress Openverse Audio API) situational SFX & intense BGM fetcher."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from runtime.tls_bundle import ca_bundle_path
from studio import core as c

OPENVERSE_AUDIO_ENDPOINT = "https://api.openverse.org/v1/audio/"
USER_AGENT = "HermesHorrorAudio/1.0 (+https://github.com/wordpress/openverse)"

_BAD_SFX_RE = re.compile(
    r"\b(?:bach|mozart|beethoven|clavier|sonata|concerto|prelude|symphony|"
    r"podcast|interview|audiobook|lecture|karaoke|acapella|remix\s+vocals|"
    r"spoken\s+word|news\s+report)\b",
    re.I,
)
_LAST_REQ_MONO = 0.0


def _normalized_key(query: str, kind: str) -> str:
    clean = re.sub(r"\s+", " ", (query or "").strip().lower())
    digest = hashlib.sha256(f"{kind}:{clean}".encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-z0-9]+", "_", clean).strip("_")[:36] or "cue"
    return f"{kind}_{slug}_{digest}"


def _score_candidate(item: dict[str, Any], query: str, *, kind: str) -> float:
    """Rank Openverse audio candidates by relevance, duration fit, source quality, and license."""
    title = str(item.get("title") or "")
    tags_raw = item.get("tags") or []
    tags = " ".join(str(t.get("name") if isinstance(t, dict) else t) for t in tags_raw)
    blob = f"{title} {tags}".lower()
    url = str(item.get("url") or "").strip()
    if not url.startswith("http"):
        return -999.0
    if kind in ("spot", "bed") and _BAD_SFX_RE.search(blob):
        return -999.0

    dur_ms = int(item.get("duration") or 0)
    if kind == "spot":
        if dur_ms and (dur_ms < 450 or dur_ms > 24000):
            return -500.0
    elif kind == "bed":
        if dur_ms and (dur_ms < 5000 or dur_ms > 420000):
            return -500.0
    elif kind == "bgm":
        if dur_ms and (dur_ms < 10000 or dur_ms > 480000):
            return -500.0

    src = str(item.get("source") or "").lower()
    if kind in ("spot", "bed") and src == "wikimedia_audio":
        return -200.0

    score = 0.0
    q_tokens = [w for w in re.findall(r"[a-z0-9]{3,}", (query or "").lower())]
    for tok in q_tokens:
        if re.search(rf"\b{re.escape(tok)}\b", title.lower()):
            score += 4.5
        elif re.search(rf"\b{re.escape(tok)}", blob):
            score += 2.0

    lic = str(item.get("license") or "").lower()
    if lic in ("cc0", "pdm"):
        score += 3.0
    elif lic == "by":
        score += 1.0

    if kind in ("spot", "bed") and src == "freesound":
        score += 3.0
    elif kind == "bgm" and src in ("freesound", "jamendo"):
        score += 2.5

    if kind == "spot" and 900 <= dur_ms <= 8500:
        score += 2.5
    elif kind == "bed" and 10000 <= dur_ms <= 120000:
        score += 2.0
    elif kind == "bgm" and 20000 <= dur_ms <= 240000:
        score += 2.0

    if "-hq.mp3" in url.lower():
        score += 0.5
    return score


def search_openverse_audio(
    query: str,
    *,
    kind: str = "spot",
    page_size: int = 10,
    timeout: float = 12.0,
    session: Any = None,
) -> list[dict[str, Any]]:
    """Query Openverse Audio API, preferring CC0/PDM Freesound/Jamendo hits suited to kind."""
    global _LAST_REQ_MONO
    import requests

    clean_q = " ".join((query or "").split()).strip()
    if not clean_q:
        return []

    sess = session or requests.Session()
    verify = ca_bundle_path() or True
    headers = {"User-Agent": USER_AGENT}
    passes = [
        {"q": clean_q, "license": "cc0,pdm", "page_size": page_size},
        {"q": clean_q, "license": "cc0,pdm,by", "page_size": page_size},
    ]
    if kind == "bgm":
        passes = [
            {"q": clean_q, "license": "cc0,pdm,by", "category": "music", "page_size": page_size},
            {"q": clean_q, "license": "cc0,pdm,by", "page_size": page_size},
        ]

    best_candidates: list[tuple[float, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for params in passes:
        wait = 0.28 - (time.monotonic() - _LAST_REQ_MONO)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQ_MONO = time.monotonic()
        try:
            resp = sess.get(OPENVERSE_AUDIO_ENDPOINT, params=params, headers=headers, timeout=timeout, verify=verify)
            if resp.status_code == 429:
                retry_s = min(4.0, float(resp.headers.get("Retry-After") or 1.5))
                time.sleep(retry_s)
                resp = sess.get(OPENVERSE_AUDIO_ENDPOINT, params=params, headers=headers, timeout=timeout, verify=verify)
            if not resp.ok:
                continue
            rows = (resp.json() or {}).get("results") or []
        except Exception:
            continue

        for row in rows:
            oid = str(row.get("id") or row.get("url") or "")
            if not oid or oid in seen_ids:
                continue
            seen_ids.add(oid)
            sc = _score_candidate(row, clean_q, kind=kind)
            if sc > 0:
                best_candidates.append((sc, row))
        if len(best_candidates) >= 2 and params.get("license") == "cc0,pdm":
            break

    best_candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in best_candidates]


def _detect_lead_trim_sec(ff_fn, raw_file: Path) -> float:
    """Return start offset (seconds) of first audible audio transient to skip dead lead-in."""
    try:
        res = ff_fn(["-v", "info", "-i", str(raw_file), "-t", "6", "-af", "silencedetect=noise=-38dB:d=0.10", "-f", "null", "-"])
        m = re.search(r"silence_start:\s*([\d.]+).*?silence_end:\s*([\d.]+)", res.stderr or "", re.S)
        if m and float(m.group(1)) < 0.08:
            lead_end = float(m.group(2))
            if 0.05 <= lead_end <= 3.5:
                return max(0.0, lead_end - 0.02)
    except Exception:
        pass
    return 0.0


def fetch_and_prepare_openverse_asset(
    query: str,
    *,
    kind: str = "spot",
    cache_dir: Path | None = None,
    ff_fn: Any = None,
    timeout: float = 15.0,
    session: Any = None,
) -> dict[str, Any] | None:
    """Search Openverse for query, download top candidate, master 48kHz OGG, and cache locally."""
    import requests
    from studio import editor

    ff = ff_fn or editor.ff
    root_cache = Path(cache_dir or (c.LOCAL / "openverse-cache"))
    root_cache.mkdir(parents=True, exist_ok=True)
    key = _normalized_key(query, kind)
    meta_path = root_cache / f"{key}.json"
    ogg_path = root_cache / f"{key}.ogg"

    if meta_path.is_file() and ogg_path.is_file() and ogg_path.stat().st_size > 1500:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["abs_path"] = str(ogg_path.resolve())
            return meta
        except Exception:
            pass

    hits = search_openverse_audio(query, kind=kind, timeout=timeout, session=session)
    if not hits:
        return None

    sess = session or requests.Session()
    verify = ca_bundle_path() or True
    headers = {"User-Agent": USER_AGENT}
    for hit in hits[:3]:
        dl_url = str(hit.get("url") or "").strip()
        if not dl_url.startswith("http"):
            continue
        ext = Path(urlparse(dl_url).path).suffix.lower()
        if ext not in (".mp3", ".ogg", ".wav", ".flac", ".m4a"):
            ext = ".mp3"
        raw_path = root_cache / f"{key}_raw{ext}"
        try:
            resp = sess.get(dl_url, headers=headers, timeout=timeout, verify=verify)
            if not resp.ok or len(resp.content) < 2000:
                continue
            raw_path.write_bytes(resp.content)
            _, _, raw_dur = c.media(raw_path, "audio")
            if raw_dur < 0.35:
                raw_path.unlink(missing_ok=True)
                continue

            ss = _detect_lead_trim_sec(ff, raw_path) if kind == "spot" else 0.0
            avail = max(0.35, raw_dur - ss)
            if kind == "spot":
                cap = min(5.5, avail)
                fi, fo, target_lufs = 0.015, min(0.45, cap * 0.30), -14.0
            elif kind == "bed":
                cap = min(28.0, avail)
                fi, fo, target_lufs = 0.60, min(0.80, cap * 0.25), -19.0
            else:
                cap = min(40.0, avail)
                fi, fo, target_lufs = 0.80, min(1.20, cap * 0.25), -18.0

            fade_out_st = max(0.05, cap - fo)
            af = (
                f"aresample=48000,aformat=channel_layouts=stereo,"
                f"afade=t=in:st=0:d={fi:.3f},afade=t=out:st={fade_out_st:.3f}:d={fo:.3f},"
                f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=8,aresample=48000"
            )
            ff([
                "-v", "error", "-ss", f"{ss:.3f}", "-t", f"{cap:.3f}", "-i", str(raw_path),
                "-vn", "-af", af, "-ar", "48000", "-ac", "2", "-c:a", "libvorbis", "-q:a", "5", str(ogg_path),
            ])
            raw_path.unlink(missing_ok=True)
            _, _, out_dur = c.media(ogg_path, "audio")
            meta = {
                "id": f"ov_{key}",
                "query": query,
                "kind": kind,
                "title": hit.get("title") or query,
                "creator": hit.get("creator") or "",
                "license": hit.get("license") or "",
                "license_url": hit.get("license_url") or "",
                "source": hit.get("source") or "openverse",
                "source_url": hit.get("foreign_landing_url") or dl_url,
                "duration_seconds": round(out_dur, 3),
                "abs_path": str(ogg_path.resolve()),
            }
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return meta
        except (Exception, subprocess.SubprocessError):
            raw_path.unlink(missing_ok=True)
            ogg_path.unlink(missing_ok=True)
            continue
    return None
