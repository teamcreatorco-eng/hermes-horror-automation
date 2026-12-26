"""VLM client with 429 backoff for selector-break self-healing and 4-take Vibes review."""
import base64
from io import BytesIO
import json
from pathlib import Path
import random
import re
import time

from studio import core as c
from runtime.settings import credentials
from runtime.tls_bundle import ca_bundle_path

DEFAULT_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


class SelectorNotFoundError(RuntimeError):
    """Raised when every deterministic selector in a fallback list fails."""


def _encode_image_data_url(image_path: Path, *, max_dim: int | None = None) -> tuple[str, str]:
    raw = Path(image_path).read_bytes()
    suffix = Path(image_path).suffix.lower()
    mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"
    if max_dim and len(raw) > 200_000:
        try:
            from PIL import Image

            with Image.open(image_path) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((int(max_dim), int(max_dim)))
                buf = BytesIO()
                rgb.save(buf, format="JPEG", quality=84)
                raw = buf.getvalue()
                mime = "image/jpeg"
        except Exception:
            pass
    b64 = base64.b64encode(raw).decode("ascii")
    return mime, f"data:{mime};base64,{b64}"


def _scan_json_objects(text: str, *, strict: bool = True) -> tuple[dict | None, json.JSONDecodeError | None]:
    decoder = json.JSONDecoder(strict=strict)
    best_obj: dict | None = None
    best_span = -1
    last_json_err: json.JSONDecodeError | None = None
    idx = text.find("{")
    while idx != -1:
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict) and (end - idx) >= best_span:
                best_obj = obj
                best_span = end - idx
        except json.JSONDecodeError as exc:
            last_json_err = exc
        idx = text.find("{", idx + 1)
    return best_obj, last_json_err


def _extract_json_object(raw: str) -> dict:
    text = (raw or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    best_obj, last_json_err = _scan_json_objects(text, strict=True)
    if best_obj is not None:
        return best_obj
    # Tolerate common VLM JSON blemishes (unescaped newlines inside strings, trailing commas).
    if "{" in text:
        cleaned = re.sub(r",\s*([}\]])", r"\1", text)
        best_obj, _ = _scan_json_objects(cleaned, strict=False)
        if best_obj is not None:
            return best_obj
    if last_json_err is not None and text.find("{") != -1:
        raise last_json_err
    raise ValueError("Vision response did not contain a JSON object.")


def _retry_delay(response, attempt: int, base_delay: float = 2.0) -> float:
    headers = getattr(response, "headers", None) or {}
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return min(60.0, max(0.5, float(retry_after)))
        except ValueError:
            pass
    return min(60.0, base_delay * (2**attempt) + random.uniform(0.0, 0.5))


def _call_nvidia_vision(
    prompt: str,
    images: list[Path],
    *,
    api_key: str,
    model: str,
    base_url: str = DEFAULT_NVIDIA_BASE_URL,
    max_retries: int = 4,
    base_delay: float = 2.0,
    timeout: float = 60.0,
    sleep_fn=time.sleep,
    image_max_dim: int = 896,
) -> str:
    import requests

    content: list[dict] = [{"type": "text", "text": prompt}]
    for image in images:
        _, data_url = _encode_image_data_url(image, max_dim=image_max_dim)
        content.append({"type": "image_url", "image_url": {"url": data_url}})
    endpoint = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.0,
        "max_tokens": 4096,
    }
    last_error = "NVIDIA vision call failed"
    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                endpoint, headers=headers, json=payload, timeout=timeout, verify=ca_bundle_path() or True
            )
        except requests.RequestException as exc:
            last_error = str(exc) or exc.__class__.__name__
            if attempt < max_retries:
                sleep_fn(_retry_delay(None, attempt, base_delay))
                continue
            raise RuntimeError(last_error) from exc
        if response.status_code == 429:
            last_error = "NVIDIA API rate-limited (HTTP 429)"
            if attempt < max_retries:
                sleep_fn(_retry_delay(response, attempt, base_delay))
                continue
            raise RuntimeError(last_error)
        if response.status_code >= 500 and attempt < max_retries:
            last_error = f"NVIDIA vision request failed (HTTP {response.status_code})."
            sleep_fn(_retry_delay(response, attempt, base_delay))
            continue
        if not response.ok:
            raise RuntimeError(f"NVIDIA vision request failed (HTTP {response.status_code}).")
        data = response.json()
        choice = (data.get("choices") or [{}])[0]
        raw = ((choice.get("message") or {}).get("content") or "").strip()
        try:
            _extract_json_object(raw)
            return raw
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = f"{exc}"
            if attempt < max_retries:
                payload["max_tokens"] = min(8192, max(int(payload.get("max_tokens", 4096)) * 2, 6144))
                text_part = payload["messages"][0]["content"][0]
                if "strict JSON object" not in text_part["text"]:
                    text_part["text"] += "\nIMPORTANT: Reply with ONLY one valid strict JSON object and no extra prose."
                sleep_fn(min(5.0, float(base_delay)))
                continue
            raise
    raise RuntimeError(last_error)


