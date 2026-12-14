"""Deterministic speech narration runner for Google AI Studio and ElevenLabs."""
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import struct
import tempfile
import time

from studio import core as c, editor
from runtime import notifications
from runtime import operation_store as store
from runtime.tls_bundle import tls_verify_context
from runtime import ui_selectors as selectors
from runtime.browser_session import default_download_dir, notify_owner_login, open_session, select_page
from runtime.run_lifecycle import require_active
from runtime.settings import credentials
from runtime.ui_actions import click_control, fill_control, find_first
from runtime.vision_fallback import SelectorNotFoundError

_MIN_SPEECH_DURATION_SECONDS = 0.25
DEFAULT_VOICE_DIRECTION = (
    "Calm, suspenseful, deep conversational North Indian Hinglish horror storyteller, "
    "steady crisp natural phrasing, minimal brief breaths with no long pauses"
)
_FULL_BLOCK_MAX_SCENES = 120


def narration_identity(text: str, direction: str, voice_name: str | None) -> str:
    """Compute canonical identity hash matching youtube-automation/narrationIdentity.ts."""
    payload = json.dumps(
        {"text": text.strip(), "direction": direction, "voice": voice_name or None},
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def save_narration_identity(audio_file: Path, identity: str) -> Path:
    sidecar = Path(f"{audio_file}.identity.json")
    store.save(sidecar, {"identity": identity, "audio_sha256": c.digest(audio_file)})
    return sidecar


def verify_narration_identity(audio_file: Path, identity: str) -> bool:
    sidecar = Path(f"{audio_file}.identity.json")
    if not sidecar.exists():
        return False
    saved = c.read(sidecar)
    if saved.get("identity") != identity:
        raise RuntimeError(
            f"Narration content or voice settings changed for {audio_file}. "
            "Retain the old file as backup and regenerate the matching narration."
        )
    if saved.get("audio_sha256") != c.digest(audio_file):
        raise RuntimeError(f"Narration audio changed since generation: {audio_file}.")
    return True


_ONLY_AISTUDIO_VOICE = "Riko"
_DEFAULT_ELEVENLABS_VOICE_ID = "pNInz6obpgDQGcFmaJgB"


def _normalize_requested_voice(voice_name: str | None, provider: str, *, elevenlabs_voice_env: str | None = None) -> str | None:
    cleaned = " ".join(str(voice_name or "").split()).strip()
    if provider == "google-ai-studio":
        if not cleaned or cleaned.casefold() in ("rico", "riko"):
            return _ONLY_AISTUDIO_VOICE
        return cleaned or None
    if provider == "elevenlabs":
        if cleaned.casefold() in ("rico", "riko"):
            cleaned = ""
        env_v = " ".join(str(elevenlabs_voice_env or "").split()).strip()
        return cleaned or env_v or "elevenlabs-default"
    return cleaned or None


def check_voice_lock(voice_lock_file: Path, requested_voice: str | None) -> str | None:
    """Enforce project-wide narrator voice consistency via narrator-voice.json."""
    saved_voice = None
    if voice_lock_file.exists():
        saved_voice = c.read(voice_lock_file).get("voice_name")
    if saved_voice and requested_voice and saved_voice != requested_voice:
        raise RuntimeError(
            "Narrator voice differs from this project's saved voice. "
            "Regenerate all narrator scenes consistently instead of mixing voices."
        )
    return requested_voice or saved_voice


def _normalize_speaker_label(raw: str) -> str:
    cleaned = " ".join((raw or "").replace("arrow_drop_down", " ").split()).strip()
    if " - " in cleaned and cleaned.casefold().startswith("speaker "):
        return cleaned.split(" - ", 1)[1].strip()
    return cleaned


def _read_selected_voice(page) -> str | None:
    for selector in selectors.AI_STUDIO["speaker_button"]:
        loc = page.locator(selector).first
        try:
            if loc.is_visible():
                tag = loc.evaluate("e => e.tagName")
                if str(tag).upper() == "SELECT":
                    text = loc.evaluate("e => e.selectedOptions[0]?.textContent || ''")
                else:
                    text = loc.inner_text() or ""
                normalized = _normalize_speaker_label(text)
                if normalized:
                    return normalized
        except Exception:
            continue
    return None


def _open_aistudio_composer(page, *, timeout_ms: int = 600000) -> None:
    """Open Create new dialog when AI Studio lands on the /generate-speech hub page."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    text_sel = ", ".join(selectors.AI_STUDIO["text_input"])
    hub_sel = ", ".join(selectors.AI_STUDIO["create_dialog"])
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    notified = False
    started = time.monotonic()
    while time.monotonic() < deadline:
        if page.locator(text_sel).first.is_visible():
            return
        hub_card = page.locator(hub_sel).first
        try:
            if hub_card.is_visible():
                hub_card.click(timeout=10000)
                page.wait_for_timeout(400)
                if page.locator(text_sel).first.is_visible():
                    return
                continue
        except Exception:
            pass
        if not notified and (time.monotonic() - started) >= 3.0:
            notified = True
            notify_owner_login(
                "Google AI Studio needs sign-in in the open automation Chrome window (.local/chrome-profile). Waiting for login..."
            )
        page.wait_for_timeout(400)
    raise SelectorNotFoundError(f"AI Studio speech composer did not appear at {page.url}")


def _select_aistudio_voice(page, chosen_voice: str | None) -> str | None:
    if not chosen_voice:
        return _read_selected_voice(page)
    current = _read_selected_voice(page)
    if current and chosen_voice.casefold() in current.casefold():
        return chosen_voice
    click_control(page, "Speaker settings", selectors.AI_STUDIO["speaker_button"], timeout_ms=15000)
    search_sel = ", ".join(selectors.AI_STUDIO["voice_search"])
    search_deadline = time.monotonic() + 3.0
    while time.monotonic() < search_deadline:
        search_box = page.locator(search_sel).first
        if search_box.is_visible():
            try:
                search_box.click(timeout=2000)
                search_box.fill("")
                search_box.type(chosen_voice, delay=35)
            except Exception:
                search_box.fill(chosen_voice)
            break
        page.wait_for_timeout(150)

    matched = None
    match_deadline = time.monotonic() + 8.0
    exact_aria_sel = f"button[aria-label='{chosen_voice}' i]"
    opt_sel = ", ".join(selectors.AI_STUDIO["voice_options"])
    while time.monotonic() < match_deadline and matched is None:
        # Prefer exact aria-label match first (avoids Favorite/Remix/Play buttons in Speaker settings).
        exact_aria = page.locator(exact_aria_sel).first
        try:
            if exact_aria.count() > 0 and exact_aria.is_visible():
                matched = exact_aria
                break
        except Exception:
            pass
        options = page.locator(opt_sel)
        for idx in range(options.count()):
            opt = options.nth(idx)
            try:
                if not opt.is_visible():
                    continue
                aria = (opt.get_attribute("aria-label") or "").strip()
                if aria.casefold().startswith(("favorite ", "remix ", "play ", "close")):
                    continue
                if chosen_voice.casefold() in (opt.inner_text() or "").casefold() or chosen_voice.casefold() == aria.casefold():
                    matched = opt
                    break
            except Exception:
                continue
        if matched is None:
            page.wait_for_timeout(200)
    if matched is None:
        raise RuntimeError(f"Requested AI Studio voice '{chosen_voice}' was not found in Speaker settings.")
    matched.click(timeout=10000)
    close_btn = page.locator(", ".join(selectors.AI_STUDIO["voice_panel_close"])).first
    try:
        if close_btn.is_visible():
            close_btn.click(timeout=3000)
    except Exception:
        pass
    return chosen_voice


def _wait_for_ready_input(page, candidates: list[str], label: str, *, timeout_ms: int = 600000):
    """Wait for the speech composer input; alert the bound owner on Telegram if sign-in is needed."""
    probe_ms = min(3000, timeout_ms)
    try:
        return find_first(page, candidates, timeout_ms=probe_ms)
    except SelectorNotFoundError:
        notify_owner_login(f"{label} needs sign-in in the open automation Chrome window (.local/chrome-profile). Waiting for login...")
        return find_first(page, candidates, timeout_ms=max(1000, timeout_ms - probe_ms))


def _apply_aistudio_style(page, direction: str) -> None:
    """Fill style instructions either inline or via the Style overlay menu."""
    if not direction:
        return
    style_sel = ", ".join(selectors.AI_STUDIO["style_input"])
    style_box = page.locator(style_sel).first
    opened_menu = False
    try:
        if not style_box.is_visible():
            trig = page.locator(", ".join(selectors.AI_STUDIO["style_trigger"])).first
            if trig.is_visible():
                trig.click(timeout=5000)
                opened_menu = True
                page.wait_for_timeout(200)
                style_box = page.locator(style_sel).first
        if style_box.is_visible():
            style_box.fill(direction)
            if opened_menu:
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
    except Exception:
        pass


def _audio_sources(page) -> list[str]:
    """Return playable non-placeholder audio sources, skipping Angular src='null' placeholders."""
    return page.locator("audio").evaluate_all(
        """els => els.map(el => {
            const raw = (el.getAttribute('src') || '').trim();
            if (!raw || raw === 'null' || raw === 'undefined') return '';
            const src = el.currentSrc || raw;
            if (!src || /\\/(?:null|undefined)(?:[?#].*)?$/i.test(src)) return '';
            return src;
        }).filter(Boolean)"""
    )


def _aistudio_fatal_error(page) -> str | None:
    """Detect immediate AI Studio permission/API-key errors instead of hanging for full timeout."""
    try:
        alerts = page.evaluate(
            """() => [...document.querySelectorAll('[role="alert"], .v4-toast-error, mat-error, .mat-mdc-snack-bar-label')]
                .map(el => (el.innerText || '').trim())
                .filter(Boolean)"""
        )
    except Exception:
        return None
    for msg in alerts or []:
        lowered = msg.casefold()
        if any(token in lowered for token in ("403", "401", "permission denied", "unauthorized", "paid api key")):
            return msg.replace("\n", " ")
    return None


def _wav_duration_seconds(raw: bytes) -> float | None:
    """Return PCM duration for chunked RIFF WAVE payloads, or None for unchunked mock headers."""
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise RuntimeError("AI Studio did not return a valid RIFF WAVE file. Refusing to save invalid narration.")
    byte_rate = 0
    sample_rate = 0
    block_align = 0
    data_size: int | None = None
    pos = 12
    while pos + 8 <= len(raw):
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack("<I", raw[pos + 4 : pos + 8])[0]
        payload_start = pos + 8
        payload_end = min(len(raw), payload_start + chunk_size)
        if chunk_id == b"fmt " and payload_end - payload_start >= 14:
            _ch, sample_rate, byte_rate, block_align = struct.unpack(
                "<HIIH", raw[payload_start + 2 : payload_start + 14]
            )
        elif chunk_id == b"fmt " and payload_end - payload_start >= 12:
            byte_rate = struct.unpack("<I", raw[payload_start + 8 : payload_start + 12])[0]
        elif chunk_id == b"data":
            data_size = payload_end - payload_start
        next_pos = payload_start + chunk_size + (chunk_size & 1)
        if next_pos <= pos:
            break
        pos = next_pos
    effective_rate = (sample_rate * block_align) if (sample_rate > 0 and block_align > 0) else byte_rate
    if effective_rate > 0 and data_size is not None:
        return data_size / float(effective_rate)
    return None


def _aistudio_is_generating(page) -> bool:
    for sel in ("button:has-text('Stop')", "button[aria-label*='Stop' i]", "button:has-text('Cancel')"):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def _download_aistudio_wav(page) -> bytes | None:
    """Download the full WAV via AI Studio's Download button when <audio src> stays a tiny stream chunk."""
    for selector in selectors.AI_STUDIO["download_button"]:
        loc = page.locator(selector).first
        try:
            if loc.count() <= 0 or not loc.is_visible() or not loc.is_enabled():
                continue
            if str(loc.get_attribute("aria-disabled") or "").lower() == "true":
                continue
            with tempfile.TemporaryDirectory() as tmp_dir:
                with page.expect_download(timeout=15000) as dl_info:
                    loc.click(timeout=5000)
                dl_path = Path(tmp_dir) / (dl_info.value.suggested_filename or "aistudio.wav")
                dl_info.value.save_as(str(dl_path))
                raw = dl_path.read_bytes()
        except Exception:
            return None
        wav_dur = _wav_duration_seconds(raw)
        if wav_dur is None or wav_dur >= _MIN_SPEECH_DURATION_SECONDS:
            return raw
        return None
    return None


def _fetch_audio_bytes(page, audio_src: str) -> bytes:
    encoded = page.evaluate(
        """async (source) => {
            const response = await fetch(source);
            if (!response.ok) throw new Error('Generated audio download failed.');
            const blob = await response.blob();
            return new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(String(reader.result).split(',')[1]);
                reader.onerror = reject;
                reader.readAsDataURL(blob);
            });
        }""",
        audio_src,
    )
    raw = base64.b64decode(encoded)
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise RuntimeError("AI Studio did not return a valid RIFF WAVE file. Refusing to save invalid narration.")
    return raw


def _dismiss_aistudio_modals(page) -> None:
    """Close benign Google AI Studio consent, API-key hint, or workspace banners if visible."""
    for sel in (
        "button:has-text('Got it')",
        "button:has-text('Agree')",
        "button:has-text('Accept')",
        "button:has-text('Dismiss')",
        "button[aria-label='Close']",
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=2000)
                page.wait_for_timeout(150)
        except Exception:
            continue


def _format_aistudio_permission_error(fatal: str, has_el_api_key: bool) -> str:
    extra = (
        " ELEVENLABS_API_KEY is configured in .env — you can switch to ElevenLabs API (--provider elevenlabs) immediately."
        if has_el_api_key
        else " Add ELEVENLABS_API_KEY in .env to enable fast ElevenLabs API voiceover, or sign in with an unrestricted personal Gmail on aistudio.google.com in .local/chrome-profile."
    )
    return (
        f"Google AI Studio rejected automated generation ({fatal}). "
        "This usually means the signed-in Google account in .local/chrome-profile lacks permission/terms/project access on aistudio.google.com/generate-speech."
        + extra
        + " Or open https://aistudio.google.com/generate-speech in your normal Chrome window with your locked voice (e.g. Riko), "
        "paste each line manually, save the WAVs as narration/narration-0001.wav.., then rerun studio.py tts."
    )


def _wait_for_settled_aistudio_audio(
    page,
    baseline: list[str],
    *,
    timeout_ms: int,
    poll_ms: int,
) -> bytes | None:
    """Wait until AI Studio finishes generating and settles beyond any tiny streaming preview chunk."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    short_seen_at: float | None = None
    dl_checked_at = 0.0
    dl_attempts = 0
    dl_cooldown_s = 5.0 if timeout_ms >= 5000 else 1.5
    saw_generating = False
    saw_audio_reset = False
    stable_src: str | None = None
    stable_raw: bytes | None = None
    settle_for_download_s = min(1.2, max(0.25, (timeout_ms / 1000.0) * 0.25))
    while time.monotonic() < deadline:
        fatal = _aistudio_fatal_error(page)
        if fatal:
            has_el = bool((credentials().get("ELEVENLABS_API_KEY") or "").strip())
            raise RuntimeError(_format_aistudio_permission_error(fatal, has_el))
        if _aistudio_is_generating(page):
            saw_generating = True
            stable_src = None
            stable_raw = None
            short_seen_at = None
            page.wait_for_timeout(poll_ms)
            continue
        sources = _audio_sources(page)
        if baseline and not any(src in sources for src in baseline):
            saw_audio_reset = True
        fresh = list(dict.fromkeys(s for s in sources if s not in baseline))
        if len(fresh) > 1:
            raise RuntimeError("AI Studio exposed multiple new audio results; identify matching narration before saving.")
        if len(fresh) == 1:
            src = fresh[0]
            raw = _fetch_audio_bytes(page, src)
            wav_dur = _wav_duration_seconds(raw)
            if wav_dur is None:
                return raw
            if wav_dur < _MIN_SPEECH_DURATION_SECONDS:
                stable_src = None
                stable_raw = None
                now = time.monotonic()
                if short_seen_at is None:
                    short_seen_at = now
                if dl_attempts < 3 and now - short_seen_at >= settle_for_download_s and now - dl_checked_at >= dl_cooldown_s:
                    dl_checked_at = now
                    dl_attempts += 1
                    dl_raw = _download_aistudio_wav(page)
                    if dl_raw is not None:
                        return dl_raw
                if now - short_seen_at >= min(18.0, max(2.0, timeout_ms / 1000.0)):
                    return None
                page.wait_for_timeout(poll_ms)
                continue
            if stable_src == src and stable_raw is not None and len(stable_raw) == len(raw):
                return raw
            stable_src = src
            stable_raw = raw
        elif saw_generating or saw_audio_reset:
            now = time.monotonic()
            if short_seen_at is None:
                short_seen_at = now
            if dl_attempts < 3 and now - short_seen_at >= settle_for_download_s and now - dl_checked_at >= dl_cooldown_s:
                dl_checked_at = now
                dl_attempts += 1
                dl_raw = _download_aistudio_wav(page)
                if dl_raw is not None:
                    return dl_raw
        page.wait_for_timeout(poll_ms)
    return stable_raw


def _wait_for_run_ready(run_btn, page, *, timeout_ms: int = 8000) -> None:
    """Wait until AI Studio's Angular Run button clears both disabled and aria-disabled=true."""
    deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        try:
            aria_dis = str(run_btn.get_attribute("aria-disabled") or "").strip().lower()
            if run_btn.is_enabled() and aria_dis != "true":
                return
        except Exception:
            return
        page.wait_for_timeout(120)


def _trigger_aistudio_run(page, text_box, run_btn, baseline: list[str], *, confirm_start: bool) -> None:
    """Click Run reliably and fall back once to AI Studio's Ctrl/Cmd+Enter shortcut if Angular ignored the click."""
    _wait_for_run_ready(run_btn, page)
    run_btn.click(timeout=10000)
    if not confirm_start:
        return
    start_deadline = time.monotonic() + 3.5
    while time.monotonic() < start_deadline:
        if _aistudio_is_generating(page) or _audio_sources(page) != baseline:
            return
        page.wait_for_timeout(200)
    try:
        text_box.click(timeout=3000)
        page.keyboard.press("ControlOrMeta+Enter")
    except Exception:
        pass


def generate_narration(
    page,
    text: str,
    direction: str,
    target: Path | str,
    *,
    attempt_timeout_ms: int = 180000,
    handoff_timeout_ms: int = 600000,
    poll_ms: int = 500,
) -> Path:
    """Generate AI Studio narration: Style + Text, reliable Run trigger, reload self-heal on transient permission error, RIFF WAVE check."""
    target_path = Path(target)
    reloaded_on_fatal = False
    while True:
        _open_aistudio_composer(page, timeout_ms=600000)
        _dismiss_aistudio_modals(page)
        text_box = _wait_for_ready_input(page, selectors.AI_STUDIO["text_input"], "Google AI Studio", timeout_ms=600000)

        # Keep style instructions separate from spoken words.
        _apply_aistudio_style(page, direction)
        text_box.fill(text)

        run_btn = find_first(page, selectors.AI_STUDIO["run_button"], timeout_ms=15000)
        raw: bytes | None = None
        confirm_start = attempt_timeout_ms >= 15000
        try:
            for _ in range(2):
                baseline = _audio_sources(page)
                _trigger_aistudio_run(page, text_box, run_btn, baseline, confirm_start=confirm_start)
                raw = _wait_for_settled_aistudio_audio(page, baseline, timeout_ms=attempt_timeout_ms, poll_ms=poll_ms)
                if raw is not None:
                    break
            break
        except RuntimeError as exc:
            cur_url = str(getattr(page, "url", "") or "")
            if (
                not reloaded_on_fatal
                and cur_url.startswith("http")
                and "rejected automated generation" in str(exc)
            ):
                reloaded_on_fatal = True
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(800)
                continue
            raise

    if raw is None:
        handoff_msg = "Hey, when I open Google AI Studio, just click on the Run button so I can proceed."
        print(handoff_msg, flush=True)
        notify_owner_login(handoff_msg)
        baseline = _audio_sources(page)
        raw = _wait_for_settled_aistudio_audio(page, baseline, timeout_ms=handoff_timeout_ms, poll_ms=poll_ms)
        if raw is None:
            raise RuntimeError(
                "AI Studio did not produce audio after two attempts and the user handoff. "
                "Completed narration files are retained for resume."
            )

    wav_dur = _wav_duration_seconds(raw)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp.write_bytes(raw)
    if wav_dur is not None:
        _, _, decoded_dur = c.media(tmp, "audio")
        if decoded_dur < _MIN_SPEECH_DURATION_SECONDS:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"AI Studio returned truncated audio ({decoded_dur:.2f}s) instead of complete speech. Refusing to save."
            )
    tmp.replace(target_path)
    return target_path


def _resolve_elevenlabs_voice_id(client, api_key: str, requested_voice: str | None) -> str:
    """Resolve an explicit ElevenLabs voice ID/name or pick an available account voice."""
    clean = " ".join(str(requested_voice or "").split()).strip()
    if clean and re.fullmatch(r"[A-Za-z0-9]{15,36}", clean):
        return clean
    try:
        resp = client.get(
            "https://api.elevenlabs.io/v1/voices",
            headers={"xi-api-key": api_key, "Accept": "application/json"},
        )
        if resp.is_success:
            voices = (resp.json() or {}).get("voices") or []
            if clean and clean.casefold() not in ("elevenlabs-default", "riko", "rico"):
                for v in voices:
                    vname = str(v.get("name") or "").strip()
                    vid = str(v.get("voice_id") or "").strip()
                    if vid and (vname.casefold() == clean.casefold() or clean.casefold() in vname.casefold()):
                        return vid
            if voices:
                first_vid = str(voices[0].get("voice_id") or "").strip()
                if first_vid:
                    return first_vid
    except Exception:
        pass
    return _DEFAULT_ELEVENLABS_VOICE_ID


def _generate_elevenlabs_api(
    text: str,
    target_path: Path | str,
    *,
    api_key: str,
    voice_id: str | None = None,
    model_id: str = "eleven_multilingual_v2",
) -> Path:
    """Synthesize speech directly via ElevenLabs REST API using ELEVENLABS_API_KEY without opening Chrome."""
    import httpx

    clean_key = str(api_key or "").strip()
    c.need(clean_key, "ELEVENLABS_API_KEY is missing in .env")
    out = Path(target_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(verify=tls_verify_context(), timeout=httpx.Timeout(90.0, connect=15.0)) as client:
        resolved_vid = _resolve_elevenlabs_voice_id(client, clean_key, voice_id)
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{resolved_vid}"
        payload = {
            "text": text,
            "model_id": model_id,
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.78},
        }
        headers = {
            "xi-api-key": clean_key,
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
        }
        response = None
        for attempt in range(3):
            try:
                response = client.post(url, json=payload, headers=headers)
            except httpx.TransportError as exc:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"ElevenLabs API network error ({type(exc).__name__}); credentials withheld.") from None
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        if response is None or not response.is_success:
            status = getattr(response, "status_code", "unknown")
            if status in (401, 403):
                raise RuntimeError(
                    f"ElevenLabs API rejected ELEVENLABS_API_KEY (HTTP {status}). Verify ELEVENLABS_API_KEY and credits in .env; credentials withheld."
                )
            raise RuntimeError(f"ElevenLabs API synthesis failed (HTTP {status}). Credentials withheld.")
        audio_bytes = response.content
    if len(audio_bytes) < 128:
        raise RuntimeError("ElevenLabs API returned an empty audio payload.")
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_bytes(audio_bytes)
    try:
        _, _, decoded_dur = c.media(tmp, "audio")
        if decoded_dur < _MIN_SPEECH_DURATION_SECONDS:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(
                f"ElevenLabs API returned truncated audio ({decoded_dur:.2f}s) instead of complete speech."
            )
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(out)
    return out


def _dismiss_elevenlabs_overlays(page) -> None:
    """Close cookie banners, upgrade modals, and tooltips on ElevenLabs web SPA."""
    for group in (selectors.ELEVENLABS["cookie_reject"], selectors.ELEVENLABS.get("modal_close") or []):
        for sel in group:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=2500)
                    page.wait_for_timeout(150)
            except Exception:
                continue
    try:
        if page.locator("[role='dialog']").count() > 0 and page.locator("[role='dialog']").first.is_visible():
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
    except Exception:
        pass


def _generate_elevenlabs(page, text: str, target_path: Path) -> Path:
    """Generate and download narration MP3 via signed-in ElevenLabs web UI with modal & route resilience."""
    target_url = selectors.ELEVENLABS_URL
    page.goto(target_url, wait_until="domcontentloaded")
    page.wait_for_timeout(400)
    _dismiss_elevenlabs_overlays(page)
    cur_url = str(getattr(page, "url", "") or "").lower()
    if "text-to-speech" not in cur_url and "speech-synthesis" not in cur_url:
        tts_nav = page.locator(", ".join(selectors.ELEVENLABS["tts_nav"])).first
        try:
            if tts_nav.count() > 0 and tts_nav.is_visible():
                tts_nav.click(timeout=5000)
                page.wait_for_timeout(400)
        except Exception:
            pass
    _dismiss_elevenlabs_overlays(page)
    _wait_for_ready_input(page, selectors.ELEVENLABS["text_input"], "ElevenLabs", timeout_ms=600000)
    last_fill_err = None
    for _ in range(3):
        try:
            _dismiss_elevenlabs_overlays(page)
            fill_control(page, "ElevenLabs Main textarea", selectors.ELEVENLABS["text_input"], text, timeout_ms=20000)
            last_fill_err = None
            break
        except Exception as exc:
            last_fill_err = exc
            page.wait_for_timeout(350)
    if last_fill_err is not None:
        raise last_fill_err
    _dismiss_elevenlabs_overlays(page)
    click_control(page, "Generate speech", selectors.ELEVENLABS["generate"], timeout_ms=15000)
    dl_btn = find_first(page, selectors.ELEVENLABS["download_button"], timeout_ms=120000)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with page.expect_download(timeout=120000) as dl_info:
        _dismiss_elevenlabs_overlays(page)
        try:
            dl_btn.click(timeout=10000)
        except Exception:
            dl_btn.click(timeout=10000, force=True)
    dl_info.value.save_as(str(target_path))
    c.media(target_path, "audio")
    return target_path


def _archive_stale_narration(audio_file: Path) -> Path | None:
    """Move an outdated or oversized narration file and its sidecar into narration/_backups."""
    if not audio_file.exists():
        return None
    backup_dir = audio_file.parent / "_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    short_hash = c.digest(audio_file)[:8]
    dest = backup_dir / f"{audio_file.stem}-{ts}-{short_hash}{audio_file.suffix}"
    counter = 1
    while dest.exists():
        dest = backup_dir / f"{audio_file.stem}-{ts}-{short_hash}-{counter}{audio_file.suffix}"
        counter += 1
    shutil.move(str(audio_file), str(dest))
    sidecar = Path(f"{audio_file}.identity.json")
    if sidecar.exists():
        shutil.move(str(sidecar), str(backup_dir / f"{dest.name}.identity.json"))
    return dest


def _speech_exceeds_video_budget(
    audio_file: Path, project_path: Path, state: dict, scene_num: int
) -> tuple[str | None, float]:
    """Return (error_message, video_duration) if a real selected clip exists and speech exceeds its 1.0x natural velocity budget."""
    sel = (state.get("selections") or {}).get(str(scene_num))
    if not isinstance(sel, dict) or not (sel.get("file") or sel.get("path")):
        return None, 0.0
    try:
        sel_path = c.checked_file(project_path, sel)
    except Exception:
        return None, 0.0
    if not sel_path.is_file() or not audio_file.is_file():
        return None, 0.0
    try:
        _, _, vdur = c.media(sel_path, "video")
    except Exception:
        return None, 0.0
    if vdur <= 0:
        return None, 0.0
    with tempfile.TemporaryDirectory() as tmp:
        try:
            editor.clean_speech(audio_file, Path(tmp) / "fit.wav", vdur, trim_to_speech=True)
            return None, vdur
        except ValueError as exc:
            msg = str(exc)
            if ("requires" in msg and "speed" in msg) or "no usable speech" in msg or "effectively silent" in msg:
                return msg, vdur
            return None, vdur


def _compact_excess_pauses(audio_file: Path, clip_budget: float) -> bool:
    """Trim only outer leading/trailing dead air as one unbroken span — never make internal voiceover cuts."""
    if clip_budget <= 0 or not audio_file.is_file():
        return False

    try:
        dur, gaps = _detect_silence_gaps(audio_file, noise_db=-40, min_silence=0.12)
    except Exception:
        return False
    if not gaps or dur <= _MIN_SPEECH_DURATION_SECONDS:
        return False
    head_cut = max(0.0, gaps[0][1] - 0.02) if gaps[0][0] <= 0.02 else 0.0
    tail_cut = min(dur, gaps[-1][0] + 0.02) if gaps[-1][1] >= dur - 0.02 else dur
    active = tail_cut - head_cut
    if active < _MIN_SPEECH_DURATION_SECONDS or active >= dur - 0.04:
        return False
    tmp = audio_file.with_suffix(".compact.wav")
    try:
        editor.ff([
            "-v", "error", "-i", str(audio_file),
            "-af", f"atrim=start={head_cut:.4f}:end={tail_cut:.4f},asetpts=PTS-STARTPTS",
            "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(tmp),
        ])
        _, _, new_dur = c.media(tmp, "audio")
        if new_dur >= _MIN_SPEECH_DURATION_SECONDS and new_dur < dur - 0.04:
            tmp.replace(audio_file)
            return True
    except Exception:
        pass
    finally:
        tmp.unlink(missing_ok=True)
    return False


def _maybe_auto_retime_scene(
    project_path: Path,
    plan: dict,
    state: dict,
    scene_num: int,
    vdur: float,
    *,
    target_max_words: int,
) -> tuple[dict, dict, str] | None:
    """Condense an overlong non-supplied narrator/offscreen line in place preserving verified Flow/Vibes assets."""
    if plan.get("script_source") == "supplied":
        return None
    line, scene = c.line_for(plan, scene_num)
    if scene.get("audio_mode") not in ("narration", "offscreen"):
        return None
    old_txt = " ".join(str(line.get("text") or "").split())
    old_words = len(old_txt.split())
    if old_words <= target_max_words:
        return None

    from runtime import chatgpt_prompts as cp

    condensed = cp.condense_hindi_line(old_txt, max_words=target_max_words, allow_llm=True)
    new_words = len(condensed.split())
    min_floor = 2 if vdur <= 2.8 else 3
    if not condensed or new_words >= old_words or new_words < min_floor:
        return None
    c.retime_scene_text(project_path, plan, state, scene_num, condensed)
    _, fresh_plan, fresh_state = c.project(project_path)
    print(
        f"Scene {scene_num}: auto-trimmed narration from {old_words} to {new_words} words for {vdur:.2f}s clip at 1.0x speed.",
        flush=True,
    )
    return fresh_plan, fresh_state, condensed


def _generate_aistudio_with_pace_fit(
    page,
    text: str,
    voice_direction: str,
    out_wav: Path,
    project_path: Path,
    state: dict,
    scene_num: int,
    *,
    auto_retime_fn=None,
) -> Path:
    """Generate AI Studio WAV, compact dead pauses, retry brisker, and trim overlong scratch lines cleanly if needed."""
    vdur_hint = _clip_budget_seconds(project_path, state, scene_num)
    initial_direction = voice_direction
    if voice_direction == DEFAULT_VOICE_DIRECTION and vdur_hint >= 3.5:
        comfort_sec = max(2.0, vdur_hint - 0.65)
        initial_direction = f"{voice_direction}, finishing comfortably inside {comfort_sec:.1f} seconds"
    generate_narration(page, text, initial_direction, out_wav)
    fit_err, vdur = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if not fit_err:
        return out_wav
    if _compact_excess_pauses(out_wav, vdur):
        fit_comp, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
        if not fit_comp:
            return out_wav

    _archive_stale_narration(out_wav)
    target_hint = f" fitting well under {max(2.5, vdur - 0.35):.1f} seconds" if vdur > 0 else ""
    brisk_direction = (
        f"{voice_direction}; rapid crisp one-breath delivery{target_hint}, zero pauses"
    )
    generate_narration(page, text, brisk_direction, out_wav)
    fit_err2, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if not fit_err2:
        return out_wav
    if _compact_excess_pauses(out_wav, vdur):
        fit_comp2, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
        if not fit_comp2:
            return out_wav

    active_text = text
    if auto_retime_fn is not None and len(active_text.split()) > 8:
        tight_words = max(6, min(9, int(round(vdur * 1.75)))) if vdur > 0 else 8
        retimed = auto_retime_fn(vdur, tight_words)
        if retimed and len(retimed.split()) < len(active_text.split()):
            active_text = retimed

    _archive_stale_narration(out_wav)
    fast_target = max(1.8, vdur * 0.85) if vdur > 0 else 4.0
    fast_direction = (
        f"Calm, focused North Indian Hinglish horror storyteller, steady connected delivery fitting cleanly inside {fast_target:.1f} seconds with minimal pauses"
    )
    generate_narration(page, active_text, fast_direction, out_wav)
    fit_err3, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if fit_err3 and _compact_excess_pauses(out_wav, vdur):
        fit_err3, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    min_rescue_words = 2 if (vdur > 0 and vdur <= 2.8) else 3
    if fit_err3 and auto_retime_fn is not None and len(active_text.split()) > min_rescue_words:
        base_ultra = max(min_rescue_words, min(6, int(round(vdur * 1.15)))) if vdur > 0 else 5
        ultra_tight = max(min_rescue_words, min(base_ultra, len(active_text.split()) - 2))
        retimed4 = auto_retime_fn(vdur, ultra_tight)
        if retimed4 and len(retimed4.split()) < len(active_text.split()):
            active_text = retimed4
            _archive_stale_narration(out_wav)
            generate_narration(page, active_text, fast_direction, out_wav)
            fit_err3, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
            if fit_err3 and _compact_excess_pauses(out_wav, vdur):
                fit_err3, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if fit_err3:
        clip_lbl = f"{vdur:.2f}s" if vdur > 0 else "target"
        print(
            f"Scene {scene_num}: keeping unbroken 1.0x narration (spoken span exceeds {clip_lbl} clip); editor will fit video cleanly around audio.",
            flush=True,
        )
    return out_wav


def _detect_silence_gaps(audio_file: Path, *, noise_db: int = -38, min_silence: float = 0.12) -> tuple[float, list[tuple[float, float]]]:
    """Return (duration_seconds, [(silence_start, silence_end), ...]) via FFmpeg silencedetect."""
    _, _, duration = c.media(audio_file, "audio")
    scan = editor.ff([
        "-i", str(audio_file),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence:.2f}",
        "-f", "null", "-",
    ]).stderr
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", scan)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", scan)]
    gaps: list[tuple[float, float]] = []
    for idx, st in enumerate(starts):
        en = ends[idx] if idx < len(ends) else duration
        if en > st:
            gaps.append((st, min(duration, en)))
    return duration, gaps


