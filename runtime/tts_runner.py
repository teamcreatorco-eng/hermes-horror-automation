"""Deterministic speech narration runner for Google AI Studio and ElevenLabs."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import struct
import tempfile
import time

from studio import core as c, editor
from runtime import notifications
from runtime import operation_store as store
from runtime import ui_selectors as selectors
from runtime.browser_session import default_download_dir, notify_owner_login, open_session, select_page
from runtime.run_lifecycle import require_active
from runtime.settings import credentials
from runtime.ui_actions import click_control, fill_control, find_first
from runtime.vision_fallback import SelectorNotFoundError

_MIN_SPEECH_DURATION_SECONDS = 0.25
DEFAULT_VOICE_DIRECTION = "Tense, brisk, everyday conversational North Indian Hinglish horror storyteller, steady fluent pace, zero dead pauses"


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
    data_size: int | None = None
    pos = 12
    while pos + 8 <= len(raw):
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack("<I", raw[pos + 4 : pos + 8])[0]
        payload_start = pos + 8
        payload_end = min(len(raw), payload_start + chunk_size)
        if chunk_id == b"fmt " and payload_end - payload_start >= 12:
            byte_rate = struct.unpack("<I", raw[payload_start + 8 : payload_start + 12])[0]
        elif chunk_id == b"data":
            data_size = payload_end - payload_start
        next_pos = payload_start + chunk_size + (chunk_size & 1)
        if next_pos <= pos:
            break
        pos = next_pos
    if byte_rate > 0 and data_size is not None:
        return data_size / float(byte_rate)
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
    stable_src: str | None = None
    stable_raw: bytes | None = None
    while time.monotonic() < deadline:
        fatal = _aistudio_fatal_error(page)
        if fatal:
            raise RuntimeError(
                f"Google AI Studio rejected automated generation ({fatal}). "
                "Open https://aistudio.google.com/generate-speech in your normal Chrome window with your locked voice (e.g. Riko), "
                "paste each line manually, save the WAVs as narration/narration-0001.wav.., then rerun studio.py tts."
            )
        if _aistudio_is_generating(page):
            stable_src = None
            stable_raw = None
            page.wait_for_timeout(poll_ms)
            continue
        sources = _audio_sources(page)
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
                if short_seen_at is None:
                    short_seen_at = time.monotonic()
                if time.monotonic() - short_seen_at >= min(18.0, max(2.0, timeout_ms / 1000.0)):
                    return None
                page.wait_for_timeout(poll_ms)
                continue
            if stable_src == src and stable_raw is not None and len(stable_raw) == len(raw):
                return raw
            stable_src = src
            stable_raw = raw
        page.wait_for_timeout(poll_ms)
    return stable_raw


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
    """Port of youtube-automation generateNarration: Style + Text, 2-try Run, user handoff, RIFF WAVE check."""
    target_path = Path(target)
    _open_aistudio_composer(page, timeout_ms=600000)
    text_box = _wait_for_ready_input(page, selectors.AI_STUDIO["text_input"], "Google AI Studio", timeout_ms=600000)

    # Keep style instructions separate from spoken words.
    _apply_aistudio_style(page, direction)
    text_box.fill(text)

    run_btn = find_first(page, selectors.AI_STUDIO["run_button"], timeout_ms=15000)
    baseline = _audio_sources(page)

    raw: bytes | None = None
    for _ in range(2):
        run_btn.click(timeout=10000)
        raw = _wait_for_settled_aistudio_audio(page, baseline, timeout_ms=attempt_timeout_ms, poll_ms=poll_ms)
        if raw is not None:
            break

    if raw is None:
        handoff_msg = "Hey, when I open Google AI Studio, just click on the Run button so I can proceed."
        print(handoff_msg, flush=True)
        notify_owner_login(handoff_msg)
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


def _generate_elevenlabs(page, text: str, target_path: Path) -> Path:
    """Generate and download narration MP3 via signed-in ElevenLabs web UI."""
    page.goto(selectors.ELEVENLABS_URL, wait_until="domcontentloaded")
    reject = page.locator(", ".join(selectors.ELEVENLABS["cookie_reject"])).first
    try:
        if reject.is_visible():
            reject.click(timeout=3000)
    except Exception:
        pass
    tts_nav = page.locator(", ".join(selectors.ELEVENLABS["tts_nav"])).first
    try:
        if tts_nav.is_visible():
            tts_nav.click(timeout=5000)
    except Exception:
        pass
    _wait_for_ready_input(page, selectors.ELEVENLABS["text_input"], "ElevenLabs", timeout_ms=600000)
    fill_control(page, "ElevenLabs Main textarea", selectors.ELEVENLABS["text_input"], text, timeout_ms=20000)
    click_control(page, "Generate speech", selectors.ELEVENLABS["generate"], timeout_ms=15000)
    dl_btn = find_first(page, selectors.ELEVENLABS["download_button"], timeout_ms=120000)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with page.expect_download(timeout=120000) as dl_info:
        dl_btn.click(timeout=10000)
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
    """Return (error_message, video_duration) if a real selected clip exists and speech exceeds its <=1.2x budget."""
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
            editor.clean_speech(audio_file, Path(tmp) / "fit.wav", vdur)
            return None, vdur
        except ValueError as exc:
            msg = str(exc)
            if ("requires" in msg and "speed" in msg) or "no usable speech" in msg or "effectively silent" in msg:
                return msg, vdur
            return None, vdur


def _generate_aistudio_with_pace_fit(
    page,
    text: str,
    voice_direction: str,
    out_wav: Path,
    project_path: Path,
    state: dict,
    scene_num: int,
) -> Path:
    """Generate AI Studio WAV and automatically retry once at brisker pace if it exceeds the scene clip's 1.2x budget."""
    generate_narration(page, text, voice_direction, out_wav)
    fit_err, vdur = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if not fit_err:
        return out_wav
    _archive_stale_narration(out_wav)
    target_hint = f" fitting well under {max(3.0, vdur - 0.3):.1f} seconds" if vdur > 0 else ""
    brisk_direction = (
        f"{voice_direction}; rapid crisp one-breath delivery{target_hint}, zero pauses"
    )
    generate_narration(page, text, brisk_direction, out_wav)
    fit_err2, _ = _speech_exceeds_video_budget(out_wav, project_path, state, scene_num)
    if fit_err2:
        raise RuntimeError(
            f"Scene {scene_num}: regenerated narration still exceeds the selected clip's 1.2x speed limit ({fit_err2})."
        )
    return out_wav