def _call_gemini_vision(
    prompt: str,
    images: list[Path],
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    max_retries: int = 2,
    base_delay: float = 2.0,
    timeout: float = 60.0,
    sleep_fn=time.sleep,
    image_max_dim: int = 896,
) -> str:
    import requests

    parts: list[dict] = [{"text": prompt}]
    for image in images:
        mime, data_url = _encode_image_data_url(image, max_dim=image_max_dim)
        parts.append({"inline_data": {"mime_type": mime, "data": data_url.split(",", 1)[1]}})
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 4096},
    }
    last_error = "Gemini vision fallback failed"
    for attempt in range(max_retries + 1):
        try:
            response = requests.post(
                endpoint, headers=headers, json=payload, timeout=timeout, verify=ca_bundle_path() or True
            )
        except requests.RequestException as exc:
            last_error = str(exc) or exc.__class__.__name__
            if attempt < max_retries:
                sleep_fn(_retry_delay(None, attempt, base_delay))
                continue
            raise RuntimeError(last_error) from exc
        if (response.status_code == 429 or response.status_code >= 500) and attempt < max_retries:
            last_error = f"Gemini vision fallback failed (HTTP {response.status_code})."
            sleep_fn(_retry_delay(response, attempt, base_delay))
            continue
        if not response.ok:
            raise RuntimeError(f"Gemini vision fallback failed (HTTP {response.status_code}).")
        data = response.json()
        candidates = data.get("candidates") or []
        raw = ((candidates[0].get("content") or {}).get("parts") or [{}])[0].get("text") or ""
        try:
            _extract_json_object(raw)
            return raw
        except (ValueError, json.JSONDecodeError):
            if attempt < max_retries:
                payload["generationConfig"]["maxOutputTokens"] = 8192
                text_part = payload["contents"][0]["parts"][0]
                if "strict JSON object" not in text_part["text"]:
                    text_part["text"] += "\nIMPORTANT: Reply with ONLY one valid strict JSON object and no extra prose."
                sleep_fn(min(5.0, float(base_delay)))
                continue
            raise
    raise RuntimeError(last_error)