def _text_speech_weight(text: str) -> int:
    """Estimate relative Hindi/Hinglish spoken weight from non-space character count."""
    cleaned = re.sub(r"[\s।,.!?\"'\-–—]+", "", text or "")
    return max(2, len(cleaned))


def _choose_cut_points(
    total_dur: float,
    weights: list[int],
    silence_gaps: list[tuple[float, float]],
    budgets: list[float] | None = None,
) -> list[float]:
    """Pick optimal strictly increasing scene boundary cuts snapping to acoustic silence gaps via DP."""
    k = len(weights)
    if k <= 1:
        return [0.0, total_dur]

    speech_start = 0.0
    speech_end = total_dur
    if silence_gaps and silence_gaps[0][0] < 0.06:
        speech_start = min(max(0.0, silence_gaps[0][1] - 0.04), total_dur * 0.25)
    if silence_gaps and silence_gaps[-1][1] >= total_dur - 0.06:
        speech_end = max(min(total_dur, silence_gaps[-1][0] + 0.04), speech_start + 0.3 * k)
    span = max(0.3 * k, speech_end - speech_start)

    total_w = max(1, sum(weights))
    cum = 0
    ideal: list[float] = []
    for w in weights[:-1]:
        cum += w
        ideal.append(speech_start + (cum / float(total_w)) * span)

    pauses: list[tuple[float, float]] = []
    for st, en in silence_gaps:
        mid = 0.5 * (st + en)
        if speech_start + 0.15 < mid < speech_end - 0.15:
            pauses.append((mid, en - st))

    # Build candidate cut positions for each interior boundary i in 0..k-2.
    min_seg = min(0.40, span / (2.5 * k))
    cands_per_cut: list[list[tuple[float, float]]] = []
    for t_ideal in ideal:
        row: list[tuple[float, float]] = []
        for mid, width in pauses:
            if abs(mid - t_ideal) <= max(3.5, span * 0.35):
                # Reward genuine longer inter-line pauses quadratically over brief intra-sentence comma dips.
                bonus = min(20.0, (max(0.0, width) ** 2) * 20.0)
                row.append((mid, -bonus))
        row.append((t_ideal, 4.0))  # proportional fallback if no silence gap occurred nearby
        row.sort(key=lambda item: item[0])
        cands_per_cut.append(row)

    # Dynamic programming over interior boundaries i = 0..k-2.
    dp: list[dict[int, tuple[float, int | None]]] = []
    first_layer: dict[int, tuple[float, int | None]] = {}
    for c_idx, (t_cut, base_pen) in enumerate(cands_per_cut[0]):
        seg = t_cut
        if seg < min_seg:
            continue
        cost = ((t_cut - ideal[0]) ** 2) + base_pen
        if budgets and budgets[0] > 0 and seg > budgets[0] * 0.96:
            cost += ((seg - budgets[0] * 0.96) ** 2) * 8.0
        first_layer[c_idx] = (cost, None)
    if not first_layer:
        first_layer[len(cands_per_cut[0]) - 1] = (10.0, None)
    dp.append(first_layer)

    for i in range(1, k - 1):
        layer: dict[int, tuple[float, int | None]] = {}
        prev_layer = dp[-1]
        for c_idx, (t_cut, base_pen) in enumerate(cands_per_cut[i]):
            best_cost: float | None = None
            best_prev: int | None = None
            for p_idx, (p_cost, _) in prev_layer.items():
                p_t = cands_per_cut[i - 1][p_idx][0]
                seg = t_cut - p_t
                if seg < min_seg:
                    continue
                step = p_cost + ((t_cut - ideal[i]) ** 2) + base_pen
                if budgets and budgets[i] > 0 and seg > budgets[i] * 0.96:
                    step += ((seg - budgets[i] * 0.96) ** 2) * 8.0
                if best_cost is None or step < best_cost:
                    best_cost = step
                    best_prev = p_idx
            if best_cost is not None:
                layer[c_idx] = (best_cost, best_prev)
        if not layer:
            # Relaxed monotonic fallback if all candidates collided.
            p_idx = min(prev_layer, key=lambda idx: prev_layer[idx][0])
            t_fb = max(cands_per_cut[i][-1][0], cands_per_cut[i - 1][p_idx][0] + min_seg)
            cands_per_cut[i].append((min(total_dur - 0.1 * (k - i), t_fb), 8.0))
            layer[len(cands_per_cut[i]) - 1] = (prev_layer[p_idx][0] + 10.0, p_idx)
        dp.append(layer)

    # Pick ending transition to total_dur minimizing last-segment overflow.
    best_last_cost: float | None = None
    best_idx: int | None = None
    for c_idx, (cost, _) in dp[-1].items():
        seg = total_dur - cands_per_cut[-1][c_idx][0]
        if seg < min_seg * 0.5:
            continue
        total_cost = cost
        if budgets and budgets[-1] > 0 and seg > budgets[-1] * 0.96:
            total_cost += ((seg - budgets[-1] * 0.96) ** 2) * 8.0
        if best_last_cost is None or total_cost < best_last_cost:
            best_last_cost = total_cost
            best_idx = c_idx
    if best_idx is None:
        best_idx = min(dp[-1], key=lambda idx: dp[-1][idx][0])

    chosen_mids: list[float] = []
    cur_idx: int | None = best_idx
    for i in range(k - 2, -1, -1):
        assert cur_idx is not None
        chosen_mids.append(cands_per_cut[i][cur_idx][0])
        cur_idx = dp[i][cur_idx][1]
    chosen_mids.reverse()
    return [0.0, *chosen_mids, total_dur]