def run_tts(
    project: str | Path,
    *,
    provider: str | None = None,
    voice_name: str | None = None,
    voice_direction: str = DEFAULT_VOICE_DIRECTION,
    profile_dir: Path | str | None = None,
    download_dir: Path | str | None = None,
) -> dict:
    """Generate/validate all non-native speech files, lock speaker voice, and register in state.json."""
    path, plan, state = c.project(project)
    require_active(path)
    with store.lock(path.parent):
        c.approved(plan, state)
        current_hash = c.plan_hash(plan)
        cfg = c.config()
        secrets = credentials()
        selected_provider = provider or cfg.get("preferences", {}).get("audio_provider") or secrets.get("AUDIO_PROVIDER") or "google-ai-studio"
        c.need(selected_provider in c.PROVIDERS, f"Unsupported audio provider: {selected_provider}")

        pref_voice = cfg.get("preferences", {}).get("voices", {}).get("NARRATOR", {}).get("name")
        requested_voice = voice_name or pref_voice
        voice_lock_file = path.parent / "narrator-voice.json"
        chosen_voice = check_voice_lock(voice_lock_file, requested_voice)

        speech_rows = [
            (line, scene)
            for line, scene in zip(plan["script"], plan["scenes"])
            if scene["audio_mode"] != "native"
        ]
        if not speech_rows:
            return {"project": str(path), "narrated_scenes": 0, "native_only": True}

        narration_dir = path.parent / "narration"
        existing: dict[int, Path] = {}
        for line, scene in speech_rows:
            n = scene["scene"]
            expected_identity = narration_identity(line["text"], voice_direction, chosen_voice)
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
                fit_err, _ = _speech_exceeds_video_budget(candidate, path, state, n)
                if fit_err:
                    _archive_stale_narration(candidate)
                    continue
                existing[n] = candidate
                break

        if len(existing) < len(speech_rows):
            aud_progress = notifications.LiveProgress(path, "audio")
            aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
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
                    for line, scene in speech_rows:
                        n = scene["scene"]
                        if n in existing:
                            continue
                        if locked_voice:
                            live_voice = _read_selected_voice(page)
                            if live_voice and live_voice != locked_voice:
                                raise RuntimeError("AI Studio narrator voice changed during generation; restore locked voice before continuing.")
                        out_wav = narration_dir / f"narration-{n:04}.wav"
                        _generate_aistudio_with_pace_fit(page, line["text"], voice_direction, out_wav, path, state, n)
                        save_narration_identity(out_wav, narration_identity(line["text"], voice_direction, chosen_voice))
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
                        save_narration_identity(out_mp3, narration_identity(line["text"], voice_direction, chosen_voice))
                        existing[n] = out_mp3
                        aud_progress.update(f"Generating voiceover: {len(existing)} / {len(speech_rows)} lines")
            aud_progress.update(f"Voiceover is complete ({len(existing)} / {len(speech_rows)} lines).")

        final_voice_name = chosen_voice or "selected-ui-voice"
        if chosen_voice and not voice_lock_file.exists():
            store.save(voice_lock_file, {"voice_name": final_voice_name})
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
                    "chosen_at": c.now(),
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
        c.update(path, state)

        return {
            "project": str(path),
            "provider": selected_provider,
            "voice": final_voice_name,
            "narrated_scenes": len(speech_rows),
        }