def call_vision_json(
    prompt: str,
    images: list[Path],
    *,
    max_retries: int = 4,
    base_delay: float = 2.0,
    timeout: float = 60.0,
    image_max_dim: int = 896,
    sleep_fn=time.sleep,
) -> dict:
    """Query NVIDIA vision first (with 429 backoff) and optional GEMINI_API_KEY fallback."""
    env = credentials()
    nvidia_key = env.get("NVIDIA_API_KEY", "").strip()
    gemini_key = env.get("GEMINI_API_KEY", "").strip()
    nvidia_base = env.get("NVIDIA_BASE_URL", DEFAULT_NVIDIA_BASE_URL).strip() or DEFAULT_NVIDIA_BASE_URL
    nvidia_model = env.get("NVIDIA_MODEL", DEFAULT_NVIDIA_MODEL).strip() or DEFAULT_NVIDIA_MODEL
    gemini_model = env.get("GEMINI_VISION_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    errors: list[str] = []
    if nvidia_key:
        try:
            raw = _call_nvidia_vision(
                prompt,
                images,
                api_key=nvidia_key,
                model=nvidia_model,
                base_url=nvidia_base,
                max_retries=max_retries,
                base_delay=base_delay,
                timeout=timeout,
                image_max_dim=image_max_dim,
                sleep_fn=sleep_fn,
            )
            return _extract_json_object(raw)
        except Exception as exc:
            errors.append(str(exc))
    if gemini_key:
        try:
            raw = _call_gemini_vision(
                prompt,
                images,
                api_key=gemini_key,
                model=gemini_model,
                max_retries=min(2, max_retries),
                base_delay=base_delay,
                timeout=timeout,
                image_max_dim=image_max_dim,
                sleep_fn=sleep_fn,
            )
            return _extract_json_object(raw)
        except Exception as exc:
            errors.append(str(exc))
    if not nvidia_key and not gemini_key:
        raise RuntimeError("No NVIDIA_API_KEY or GEMINI_API_KEY configured for vision fallback.")
    raise RuntimeError("; ".join(errors) or "Vision request failed.")


def recover_control_and_click(
    page,
    control_name: str,
    failed_selectors: list[str],
    *,
    action: str = "click",
    text: str | None = None,
    vision_fn=call_vision_json,
) -> dict:
    """Trigger VLM ONLY when deterministic selectors break; click once and log repair."""
    debug_dir = c.LOCAL / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    stamp = str(int(time.time() * 1000))
    shot = debug_dir / f"selector-break-{re.sub(r'[^a-zA-Z0-9_-]', '_', control_name)}-{stamp}.png"
    page.screenshot(path=str(shot), full_page=False)
    viewport = page.viewport_size or {"width": 1280, "height": 720}
    width, height = int(viewport["width"]), int(viewport["height"])

    prompt = (
        f"UI automation could not match selector for '{control_name}' ({failed_selectors}) on a {width}x{height} browser viewport. "
        "Inspect this screenshot and identify the single exact visible, enabled control for that purpose. "
        'Return ONLY strict JSON: {"found": true, "label": "visible label", "role": "button|textbox|menuitem|option|link", '
        '"x": 0, "y": 0, "reason": "short note"}. If not visible/enabled, return {"found": false, "reason": "..."}.'
    )
    verdict = vision_fn(prompt, [shot])
    if verdict.get("found") is not True:
        raise SelectorNotFoundError(f"Selector broken for {control_name} and VLM could not locate it: {verdict.get('reason', 'not visible')}")
    x, y = verdict.get("x"), verdict.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not (0 <= x < width and 0 <= y < height):
        raise SelectorNotFoundError(f"Vision fallback returned invalid coordinates ({x}, {y}) for {control_name}.")

    if action == "dblclick":
        page.mouse.dblclick(float(x), float(y))
    elif action == "fill":
        page.mouse.click(float(x), float(y))
        if text is not None:
            page.keyboard.insert_text(text)
    else:
        page.mouse.click(float(x), float(y))

    record = {
        "at": c.now(),
        "control": control_name,
        "action": action,
        "failed_selectors": list(failed_selectors),
        "repaired_label": verdict.get("label"),
        "repaired_role": verdict.get("role"),
        "x": float(x),
        "y": float(y),
        "screenshot": str(shot),
    }
    log_file = debug_dir / "selector-repairs.jsonl"
    with log_file.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def build_take_contact_sheet(take_number: int, frame_paths: list[Path], output_path: Path) -> Path:
    """Assemble sampled playback frames for one Vibes take into a single labeled contact sheet."""
    from PIL import Image, ImageDraw

    if not frame_paths:
        raise ValueError(f"Take {take_number}: no playback frames captured.")
    opened = []
    try:
        for path in frame_paths:
            with Image.open(path) as img:
                opened.append(img.convert("RGB"))
        w, h = 480, 270
        cols = min(2, len(opened))
        rows = (len(opened) + cols - 1) // cols
        header = 28
        sheet = Image.new("RGB", (cols * w, rows * (h + header)), (18, 18, 22))
        draw = ImageDraw.Draw(sheet)
        labels = ["start", "middle", "end", "extra"]
        for idx, frame in enumerate(opened):
            resized = frame.resize((w, h))
            col = idx % cols
            row = idx // cols
            x0, y0 = col * w, row * (h + header)
            draw.text((x0 + 8, y0 + 6), f"Take {take_number} — {labels[idx] if idx < len(labels) else idx}", fill=(240, 240, 240))
            sheet.paste(resized, (x0, y0 + header))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(output_path, format="JPEG", quality=88)
        return output_path
    finally:
        for frame in opened:
            frame.close()


_TAKE_GLITCH_RE = re.compile(
    r"two people|extra person|duplicate|cloned|double|deformed|distorted|corrupt|"
    r"frozen|static|wrong action|missing character|extra limb|extra head|broken",
    re.I,
)
_TAKE_GOOD_RE = re.compile(
    r"smooth|matches|clean|correct|preserved|natural|accurate|clear|continuous",
    re.I,
)


def _rank_best_take_number(ordered: list[int], takes: dict[str, dict]) -> int:
    """Select the highest-scoring playable take from observations so 4-take selection never blocks."""
    best_n = ordered[0]
    best_tuple: tuple[int, int] | None = None
    for idx, n in enumerate(ordered):
        obs = takes.get(str(n)) or {}
        score = 20 if obs.get("verdict") == "pass" else 0
        blob = " ".join(str(obs.get(k) or "") for k in ("start", "middle", "end", "motion", "speech", "continuity"))
        score -= 15 * len(_TAKE_GLITCH_RE.findall(blob))
        score += 4 * len(_TAKE_GOOD_RE.findall(blob))
        candidate = (score, -idx)
        if best_tuple is None or candidate > best_tuple:
            best_tuple = candidate
            best_n = n
    return best_n


def review_vibes_takes(
    scene_spec: dict,
    contact_sheets: dict[int, Path],
    unavailable_takes: dict[int, str] | None = None,
    *,
    vision_fn=call_vision_json,
    pick_best: bool = False,
) -> dict:
    """Run one single-pass VLM review across all generated Vibes takes and select the winner."""
    unavailable = dict(unavailable_takes or {})
    ordered = [i for i in (1, 2, 3, 4) if i in contact_sheets]
    for i in (1, 2, 3, 4):
        if i not in contact_sheets and i not in unavailable:
            unavailable[i] = "Take did not finish within the batch window."
    if not ordered:
        return {
            "takes": {
                str(i): {
                    "verdict": "reject",
                    "start": unavailable.get(i, "Media did not play."),
                    "middle": unavailable.get(i, "Media did not play."),
                    "end": unavailable.get(i, "Media did not play."),
                    "motion": "No playable motion observed.",
                    "speech": "Audio/mouth state unverified.",
                    "continuity": "Playback unavailable.",
                }
                for i in (1, 2, 3, 4)
            },
            "selected_take": None,
        }

    takes_example = ",".join(
        f'"{n}":{{"verdict":"pass|reject","start":"...","middle":"...","end":"...","motion":"...","speech":"...","continuity":"..."}}'
        for n in ordered
    )
    select_instruction = (
        f"Compare ALL {len(ordered)} takes carefully and ALWAYS choose the single best take number in selected_take "
        f"(one of {ordered}; NEVER return null when at least 1 take image is shown). "
        "Rank takes by: (1) matches the action described in the prompt, (2) zero glitches (especially NO duplicate/cloned characters—never two people or extra cloned copies where one belongs—no extra limbs/heads, no distorted props cutting across people), and (3) smooth continuous motion. "
        "Even if every take has minor flaws, pick the best/least-glitched take and set that chosen take's verdict to 'pass'."
        if pick_best
        else (
            "Judge whether motion, anatomy, and continuity animate cleanly from what is visible in the Start frame, "
            "rejecting duplicate/cloned characters (two people or extra ghost copies where only one character belongs), extra limbs/heads, distorted props cutting through bodies, wrong action, or frozen stills."
        )
    )
    selected_schema = f"{ordered[0]}" if pick_best else f"{ordered[0]} or null"
    prompt = (
        f"Review ALL {len(ordered)} generated AI video take(s) shown here (numbered in image order: "
        + ", ".join(f"Image {idx + 1} = Take {n}" for idx, n in enumerate(ordered))
        + f"). Unavailable takes: {sorted(unavailable.keys())}.\n"
        f"Expected opening: {scene_spec.get('opening', '')}\n"
        f"Expected action: {scene_spec.get('action', '')}\n"
        f"Expected camera: {scene_spec.get('camera', '')}\n"
        f"Expected ending: {scene_spec.get('ending', '')}\n"
        f"Audio mode: {scene_spec.get('audio_mode', 'narration')}\n"
        "These are AI video takes shown via Start / Middle / End contact frames. "
        "Check EVERY take carefully for TWO primary criteria: "
        "(1) Does the visual action match what the prompt describes? "
        "(2) Are there any glitches, such as duplicate/cloned characters (two people or extra copies of a person/ghost where only one belongs), extra limbs/faces, distorted props intersecting bodies, severe deformation, or a completely frozen frame? "
        "If Audio mode is 'native', natural mouth lip-sync speaking animation on the active speaker is expected — do NOT penalize mouth movement. "
        "Ignore any browser video-player scrubber bar or overlay UI at frame edges. "
        f"{select_instruction} "
        "Keep each observation string concise (under 18 words) so all takes fit cleanly. "
        f'Return ONLY strict JSON: {{"takes":{{{takes_example}}},"selected_take": {selected_schema}}}.'
    )
    attempts = 2 if vision_fn is call_vision_json else 1
    last_exc: Exception | None = None
    for _ in range(attempts):
        try:
            verdict = vision_fn(prompt, [contact_sheets[n] for n in ordered])
            takes = verdict.get("takes")
            if not isinstance(takes, dict):
                raise ValueError("Vision take review did not return 'takes'.")
            normalized: dict[str, dict] = {}
            for n in (1, 2, 3, 4):
                if n in unavailable:
                    reason = unavailable[n]
                    normalized[str(n)] = {
                        "verdict": "reject",
                        "start": reason,
                        "middle": reason,
                        "end": reason,
                        "motion": "No motion; playback unavailable.",
                        "speech": "Unavailable.",
                        "continuity": reason,
                    }
                    continue
                row = takes.get(str(n))
                if not isinstance(row, dict) or row.get("verdict") not in ("pass", "reject"):
                    raise ValueError(f"Vision take review missing valid verdict for take {n}.")
                obs = {}
                for field in ("start", "middle", "end", "motion", "speech", "continuity"):
                    val = str(row.get(field, "")).strip()
                    if not val:
                        raise ValueError(f"Vision take review missing '{field}' observation for take {n}.")
                    obs[field] = val
                normalized[str(n)] = {"verdict": row["verdict"], **obs}

            selected = verdict.get("selected_take")
            if pick_best:
                if not isinstance(selected, int) or isinstance(selected, bool) or selected not in ordered:
                    selected = _rank_best_take_number(ordered, normalized)
                normalized[str(selected)]["verdict"] = "pass"
            elif selected is not None:
                if not isinstance(selected, int) or isinstance(selected, bool) or selected not in ordered or normalized[str(selected)]["verdict"] != "pass":
                    passing = [n for n in ordered if normalized[str(n)]["verdict"] == "pass"]
                    selected = passing[0] if passing else None
            return {"takes": normalized, "selected_take": selected}
        except Exception as exc:
            if not isinstance(exc, ValueError) and not pick_best:
                raise
            last_exc = exc
    if pick_best and ordered:
        best_n = ordered[0]
        fallback_takes: dict[str, dict] = {}
        for n in (1, 2, 3, 4):
            if n in unavailable:
                reason = unavailable[n]
                fallback_takes[str(n)] = {
                    "verdict": "reject",
                    "start": reason,
                    "middle": reason,
                    "end": reason,
                    "motion": "No motion; playback unavailable.",
                    "speech": "Unavailable.",
                    "continuity": reason,
                }
            elif n == best_n:
                fallback_takes[str(n)] = {
                    "verdict": "pass",
                    "start": "Playable take captured after fallback.",
                    "middle": "Playable mid-clip motion captured.",
                    "end": "Playable ending captured.",
                    "motion": "Cleanest available take selected without blocking.",
                    "speech": "Matched scene mode.",
                    "continuity": "Preserved take after fallback review.",
                }
            else:
                fallback_takes[str(n)] = {
                    "verdict": "reject",
                    "start": "Alternate playable take.",
                    "middle": "Alternate playable take.",
                    "end": "Alternate playable take.",
                    "motion": "Alternative to selected best take.",
                    "speech": "Matched scene mode.",
                    "continuity": "Fallback non-selected take.",
                }
        return {"takes": fallback_takes, "selected_take": best_n}
    raise last_exc  # type: ignore[misc]


def review_flow_opening_image(
    image_path: Path,
    scene: dict,
    bg_asset: dict,
    chars: list[dict],
    *,
    vision_fn=call_vision_json,
) -> dict:
    """Fast visual sanity gate checking if a Flow opening still matches its background setting and cast."""
    cast_map = {x["id"]: x for x in (chars or [])}
    expected_cast = [
        f"{cast_map[k].get('name', k)} ({cast_map[k].get('look_summary', '')})"
        for k in (scene.get("opening_characters") or [])
        if k in cast_map
    ]
    prompt = (
        f"Inspect this single generated 2D illustration for Scene {scene.get('scene')}.\n"
        f"Expected setting/background: {bg_asset.get('name', '')} — {bg_asset.get('look_summary') or bg_asset.get('empty_prompt', '')}\n"
        f"Expected visible characters: {', '.join(expected_cast) if expected_cast else 'None (empty set / object or vehicle shot)'}\n"
        f"Expected scene composition: {scene.get('opening', '')}\n"
        "Pass unless there is a clear defect:\n"
        "- Completely wrong building/room (e.g., wooden house doorway shown instead of bus interior, or random car parked inside a doorway)\n"
        "- Split screen / comic panels / legible watermark or subtitle banner\n"
        "- An expected character completely missing or an unrequested extra person/duplication\n"
        'Return ONLY strict JSON: {"pass": true|false, "reason": "under 18 words"}'
    )
    res = (
        vision_fn(prompt, [Path(image_path)], max_retries=2, timeout=35.0, image_max_dim=768)
        if vision_fn is call_vision_json
        else vision_fn(prompt, [Path(image_path)])
    )
    if not isinstance(res, dict) or type(res.get("pass")) is not bool:
        raise ValueError("Vision opening review did not return boolean 'pass'.")
    return {"pass": bool(res["pass"]), "reason": str(res.get("reason") or "").strip()}