def split_block_wav_to_scenes(
    block_wav: Path,
    block_rows: list[tuple[dict, dict]],
    out_files: list[Path],
    clip_budgets: list[float] | None = None,
) -> list[Path]:
    """Split one cohesive multi-line AI Studio WAV cleanly at silence pauses into per-scene WAVs."""
    total_dur, gaps = _detect_silence_gaps(block_wav)
    weights = [_text_speech_weight(line["text"]) for line, _ in block_rows]
    cuts = _choose_cut_points(total_dur, weights, gaps, budgets=clip_budgets)
    for idx, (out_path, st, en) in enumerate(zip(out_files, cuts[:-1], cuts[1:])):
        seg_dur = max(_MIN_SPEECH_DURATION_SECONDS, en - st)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fade_out_st = max(0.0, seg_dur - 0.004)
        editor.ff([
            "-v", "error",
            "-i", str(block_wav),
            "-af", f"atrim=start={st:.4f}:end={en:.4f},asetpts=PTS-STARTPTS,afade=t=in:d=0.004,afade=t=out:st={fade_out_st:.4f}:d=0.004",
            "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le",
            str(out_path),
        ])
        _, _, actual_dur = c.media(out_path, "audio")
        if actual_dur < _MIN_SPEECH_DURATION_SECONDS:
            raise RuntimeError(
                f"Split narration slice for scene {block_rows[idx][1]['scene']} is too short ({actual_dur:.2f}s)."
            )
    return out_files


def _clip_budget_seconds(project_path: Path, state: dict, scene_num: int) -> float:
    sel = (state.get("selections") or {}).get(str(scene_num))
    if not isinstance(sel, dict):
        return 0.0
    if isinstance(sel.get("duration_seconds"), (int, float)) and sel["duration_seconds"] > 0:
        return float(sel["duration_seconds"])
    try:
        sel_path = c.checked_file(project_path, sel)
        if sel_path.is_file():
            return float(c.media(sel_path, "video")[2])
    except Exception:
        pass
    return 0.0


def _native_clip_needs_tts_fallback(project_path: Path, state: dict, scene_num: int) -> bool:
    """Return True when a native-dialogue scene's selected video file exists but has no audio stream."""
    sel = (state.get("selections") or {}).get(str(scene_num))
    if not isinstance(sel, dict) or not (sel.get("file") or sel.get("path")):
        return False
    try:
        sel_path = c.checked_file(project_path, sel)
    except Exception:
        return False
    if not sel_path.is_file():
        return False
    try:
        streams = c.probe(sel_path).get("streams", [])
        return not any(s.get("codec_type") == "audio" for s in streams)
    except Exception:
        return False


def _contiguous_missing_blocks(
    plan: dict,
    speech_rows: list[tuple[dict, dict]],
    existing: dict[int, Path],
    *,
    max_lines: int = _FULL_BLOCK_MAX_SCENES,
) -> list[list[tuple[dict, dict]]]:
    """Group missing speech scenes into one single-go block when max_lines > 1, or 1-per-scene when max_lines == 1."""
    blocks: list[list[tuple[dict, dict]]] = []
    cur: list[tuple[dict, dict]] = []
    for line, scene in speech_rows:
        n = scene["scene"]
        if n in existing:
            continue
        cur.append((line, scene))
        if len(cur) >= max_lines:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)
    return blocks


def _contiguous_audio_subgroups(
    plan: dict,
    block: list[tuple[dict, dict]],
    project_path: Path,
    state: dict,
) -> list[list[tuple[dict, dict]]]:
    """Group scenes inside block into uninterrupted runs separated only by real-audio native/ambient scenes."""
    block_map = {sc["scene"]: (ln, sc) for ln, sc in block}
    groups: list[list[tuple[dict, dict]]] = []
    cur: list[tuple[dict, dict]] = []
    for scene in plan.get("scenes", []):
        n = scene["scene"]
        if n in block_map:
            is_separated = (
                scene.get("audio_mode") == "ambient"
                or (scene.get("audio_mode") == "native" and not _native_clip_needs_tts_fallback(project_path, state, n))
            )
            if is_separated:
                if cur:
                    groups.append(cur)
                    cur = []
            else:
                cur.append(block_map[n])
        elif cur:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)
    return groups or [list(block)]


def _process_continuous_block_wav(
    block_wav: Path,
    block: list[tuple[dict, dict]],
    plan: dict,
    project_path: Path,
    state: dict,
    narration_dir: Path,
    identity_direction: str,
    chosen_voice: str | None,
    existing: dict[int, Path],
) -> list[dict]:
    """Validate and keep continuous sub-block audio unbroken (zero internal cuts) plus compatibility slices."""
    sub_groups = _contiguous_audio_subgroups(plan, block, project_path, state)
    budgets_by_scene = {sc["scene"]: _clip_budget_seconds(project_path, state, sc["scene"]) for _, sc in block}

    if len(sub_groups) == 1:
        sub_wav_pairs: list[tuple[list[tuple[dict, dict]], Path]] = [(sub_groups[0], block_wav)]
    else:
        combined_rows: list[tuple[dict, dict]] = []
        sub_targets: list[Path] = []
        sub_budgets: list[float] = []
        for grp in sub_groups:
            sa, sb = grp[0][1]["scene"], grp[-1][1]["scene"]
            combined_rows.append(({"text": " ".join(ln["text"] for ln, _ in grp)}, {"scene": sa}))
            if len(grp) == 1:
                sub_targets.append(narration_dir / f"narration-{sa:04}.wav")
            else:
                sub_targets.append(narration_dir / f"narration-subblock-{sa:04}-{sb:04}.wav")
            g_buds = [budgets_by_scene.get(sc["scene"], 0.0) for _, sc in grp]
            sub_budgets.append(sum(g_buds) if all(b > 0 for b in g_buds) else 0.0)
        split_block_wav_to_scenes(block_wav, combined_rows, sub_targets, clip_budgets=sub_budgets)
        sub_wav_pairs = list(zip(sub_groups, sub_targets))

    block_errors: list[str] = []
    block_records: list[dict] = []
    for grp, sub_wav in sub_wav_pairs:
        g_buds = [budgets_by_scene.get(sc["scene"], 0.0) for _, sc in grp]
        total_vid = sum(g_buds)
        has_all_clips = bool(g_buds) and all(b > 0 for b in g_buds)
        if has_all_clips:
            _, _, _, active_span = editor._measure_continuous_span(sub_wav)
            max_spoken = max(0.10, total_vid - 0.025)
            if active_span > max_spoken:
                sa, sb = grp[0][1]["scene"], grp[-1][1]["scene"]
                lbl = f"Scene {sa}" if sa == sb else f"Scenes {sa}-{sb}"
                block_errors.append(
                    f"{lbl} ({active_span:.2f}s continuous voiceover > {max_spoken:.2f}s across {len(grp)} clips)"
                )

        if len(grp) == 1:
            ln, sc = grp[0]
            n = sc["scene"]
            target_wav = narration_dir / f"narration-{n:04}.wav"
            if sub_wav.resolve() != target_wav.resolve():
                shutil.copy2(sub_wav, target_wav)
            save_narration_identity(target_wav, narration_identity(ln["text"], identity_direction, chosen_voice))
            existing[n] = target_wav
        else:
            ref_files = [narration_dir / f"narration-{sc['scene']:04}.wav" for _, sc in grp]
            split_block_wav_to_scenes(sub_wav, grp, ref_files, clip_budgets=g_buds)
            for (ln, sc), rf in zip(grp, ref_files):
                save_narration_identity(rf, narration_identity(ln["text"], identity_direction, chosen_voice))
                existing[sc["scene"]] = rf
            block_records.append({
                "scenes": [sc["scene"] for _, sc in grp],
                "wav": sub_wav,
                "speech_sha256": c.plan_hash([ln["text"] for ln, _ in grp]),
            })

    if block_errors:
        print(
            f"Continuous voiceover note: {'; '.join(block_errors)} — continuing without audio cuts; editor will extend tail frames cleanly at 1.0x.",
            flush=True,
        )
    return block_records


def run_tts(
    project: str | Path,
    *,
    provider: str | None = None,
    voice_name: str | None = None,
    voice_direction: str = DEFAULT_VOICE_DIRECTION,
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
    chunk_mode: str = "scene",
    target_seconds: float | None = None,
    from_audio: str | Path | None = None,
    force: bool = False,
) -> dict:
    """Generate/validate all non-native speech files, lock speaker voice, and register in state.json."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        c.need(chunk_mode in ("full", "scene"), f"Unsupported tts chunk_mode: {chunk_mode}")
        if target_seconds is not None:
            c.need(float(target_seconds) >= 5.0, "target_seconds must be at least 5 seconds")
        current_hash = c.plan_hash(plan)
        cfg = c.config()
        secrets = credentials()
        selected_provider = (
            provider
            or state.get("tts_provider_choice")
            or cfg.get("preferences", {}).get("audio_provider")
            or secrets.get("AUDIO_PROVIDER")
            or "google-ai-studio"
        )
        c.need(selected_provider in c.PROVIDERS, f"Unsupported audio provider: {selected_provider}")

        elevenlabs_api_key = (secrets.get("ELEVENLABS_API_KEY") or "").strip()
        pref_voice = cfg.get("preferences", {}).get("voices", {}).get("NARRATOR", {}).get("name")
        requested_voice = _normalize_requested_voice(
            voice_name or pref_voice,
            selected_provider,
            elevenlabs_voice_env=secrets.get("ELEVENLABS_VOICE_ID"),
        )
        voice_lock_file = path.parent / "narrator-voice.json"
        chosen_voice = check_voice_lock(voice_lock_file, requested_voice)

        speech_rows = [
            (line, scene)
            for line, scene in zip(plan["script"], plan["scenes"])
            if scene["audio_mode"] not in ("native", "ambient")
            or (
                scene["audio_mode"] == "native"
                and _native_clip_needs_tts_fallback(path, state, scene["scene"])
            )
        ]
        if not speech_rows:
            return {"project": str(path), "narrated_scenes": 0, "native_only": True}

        identity_direction = voice_direction

        narration_dir = path.parent / "narration"
        if (force or from_audio is not None) and narration_dir.is_dir():
            for line, scene in speech_rows:
                n = scene["scene"]
                for ext in ("wav", "mp3", "m4a"):
                    _archive_stale_narration(narration_dir / f"narration-{n:04}.{ext}")
            state["audio_blocks"] = []

        existing: dict[int, Path] = {}
        pending_block_records: list[dict] = []
        valid_cached_block_scenes: set[int] = set()
        if chunk_mode == "full":
            for blk in (state.get("audio_blocks") or []):
                if not isinstance(blk, dict) or blk.get("plan_sha256") != current_hash:
                    continue
                sc_list = blk.get("scenes") or []
                if len(sc_list) < 2:
                    continue
                try:
                    blk_wav = c.checked_file(path, blk)
                    buds = [_clip_budget_seconds(path, state, sn) for sn in sc_list]
                    if all(b > 0 for b in buds):
                        _, _, _, active_span = editor._measure_continuous_span(blk_wav)
                        if active_span <= max(0.10, sum(buds) - 0.025):
                            valid_cached_block_scenes.update(sc_list)
                            pending_block_records.append({
                                "scenes": list(sc_list),
                                "wav": blk_wav,
                                "speech_sha256": blk.get("speech_sha256"),
                            })
                    else:
                        valid_cached_block_scenes.update(sc_list)
                        pending_block_records.append({
                            "scenes": list(sc_list),
                            "wav": blk_wav,
                            "speech_sha256": blk.get("speech_sha256"),
                        })
                except Exception:
                    continue

        if from_audio is not None:
            src_audio = Path(from_audio).expanduser().resolve()
            c.media(src_audio, "audio")
            narration_dir.mkdir(parents=True, exist_ok=True)
            block_wav = narration_dir / "narration-supplied-full.wav"
            shutil.copy2(src_audio, block_wav)
            if len(speech_rows) >= 2:
                pending_block_records = _process_continuous_block_wav(
                    block_wav,
                    speech_rows,
                    plan,
                    path,
                    state,
                    narration_dir,
                    identity_direction,
                    chosen_voice,
                    existing,
                )
            else:
                line, scene = speech_rows[0]
                n = scene["scene"]
                out_wav = narration_dir / f"narration-{n:04}.wav"
                shutil.copy2(block_wav, out_wav)
                ferr, vdur_from = _speech_exceeds_video_budget(out_wav, path, state, n)
                if ferr:
                    print(
                        f"Scene {n}: keeping supplied unbroken 1.0x narration (spoken span exceeds {vdur_from:.2f}s clip); editor will fit video cleanly.",
                        flush=True,
                    )
                save_narration_identity(out_wav, narration_identity(line["text"], identity_direction, chosen_voice))
                existing[n] = out_wav

        for line, scene in speech_rows:
            n = scene["scene"]
            if n in existing:
                continue
            expected_identity = narration_identity(line["text"], identity_direction, chosen_voice)
            for ext in ("wav", "mp3", "m4a"):
                candidate = narration_dir / f"narration-{n:04}.{ext}"
                if not candidate.is_file():
                    continue
                _, _, cached_dur = c.media(candidate, "audio")
                if cached_dur < _MIN_SPEECH_DURATION_SECONDS:
                    _archive_stale_narration(candidate)
                    continue
                try:
                    verify_narration_identity(candidate, expected_identity)
                except RuntimeError as exc:
                    if "Narration content or voice settings changed" not in str(exc):
                        raise
                    _archive_stale_narration(candidate)
                    continue
                already_accepted = (
                    (state.get("audio") or {}).get(str(n), {}).get("plan_sha256") == current_hash
                )
                if n not in valid_cached_block_scenes and not already_accepted:
                    fit_err, _ = _speech_exceeds_video_budget(candidate, path, state, n)
                    if fit_err:
                        _archive_stale_narration(candidate)
                        continue
                existing[n] = candidate
                break

        retimed_any = False
        if len(existing) < len(speech_rows):
            for idx, (line, scene) in enumerate(list(speech_rows)):
                n = scene["scene"]
                if n in existing or chunk_mode != "scene":
                    continue
                vdur = _clip_budget_seconds(path, state, n)
                if vdur > 0:
                    words = len((line.get("text") or "").split())
                    soft_cap = max(13, int(round(vdur * 2.5)))
                    if (
                        plan.get("script_source") != "supplied"
                        and scene.get("audio_mode") in ("narration", "offscreen")
                        and words > soft_cap
                    ):
                        target_w = max(7, min(11, int(round(vdur * 2.1))))
                        reloaded = _maybe_auto_retime_scene(path, plan, state, n, vdur, target_max_words=target_w)
                        if reloaded is not None:
                            plan, state, _ = reloaded
                            current_hash = c.plan_hash(plan)
                            speech_rows[idx] = (plan["script"][n - 1], plan["scenes"][n - 1])
                            retimed_any = True
            aud_progress = notifications.LiveProgress(path, "audio")
            aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
            if selected_provider == "elevenlabs" and elevenlabs_api_key:
                if chosen_voice:
                    store.save(voice_lock_file, {"voice_name": chosen_voice})
                for line, scene in speech_rows:
                    n = scene["scene"]
                    if n in existing:
                        continue
                    out_mp3 = narration_dir / f"narration-{n:04}.mp3"
                    _generate_elevenlabs_api(
                        line["text"],
                        out_mp3,
                        api_key=elevenlabs_api_key,
                        voice_id=secrets.get("ELEVENLABS_VOICE_ID") or chosen_voice,
                    )
                    save_narration_identity(out_mp3, narration_identity(line["text"], identity_direction, chosen_voice))
                    existing[n] = out_mp3
                    aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
            else:
                dl_dir = Path(download_dir or default_download_dir()).resolve()
                with open_session(profile_dir, headless=False, download_dir=dl_dir) as (context, _):
                    page = select_page(context, ("aistudio.google.com", "elevenlabs.io"))
                    if selected_provider == "google-ai-studio":
                        url = secrets.get("AI_STUDIO_SPEECH_URL") or selectors.AI_STUDIO_SPEECH_URL
                        page.goto(url, wait_until="domcontentloaded")
                        _open_aistudio_composer(page, timeout_ms=600000)
                        _wait_for_ready_input(page, selectors.AI_STUDIO["text_input"], "Google AI Studio", timeout_ms=600000)
                        single = page.locator(", ".join(selectors.AI_STUDIO["single_speaker"])).first
                        try:
                            if single.is_visible():
                                single.click(timeout=5000)
                        except Exception:
                            pass
                        locked_voice = _select_aistudio_voice(page, chosen_voice)
                        if locked_voice:
                            store.save(voice_lock_file, {"voice_name": locked_voice})
                            chosen_voice = locked_voice

                        missing_blocks = _contiguous_missing_blocks(
                            plan,
                            speech_rows,
                            existing,
                            max_lines=(_FULL_BLOCK_MAX_SCENES if chunk_mode == "full" else 1),
                        )
                        for block in missing_blocks:
                            if len(block) >= 2 and chunk_mode == "full":
                                if locked_voice:
                                    live_voice = _read_selected_voice(page)
                                    if live_voice and live_voice != locked_voice:
                                        raise RuntimeError("AI Studio narrator voice changed during generation; restore locked voice before continuing.")
                                budgets = [_clip_budget_seconds(path, state, sc["scene"]) for _, sc in block]
                                total_budget = sum(b for b in budgets if b > 0)
                                if target_seconds is not None:
                                    block_target = float(target_seconds) * (len(block) / float(len(speech_rows)))
                                    if total_budget > 0:
                                        block_target = min(block_target, total_budget * 0.90)
                                elif total_budget > 0:
                                    block_target = total_budget * 0.85
                                else:
                                    plan_target = plan.get("target_seconds")
                                    block_target = (float(plan_target) * (len(block) / float(max(1, len(plan.get("scenes", []))))) * 0.88) if plan_target else (len(block) * 4.5)

                                total_words = sum(len((line.get("text") or "").split()) for line, _ in block)
                                positive_budgets = [b for b in budgets if b > 0]
                                tight_pace = bool(
                                    positive_budgets
                                    and voice_direction == DEFAULT_VOICE_DIRECTION
                                    and (
                                        (total_budget > 0 and (total_words / total_budget) >= 1.7)
                                        or min(positive_budgets) <= 6.2
                                    )
                                )
                                if tight_pace:
                                    tight_target = max(4.0, (total_budget * 0.75) if total_budget > 0 else block_target)
                                    block_dir_hint = (
                                        f"Calm, suspenseful, crisp conversational North Indian Hinglish horror storyteller, "
                                        f"connected brisk natural delivery finishing all {len(block)} lines comfortably under {tight_target:.0f} seconds "
                                        f"with short natural breaths and NO long pauses"
                                    )
                                else:
                                    block_dir_hint = (
                                        f"{voice_direction}; pace naturally over roughly {max(4.0, block_target):.0f} seconds "
                                        f"across {len(block)} lines with brief clean pauses"
                                    )
                                joined_text = "\n\n".join(line["text"].strip() for line, _ in block)
                                first_n, last_n = block[0][1]["scene"], block[-1][1]["scene"]
                                block_wav = narration_dir / f"narration-block-{first_n:04}-{last_n:04}.wav"
                                if block_wav.exists():
                                    _archive_stale_narration(block_wav)
                                generate_narration(page, joined_text, block_dir_hint, block_wav)
                                new_records = _process_continuous_block_wav(
                                    block_wav,
                                    block,
                                    plan,
                                    path,
                                    state,
                                    narration_dir,
                                    identity_direction,
                                    chosen_voice,
                                    existing,
                                )
                                pending_block_records.extend(new_records)
                                aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
                            else:
                                for line, scene in block:
                                    n = scene["scene"]
                                    if locked_voice:
                                        live_voice = _read_selected_voice(page)
                                        if live_voice and live_voice != locked_voice:
                                            raise RuntimeError("AI Studio narrator voice changed during generation; restore locked voice before continuing.")
                                    out_wav = narration_dir / f"narration-{n:04}.wav"
                                    runtime_trimmed: dict[str, str] = {}

                                    def _runtime_retime(clip_dur: float, tight_w: int, *, _n=n) -> str | None:
                                        nonlocal plan, state, current_hash, retimed_any
                                        reloaded = _maybe_auto_retime_scene(path, plan, state, _n, clip_dur, target_max_words=tight_w)
                                        if reloaded is None:
                                            return None
                                        plan, state, new_txt = reloaded
                                        current_hash = c.plan_hash(plan)
                                        retimed_any = True
                                        runtime_trimmed["text"] = new_txt
                                        return new_txt

                                    _generate_aistudio_with_pace_fit(
                                        page,
                                        line["text"],
                                        voice_direction,
                                        out_wav,
                                        path,
                                        state,
                                        n,
                                        auto_retime_fn=_runtime_retime,
                                    )
                                    final_line_text = runtime_trimmed.get("text") or line["text"]
                                    save_narration_identity(out_wav, narration_identity(final_line_text, identity_direction, chosen_voice))
                                    existing[n] = out_wav
                                    aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
                    else:
                        if chosen_voice:
                            store.save(voice_lock_file, {"voice_name": chosen_voice})
                        for line, scene in speech_rows:
                            n = scene["scene"]
                            if n in existing:
                                continue
                            out_mp3 = narration_dir / f"narration-{n:04}.mp3"
                            _generate_elevenlabs(page, line["text"], out_mp3)
                            save_narration_identity(out_mp3, narration_identity(line["text"], identity_direction, chosen_voice))
                            existing[n] = out_mp3
                            aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
            aud_progress.update("Voiceover ready.")

        if retimed_any:
            _, plan, state = c.project(path)
            current_hash = c.plan_hash(plan)
            speech_rows = [
                (plan["script"][sc["scene"] - 1], sc)
                for sc in plan["scenes"]
                if sc["audio_mode"] not in ("native", "ambient")
                or (sc["audio_mode"] == "native" and _native_clip_needs_tts_fallback(path, state, sc["scene"]))
            ]
        final_voice_name = chosen_voice or "selected-ui-voice"
        if chosen_voice and not voice_lock_file.exists():
            store.save(voice_lock_file, {"voice_name": final_voice_name})
        voice_chosen_at = c.now()
        speaker_voices: dict[str, dict] = {}
        for line, scene in speech_rows:
            n = scene["scene"]
            audio_file = existing[n]
            speaker = line["speaker"]
            voice_record = speaker_voices.get(speaker)
            if voice_record is None:
                voice_record = {
                    "provider": selected_provider,
                    "id": final_voice_name,
                    "name": final_voice_name,
                    "plan_sha256": current_hash,
                    "chosen_at": voice_chosen_at,
                }
                speaker_voices[speaker] = voice_record
            state.setdefault("voices", {})[speaker] = voice_record
            item = c.import_file(path, audio_file, "audio", f"scene-{n:03}")
            item.update(
                plan_sha256=current_hash,
                voice=voice_record.copy(),
                text_sha256=hashlib.sha256(line["text"].encode("utf-8")).hexdigest(),
                verified_by="agent",
                evidence=f"Verified {selected_provider} ({final_voice_name}) output via deterministic runner.",
            )
            state.setdefault("audio", {})[str(n)] = item
        imported_blocks: list[dict] = []
        seen_block_scenes: set[tuple[int, ...]] = set()
        for blk_rec in pending_block_records:
            key = tuple(blk_rec["scenes"])
            if key in seen_block_scenes:
                continue
            seen_block_scenes.add(key)
            first_sc = blk_rec["scenes"][0]
            last_sc = blk_rec["scenes"][-1]
            blk_speaker = plan["script"][first_sc - 1]["speaker"]
            blk_voice = speaker_voices.get(blk_speaker) or next(iter(speaker_voices.values()))
            blk_item = c.import_file(path, blk_rec["wav"], "audio", f"block-{first_sc:03}-{last_sc:03}")
            blk_item.update(
                scenes=list(blk_rec["scenes"]),
                plan_sha256=current_hash,
                speech_sha256=blk_rec["speech_sha256"],
                voice=blk_voice.copy(),
            )
            imported_blocks.append(blk_item)
        state["audio_blocks"] = imported_blocks
        c.update(path, state)
        if from_audio is None:
            provider_url = selectors.AI_STUDIO_SPEECH_URL if selected_provider == "google-ai-studio" else selectors.ELEVENLABS_URL
            c.touch_session(selected_provider, url=provider_url, voice_id=final_voice_name)

        return {
            "project": str(path),
            "provider": selected_provider,
            "voice": final_voice_name,
            "narrated_scenes": len(speech_rows),
        }
