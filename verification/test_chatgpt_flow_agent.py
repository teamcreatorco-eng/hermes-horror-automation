"""End-to-end tests for ChatGPT prompt authoring, 3-idea Telegram intake, Flow Agent ZIP, and audio mixing."""
from contextlib import contextmanager
import json
from pathlib import Path
import random
import shutil
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from PIL import Image

from runtime import (
    browser_session,
    chatgpt_prompts as cp,
    chatgpt_runner,
    flow_agent_runner,
    intake_callbacks,
    production_tools,
    run_lifecycle as lifecycle,
    tts_runner,
    ui_selectors as selectors,
)
from runtime.visual_prompts import compile_plan
from studio import cli, core as c, editor, gallery


def _make_png(path: Path, color=(40, 20, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 36), color).save(path, format="PNG")
    return path


def _make_mp4(path: Path, *, with_audio: bool = True, dur: str = "1.00") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if with_audio:
        editor.ff([
            "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", dur, "-c:v", "libx264", "-profile:v", "high", "-level:v", "3.1",
            "-pix_fmt", "yuv420p", "-c:a", "aac", path,
        ])
    else:
        editor.ff([
            "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
            "-t", dur, "-c:v", "libx264", "-profile:v", "high", "-level:v", "3.1",
            "-pix_fmt", "yuv420p", path,
        ])
    return path


def _make_wav(path: Path, *, dur: str = "0.60") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    editor.ff([
        "-v", "error", "-f", "lavfi", "-i", "sine=frequency=520:sample_rate=48000",
        "-t", dur, "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", path,
    ])
    return path


SAMPLE_IDEAS_REPLY = """
1. **भूतिया बस (Bhutiya Bus)**
• Hindi Title: भूतिया बस (Bhutiya Bus)
• One-line English hook: Every night at midnight the last bus returns to the exact same stop with passengers who died ten years ago.
• Brief: Sana misses her hostel bus and boards an empty rusted bus in the pouring rain, only to realize the silent passengers repeat her own actions every loop.
• Core hook: FEAR + CURIOSITY
• Monster/Entity: Faceless Bus Driver Spirit

2. **पीपल की परछाईं (Peepal Ki Parchhayi)**
• Hindi Title: पीपल की परछाईं (Peepal Ki Parchhayi)
• One-line English hook: Whoever breaks a twig from the cursed village peepal tree hears footsteps behind them until midnight.
• Brief: Young teacher Kabir takes shelter under an ancient peepal tree during a storm and takes an amulet home.
• Core hook: DREAD + TABOO
• Monster/Entity: Peepal Chudail

3. **शापित पायज़ेब (Shapit Payzeb)**
• Hindi Title: शापित पायज़ेब (Shapit Payzeb)
• One-line English hook: Every night the locked iron trunk inside the old mansion echoes with the chime of silver anklets.
• Brief: Newlywed Meera discovers an heirloom trunk hidden behind the courtyard storeroom wall.
• Core hook: SHOCK + DREAD
• Monster/Entity: Pret-Aatma
""".strip()

SAMPLE_STORY_REPLY = """
रात के बारह बज चुके थे। पीपल के पेड़ के नीचे ठंडी हवा चल रही थी। "कबीर... पीछे मुड़कर मत देखना।" तभी अंधेरे में पायल की आवाज़ गूँज उठी।
""".strip()

SAMPLE_CHARS_REPLY = """
1. NAME: Kabir
2. ASSET TAG – @CHAR-01-KABIR
3. REFERENCE-SHEET IMAGE PROMPT:
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, Indian character design, 26-year-old lean Indian man with wheatish skin, short messy black hair, thin spectacles, worn brown woollen jacket over olive kurta, neutral 3/4 reference pose, neutral grey studio background, flat 2D vector art, no text, no watermark, --ar 16:9

1. NAME: Peepal Chudail
2. ASSET TAG – @CHAR-02-CHUDAIL
3. REFERENCE-SHEET IMAGE PROMPT:
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, pale greenish-grey skin, long messy black hair, glowing white eyes, tattered deep-red saree, eerie cold under-glow, neutral 3/4 reference pose, neutral grey studio background, flat 2D vector art, no text, no watermark, --ar 16:9

CHARACTER TAG TABLE:
| Tag | Name | One-line Look |
| @CHAR-01-KABIR | Kabir | 26-yr Indian man in glasses and brown jacket over olive kurta |
| @CHAR-02-CHUDAIL | Peepal Chudail | pale-grey skin, long messy black hair, glowing white eyes, tattered red saree |

All character sheets ready. Upload + tag in Flow, then proceed to Step 3B.
""".strip()

SAMPLE_BGS_REPLY = """
1. LOCATION NAME: Peepal Road
2. ASSET TAG – #BGD-01-PEEPAL-ROAD
3. EMPTY BACKGROUND-PLATE IMAGE PROMPT:
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, desolate Indian village road beneath an ancient peepal tree at midnight mist, empty stone shrine base, empty set with no people, no ghosts, flat 2D vector art, no text, no watermark, --ar 16:9

1. LOCATION NAME: Courtyard Lane
2. ASSET TAG – #BGD-02-COURTYARD-LANE
3. EMPTY BACKGROUND-PLATE IMAGE PROMPT:
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, misty village lane behind a weathered courtyard wall with wooden pillar and cold teal fog, empty set with no people, no characters, no silhouettes, flat 2D vector art, no text, no watermark, --ar 16:9

1. LOCATION NAME: Courtyard Gate
2. ASSET TAG – #BGD-03-COURTYARD-GATE
3. EMPTY BACKGROUND-PLATE IMAGE PROMPT:
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, empty moonlit courtyard threshold and iron-barred gate at dawn mist, scattered silver pebbles near heavy wooden doorway, empty set with no people, no characters, flat 2D vector art, no text, no watermark, --ar 16:9

BACKGROUND TAG TABLE:
| Tag | Location | One-line Look |
| #BGD-01-PEEPAL-ROAD | Peepal Road | Desolate moonlit village road under ancient peepal tree |
| #BGD-02-COURTYARD-LANE | Courtyard Lane | Misty village lane behind weathered courtyard wall and pillar |
| #BGD-03-COURTYARD-GATE | Courtyard Gate | Empty moonlit courtyard threshold and wooden gate |

All background plates ready. Upload + tag in Flow, then proceed to Step 3C.
""".strip()

SAMPLE_ANIM_PART1 = """
Duration: 1 min | Minimum Scenes: 7 | Generating: 3

SCENE 1 — Peepal Night
**TIMESTAMP:** 00:00 – 00:07 (7 sec)
**ASSETS:** #BGD-01-PEEPAL-ROAD + @CHAR-01-KABIR
**SPEAKER:** NARRATOR (layer voiceover in editing)
---
STILL IMAGE PROMPT (generate first, use as first frame)
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, desolate village road under an ancient peepal tree in midnight mist, @CHAR-01-KABIR standing tight with fear holding an iron lantern, wide shot, cold teal-blue moonlight and warm lantern glow, flat 2D vector art, no text, no watermark, --ar 16:9.
---
## ANIMATION + AUDIO PROMPT
### SYSTEM & ENVIRONMENT
**CLIP LENGTH:** 7 seconds
**STYLE ANCHOR:**
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading. Maintain 100% flat 2D vector art aesthetics.
**ACTIVE ENVIRONMENT:**
Desolate village road under ancient peepal tree
**ACTIVE CHARACTERS:**
@CHAR-01-KABIR
---
### VISUAL ACTION & CAMERA
**SCENE ACTION:**
Slow push-in toward @CHAR-01-KABIR holding a flickering lantern as mist creeps past his boots.
**PHYSICS/EFFECTS:**
Lantern flame trembles and peepal leaves rustle in cold breeze.
---
### LIP-SYNC CONTROL & AUDIO
**[LIP-SYNC LOCK]:**
No character speaks. Mouths remain calm and closed.
**AUDIO PROTOCOL:**
No voice synthesis.
**SOUND DESIGN:**
Low howling wind and distant owl hoot. *(Narrator VO "रात के बारह बज चुके थे। पीपल के पेड़ के नीचे ठंडी हवा चल रही थी।" layered in editing.)*
---
### NEGATIVE RESTRICTIONS
- NO photorealism
- NO 3D rendering
- NO text overlays
- NO watermarks
""".strip()

SAMPLE_ANIM_PART2 = """
SCENE 2 — The Whisper Behind
**TIMESTAMP:** 00:07 – 00:14 (7 sec)
**ASSETS:** #BGD-02-COURTYARD-LANE + @CHAR-01-KABIR, @CHAR-02-CHUDAIL
**SPEAKER:** @CHAR-02-CHUDAIL
---
STILL IMAGE PROMPT (generate first, use as first frame)
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, misty village lane behind a courtyard wall, @CHAR-01-KABIR frozen mid-step while @CHAR-02-CHUDAIL hovers behind a pillar with glowing white eyes, medium two-shot, cold teal fog and eerie under-lighting, flat 2D vector art, no text, no watermark, --ar 16:9.
---
## ANIMATION + AUDIO PROMPT
### SYSTEM & ENVIRONMENT
**CLIP LENGTH:** 7 seconds
**STYLE ANCHOR:**
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading. Maintain 100% flat 2D vector art aesthetics.
**ACTIVE ENVIRONMENT:**
Misty village lane behind courtyard wall
**ACTIVE CHARACTERS:**
@CHAR-01-KABIR, @CHAR-02-CHUDAIL
---
### VISUAL ACTION & CAMERA
**SCENE ACTION:**
Medium two-shot. @CHAR-02-CHUDAIL drifts slightly forward as her jaw moves in an eerie whisper behind @CHAR-01-KABIR.
**PHYSICS/EFFECTS:**
Cold teal fog swirls around tattered red saree hems.
---
### LIP-SYNC CONTROL & AUDIO
**[LIP-SYNC LOCK]:**
Only @CHAR-02-CHUDAIL's mouth animates to the dialogue. @CHAR-01-KABIR keeps mouth closed.
**AUDIO PROTOCOL:**
Native Indian voice synthesis only.
**SPEAKER IDENTITY:**
Spectral female entity, hollow chilling whisper.
**LINGUISTIC CONSTRAINT:**
100% native Indian accent.
**DIALOGUE (DEVANAGARI ONLY):**
"कबीर... पीछे मुड़कर मत देखना।"
**SOUND DESIGN:**
Soft spectral wind beneath whisper.
---
### NEGATIVE RESTRICTIONS
- NO photorealism
- NO speech by Kabir
- NO watermarks

---

SCENE 3 — Payal Chime
**TIMESTAMP:** 00:14 – 00:20 (6 sec)
**ASSETS:** #BGD-03-COURTYARD-GATE
**SPEAKER:** none
---
STILL IMAGE PROMPT (generate first, use as first frame)
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, empty moonlit courtyard threshold with scattered silver anklet beads glinting near heavy wooden door, low-angle close shot, cold indigo-teal shadows, flat 2D vector art, no text, no watermark, --ar 16:9.
---
## ANIMATION + AUDIO PROMPT
### SYSTEM & ENVIRONMENT
**CLIP LENGTH:** 6 seconds
**STYLE ANCHOR:**
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading.
**ACTIVE ENVIRONMENT:**
Empty moonlit courtyard threshold
**ACTIVE CHARACTERS:**
none
---
### VISUAL ACTION & CAMERA
**SCENE ACTION:**
Slow tilt up from glinting silver anklet beads as door shadow stretches across doorway floor.
**PHYSICS/EFFECTS:**
Moonlight flickers over wet courtyard stones.
---
### LIP-SYNC CONTROL & AUDIO
**[LIP-SYNC LOCK]:**
No characters speak.
**AUDIO PROTOCOL:**
SFX only.
**SOUND DESIGN:**
Sharp silver anklet jingle echoing in dark courtyard.
---
### NEGATIVE RESTRICTIONS
- NO characters visible
- NO watermarks

---

SCENE 4 — Courtyard Dawn
**TIMESTAMP:** 00:20 – 00:27 (7 sec)
**ASSETS:** #BGD-03-COURTYARD-GATE + @CHAR-01-KABIR
**SPEAKER:** NARRATOR (layer voiceover in editing)
---
STILL IMAGE PROMPT (generate first, use as first frame)
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, empty courtyard gate at dawn mist, @CHAR-01-KABIR standing pale outside gate looking back, wide shot, flat 2D vector art, no text, no watermark, --ar 16:9.
---
## ANIMATION + AUDIO PROMPT
### SYSTEM & ENVIRONMENT
**CLIP LENGTH:** 7 seconds
**STYLE ANCHOR:**
2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading.
**ACTIVE ENVIRONMENT:**
Courtyard gate at dawn mist
**ACTIVE CHARACTERS:**
@CHAR-01-KABIR
---
### VISUAL ACTION & CAMERA
**SCENE ACTION:**
Wide shot. @CHAR-01-KABIR backs slowly away from gate as morning mist rises.
**PHYSICS/EFFECTS:**
Pale mist drifts past gate bars.
---
### LIP-SYNC CONTROL & AUDIO
**[LIP-SYNC LOCK]:**
Mouth closed.
**AUDIO PROTOCOL:**
No voice synthesis.
**SOUND DESIGN:**
Distant temple bell in mist. *(Narrator VO "सुबह तक दरवाज़ा बंद हो चुका था।" layered in editing.)*
---
### NEGATIVE RESTRICTIONS
- NO photorealism
- NO watermarks
""".strip()


class _FakeLocator:
    def __init__(self, page, selector: str):
        self.page = page
        self.selector = selector
        self.first = self

    def count(self) -> int:
        return self.page.loc_count(self.selector)

    def nth(self, idx: int):
        return self

    def is_visible(self) -> bool:
        return self.count() > 0

    def is_enabled(self) -> bool:
        return self.count() > 0

    def bounding_box(self):
        return {"x": 1150, "y": 40, "width": 120, "height": 32}

    def evaluate(self, script: str, *args):
        if "tagName" in script:
            return "TEXTAREA"
        return ""

    def click(self, timeout: int = 0) -> None:
        self.page.on_click(self.selector)

    def fill(self, text: str, timeout: int = 0) -> None:
        self.page.filled_text = text

    def input_value(self) -> str:
        return self.page.filled_text

    def inner_text(self) -> str:
        return self.page.filled_text

    def press(self, key: str) -> None:
        self.page.on_click("button[aria-label='Start generation']")


class _FakeChatGPTPage:
    def __init__(self):
        self.url = "https://chatgpt.com/"
        self.prompts: list[str] = []
        self.turns: list[str] = []
        self.filled_text = ""
        self.continue_pending = False
        self.continue_clicks = 0
        self._closed = False

    def is_closed(self) -> bool:
        return self._closed

    def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url

    def bring_to_front(self) -> None:
        pass

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def locator(self, selector: str):
        return _FakeLocator(self, selector)

    def loc_count(self, selector: str) -> int:
        if "login" in selector.lower() and "prompt-textarea" not in selector:
            return 0
        if "stop-button" in selector or "Stop streaming" in selector:
            return 0
        if "Continue generating" in selector:
            return 1 if self.continue_pending else 0
        if "prompt-textarea" in selector or "Send" in selector or "send-button" in selector:
            return 1
        return 0

    def on_click(self, selector: str) -> None:
        if "Continue generating" in selector:
            self.continue_pending = False
            self.continue_clicks += 1
            self.turns[-1] = self.turns[-1] + "\n\n" + SAMPLE_ANIM_PART2
            return
        if "send" in selector.lower() or "Send" in selector:
            text = self.filled_text
            self.prompts.append(text)
            if "METHOD A" in text:
                self.url = "https://chatgpt.com/c/conv-hindi-999"
                self.turns.append(SAMPLE_IDEAS_REPLY)
            elif "Word Count:" in text:
                self.turns.append(SAMPLE_STORY_REPLY)
            elif "REFERENCE-SHEET IMAGE PROMPT" in text:
                self.turns.append(SAMPLE_CHARS_REPLY)
            elif "EMPTY BACKGROUND-PLATE IMAGE PROMPT" in text:
                self.turns.append(SAMPLE_BGS_REPLY)
            elif "Break the script into ~5" in text or "Break the script into 6" in text:
                self.continue_pending = True
                self.turns.append(SAMPLE_ANIM_PART1)

    def evaluate(self, script: str, *args):
        if "data-message-author-role" in script:
            return list(self.turns)
        if "cloudflare" in script or "innerText" in script:
            return "ChatGPT"
        return ""


class _FakeDownloadObj:
    def __init__(self, src_zip: Path):
        self.src_zip = src_zip
        self.suggested_filename = src_zip.name

    def save_as(self, dest: str) -> None:
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.src_zip, dest)


class _FakeDownloadCM:
    def __init__(self, src_zip: Path):
        self.value = _FakeDownloadObj(src_zip)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeFlowAgentPage:
    def __init__(self, export_zip: Path):
        self.url = "https://flow.google.com/"
        self.export_zip = export_zip
        self.agent_on = False
        self.side_open = False
        self.menu_open = False
        self.filled_text = ""
        self.sent_prompts: list[str] = []
        self.media_items: list[dict] = []

    def is_closed(self) -> bool:
        return False

    def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url

    def bring_to_front(self) -> None:
        pass

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def wait_for_url(self, pat, timeout: int = 0) -> None:
        self.url = "https://flow.google.com/project/agent-proj-001"

    def locator(self, selector: str):
        return _FakeLocator(self, selector)

    def loc_count(self, selector: str) -> int:
        if "New project" in selector and "/project/" not in self.url:
            return 1
        if "Flow agent" in selector:
            return 1
        if "Use side panel" in selector:
            return 1 if (self.agent_on and not self.side_open) else 0
        if "side_panel_open_marker" in selector or "right_panel_close" in selector or "Open session history" in selector:
            return 1 if self.side_open else 0
        if "Add new" in selector:
            return 0
        if "What do you want to create?" in selector or "Start generation" in selector:
            return 1 if (self.side_open or "/project/" in self.url) else 0
        if "More options" in selector:
            return 1 if "/project/" in self.url else 0
        if "Download project" in selector:
            return 1 if self.menu_open else 0
        return 0

    def on_click(self, selector: str) -> None:
        if "New project" in selector:
            self.url = "https://flow.google.com/project/agent-proj-001"
        elif "Flow agent" in selector:
            self.agent_on = not self.agent_on
        elif "Use side panel" in selector:
            self.side_open = True
        elif "More options" in selector:
            self.menu_open = True
        elif "Download project" in selector:
            self.menu_open = False
        elif "Start generation" in selector:
            text = self.filled_text
            self.sent_prompts.append(text)
            if "@CHAR-01-KABIR" in text and "scene 1" not in text.lower() and "empty background plate" not in text.lower():
                self.media_items.extend([
                    {"media_id": "m-c1", "src": "https://flow.google.com/c1", "src_key": "c1", "label": "@CHAR-01-KABIR"},
                    {"media_id": "m-c2", "src": "https://flow.google.com/c2", "src_key": "c2", "label": "@CHAR-02-CHUDAIL"},
                ])
            elif "empty background plate" in text.lower() and "scene 1" not in text.lower():
                self.media_items.extend([
                    {"media_id": "m-b1", "src": "https://flow.google.com/b1", "src_key": "b1", "label": "#BGD-01-PEEPAL-ROAD"},
                    {"media_id": "m-b2", "src": "https://flow.google.com/b2", "src_key": "b2", "label": "#BGD-02-COURTYARD-LANE"},
                    {"media_id": "m-b3", "src": "https://flow.google.com/b3", "src_key": "b3", "label": "#BGD-03-COURTYARD-GATE"},
                ])
            elif "rename every single generated scene image" in text.lower():
                self.media_items.extend([
                    {"media_id": "m-s1", "src": "https://flow.google.com/s1", "src_key": "s1", "label": "scene 1"},
                    {"media_id": "m-s2", "src": "https://flow.google.com/s2", "src_key": "s2", "label": "scene 2"},
                    {"media_id": "m-s3", "src": "https://flow.google.com/s3", "src_key": "s3", "label": "scene 3"},
                    {"media_id": "m-s4", "src": "https://flow.google.com/s4", "src_key": "s4", "label": "scene 4"},
                ])

    def expect_download(self, timeout: int = 0):
        return _FakeDownloadCM(self.export_zip)

    def evaluate(self, script: str, *args):
        if "data-media-id" in script:
            return list(self.media_items)
        if "progressbar" in script:
            return False
        if "tagName" in script:
            return "DIV"
        return ""


class ChatGPTAndFlowAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = self.root / ".local"
        self.projects = self.root / "projects"
        self.local.mkdir(parents=True, exist_ok=True)
        self.projects.mkdir(parents=True, exist_ok=True)
        for name, val in (("ROOT", self.root), ("LOCAL", self.local), ("PROJECTS", self.projects)):
            p = patch.object(c, name, val)
            p.start()
            self.addCleanup(p.stop)
        (self.root / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz\nTELEGRAM_ALLOWED_USERS=42\n",
            encoding="utf-8",
        )
        cfg = {
            "preferences": {"skip_intro": True, "audio_provider": "google-ai-studio", "voices": {"NARRATOR": {"provider": "google-ai-studio", "id": "Riko", "name": "Riko"}}},
            "browser": {
                s: {"url": f"https://{s}.example/", "observed_at": c.now()}
                for s in ("flow", "vibes", "google-ai-studio", "chatgpt")
            },
            "voices": {"google-ai-studio": {"provider": "google-ai-studio", "observed_at": c.now(), "account_scope": "test", "partial": True, "voices": [{"id": "Riko", "name": "Riko"}]}},
        }
        c.save(self.local / "config.json", cfg)

    def test_category_rotation_and_verbatim_prompt_templates(self):
        rng = random.Random(7)
        picks = [cp.pick_category(rng=rng) for _ in range(5)]
        self.assertEqual(5, len(set(picks)))

        idea_p = cp.render_idea_prompt(picks[0], idea_count=3)
        self.assertIn(f"[METHOD A — Category: {picks[0]}]", idea_p)
        self.assertIn("Give me 3 story ideas.", idea_p)

        story_p = cp.render_story_prompt(
            {"title": "भूतिया बस (Bhutiya Bus)", "hook": "Midnight bus loop", "monster": "Driver"},
            duration_seconds=120,
            language="Hinglish",
        )
        self.assertIn("Language: Hinglish", story_p)
        self.assertIn("Duration: 2 min", story_p)
        self.assertIn("Word Count: 300 words", story_p)

        anim_p = cp.render_animation_prompt(duration_seconds=60)
        self.assertIn("Duration: 1 min | Minimum Scenes: 7 |", anim_p)

    async def test_chatgpt_ideas_telegram_buttons_and_continue_generating_build(self):
        proj_dir = self.projects / "cgpt-demo"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)

        fake_cgpt = _FakeChatGPTPage()

        @contextmanager
        def fake_open(*args, **kwargs):
            dl = self.local / "downloads"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_cgpt]), dl

        sent_tg = []

        def fake_tg(self_api, method, data=None, files=None):
            sent_tg.append((method, dict(data or {})))
            return {"message_id": 880 + len(sent_tg)}

        with patch("runtime.chatgpt_runner.open_session", fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=fake_cgpt), \
             patch("runtime.intake_callbacks.Telegram.call", fake_tg):
            ideas_res = chatgpt_runner.generate_ideas(plan_path, category="Village Folk Horror", idea_count=3, poll_seconds=0.01)

        self.assertTrue(ideas_res["telegram_sent"])
        self.assertEqual("https://chatgpt.com/c/conv-hindi-999", ideas_res["thread_url"])
        self.assertEqual(3, len(ideas_res["ideas"]))
        markup = json.loads(sent_tg[0][1]["reply_markup"])
        self.assertEqual(["Pick Idea 1", "Pick Idea 2", "Pick Idea 3"], [b["text"] for b in markup["inline_keyboard"][0]])

        # Tap "Pick Idea 2" -> verifies callback routes to chatgpt-build --idea idea-2 -> flow-agent
        ctrl = c.read(lifecycle.control_file())
        adapter = NS(
            _is_callback_user_authorized=lambda *a, **k: True,
            build_source=lambda **k: NS(platform="telegram", **k),
            handle_message=AsyncMock(),
        )
        pick_q = NS(
            data=f"hi:{ctrl['options_token']}:i:2",
            id="qi2",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=sent_tg[0][1].get("message_id", 881), message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        with patch.dict("sys.modules", {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await intake_callbacks.handle(adapter, NS(callback_query=pick_q, update_id=50))
        dispatched = adapter.handle_message.call_args.args[0].text
        self.assertIn("chatgpt-build", dispatched)
        self.assertIn("--idea idea-2", dispatched)
        self.assertIn("flow-agent", dispatched)

        # Build Steps 3, 4, (skip 5), 6 in same ChatGPT thread + auto-click Continue generating
        with patch("runtime.chatgpt_runner.open_session", fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=fake_cgpt):
            build_res = chatgpt_runner.build_from_chatgpt(plan_path, idea_choice="idea-2", timeout_seconds=12, poll_seconds=0.01)

        self.assertEqual(1, fake_cgpt.continue_clicks)
        self.assertEqual(2, build_res["characters"])
        self.assertEqual(3, build_res["backgrounds"])
        self.assertEqual(4, build_res["scenes"])

        saved_plan = c.read(plan_path)
        self.assertEqual(3, len(saved_plan["backgrounds"]))
        self.assertEqual("BG-01-PEEPAL-ROAD", saved_plan["scenes"][0]["background"])
        self.assertEqual("BG-02-COURTYARD-LANE", saved_plan["scenes"][1]["background"])
        self.assertEqual("BG-03-COURTYARD-GATE", saved_plan["scenes"][2]["background"])
        self.assertEqual(["narration", "native", "ambient", "narration"], [s["audio_mode"] for s in saved_plan["scenes"]])
        self.assertEqual("NARRATOR", saved_plan["script"][0]["speaker"])
        self.assertEqual("CHAR-02-CHUDAIL", saved_plan["script"][1]["speaker"])
        self.assertEqual("NONE", saved_plan["script"][2]["speaker"])

        compiled = c.read(proj_dir / "visual-prompts.json")
        self.assertIn("BG-01-PEEPAL-ROAD", compiled["images"])
        self.assertEqual(["BG-01-PEEPAL-ROAD", "CHAR-01-KABIR"], compiled["images"]["opening-001"]["references"])
        self.assertEqual(["#BGD-01-PEEPAL-ROAD", "@CHAR-01-KABIR"], compiled["images"]["opening-001"]["tags"])
        # Verbatim ChatGPT prompts preserved (including lip-sync / negative restrictions / Narrator VO quotes).
        self.assertIn("[LIP-SYNC LOCK]", compiled["motions"]["2"]["prompt"])
        self.assertIn("कबीर... पीछे मुड़कर मत देखना।", compiled["motions"]["2"]["prompt"])

        # Prepare mock Flow project export ZIP containing @CHAR-01-KABIR, #BGD-01..03, scene 1..4
        zip_file = self.root / "flow-export.zip"
        src_imgs = self.root / "zip_src"
        _make_png(src_imgs / "@CHAR-01-KABIR.png", (10, 20, 30))
        _make_png(src_imgs / "#BGD-01-PEEPAL-ROAD.png", (12, 24, 36))
        _make_png(src_imgs / "#BGD-02-COURTYARD-LANE.png", (14, 28, 42))
        _make_png(src_imgs / "#BGD-03-COURTYARD-GATE.png", (16, 32, 48))
        _make_png(src_imgs / "scene 1.png", (20, 40, 60))
        _make_png(src_imgs / "scene 2.png", (50, 40, 20))
        _make_png(src_imgs / "scene 3.png", (70, 20, 20))
        _make_png(src_imgs / "scene 4.png", (90, 60, 20))
        with zipfile.ZipFile(zip_file, "w") as zf:
            for item in src_imgs.glob("*.png"):
                zf.write(item, arcname=item.name)

        fake_flow = _FakeFlowAgentPage(zip_file)

        @contextmanager
        def fake_flow_open(*args, **kwargs):
            dl = self.local / "downloads"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_flow]), dl

        gallery_calls = []

        def fake_gal_tg(self_api, method, data=None, files=None):
            gallery_calls.append((method, dict(data or {}), bool(files)))
            if method == "sendMediaGroup":
                media = json.loads((data or {}).get("media") or "[]")
                return [{"message_id": 900 + len(gallery_calls) + i} for i in range(max(1, len(media)))]
            return {"message_id": 900 + len(gallery_calls)}

        with patch("runtime.flow_agent_runner.open_session", fake_flow_open), \
             patch("runtime.flow_agent_runner.select_page", return_value=fake_flow), \
             patch("runtime.flow_agent_runner.Telegram.call", fake_gal_tg), \
             patch("runtime.notifications.Telegram.call", fake_gal_tg):
            flow_res = flow_agent_runner.run_flow_agent(plan_path, timeout_seconds=12, poll_seconds=0.01)

        self.assertEqual("agent", flow_res["flow_mode"])
        self.assertTrue(fake_flow.side_open)
        self.assertEqual(3, len(fake_flow.sent_prompts))
        self.assertIn("#BGD-01-PEEPAL-ROAD", fake_flow.sent_prompts[1])
        self.assertIn("background: #BGD-01-PEEPAL-ROAD | characters: @CHAR-01-KABIR", fake_flow.sent_prompts[2])
        self.assertIn("rename every single generated scene image strictly as scene 1", fake_flow.sent_prompts[2].lower())

        # Verify gallery Continue -> selective TTS (only NARRATOR Scenes 1 & 4!) -> Video Editor preserves Scenes 2 & 3 native/ambient audio!
        _, plan_doc, st = c.project(plan_path)
        gal = c.read(proj_dir / "scene-gallery.json")
        st["gallery"] = {"id": gal["id"], "status": "continued", "at": c.now()}

        # Import winning video clips for all 4 scenes (matching 720p H.264 format + passing reviews)
        vid_src = _make_mp4(self.root / "clip.mp4", with_audio=True, dur="1.00")
        p_hash = c.plan_hash(plan_doc)
        for n in (1, 2, 3, 4):
            inp_fp = c.input_fingerprint(plan_path, plan_doc, st, n)
            rev = {
                "url": f"https://vibes.ai/projects/p1/content/b1-content-{n}",
                "verdict": "pass",
                "reviewed_by": "agent",
                "full_playback": True,
                "observations": {"start": "ok", "middle": "ok", "end": "ok", "motion": "smooth", "speech": "ok", "continuity": "ok"},
                "native_sync_verified": plan_doc["scenes"][n - 1]["audio_mode"] == "native",
                "speech_only_verified": plan_doc["scenes"][n - 1]["audio_mode"] == "native",
                "input_sha256": inp_fp,
                "plan_sha256": p_hash,
                "at": c.now(),
            }
            st.setdefault("reviews", {}).setdefault(str(n), {})["b1"] = {
                "1": rev,
                "2": {"url": "", "verdict": "reject", "reviewed_by": "agent", "full_playback": False, "observations": {k: "x" for k in ("start", "middle", "end", "motion", "speech", "continuity")}, "input_sha256": inp_fp, "plan_sha256": p_hash, "at": c.now()},
                "3": {"url": "", "verdict": "reject", "reviewed_by": "agent", "full_playback": False, "observations": {k: "x" for k in ("start", "middle", "end", "motion", "speech", "continuity")}, "input_sha256": inp_fp, "plan_sha256": p_hash, "at": c.now()},
                "4": {"url": "", "verdict": "reject", "reviewed_by": "agent", "full_playback": False, "observations": {k: "x" for k in ("start", "middle", "end", "motion", "speech", "continuity")}, "input_sha256": inp_fp, "plan_sha256": p_hash, "at": c.now()},
            }
            v_item = c.import_file(plan_path, vid_src, "videos", f"scene-{n:03}-take-1")
            v_item.update(batch="b1", take=1, provider="vibes", source_url=rev["url"], review_sha256=c.plan_hash(rev), plan_sha256=p_hash)
            st.setdefault("selections", {})[str(n)] = v_item

        # Import WAV ONLY for Scenes 1 & 4 (NARRATOR); verify ready/editor require NO audio files for Scene 2 (native) or Scene 3 (ambient)!
        wav1 = _make_wav(self.root / "narr-1.wav", dur="0.60")
        voice = {"provider": "google-ai-studio", "id": "Riko", "name": "Riko", "plan_sha256": p_hash, "chosen_at": c.now()}
        st["voices"] = {"NARRATOR": voice}
        for n in (1, 4):
            aud = c.import_file(plan_path, wav1, "audio", f"scene-{n:03}")
            aud.update(
                plan_sha256=p_hash,
                voice=voice.copy(),
                text_sha256=__import__("hashlib").sha256(plan_doc["script"][n - 1]["text"].encode()).hexdigest(),
                verified_by="agent",
                evidence="clean wav",
            )
            st.setdefault("audio", {})[str(n)] = aud
        c.update(plan_path, st)

        _, plan_doc, st = c.project(plan_path)
        self.assertTrue(c.ready(plan_path, plan_doc, st))

        delivery = editor.render(plan_path, plan_doc, st)
        report = c.read(delivery["edit_report"])
        self.assertEqual("narration", report["scenes"][0]["mode"])
        self.assertTrue(report["scenes"][0].get("mixed_ambient_bed"))
        self.assertEqual("native", report["scenes"][1]["mode"])
        self.assertEqual("ambient", report["scenes"][2]["mode"])
        self.assertEqual("narration", report["scenes"][3]["mode"])
        self.assertTrue(Path(delivery["video_path"]).is_file())

    def test_modern_chatgpt_dil_dom_and_multiline_ideas_parser(self):
        real_reply = (
            "3 Horror Story Ideas — Haunted Stepwell / Andheri Baori\n\n"
            "1. आखिरी सीढ़ी पर बैठी चुड़ैल\n"
            "Transliteration: Aakhiri Seedhi Par Baithi Chudail\n"
            "Hook: Every night a man hears crying from an abandoned baori.\n"
            "Story Brief:\n"
            "A poor delivery boy takes a shortcut through an old stepwell and hears someone calling his nickname.\n"
            "Core Hook: FEAR + CURIOSITY + SHOCK\n"
            "Entity Archetype: Baori ki Chudail / Ulte Pairon Wali Dayaan\n\n"
            "2. बावड़ी के नीचे कौन रोता है?\n"
            "Transliteration: Baori Ke Neeche Kaun Rota Hai?\n"
            "Hook: A child's voice echoes from beneath a dried-up baori.\n"
            "Story Brief:\n"
            "A widowed mother moves home with her daughter who hears crying beneath the stone stairs.\n"
            "Core Hook: DREAD + FEAR\n"
            "Entity Archetype: Balika ki Bhatakti Rooh\n\n"
            "3. तांत्रिक का बावड़ी वाला श्राप\n"
            "Transliteration: Tantrik Ka Baori Wala Shraap\n"
            "Hook: A farmer trades one shadow every Amavasya.\n"
            "Story Brief:\n"
            "A tantrik performs a ritual in the baori that binds the whole village.\n"
            "Core Hook: DREAD + TABOO\n"
            "Entity Archetype: Baori Mein Band Rakshas\n\n"
            "Strategic Ranking\n1\tआखिरी सीढ़ी पर बैठी चुड़ैल\nMy recommendation: Idea 2"
        )
        ideas = cp.parse_chatgpt_ideas(real_reply)
        self.assertEqual(3, len(ideas))
        self.assertEqual("आखिरी सीढ़ी पर बैठी चुड़ैल (Aakhiri Seedhi Par Baithi Chudail)", ideas[0]["title"])
        self.assertIn("poor delivery boy takes a shortcut", ideas[0]["brief"])
        self.assertEqual("Baori ki Chudail / Ulte Pairon Wali Dayaan", ideas[0]["monster"])

        fake_dil = NS(
            evaluate=lambda script, *a: [real_reply] if "data-markdown-text-style" in script else [],
            locator=lambda sel: NS(first=NS(count=lambda: 0, is_visible=lambda: False), count=lambda: 1 if "Ask ChatGPT" in sel else 0),
        )
        self.assertFalse(chatgpt_runner._is_login_required(fake_dil))
        self.assertEqual([real_reply], chatgpt_runner._assistant_texts(fake_dil))

    def test_production_tools_allows_new_chatgpt_and_flow_agent_commands(self):
        from types import SimpleNamespace

        with patch("runtime.production_tools.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="OK", stderr="")) as run:
            for cmd in (
                "python studio.py chatgpt-ideas --project projects/demo/plan.json",
                "python studio.py chatgpt-build --project projects/demo/plan.json --idea idea-1",
                "python studio.py flow-agent --project projects/demo/plan.json",
            ):
                res = json.loads(production_tools.intercept("terminal", {"command": cmd}))
                self.assertEqual("OK", res["output"])
                self.assertEqual(7200, run.call_args.kwargs.get("timeout"))
            res_n = json.loads(
                production_tools.intercept("terminal", {"command": "python runtime/notifications.py ideas --project projects/demo/plan.json"})
            )
            self.assertEqual("OK", res_n["output"])

    def test_send_and_wait_handles_virtualized_turns_and_prosemirror_paste(self):
        class _FakeProseBox:
            def __init__(self, page):
                self.page = page
                self.first = self

            def count(self):
                return 1

            def nth(self, idx):
                return self

            def is_visible(self):
                return True

            def click(self, timeout=0):
                self.page.clicks += 1

            def evaluate(self, script, *args):
                if "tagName" in script:
                    return "DIV"
                if "ClipboardEvent" in script:
                    self.page.filled_text = args[0]
                    return len(args[0].strip())
                return ""

        class _FakeSendLoc:
            def __init__(self, page):
                self.page = page
                self.first = self

            def count(self):
                return 1

            def nth(self, idx):
                return self

            def is_visible(self):
                return True

            def is_enabled(self):
                return True

            def click(self, timeout=0):
                # Virtualize old turn: still 2 items mounted, but first unmounts and new key/text mounts!
                self.page.entries = [
                    {"key": "msg-2:assistant", "final": True, "text": "Step 3 script reply"},
                    {"key": "msg-3:assistant", "final": True, "text": "Step 4 character sheets reply"},
                ]

        class _FakeVirtualizedPage:
            def __init__(self):
                self.url = "https://chatgpt.com/c/virt-999"
                self.entries = [
                    {"key": "msg-1:assistant", "final": True, "text": "Step 1 ideas reply"},
                    {"key": "msg-2:assistant", "final": True, "text": "Step 3 script reply"},
                ]
                self.filled_text = ""
                self.clicks = 0
                self.keyboard = NS(press=lambda k: None, insert_text=lambda t: None)

            def is_closed(self):
                return False

            def wait_for_timeout(self, ms):
                pass

            def evaluate(self, script, *a):
                if "data-chatgpt-assistant-response" in script:
                    return list(self.entries)
                return ""

            def locator(self, sel):
                if "Ask ChatGPT" in sel:
                    return _FakeProseBox(self)
                if "send-button" in sel or "Send" in sel:
                    return _FakeSendLoc(self)
                return NS(first=NS(count=lambda: 0, is_visible=lambda: False, is_enabled=lambda: False), count=lambda: 0)

        page = _FakeVirtualizedPage()
        reply, thread = chatgpt_runner._send_and_wait_reply(
            page, "Character prompt payload", timeout_seconds=15, poll_seconds=0.05
        )
        self.assertEqual("Step 4 character sheets reply", reply)
        self.assertEqual("https://chatgpt.com/c/virt-999", thread)
        self.assertEqual("Character prompt payload", page.filled_text)

    def test_fill_chatgpt_prompt_retries_on_stale_hydration_element_and_skips_writing_box(self):
        self.assertNotIn("div.ProseMirror[contenteditable='true']", selectors.CHATGPT["prompt_input"])
        self.assertEqual(selectors.CHATGPT["prompt_input"][-1], "textarea[placeholder*='Ask ChatGPT']")

        calls = {"n": 0}

        class _FlakyBox:
            def __init__(self):
                self.first = self

            def click(self, timeout=0):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("Element is not attached to the DOM")

            def evaluate(self, script, *args):
                if "tagName" in script:
                    return "TEXTAREA"
                return ""

            def fill(self, text, timeout=0):
                calls["filled"] = text

        flaky_page = NS(
            is_closed=lambda: False,
            wait_for_timeout=lambda ms: None,
            keyboard=NS(press=lambda k: None, insert_text=lambda t: None),
        )
        with patch("runtime.chatgpt_runner.find_first", return_value=_FlakyBox()):
            chatgpt_runner._fill_chatgpt_prompt(flaky_page, "Retry multiline prompt")
        self.assertEqual(2, calls["n"])
        self.assertEqual("Retry multiline prompt", calls["filled"])

    def test_chatgpt_build_resumes_from_incremental_step_checkpoint(self):
        proj_dir = self.projects / "cgpt-resume"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        picked = {
            "id": "idea-1",
            "index": 1,
            "title": "पीपल की परछाईं (Peepal Ki Parchhayi)",
            "hook": "Footsteps",
            "monster": "Peepal Chudail",
        }
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror Resume",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [picked],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)
        (proj_dir / "browser-context.json").write_text(json.dumps({"chatgpt_thread_url": "https://chatgpt.com/c/conv-resume"}), encoding="utf-8")
        (proj_dir / "chatgpt-steps.json").write_text(
            json.dumps(
                {
                    "picked_idea": picked,
                    "language": "Hinglish",
                    "target_seconds": 60,
                    "thread_url": "https://chatgpt.com/c/conv-resume",
                    "story_raw": SAMPLE_STORY_REPLY,
                    "characters_raw": SAMPLE_CHARS_REPLY,
                    "backgrounds_raw": SAMPLE_BGS_REPLY,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        sent_prompts: list[str] = []

        class _ResumeOnlyStep6Page(_FakeChatGPTPage):
            def on_click(self, selector: str) -> None:
                if "send" in selector.lower() or "Send" in selector:
                    sent_prompts.append(self.filled_text)
                    self.turns.append(SAMPLE_ANIM_PART1 + "\n\n" + SAMPLE_ANIM_PART2)

        fake_page = _ResumeOnlyStep6Page()

        @contextmanager
        def _fake_open_session(*args, **kwargs):
            dl = self.local / "downloads"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_page]), dl

        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open_session), patch("runtime.chatgpt_runner.select_page", return_value=fake_page):
            built = chatgpt_runner.build_from_chatgpt(plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01)

        self.assertEqual(1, len(sent_prompts))
        self.assertIn("Break the script into ~5", sent_prompts[0])
        self.assertEqual(4, built["scenes"])
        steps_saved = c.read(proj_dir / "chatgpt-steps.json")
        self.assertTrue(steps_saved.get("animation_complete"))

    def test_step6_auto_confirms_when_chatgpt_asks_about_skipped_bgd_tags(self):
        proj_dir = self.projects / "cgpt-bgd-clarify"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        picked = {"id": "idea-1", "index": 1, "title": "पीपल की परछाईं (Peepal Ki Parchhayi)", "hook": "Footsteps", "monster": "Peepal Chudail"}
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror Clarify",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [picked],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)
        (proj_dir / "browser-context.json").write_text(json.dumps({"chatgpt_thread_url": "https://chatgpt.com/c/conv-bgd"}), encoding="utf-8")
        (proj_dir / "chatgpt-steps.json").write_text(
            json.dumps(
                {
                    "picked_idea": picked,
                    "language": "Hinglish",
                    "target_seconds": 60,
                    "thread_url": "https://chatgpt.com/c/conv-bgd",
                    "story_raw": SAMPLE_STORY_REPLY,
                    "characters_raw": SAMPLE_CHARS_REPLY,
                    "backgrounds_raw": SAMPLE_BGS_REPLY,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        sent: list[str] = []

        class _ClarifyOncePage(_FakeChatGPTPage):
            def on_click(self, selector: str) -> None:
                if "send" in selector.lower() or "Send" in selector:
                    sent.append(self.filled_text)
                    if len(sent) == 1:
                        self.turns.append("One missing piece: Can I create #BGD background tags before outputting the scenes?")
                    else:
                        self.turns.append(SAMPLE_ANIM_PART1 + "\n\n" + SAMPLE_ANIM_PART2)

        fake_page = _ClarifyOncePage()

        @contextmanager
        def _fake_open_session(*args, **kwargs):
            dl = self.local / "downloads"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_page]), dl

        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open_session), patch("runtime.chatgpt_runner.select_page", return_value=fake_page):
            built = chatgpt_runner.build_from_chatgpt(plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01)

        self.assertEqual(2, len(sent))
        self.assertIn("proceed immediately", sent[1].lower())
        self.assertEqual(4, built["scenes"])

    def test_extract_narrator_vo_prefers_dialogue_over_sfx_emphasis_quote(self):
        vo = cp._extract_narrator_vo(
            'Heartbeat sound, sudden low bass impact on "मर चुका था", paper rustling. Narrator VO layered in editing.',
            '"रजिस्टर में नाम देखते ही राधिका काँप गई… वो आदमी बीस साल पहले मर चुका था!"',
        )
        self.assertEqual("रजिस्टर में नाम देखते ही राधिका काँप गई… वो आदमी बीस साल पहले मर चुका था!", vo)
        vo_explicit = cp._extract_narrator_vo(
            'Sudden sting. *(Narrator VO "और उसकी रूह काँप उठी..." layered in editing.)*',
            "none",
        )
        self.assertEqual("और उसकी रूह काँप उठी...", vo_explicit)

    def test_flow_agent_busy_ignores_show_thinking_and_detects_real_status(self):
        # Verify the live JS expression in _agent_panel_busy ignores "Show thinking" and conversational prose
        self.assertIsNotNone(flow_agent_runner._agent_panel_busy)
        import re as _re
        sample_done = (
            "Here are the 3 character reference sheet images generated in 16:9:\n"
            "@CHAR-01-RADHIKA\nthumb_up\nShow thinking\narrow_forward_ios\nWhat do you want to create?"
        )
        cleaned = _re.sub(r"\b(?:show|hide)\s+thinking\b", "", sample_done, flags=_re.I)[-300:]
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        busy_pat = _re.compile(r"^(?:thinking|generating|creating|working on)(?:\.{3}|…|\s+(?:images?|assets?))?$", _re.I)
        self.assertFalse(any(len(ln) <= 60 and busy_pat.match(ln) for ln in lines))
        self.assertTrue(busy_pat.match("Thinking..."))
        self.assertTrue(busy_pat.match("Generating images"))

    def test_download_project_zip_clicks_confirmation_dialog(self):
        dl_dir = self.local / "dl-confirm"
        export_zip = self.root / "confirm-export.zip"
        with zipfile.ZipFile(export_zip, "w") as zf:
            buf_path = self.root / "sample.png"
            _make_png(buf_path)
            zf.write(buf_path, arcname="scene 1.png")

        clicked = []

        class _ConfirmDialogPage(_FakeFlowAgentPage):
            def __init__(self, zp):
                super().__init__(zp)
                self.url = "https://flow.google.com/project/agent-proj-confirm"
                self.confirm_open = False

            def loc_count(self, selector: str) -> int:
                if "[role='dialog']" in selector or "download_project_confirm" in selector:
                    return 1 if self.confirm_open else 0
                return super().loc_count(selector)

            def on_click(self, selector: str) -> None:
                clicked.append(selector)
                if "Download project" in selector:
                    self.menu_open = False
                    self.confirm_open = True
                elif "[role='dialog']" in selector:
                    self.confirm_open = False
                else:
                    super().on_click(selector)

        pg = _ConfirmDialogPage(export_zip)
        out_zip = flow_agent_runner._click_download_project_zip(pg, dl_dir, timeout_seconds=15)
        self.assertTrue(out_zip.is_file())
        self.assertFalse(pg.confirm_open)
        self.assertTrue(any("[role='dialog']" in s for s in clicked))

    def test_extract_and_map_zip_matches_underscore_hash_flow_filenames(self):
        zp = self.root / "flow-underscore.zip"
        png = self.root / "base.png"
        _make_png(png, color=(10, 20, 30))
        with zipfile.ZipFile(zp, "w") as zf:
            # Write files in scrambled ZIP order like real Flow exports: scene 3 before scene 1, with _hash suffixes
            for name in (
                "@CHAR-02-UNDEAD-DOCTOR_-_Boodha_Doctor_a74c07d3.png",
                "scene_3_83cb19cb.png",
                "scene_1_1d516331.png",
                "@CHAR-01-RADHIKA_-_Radhika_Sharma_43178852.png",
                "scene_2_31d2a393.png",
            ):
                p = self.root / name
                Image.new("RGB", (64, 36), (len(name) * 7 % 250, 40, 80)).save(p, format="PNG")
                zf.write(p, arcname=name)

        plan = {
            "characters": [
                {"id": "CHAR-01-RADHIKA", "name": "Radhika Sharma"},
                {"id": "CHAR-02-UNDEAD-DOCTOR", "name": "Boodha Doctor"},
            ],
            "scenes": [{"scene": 1}, {"scene": 2}, {"scene": 3}],
        }
        mapped = flow_agent_runner._extract_and_map_zip(zp, self.root / "unpack", plan)
        self.assertIn("CHAR-01-RADHIKA", mapped)
        self.assertEqual("@CHAR-01-RADHIKA_-_Radhika_Sharma_43178852.png", mapped["CHAR-01-RADHIKA"].name)
        self.assertEqual("@CHAR-02-UNDEAD-DOCTOR_-_Boodha_Doctor_a74c07d3.png", mapped["CHAR-02-UNDEAD-DOCTOR"].name)
        self.assertEqual("scene_1_1d516331.png", mapped["opening-001"].name)
        self.assertEqual("scene_2_31d2a393.png", mapped["opening-002"].name)
        self.assertEqual("scene_3_83cb19cb.png", mapped["opening-003"].name)

    def test_build_from_chatgpt_simplifies_all_scenes_in_fresh_chat_and_resumes_cleanly(self):
        proj_dir = self.projects / "cgpt-simplify-all"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        picked = {"id": "idea-1", "index": 1, "title": "रहस्य (Rahasya)", "hook": "Rain", "monster": "Chudail"}
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror Simplify",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [picked],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)
        (proj_dir / "browser-context.json").write_text(
            json.dumps({"chatgpt_thread_url": "https://chatgpt.com/c/conv-main"}), encoding="utf-8"
        )
        (proj_dir / "chatgpt-steps.json").write_text(
            json.dumps(
                {
                    "picked_idea": picked,
                    "language": "Hinglish",
                    "target_seconds": 60,
                    "thread_url": "https://chatgpt.com/c/conv-main",
                    "story_raw": SAMPLE_STORY_REPLY,
                    "characters_raw": SAMPLE_CHARS_REPLY,
                    "animation_raw": SAMPLE_ANIM_PART1 + "\n\n" + SAMPLE_ANIM_PART2,
                    "animation_complete": True,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        sent_simplify: list[tuple[str, str]] = []

        class _SimplifyChatPage(_FakeChatGPTPage):
            def __init__(self):
                super().__init__()
                self.url = selectors.CHATGPT_URL

            def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
                self.url = url

            def on_click(self, selector: str) -> None:
                if "send" in selector.lower() or "Send" in selector:
                    txt = self.filled_text
                    sent_simplify.append((self.url, txt))
                    if self.url == selectors.CHATGPT_URL:
                        self.url = "https://chatgpt.com/c/conv-simplify-999"
                    if len(sent_simplify) == 1:
                        self.turns.append("Scene 01 received. Do you want me to regenerate this very simple prompt?")
                    elif len(sent_simplify) == 2:
                        self.turns.append(
                            "SCENE 01 — Simple Beat\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n"
                            "@CHAR-01-KABIR stands calmly at the counter without speaking.\n"
                            "CAMERA MOVEMENT\nSlow push-in.\n\nIf you want, I can:\nSimplify further"
                        )
                    else:
                        idx_num = len(sent_simplify) - 1
                        dial = ' Speaks "कबीर!" softly.' if idx_num == 2 else ""
                        self.turns.append(
                            f"SCENE {idx_num:02d} — Simple {idx_num}\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n"
                            f"@CHAR-01-KABIR reacts gently.{dial}\nCAMERA MOVEMENT\nSteady medium shot."
                        )

        main_page = _FakeChatGPTPage()
        simplify_page = _SimplifyChatPage()
        closed_tabs = []
        simplify_page.close = lambda: closed_tabs.append(True)

        class _FakeContext:
            def __init__(self):
                self.pages = [main_page]
                self.new_calls = 0

            def new_page(self):
                self.new_calls += 1
                return simplify_page

        ctx = _FakeContext()

        @contextmanager
        def _fake_open(*args, **kwargs):
            dl = self.local / "downloads"
            dl.mkdir(parents=True, exist_ok=True)
            yield ctx, dl

        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=main_page):
            built = chatgpt_runner.build_from_chatgpt(
                plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01, simplify_prompts=True
            )

        self.assertEqual(1, ctx.new_calls)
        self.assertEqual([True], closed_tabs)
        self.assertEqual(5, len(sent_simplify))  # 1st scene + auto-confirm + scenes 2, 3, 4
        self.assertIn("Make it as simple as possible", sent_simplify[0][1])
        self.assertEqual(chatgpt_runner._SIMPLIFY_FIRST_LINE, sent_simplify[1][1])
        self.assertTrue(all(sent_simplify[i][1].startswith(chatgpt_runner._SIMPLIFY_NEXT_LINE) for i in (2, 3, 4)))
        self.assertEqual(4, built["scenes"])

        saved_ctx = c.read(proj_dir / "browser-context.json")
        self.assertEqual("https://chatgpt.com/c/conv-simplify-999", saved_ctx["chatgpt_simplify_thread_url"])
        compiled = c.read(proj_dir / "visual-prompts.json")
        self.assertIn("SCENE 01 — Simple Beat", compiled["motions"]["1"]["prompt"])
        self.assertNotIn("If you want, I can", compiled["motions"]["1"]["prompt"])
        self.assertIn("SCENE 04 — Simple 4", compiled["motions"]["4"]["prompt"])
        saved_plan = c.read(plan_path)
        self.assertTrue(c.validate(saved_plan))
        self.assertTrue(saved_plan["scenes"][0].get("full_animation_prompt"))

        # Verify incremental resume does NOT re-send already-simplified scenes when all 4 are present.
        sent_simplify.clear()
        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open) as open_mock:
            resumed = chatgpt_runner.build_from_chatgpt(
                plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01, simplify_prompts=True
            )
        open_mock.assert_not_called()
        self.assertEqual(4, resumed["scenes"])

    def test_simplification_retries_on_bare_scene_stub_and_rejects_incomplete_cache(self):
        proj_dir = self.projects / "cgpt-scene-stub"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        picked = {"id": "idea-1", "index": 1, "title": "रहस्य", "hook": "Rain", "monster": "Chudail"}
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror Stub Guard",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [picked],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)
        (proj_dir / "browser-context.json").write_text(
            json.dumps(
                {
                    "chatgpt_thread_url": "https://chatgpt.com/c/conv-main-stub",
                    "chatgpt_simplify_thread_url": "https://chatgpt.com/c/conv-simp-stub",
                }
            ),
            encoding="utf-8",
        )
        # Seed Scenes 1,2,4 cleanly while Scene 3 has a poisoned 'SCENE' stub from an interrupted turn.
        (proj_dir / "chatgpt-steps.json").write_text(
            json.dumps(
                {
                    "picked_idea": picked,
                    "language": "Hinglish",
                    "target_seconds": 60,
                    "thread_url": "https://chatgpt.com/c/conv-main-stub",
                    "simplify_thread_url": "https://chatgpt.com/c/conv-simp-stub",
                    "story_raw": SAMPLE_STORY_REPLY,
                    "characters_raw": SAMPLE_CHARS_REPLY,
                    "animation_raw": SAMPLE_ANIM_PART1 + "\n\n" + SAMPLE_ANIM_PART2,
                    "animation_complete": True,
                    "simplified_prompts": {
                        "1": "SCENE 01\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n@CHAR-01-KABIR stands calmly without speaking.\nCAMERA MOVEMENT\nPush-in.",
                        "2": "SCENE 02\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n@CHAR-01-KABIR walks forward calmly.\nCAMERA MOVEMENT\nSteady tracking.",
                        "3": "SCENE",
                        "4": "SCENE 04\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n@CHAR-01-KABIR looks toward the fog.\nCAMERA MOVEMENT\nSlow tilt.",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        class _StubRetryPage(_FakeChatGPTPage):
            def __init__(self):
                super().__init__()
                self.url = "https://chatgpt.com/c/conv-simp-stub"
                self.calls = 0

            def on_click(self, selector: str) -> None:
                if "send" in selector.lower() or "Send" in selector:
                    self.calls += 1
                    self.prompts.append(self.filled_text)
                    if self.calls == 1:
                        # First reply returns bare 'SCENE' stub; runner must reject & retry in chat.
                        self.turns.append("SCENE")
                    else:
                        self.turns.append(
                            "SCENE 03 — Clean Retry\nCLIP LENGTH: 7 seconds\nSCENE ACTION\n"
                            "@CHAR-01-KABIR pauses gently beneath the tree without speaking.\n"
                            "CAMERA MOVEMENT\nSlow cinematic push-in."
                        )

        main_page = _FakeChatGPTPage()
        retry_page = _StubRetryPage()

        class _FakeCtx:
            def __init__(self):
                self.pages = [main_page]

            def new_page(self):
                return retry_page

        @contextmanager
        def _fake_open(*args, **kwargs):
            dl = self.local / "dl-stub"
            dl.mkdir(parents=True, exist_ok=True)
            yield _FakeCtx(), dl

        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=main_page):
            built = chatgpt_runner.build_from_chatgpt(
                plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01, simplify_prompts=True
            )

        self.assertEqual(4, built["scenes"])
        self.assertEqual(2, retry_page.calls)
        self.assertIn("COMPLETE simplified prompt", retry_page.prompts[1])
        compiled = c.read(proj_dir / "visual-prompts.json")
        self.assertIn("SCENE 03 — Clean Retry", compiled["motions"]["3"]["prompt"])
        self.assertNotEqual("SCENE", compiled["motions"]["3"]["prompt"].strip())

    def test_direct_simplified_step6_prompts_skip_extra_thread_and_fix_rewrite_canvas_and_context_full(self):
        # 1. Step 6 template + parser handle direct simplified prompts cleanly without LIP-SYNC bleed or extra thread.
        direct_step6 = (
            "Duration: 1 min | Minimum Scenes: 7 | Generating: 2\n\n"
            "### SCENE 01 — Aakhri Sanskar\n"
            "**TIMESTAMP:** 00:00 – 00:07 (7 sec)\n"
            "**ASSETS:** Cremation ground at midnight + @CHAR-01-KABIR\n"
            "**SPEAKER:** NARRATOR (layer in edit)\n"
            "**STILL IMAGE PROMPT:**\n"
            "2D semi-realistic cartoon illustration, @CHAR-01-KABIR by funeral pyre, flat 2D vector art, --ar 16:9.\n"
            "**ANIMATION + AUDIO PROMPT:**\n"
            "CLIP LENGTH: 7 seconds\n"
            "SCENE ACTION: @CHAR-01-KABIR stands beside the pyre adjusting his cloth in mist.\n"
            "MOUTH / DIALOGUE RULE: All characters keep their mouths completely closed. No dialogue or lip movement.\n"
            "CAMERA MOVEMENT: Slow cinematic push-in toward @CHAR-01-KABIR.\n"
            "**SOUND DESIGN:** Wind and crackling flames. *(Narrator VO \"रात के बारह बज चुके थे।\" layered in editing.)*\n\n"
            "### SCENE 02 — Pukaar\n"
            "**TIMESTAMP:** 00:07 – 00:14 (7 sec)\n"
            "**ASSETS:** Misty lane + @CHAR-01-KABIR, @CHAR-02-CHUDAIL\n"
            "**SPEAKER:** @CHAR-02-CHUDAIL\n"
            "**STILL IMAGE PROMPT:**\n"
            "2D semi-realistic cartoon illustration, @CHAR-02-CHUDAIL behind @CHAR-01-KABIR, --ar 16:9.\n"
            "**ANIMATION + AUDIO PROMPT:**\n"
            "CLIP LENGTH: 7 seconds\n"
            "SCENE ACTION: @CHAR-02-CHUDAIL drifts slightly forward behind @CHAR-01-KABIR.\n"
            "MOUTH / DIALOGUE RULE: Only @CHAR-02-CHUDAIL's mouth animates saying: \"कबीर... पीछे मुड़कर मत देखना।\" @CHAR-01-KABIR keeps mouth closed.\n"
            "CAMERA MOVEMENT: Steady medium two-shot.\n"
            "**SOUND DESIGN:** Spectral wind.\n"
        )
        chars = cp.parse_character_prompts(SAMPLE_CHARS_REPLY)
        parsed = cp.parse_animation_prompts(direct_step6, characters=chars, story_text=SAMPLE_STORY_REPLY)
        self.assertEqual(2, parsed["count"])
        self.assertEqual("narration", parsed["scenes"][0]["audio_mode"])
        self.assertEqual("रात के बारह बज चुके थे।", parsed["scenes"][0]["speech_text"])
        self.assertEqual("native", parsed["scenes"][1]["audio_mode"])
        self.assertEqual("CHAR-02-CHUDAIL", parsed["scenes"][1]["speaker"])
        self.assertIn("कबीर", parsed["scenes"][1]["speech_text"])
        self.assertNotIn("LIP-SYNC CONTROL", parsed["scenes"][0]["effects"])
        self.assertNotIn("SOUND DESIGN", parsed["scenes"][0]["motion_prompt"])
        self.assertTrue(chatgpt_runner._is_concise_simplified_prompt(parsed["scenes"][0]["motion_prompt"]))

        # 2. _extract_rewritten_prompt strips ChatGPT Canvas 'Writing' header and suggestion pills cleanly.
        canvas_reply = (
            "Writing\n\n"
            "SCENE 01 — Aakhri Sanskar\n\nCLIP LENGTH: 7 seconds\n\nSCENE ACTION:\n@CHAR-01-KABIR watches quietly.\n"
            "MOUTH / DIALOGUE RULE:\nNo mouth movement.\nCAMERA MOVEMENT:\nSlow push-in.\n\n"
            "Specify the exact clip duration\nClarify the camera framing\nAdd stronger motion limits"
        )
        cleaned = chatgpt_runner._extract_rewritten_prompt(canvas_reply)
        self.assertTrue(cleaned.startswith("SCENE 01 — Aakhri Sanskar"))
        self.assertNotIn("Specify the exact clip duration", cleaned)
        self.assertNotIn("Writing", cleaned.splitlines()[0])

        # 3. _send_and_wait_reply does NOT return an unhydrated baseline turn when DOM populates from '' to old text.
        import time

        poll_entries = [
            [{"key": "k-old", "final": True, "text": ""}],  # pre-fill unhydrated baseline
            [{"key": "k-old", "final": True, "text": "SCENE 01 — Old cached reply"}],  # stale turn hydrating
            [
                {"key": "k-old", "final": True, "text": "SCENE 01 — Old cached reply"},
                {"key": "k-new", "final": True, "text": "SCENE 06 — Fresh reply"},
            ],
        ]
        poll_idx = {"i": 0}

        def next_entries(_page):
            idx = min(poll_idx["i"], len(poll_entries) - 1)
            poll_idx["i"] += 1
            return poll_entries[idx]

        fake_page = NS(
            url="https://chatgpt.com/c/conv-hydrate",
            is_closed=lambda: False,
            wait_for_timeout=lambda ms: time.sleep(min(0.06, ms / 1000.0)),
            evaluate=lambda *a, **k: "ChatGPT",
            keyboard=NS(press=lambda k: None),
            locator=lambda sel: NS(first=NS(count=lambda: 0, is_visible=lambda: False, is_enabled=lambda: False)),
        )
        with patch("runtime.chatgpt_runner._assistant_entries", side_effect=next_entries), \
             patch("runtime.chatgpt_runner._fill_chatgpt_prompt"), \
             patch("runtime.chatgpt_runner._is_streaming", return_value=False):
            got_reply, _ = chatgpt_runner._send_and_wait_reply(fake_page, "Rewrite Scene 6", timeout_seconds=5, poll_seconds=0.01)
        self.assertEqual("SCENE 06 — Fresh reply", got_reply)

        # 4. rewrite_prompt_in_thread switches to fresh ChatGPT chat on Context window full and mismatching SCENE.
        proj_dir = self.projects / "cgpt-context-full"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        c.save(plan_path, {"format": "antigravity.horror.v1", "title": "Rewrite Test"})
        c.save(proj_dir / "browser-context.json", {"chatgpt_simplify_thread_url": "https://chatgpt.com/c/conv-full"})
        urls_visited = []
        send_calls = []

        def fake_send(pg, msg, **kwargs):
            send_calls.append((pg.url, msg))
            if "conv-full" in pg.url:
                raise chatgpt_runner._ChatGPTContextFullError("Context window full")
            pg.url = "https://chatgpt.com/c/conv-fresh-rewrite"
            return (
                "Writing\n\nSCENE 06 — Purani Jhopdi\n\nCLIP LENGTH: 7 seconds\n\n"
                "SCENE ACTION:\n@CHAR-01-RAGHUNATH steps softly toward the doorway.\n"
                "MOUTH / DIALOGUE RULE:\nAll characters keep mouths closed.\n"
                "CAMERA MOVEMENT:\nSlow push-in.\n\nSpecify the exact clip duration",
                "https://chatgpt.com/c/conv-fresh-rewrite",
            )

        class _CtxFullPage:
            url = "https://chatgpt.com/c/conv-full"
            def is_closed(self): return False
            def wait_for_timeout(self, ms): pass
            def close(self): pass
            def evaluate(self, *a, **k): return ""

        rw_page = _CtxFullPage()
        fake_ctx = NS(new_page=lambda: rw_page)

        def fake_ensure(pg, dest, **kwargs):
            pg.url = dest
            urls_visited.append(dest)

        with patch("runtime.chatgpt_runner._ensure_chatgpt_ready", side_effect=fake_ensure), \
             patch("runtime.chatgpt_runner._send_and_wait_reply", side_effect=fake_send):
            rewritten = chatgpt_runner.rewrite_prompt_in_thread(
                plan_path,
                "SCENE 06 — Purani Jhopdi\n\nCLIP LENGTH: 7 seconds\n\nSCENE ACTION: ...",
                context=fake_ctx,
                timeout_seconds=15,
                poll_seconds=0.01,
            )

        self.assertEqual(["https://chatgpt.com/c/conv-full", selectors.CHATGPT_URL], urls_visited)
        self.assertTrue(rewritten.startswith("SCENE 06 — Purani Jhopdi"))
        self.assertNotIn("Specify the exact clip duration", rewritten)
        self.assertEqual("https://chatgpt.com/c/conv-fresh-rewrite", c.read(proj_dir / "browser-context.json")["chatgpt_rewrite_thread_url"])

    def test_hinglish_vo_story_headers_and_clean_character_boundaries(self):
        raw_story = (
            "आख़िरी चिट्ठी का बदला\n\n"
            "Aakhri Chitthi Ka Badla\n\n"
            "1-Minute Horror Story Hinglish\n\n"
            "STORY SCRIPT (Narrator Voiceover)\n\n"
            "Vadodara ke paas ek chhote se gaon mein Raghav akela rehta tha.\n\n"
            "Har raat 2:17 baje uske darwaze par chitthi milti thi.\n"
        )
        raw_chars = (
            "1. Raghav — The Murderer\nHuman Character\nNAME: Raghav\nASSET TAG: @CHAR-01-RAGHAV\n"
            "REFERENCE-SHEET IMAGE PROMPT:\nPlain text\n"
            "Create a full-body character reference sheet of Raghav, flat 2D vector art, no text, --ar 16:9.\n"
            "2. Gauri — The Vengeful Spirit\nMain Supernatural Entity\n\nNAME: Gauri\n\nASSET TAG: @CHAR-02-GAURI\n"
            "REFERENCE-SHEET IMAGE PROMPT:\nPlain text\n"
            "Create a full-body supernatural character sheet of Gauri, flat 2D vector art, no text, --ar 16:9.\n"
        )
        chars = cp.parse_character_prompts(raw_chars)
        self.assertEqual(2, len(chars))
        self.assertTrue(chars[0]["reference_prompt"].startswith("Create a full-body character reference sheet of Raghav"))
        self.assertNotIn("Plain text", chars[0]["reference_prompt"])
        self.assertNotIn("2. Gauri", chars[0]["reference_prompt"])
        self.assertNotIn("Main Supernatural Entity", chars[0]["reference_prompt"])
        self.assertTrue(chars[0]["reference_prompt"].endswith("--ar 16:9."))

        raw_anim = (
            "### SCENE 01 — Sunsaan Gaon\n"
            "**TIMESTAMP:** 00:00 – 00:07 (7 sec)\n"
            "**ASSETS:** Village lane + @CHAR-01-RAGHAV\n"
            "**SPEAKER:** NARRATOR (layer in edit)\n"
            "**STILL IMAGE PROMPT:**\nPlain text\n2D cartoon village night, @CHAR-01-RAGHAV, --ar 16:9.\n"
            "**ANIMATION + AUDIO PROMPT:**\n"
            "CLIP LENGTH: 7 seconds\n"
            "SCENE ACTION: @CHAR-01-RAGHAV walks toward his house.\n"
            "MOUTH / DIALOGUE RULE: All characters keep their mouths completely closed. No dialogue or lip movement.\n"
            "CAMERA MOVEMENT: Slow push-in.\n"
            "**SOUND DESIGN:** Night wind. (Narrator VO \"Vadodara ke paas ek chhote se gaon mein Raghav akela rehta tha.\" layered in editing.)\n\n"
            "### SCENE 02 — Asli Sach\n"
            "**TIMESTAMP:** 00:07 – 00:14 (7 sec)\n"
            "**ASSETS:** Doorway + @CHAR-01-RAGHAV, @CHAR-02-GAURI\n"
            "**SPEAKER:** @CHAR-02-GAURI\n"
            "**STILL IMAGE PROMPT:**\n2D cartoon doorway, @CHAR-02-GAURI, @CHAR-01-RAGHAV, --ar 16:9.\n"
            "**ANIMATION + AUDIO PROMPT:**\n"
            "CLIP LENGTH: 7 seconds\n"
            "SCENE ACTION: @CHAR-02-GAURI raises the letter.\n"
            "MOUTH / DIALOGUE RULE: Only @CHAR-02-GAURI speaks: \"मेरा खून तुमने किया था...\"\n"
            "CAMERA MOVEMENT: Medium push-in.\n"
            "**SOUND DESIGN:** Low drone.\n"
        )
        parsed = cp.parse_animation_prompts(raw_anim, characters=chars, story_text=raw_story)
        self.assertEqual("Vadodara ke paas ek chhote se gaon mein Raghav akela rehta tha.", parsed["scenes"][0]["speech_text"])
        self.assertNotIn("Plain text", parsed["scenes"][0]["still_image_prompt"])
        plan_doc, _, script_rows = cp.build_chatgpt_plan_from_outputs(
            {"format": "antigravity.horror.v1", "target_seconds": 60, "script_source": "scratch", "script_options": []},
            idea={"id": "idea-1", "title": "आख़िरी चिट्ठी का बदला", "hook": "H"},
            story_text=raw_story,
            characters=chars,
            parsed_scenes=parsed,
        )
        self.assertEqual("Vadodara ke paas ek chhote se gaon mein Raghav akela rehta tha.", script_rows[0]["text"])
        self.assertTrue(plan_doc["script_options"][0]["full_story"].startswith("Vadodara ke paas"))

        # Hinglish native character dialogue stays audio_mode='native' and narr_missing never duplicates covered lines.
        hinglish_story = (
            "Peepal Ke Ped\n\n"
            "Ravi roz raat gaon ke purane peepal ke ped ke neeche Meera se milne jaata tha. "
            "Meera khoobsurat thi, lekin usne kabhi apne ghar ka pata nahi bataya.\n\n"
            "Agle din Ravi ne gaon ki daadi ko tasveer dikhayi.\n\n"
            'Woh boli, "Beta, Meera toh tees saal pehle isi ped ke neeche mar gayi thi!"\n\n'
            "Us raat Ravi phir ped ke paas gaya. Meera muskurayi.\n\n"
            '"Ab tum bhi mujhe chhodkar nahi jaa sakte."'
        )
        hinglish_chars = cp.parse_character_prompts(
            "| @CHAR-01-RAVI | Ravi | villager |\n"
            "| @CHAR-02-MEERA | Meera | ghostly woman in red saree |\n"
            "| @CHAR-03-DAADI | Daadi | elderly village woman |\n"
        )
        hinglish_anim = (
            "SCENE 01 — Raat\n"
            "TIMESTAMP: 00:00 – 00:05 (5 sec)\n"
            "ASSETS: Village tree + @CHAR-01-RAVI\n"
            "SPEAKER: NARRATOR (layer in edit)\n"
            "STILL IMAGE PROMPT:\n2D cartoon village night tree, @CHAR-01-RAVI, --ar 16:9.\n"
            "ANIMATION + AUDIO PROMPT:\nCLIP LENGTH: 5 seconds\nSCENE ACTION: @CHAR-01-RAVI stands under the tree.\n"
            "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
            "CAMERA MOVEMENT: Slow push-in.\n"
            'SOUND DESIGN: Night wind. (Narrator VO "Ravi roz raat gaon ke purane peepal ke ped ke neeche Meera se milne jaata tha." layered in editing.)\n\n'
            "SCENE 02 — Daadi Ka Raaz\n"
            "TIMESTAMP: 00:05 – 00:10 (5 sec)\n"
            "ASSETS: Cottage + @CHAR-01-RAVI, @CHAR-03-DAADI\n"
            "SPEAKER: @CHAR-03-DAADI\n"
            "STILL IMAGE PROMPT:\n2D cartoon cottage, @CHAR-03-DAADI, @CHAR-01-RAVI, --ar 16:9.\n"
            "ANIMATION + AUDIO PROMPT:\nCLIP LENGTH: 5 seconds\nSCENE ACTION: @CHAR-03-DAADI raises her gaze gently.\n"
            'MOUTH / DIALOGUE RULE: Only @CHAR-03-DAADI speaks in native Indian Hindi accent: "Beta, Meera toh tees saal pehle isi ped ke neeche mar gayi thi!" All other characters remain calmly silent.\n'
            "CAMERA MOVEMENT: Slow push-in.\n"
            "SOUND DESIGN: Lamp crackle.\n\n"
            "SCENE 03 — Wapsi\n"
            "TIMESTAMP: 00:10 – 00:15 (5 sec)\n"
            "ASSETS: Tree + @CHAR-01-RAVI, @CHAR-02-MEERA\n"
            "SPEAKER: NARRATOR (layer in edit)\n"
            "STILL IMAGE PROMPT:\n2D cartoon tree night, @CHAR-01-RAVI, @CHAR-02-MEERA, --ar 16:9.\n"
            "ANIMATION + AUDIO PROMPT:\nCLIP LENGTH: 5 seconds\nSCENE ACTION: @CHAR-01-RAVI turns slightly as leaves sway.\n"
            "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
            "CAMERA MOVEMENT: Slow push-in.\n"
            "SOUND DESIGN: Night breeze.\n\n"
            "SCENE 04 — Muskurahat\n"
            "TIMESTAMP: 00:15 – 00:20 (5 sec)\n"
            "ASSETS: Tree + @CHAR-02-MEERA\n"
            "SPEAKER: @CHAR-02-MEERA\n"
            "STILL IMAGE PROMPT:\n2D cartoon tree mist, @CHAR-02-MEERA, --ar 16:9.\n"
            "ANIMATION + AUDIO PROMPT:\nCLIP LENGTH: 5 seconds\nSCENE ACTION: @CHAR-02-MEERA forms a faint smile.\n"
            'MOUTH / DIALOGUE RULE: Only @CHAR-02-MEERA speaks in native Indian Hindi accent: "Ab tum bhi mujhe chhodkar nahi jaa sakte." All other characters remain calmly silent.\n'
            "CAMERA MOVEMENT: Slow push-in.\n"
            "SOUND DESIGN: Low drone.\n"
        )
        parsed_h = cp.parse_animation_prompts(hinglish_anim, characters=hinglish_chars, story_text=hinglish_story)
        self.assertEqual("native", parsed_h["scenes"][1]["audio_mode"])
        self.assertEqual("CHAR-03-DAADI", parsed_h["scenes"][1]["speaker"])
        self.assertEqual("Beta, Meera toh tees saal pehle isi ped ke neeche mar gayi thi!", parsed_h["scenes"][1]["speech_text"])
        self.assertEqual("native", parsed_h["scenes"][3]["audio_mode"])
        self.assertEqual("CHAR-02-MEERA", parsed_h["scenes"][3]["speaker"])
        self.assertEqual("Ab tum bhi mujhe chhodkar nahi jaa sakte.", parsed_h["scenes"][3]["speech_text"])
        # Scene 3 (only narration scene missing VO) gets ONLY remaining story lines (not Scene 1/2/4 duplicates!).
        sc3_words = len(parsed_h["scenes"][2]["speech_text"].split())
        self.assertLessEqual(sc3_words, 30)
        self.assertNotIn("peepal ke ped ke neeche", parsed_h["scenes"][2]["speech_text"].lower())

    def test_rewrite_prompt_in_thread_offloads_when_called_inside_running_asyncio_loop(self):
        import asyncio
        from types import SimpleNamespace as NS

        proj_dir = self.projects / "cgpt-asyncio-offload"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        c.save(plan_path, {"format": "antigravity.horror.v1"})
        c.save(proj_dir / "browser-context.json", {"chatgpt_thread_url": "https://chatgpt.com/c/conv-async"})
        observed = {}

        fake_page = NS(url="https://chatgpt.com/c/conv-async", wait_for_timeout=lambda ms: None, evaluate=lambda *a, **k: "")

        @contextmanager
        def fake_open(*args, **kwargs):
            try:
                asyncio.get_running_loop()
                observed["had_running_loop"] = True
            except RuntimeError:
                observed["had_running_loop"] = False
            yield NS(pages=[fake_page]), self.local / "downloads"

        async def invoke_inside_loop():
            return chatgpt_runner.rewrite_prompt_in_thread(
                plan_path,
                "SCENE 01 — Test\n\nCLIP LENGTH: 5 seconds\n\nSCENE ACTION: Walk.",
                timeout_seconds=15,
                poll_seconds=0.01,
            )

        with patch("runtime.chatgpt_runner.open_session", fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=fake_page), \
             patch("runtime.chatgpt_runner._ensure_chatgpt_ready"), \
             patch("runtime.chatgpt_runner._send_and_wait_reply", return_value=("SCENE 01 — Test\n\nCLIP LENGTH: 5 seconds\n\nSCENE ACTION:\nWalk calmly.", "https://chatgpt.com/c/conv-async")):
            out = asyncio.run(invoke_inside_loop())

        self.assertIs(False, observed["had_running_loop"])
        self.assertIn("SCENE 01 — Test", out)

    def test_chatgpt_signed_in_profile_check_and_unsubmitted_stall_recovery(self):
        from types import SimpleNamespace as NS

        # Signed-in profile badge + composer prevents false 'sign in again' alerts even if a Login link exists.
        def mk_loc(cnt=0, vis=False, en=False, txt_len=0):
            return NS(
                first=NS(
                    count=lambda: cnt,
                    is_visible=lambda: vis,
                    is_enabled=lambda: en,
                    click=lambda **k: None,
                    evaluate=lambda *a, **k: txt_len,
                ),
                count=lambda: cnt,
            )

        signed_in_page = NS(
            locator=lambda sel: (
                mk_loc(1, True) if "profile-button" in sel or "prompt-textarea" in sel else mk_loc(1, True)
            )
        )
        self.assertFalse(chatgpt_runner._is_login_required(signed_in_page))

        # Signed-in timeout distinguishes transient stall from login wall.
        stall_page = NS(
            url="https://chatgpt.com/c/conv-stall",
            is_closed=lambda: False,
            wait_for_timeout=lambda ms: None,
            evaluate=lambda *a, **k: "ChatGPT",
            keyboard=NS(press=lambda k: None),
            locator=lambda sel: mk_loc(1, True) if ("profile-button" in sel or "prompt-textarea" in sel) else mk_loc(0, False),
        )
        with patch("runtime.chatgpt_runner._assistant_entries", return_value=[]), \
             patch("runtime.chatgpt_runner._fill_chatgpt_prompt"), \
             patch("runtime.chatgpt_runner._is_streaming", return_value=False):
            with self.assertRaisesRegex(TimeoutError, "signed in; transient UI stall"):
                chatgpt_runner._send_and_wait_reply(stall_page, "Test", timeout_seconds=1, poll_seconds=0.05)

    def test_step6_prompt_uses_5s_clips_and_condense_tightens_oversized_hindi_lines(self):
        anim_prompt = cp.render_animation_prompt(duration_seconds=60)
        self.assertIn("~5 second scenes", anim_prompt)
        self.assertIn("CLIP LENGTH: 5 seconds", anim_prompt)
        self.assertIn("NEVER exceed 13 words", anim_prompt)

        student_23w = "सुबह रवि गायब था। कमरे में सिर्फ एक लाल चूड़ी मिली और दीवार पर लिखा था... अब अगली सुहागरात तुम्हारी पत्नी की होगी!"
        condensed_det = cp.condense_hindi_line(student_23w, max_words=12, allow_llm=False)
        self.assertLessEqual(len(condensed_det.split()), 12)
        self.assertIn("रवि", condensed_det)
        self.assertIn("सुहागरात", condensed_det)

        condensed_llm = cp.condense_hindi_line(
            student_23w,
            max_words=12,
            allow_llm=True,
            llm_fn=lambda _txt, **_kw: {"text": "सुबह रवि गायब था। दीवार पर लिखा था—अगली सुहागरात तुम्हारी पत्नी की!"},
        )
        self.assertLessEqual(len(condensed_llm.split()), 12)

        scenes = [
            {"scene": 1, "audio_mode": "narration", "speech_text": "रात को ठंडी हवा चली।"},
            {"scene": 2, "audio_mode": "native", "speech_text": student_23w},
            {"scene": 3, "audio_mode": "narration", "speech_text": student_23w},
        ]
        cp.tighten_oversized_scenes(scenes, max_words=12, trigger_words=13, allow_llm=False)
        self.assertEqual("रात को ठंडी हवा चली।", scenes[0]["speech_text"])
        self.assertEqual(student_23w, scenes[1]["speech_text"])  # native speech untouched
        self.assertLessEqual(len(scenes[2]["speech_text"].split()), 12)

    def test_ten_minute_wave_batching_context_rollover_and_flow_partial_zip_recovery(self):
        from unittest.mock import MagicMock

        # 1. Verify 10-minute wave prompt preserves full worked-example quality for 20-scene waves & fresh context handoff.
        wave1 = cp.render_animation_batch_prompt(
            duration_seconds=600,
            start_scene=1,
            end_scene=20,
            target_scenes=120,
        )
        wave2_fresh = cp.render_animation_batch_prompt(
            duration_seconds=600,
            start_scene=21,
            end_scene=40,
            target_scenes=120,
            characters=[{"id": "CHAR-01-KABIR", "tag": "@CHAR-01-KABIR", "name": "Kabir", "look_summary": "Glasses, brown jacket"}],
            backgrounds=[{"id": "BG-01-COURTYARD", "tag": "#BGD-01-COURTYARD", "name": "Courtyard", "look_summary": "Misty stone yard"}],
            story_text="रात के बारह बजे कबीर पुरानी हवेली के बाहर पहुँचा।",
            fresh_thread=True,
        )
        self.assertIn("SCENE 01 through SCENE 20 (of 120 total scenes)", wave1)
        self.assertIn("WORKED EXAMPLES", wave1)
        self.assertIn("LOCKED CHARACTERS", wave2_fresh)
        self.assertIn("LOCKED BACKGROUNDS", wave2_fresh)
        self.assertIn("#BGD-01-COURTYARD", wave2_fresh)
        self.assertIn("@CHAR-01-KABIR", wave2_fresh)
        self.assertIn("SCENE 21 through SCENE 40 (of 120 total scenes)", wave2_fresh)

        # 2. Verify build_from_chatgpt batches long builds AND recovers automatically from _ChatGPTContextFullError
        #    during both Step 6 generation AND _simplify_all_scenes_in_chat!
        proj_dir = self.projects / "long-rollover-proj"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        picked = {"id": "idea-1", "index": 1, "title": "हवेली का रहस्य", "hook": "Midnight mist", "monster": "Chudail"}
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Haveli Mystery",
            "target_seconds": 240,  # 48 target scenes (>25 triggers wave batching!)
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [picked],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", {"created_at": c.now()})
        lifecycle.bind_new_project(plan_path)

        def _make_scenes_text(start_n: int, end_n: int) -> str:
            blocks = []
            for n in range(start_n, end_n + 1):
                blocks.append(
                    f"### SCENE {n:02d} — Whisper {n}\n"
                    f"**TIMESTAMP:** 00:00 – 00:05 (5 sec)\n"
                    f"**ASSETS:** #BGD-02-COURTYARD-LANE + @CHAR-01-KABIR\n"
                    f"**SPEAKER:** NARRATOR (layer in edit)\n"
                    f"**STILL IMAGE PROMPT:**\n"
                    f"2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, #BGD-02-COURTYARD-LANE misty stone courtyard at night, @CHAR-01-KABIR standing with warm iron lantern, cold teal moonlight, flat 2D vector art, no text, no watermark, --ar 16:9.\n"
                    f"**ANIMATION + AUDIO PROMPT:**\n"
                    f"CLIP LENGTH: 5 seconds\n"
                    f"SCENE ACTION: @CHAR-01-KABIR raises his lantern calmly as mist drifts across the yard.\n"
                    f"MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                    f"CAMERA MOVEMENT: Slow push-in toward @CHAR-01-KABIR.\n"
                    f"**SOUND DESIGN:** Soft night wind. *(Narrator VO \"रात के अंधेरे में हवेली का दरवाज़ा कांप उठा।\" layered in editing.)*"
                )
            return "\n\n---\n\n".join(blocks)

        fake_page = MagicMock(url="https://chatgpt.com/c/conv-old-main")
        fake_page.is_closed.return_value = False
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]

        @contextmanager
        def _fake_open(*args, **kwargs):
            dl = self.local / "dl-long"
            dl.mkdir(parents=True, exist_ok=True)
            yield fake_ctx, dl

        chat_calls = []

        def _fake_send_reload(pg, target_url, prompt_text, **kwargs):
            chat_calls.append((target_url, prompt_text))
            idx = len(chat_calls)
            if idx == 1:
                return SAMPLE_STORY_REPLY, "https://chatgpt.com/c/conv-long-1"
            if idx == 2:
                return SAMPLE_CHARS_REPLY, "https://chatgpt.com/c/conv-long-1"
            if idx == 3:
                return SAMPLE_BGS_REPLY, "https://chatgpt.com/c/conv-long-1"
            if idx == 4:
                return _make_scenes_text(1, 20), "https://chatgpt.com/c/conv-long-1"
            if idx == 5:
                # Simulate ChatGPT hitting conversation context limit mid-long build!
                raise chatgpt_runner._ChatGPTContextFullError("ChatGPT conversation reached its context window limit.")
            if idx == 6:
                return _make_scenes_text(21, 40), "https://chatgpt.com/c/conv-long-2-fresh"
            return _make_scenes_text(41, 48), "https://chatgpt.com/c/conv-long-2-fresh"

        with patch("runtime.chatgpt_runner.open_session", side_effect=_fake_open), \
             patch("runtime.chatgpt_runner.select_page", return_value=fake_page), \
             patch("runtime.chatgpt_runner._ensure_chatgpt_ready"), \
             patch("runtime.chatgpt_runner._send_with_transient_reload", side_effect=_fake_send_reload):
            built = chatgpt_runner.build_from_chatgpt(
                plan_path, idea_choice="idea-1", timeout_seconds=12, poll_seconds=0.01, simplify_prompts=False
            )

        self.assertEqual(48, built["scenes"])
        self.assertEqual(3, built["backgrounds"])
        saved_ctx = c.read(proj_dir / "browser-context.json")
        self.assertEqual("https://chatgpt.com/c/conv-long-2-fresh", saved_ctx["chatgpt_thread_url"])
        # Confirm handoff context carried story + locked character + locked background tags into fresh chat!
        self.assertIn("CONTEXT HANDOFF FOR CONTINUING STORYBOARD", chat_calls[5][1])
        self.assertIn("@CHAR-01-KABIR", chat_calls[5][1])
        self.assertIn("LOCKED BACKGROUNDS", chat_calls[5][1])
        self.assertIn("#BGD-02-COURTYARD-LANE", chat_calls[5][1])
        self.assertIn("SCENE 21 through SCENE 40", chat_calls[5][1])

        # 3. Verify _simplify_all_scenes_in_chat rotates to a fresh chat cleanly upon _ChatGPTContextFullError!
        simp_rows = [{"scene": i, "title": f"S{i}", "motion_prompt": f"Legacy prompt {i}"} for i in (1, 2)]
        simp_page = MagicMock(url="https://chatgpt.com/c/conv-simp-1")
        simp_page.is_closed.return_value = False
        simp_calls = []

        def _fake_simp_send(pg, msg, **kw):
            simp_calls.append(msg[:50])
            if len(simp_calls) == 2:
                raise chatgpt_runner._ChatGPTContextFullError("Context window full")
            sc_num = 1 if len(simp_calls) == 1 else 2
            return (
                f"SCENE {sc_num:02d}\nCLIP LENGTH: 5 seconds\nSCENE ACTION\n@CHAR-01-KABIR stands calmly.\nCAMERA MOVEMENT\nSlow push-in.",
                f"https://chatgpt.com/c/conv-simp-{'1' if len(simp_calls) == 1 else '2'}",
            )

        with patch("runtime.chatgpt_runner._ensure_chatgpt_ready"), \
             patch("runtime.chatgpt_runner._send_and_wait_reply", side_effect=_fake_simp_send):
            final_url, final_map = chatgpt_runner._simplify_all_scenes_in_chat(
                MagicMock(new_page=lambda: simp_page),
                fake_page,
                plan_path,
                simp_rows,
                {},
                simplify_url="https://chatgpt.com/c/conv-simp-1",
                timeout_seconds=12,
                poll_seconds=0.01,
            )
        self.assertEqual("https://chatgpt.com/c/conv-simp-2", final_url)
        self.assertEqual({"1", "2"}, set(final_map.keys()))

        # 4. Verify Flow Agent imports partial ZIP images FIRST and recovers missing scene 4 without losing @CHAR PNG!
        flow_dir = self.projects / "flow-partial-rec"
        flow_dir.mkdir(parents=True)
        fp_path = flow_dir / "plan.json"
        small_plan = {
            "format": "antigravity.horror.v1",
            "title": "Flow Partial Recovery",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [
                {"id": "idea-1", "title": "Flow Partial Recovery", "text": " ".join(["रात के अंधेरे में हवा चली।"] * 4)},
                {"id": "idea-2", "title": "Flow Alt", "text": " ".join(["पीपल के नीचे सन्नाटा था।"] * 4)},
            ],
            "script": [{"scene": i, "speaker": "NARRATOR", "text": "रात के अंधेरे में हवा चली।"} for i in range(1, 5)],
            "characters": [{"id": "CHAR-01-KABIR", "tag": "@CHAR-01-KABIR", "name": "Kabir", "reference_prompt": "2D Kabir sheet"}],
            "backgrounds": [],
            "scenes": [
                {
                    "scene": i,
                    "title": f"S{i}",
                    "opening": f"Misty yard {i}",
                    "action": "Mist drifts",
                    "camera": "Slow push-in",
                    "ending": "Hold",
                    "effects": "Fog",
                    "image_prompt": f"2D courtyard {i}",
                    "still_image_prompt": f"2D courtyard {i} with @CHAR-01-KABIR",
                    "motion_prompt": f"SCENE {i:02d}\nCLIP LENGTH: 5 seconds\nSCENE ACTION\n@CHAR-01-KABIR stands.\nCAMERA MOVEMENT\nSlow push-in.",
                    "opening_characters": ["CHAR-01-KABIR"],
                    "characters": ["CHAR-01-KABIR"],
                    "background": "",
                    "audio_mode": "narration",
                    "continuity_from_previous": "Opening beat" if i == 1 else f"Continues from scene {i - 1}",
                    "sound_cues": [],
                }
                for i in range(1, 5)
            ],
        }
        st_fp = {"created_at": c.now()}
        c.accept_plan(small_plan, st_fp, "idea-1")
        c.save(fp_path, small_plan)
        c.save(flow_dir / "state.json", st_fp)
        c.save(
            flow_dir / "semantic-review.json",
            {"format": "hermes.semantic-review.v1", "plan_sha256": c.plan_hash(small_plan), "scenes": [{"scene": i, "setting_consistent": True, "missing_characters": [], "camera_safe": True} for i in range(1, 5)]},
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(fp_path)

        zip1 = self.root / "partial1.zip"
        zip2 = self.root / "partial2.zip"
        src_p = self.root / "zip_partial"
        _make_png(src_p / "@CHAR-01-KABIR.png", (15, 25, 35))
        for n in (1, 2, 3):
            _make_png(src_p / f"scene {n}.png", (20 * n, 30, 40))
        with zipfile.ZipFile(zip1, "w") as zf:
            for nm in ("@CHAR-01-KABIR.png", "scene 1.png", "scene 2.png", "scene 3.png"):
                zf.write(src_p / nm, arcname=nm)
        _make_png(src_p / "scene 4.png", (90, 80, 70))
        with zipfile.ZipFile(zip2, "w") as zf:
            zf.write(src_p / "scene 4.png", arcname="scene 4.png")

        fake_fl = _FakeFlowAgentPage(zip1)
        orig_on_click = fake_fl.on_click

        def _recovery_aware_click(selector: str) -> None:
            before_len = len(fake_fl.sent_prompts)
            orig_on_click(selector)
            if len(fake_fl.sent_prompts) > before_len and "scene 4 (" in fake_fl.sent_prompts[-1].lower() and "scene 1 (" not in fake_fl.sent_prompts[-1].lower():
                fake_fl.media_items.append({"media_id": "m-s4-rec", "src": "https://flow.google.com/s4r", "src_key": "s4r", "label": "scene 4"})

        fake_fl.on_click = _recovery_aware_click
        zip_calls = []

        def _dl_seq(pg, dl_dir, **kw):
            zip_calls.append(1)
            return zip1 if len(zip_calls) == 1 else zip2

        @contextmanager
        def _fake_fl_open(*a, **kw):
            dl = self.local / "dl-fl-rec"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_fl]), dl

        with patch("runtime.flow_agent_runner.open_session", _fake_fl_open), \
             patch("runtime.flow_agent_runner.select_page", return_value=fake_fl), \
             patch("runtime.flow_agent_runner._click_download_project_zip", side_effect=_dl_seq), \
             patch("runtime.flow_agent_runner.Telegram.call", return_value={"message_id": 10}):
            res_fl = flow_agent_runner.run_flow_agent(fp_path, timeout_seconds=12, poll_seconds=0.01, send_gallery=False)

        self.assertEqual(2, len(zip_calls))
        self.assertEqual(4, res_fl["assets"])
        st_final = c.read(flow_dir / "state.json")
        # Crucial check: @CHAR-01-KABIR retained its verified PNG file across the recovery import!
        self.assertIsNotNone(st_final["assets"]["CHAR-01-KABIR"]["file"])
        self.assertTrue(all(f"opening-{i:03}" in st_final["assets"] for i in range(1, 5)))

    def test_flow_agent_side_panel_rightmost_submit_and_automatic_standard_flow_fallback(self):
        from playwright.sync_api import sync_playwright

        # 1. Verify Playwright targets ONLY the <aside> right-side Flow Agent contenteditable input and Send button
        #    (even when the bottom canvas has a disabled 'Start generation' + 'What do you want to create?' box).
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            try:
                page.set_content(
                    """<!doctype html><html><body style="margin:0">
                    <div id="bottom" style="position:fixed;left:220px;bottom:20px;width:500px">
                        <textarea aria-label="What do you want to create?" style="width:360px;height:40px"></textarea>
                        <button aria-label="Start generation" disabled>Start generation</button>
                    </div>
                    <aside style="position:fixed;right:0;top:0;width:380px;height:700px">
                        <button aria-label="Close">right_panel_close</button>
                        <div id="agent-box" contenteditable="true" role="textbox" aria-label="Ask Flow..." style="width:320px;height:60px"></div>
                        <button id="agent-send" aria-label="Send" style="width:40px;height:40px"
                            onclick="window._sentText = document.getElementById('agent-box').innerText.trim(); document.getElementById('agent-box').innerText='';">Send</button>
                    </aside>
                    </body></html>"""
                )
                flow_agent_runner._fill_and_send_side_panel(page, "Create @CHAR-01-KABIR sheet in 16:9")
                sent_val = page.evaluate("() => window._sentText || ''")
                bottom_val = page.eval_on_selector("#bottom textarea", "el => el.value")
                self.assertIn("@CHAR-01-KABIR", sent_val)
                self.assertEqual("", bottom_val)
            finally:
                context.close()
                browser.close()

        # 2. When Flow Agent side panel fails or times out, run_flow_agent releases lock cleanly and falls back
        #    automatically to runtime.flow_runner.run_flow instead of telling students to click manually.
        fb_dir = self.projects / "flow-auto-fallback"
        fb_dir.mkdir(parents=True)
        fb_plan = fb_dir / "plan.json"
        p_obj = {
            "format": "antigravity.horror.v1",
            "title": "Auto Fallback",
            "target_seconds": 60,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [
                {"id": "idea-1", "title": "Auto Fallback", "text": "रात को ठंडी हवा चली।"},
                {"id": "idea-2", "title": "Alt", "text": "पीपल के नीचे सन्नाटा था।"},
            ],
            "script": [{"scene": 1, "speaker": "NARRATOR", "text": "रात को ठंडी हवा चली।"}],
            "characters": [{"id": "CHAR-01-KABIR", "tag": "@CHAR-01-KABIR", "name": "Kabir", "reference_prompt": "2D Kabir"}],
            "backgrounds": [],
            "scenes": [
                {
                    "scene": 1,
                    "title": "S1",
                    "opening": "Misty yard",
                    "action": "Mist drifts",
                    "camera": "Slow push-in",
                    "ending": "Hold",
                    "effects": "Fog",
                    "image_prompt": "2D courtyard",
                    "still_image_prompt": "2D courtyard with @CHAR-01-KABIR",
                    "motion_prompt": "SCENE 01\nCLIP LENGTH: 5 seconds\nSCENE ACTION\n@CHAR-01-KABIR stands.\nCAMERA MOVEMENT\nSlow push-in.",
                    "opening_characters": ["CHAR-01-KABIR"],
                    "characters": ["CHAR-01-KABIR"],
                    "background": "",
                    "audio_mode": "narration",
                    "continuity_from_previous": "Opening beat",
                    "sound_cues": [],
                }
            ],
        }
        st_fb = {"created_at": c.now()}
        c.accept_plan(p_obj, st_fb, "idea-1")
        c.save(fb_plan, p_obj)
        c.save(fb_dir / "state.json", st_fb)
        c.save(
            fb_dir / "semantic-review.json",
            {"format": "hermes.semantic-review.v1", "plan_sha256": c.plan_hash(p_obj), "scenes": [{"scene": 1, "setting_consistent": True, "missing_characters": [], "camera_safe": True}]},
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(fb_plan)

        fake_pg = _FakeFlowAgentPage(self.root / "unused.zip")
        fake_pg.url = "https://flow.google.com/project/fb-proj-1"
        run_flow_calls = []

        @contextmanager
        def _fake_open_fb(*a, **kw):
            dl = self.local / "dl-fb"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_pg]), dl

        def _fake_std_flow(proj_arg, **kwargs):
            # Acquire lock inside run_flow to verify run_flow_agent released store.lock before fallback!
            with flow_agent_runner.store.lock(Path(proj_arg).parent):
                run_flow_calls.append((str(proj_arg), kwargs))
            return {"project": str(proj_arg), "flow_project_url": "https://flow.google.com/project/fb-proj-1", "assets_ready": 2, "gallery": {"sent": True}}

        with patch("runtime.flow_agent_runner.open_session", _fake_open_fb), \
             patch("runtime.flow_agent_runner.select_page", return_value=fake_pg), \
             patch("runtime.flow_agent_runner._open_flow_agent_side_panel", side_effect=RuntimeError("Could not open Google Flow Agent side panel ('Flow agent' -> 'Use side panel').")), \
             patch("runtime.flow_runner.run_flow", side_effect=_fake_std_flow):
            res = flow_agent_runner.run_flow_agent(fb_plan, timeout_seconds=5, poll_seconds=0.01, send_gallery=True)

        self.assertEqual("standard-fallback", res["flow_mode"])
        self.assertEqual(2, res["assets"])
        self.assertEqual(1, len(run_flow_calls))
        self.assertTrue(run_flow_calls[0][1]["send_gallery"])

    def test_all_python_files_avoid_python312_only_fstring_syntax_for_python311_students(self):
        import ast

        root = Path(__file__).resolve().parents[1]
        violations = []
        for py_file in sorted(root.rglob("*.py")):
            if any(part in py_file.parts for part in (".local", "__pycache__", ".git", "projects")):
                continue
            src = py_file.read_text(encoding="utf-8")
            tree = ast.parse(src, str(py_file))
            for node in ast.walk(tree):
                if hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
                    violations.append((str(py_file), node.lineno, "PEP 695 type alias"))
                if not isinstance(node, ast.JoinedStr):
                    continue
                seg = (ast.get_source_segment(src, node) or "").lstrip("fFrRuU")
                outer_q = next((q for q in ('"""', "'''", '"', "'") if seg.startswith(q)), None)
                for val in node.values:
                    if not isinstance(val, ast.FormattedValue):
                        continue
                    expr_src = ast.get_source_segment(src, val) or ""
                    if chr(92) in expr_src:
                        violations.append((str(py_file), val.lineno, f"backslash in f-string: {expr_src}"))
                    elif outer_q and len(outer_q) == 1 and outer_q in expr_src:
                        violations.append((str(py_file), val.lineno, f"same quote in f-string: {expr_src}"))
        self.assertEqual([], violations)

        wave = cp.render_animation_batch_prompt(
            duration_seconds=300,
            start_scene=21,
            end_scene=40,
            target_scenes=60,
            characters=[{"id": "CHAR-01-KABIR", "name": "Kabir", "look_summary": "Tired guard"}],
            story_text="रात को अस्पताल के गलियारे में घंटी बजी।",
            fresh_thread=True,
        )
        self.assertIn("IMPORTANT WAVE RULE FOR THIS 5 min VIDEO", wave)
        self.assertNotIn("Generate ALL scenes start to finish in order right now", wave)

    def test_background_plate_parser_clean_look_summary_and_tag_mapping(self):
        # 1. Verify look_summary strips Nano Banana boilerplate instead of clipping mid-header
        raw_chars_boilerplate = (
            "1. NAME: Ravi\n"
            "2. ASSET TAG – @CHAR-01-RAVI\n"
            "3. REFERENCE-SHEET IMAGE PROMPT:\n"
            "COPY INTO NANO BANANA / GOOGLE FLOW 2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
            "28-year-old villager in cream woollen shawl over dark brown kurta and iron lantern, neutral grey studio background, --ar 16:9"
        )
        parsed_chars = cp.parse_character_prompts(raw_chars_boilerplate)
        self.assertIn("28-year-old villager in cream woollen shawl", parsed_chars[0]["look_summary"])
        self.assertNotIn("COPY INTO NANO BANANA", parsed_chars[0]["look_summary"])

        # 2. Verify Step 5 parser produces valid BG-* IDs and #BGD-* tags
        bgs = cp.parse_background_prompts(SAMPLE_BGS_REPLY)
        self.assertEqual(["BG-01-PEEPAL-ROAD", "BG-02-COURTYARD-LANE", "BG-03-COURTYARD-GATE"], [b["id"] for b in bgs])
        self.assertEqual(["#BGD-01-PEEPAL-ROAD", "#BGD-02-COURTYARD-LANE", "#BGD-03-COURTYARD-GATE"], [b["tag"] for b in bgs])

        # 3. Verify ZIP extraction maps #BGD plates separately and never mistakes them for missing scenes
        zp = self.root / "flow-bgd.zip"
        src_p = self.root / "zip_bgd"
        for nm in ("@CHAR-01-KABIR_abc123.png", "#BGD-01-PEEPAL-ROAD_def456.png", "#BGD-02-COURTYARD-LANE_7890.png", "scene_1_1111.png", "scene_2_2222.png"):
            _make_png(src_p / nm)
        with zipfile.ZipFile(zp, "w") as zf:
            for nm in ("@CHAR-01-KABIR_abc123.png", "#BGD-01-PEEPAL-ROAD_def456.png", "#BGD-02-COURTYARD-LANE_7890.png", "scene_1_1111.png", "scene_2_2222.png"):
                zf.write(src_p / nm, arcname=nm)
        mapped = flow_agent_runner._extract_and_map_zip(
            zp,
            self.root / "unpack-bgd",
            {
                "characters": [{"id": "CHAR-01-KABIR", "name": "Kabir"}],
                "backgrounds": bgs[:2],
                "scenes": [{"scene": 1}, {"scene": 2}],
            },
        )
        self.assertEqual("@CHAR-01-KABIR_abc123.png", mapped["CHAR-01-KABIR"].name)
        self.assertEqual("#BGD-01-PEEPAL-ROAD_def456.png", mapped["BG-01-PEEPAL-ROAD"].name)
        self.assertEqual("#BGD-02-COURTYARD-LANE_7890.png", mapped["BG-02-COURTYARD-LANE"].name)
        self.assertEqual("scene_1_1111.png", mapped["opening-001"].name)
        self.assertEqual("scene_2_2222.png", mapped["opening-002"].name)

    def test_flow_agent_tags_tiles_batches_by_six_and_repairs_drifted_scenes_with_vlm_audit(self):
        # Verify:
        # 1) Go #1a (@CHAR) + Go #1b (#BGD) call _rename_flow_tile on unlabeled tiles
        # 2) Go #2 chunks scenes by 6 (8 scenes -> batches of 6 + 2) referencing BOTH #BGD and @CHAR
        # 3) Post-generation VLM audit detects bad Scene 3 background drift and regenerates ONLY Scene 3!
        proj_dir = self.projects / "flow-bgd-audit"
        proj_dir.mkdir(parents=True)
        plan_path = proj_dir / "plan.json"
        bgs = cp.parse_background_prompts(SAMPLE_BGS_REPLY)
        chars = cp.parse_character_prompts(SAMPLE_CHARS_REPLY)
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Tagged Consistency Test",
            "target_seconds": 45,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [
                {"id": "idea-1", "title": "Tagged Consistency Test", "text": " ".join(["रात को दरवाज़ा खुला।"] * 8)},
                {"id": "idea-2", "title": "Alt", "text": " ".join(["हवा तेज़ थी।"] * 8)},
            ],
            "script": [{"scene": i, "speaker": "NARRATOR", "text": "रात को दरवाज़ा खुला।"} for i in range(1, 9)],
            "characters": chars,
            "backgrounds": bgs,
            "scenes": [
                {
                    "scene": i,
                    "title": f"Beat {i}",
                    "background": bgs[(i - 1) % 3]["id"],
                    "opening": f"{bgs[(i - 1) % 3]['tag']} with @CHAR-01-KABIR",
                    "action": "Mist drifts gently",
                    "camera": "Slow push-in",
                    "ending": "Hold",
                    "effects": "Cold fog",
                    "image_prompt": f"2D horror frame {i} inside {bgs[(i - 1) % 3]['tag']}",
                    "still_image_prompt": f"2D frame {i} inside {bgs[(i - 1) % 3]['tag']} with @CHAR-01-KABIR",
                    "motion_prompt": f"SCENE {i:02d}\nCLIP LENGTH: 5 seconds\nSCENE ACTION\n@CHAR-01-KABIR stands calmly.\nCAMERA MOVEMENT\nSlow push-in.",
                    "opening_characters": ["CHAR-01-KABIR"],
                    "characters": ["CHAR-01-KABIR"],
                    "audio_mode": "narration",
                    "continuity_from_previous": "Opening beat" if i == 1 else f"Continues from scene {i - 1}",
                    "sound_cues": [],
                }
                for i in range(1, 9)
            ],
        }
        st = {"created_at": c.now()}
        c.accept_plan(plan, st, "idea-1")
        c.save(plan_path, plan)
        c.save(proj_dir / "state.json", st)
        c.save(
            proj_dir / "semantic-review.json",
            {
                "format": "hermes.semantic-review.v1",
                "plan_sha256": c.plan_hash(plan),
                "scenes": [{"scene": i, "setting_consistent": True, "missing_characters": [], "camera_safe": True} for i in range(1, 9)],
            },
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(plan_path)

        zip_initial = self.root / "audit-initial.zip"
        zip_repair = self.root / "audit-repair.zip"
        src_a = self.root / "zip_audit_init"
        for fn in ("@CHAR-01-KABIR.png", "@CHAR-02-CHUDAIL.png", "#BGD-01-PEEPAL-ROAD.png", "#BGD-02-COURTYARD-LANE.png", "#BGD-03-COURTYARD-GATE.png"):
            _make_png(src_a / fn, (10, 20, 30))
        for n in range(1, 9):
            _make_png(src_a / f"scene {n}.png", (20 * n, 30, 50))
        with zipfile.ZipFile(zip_initial, "w") as zf:
            for item in src_a.glob("*.png"):
                zf.write(item, arcname=item.name)

        src_r = self.root / "zip_audit_rep"
        _make_png(src_r / "scene 3.png", (99, 88, 77))
        with zipfile.ZipFile(zip_repair, "w") as zf:
            zf.write(src_r / "scene 3.png", arcname="scene 3.png")

        class _UnlabeledAgentPage(_FakeFlowAgentPage):
            def on_click(self, selector: str) -> None:
                if "Start generation" in selector:
                    text = self.filled_text
                    self.sent_prompts.append(text)
                    if "@CHAR-01-KABIR" in text and "scene " not in text.lower() and "empty background plate" not in text.lower():
                        # Omit labels intentionally so _tag_agent_tiles must rename them!
                        self.media_items.extend([
                            {"media_id": "u-c1", "src": "https://flow.google.com/uc1", "src_key": "uc1", "label": ""},
                            {"media_id": "u-c2", "src": "https://flow.google.com/uc2", "src_key": "uc2", "label": ""},
                        ])
                    elif "empty background plate" in text.lower() and "scene " not in text.lower():
                        self.media_items.extend([
                            {"media_id": "u-b1", "src": "https://flow.google.com/ub1", "src_key": "ub1", "label": ""},
                            {"media_id": "u-b2", "src": "https://flow.google.com/ub2", "src_key": "ub2", "label": ""},
                            {"media_id": "u-b3", "src": "https://flow.google.com/ub3", "src_key": "ub3", "label": ""},
                        ])
                    elif "rename every single generated scene image" in text.lower():
                        for m in __import__("re").finditer(r"scene\s+(\d+)\s*\(", text, __import__("re").I):
                            sn = m.group(1)
                            idx_n = len(self.media_items) + 1
                            self.media_items.append(
                                {"media_id": f"u-s{sn}-{idx_n}", "src": f"https://flow.google.com/us{sn}_{idx_n}", "src_key": f"us{sn}_{idx_n}", "label": f"scene {sn}"}
                            )
                else:
                    super().on_click(selector)

        fake_pg = _UnlabeledAgentPage(zip_initial)
        rename_calls = []
        zip_seq = []
        vlm_calls = []

        def _fake_rename(_pg, mid, tag):
            rename_calls.append((mid, tag))
            return True

        def _seq_dl(*a, **kw):
            zip_seq.append(1)
            return zip_initial if len(zip_seq) == 1 else zip_repair

        def _fake_vision(prompt, imgs):
            vlm_calls.append(prompt)
            if "Scene 3." in prompt:
                return {"pass": False, "reason": "wrong house interior instead of courtyard gate"}
            return {"pass": True, "reason": "setting and character match"}

        @contextmanager
        def _fake_open(*a, **kw):
            dl = self.local / "dl-audit"
            dl.mkdir(parents=True, exist_ok=True)
            yield NS(pages=[fake_pg]), dl

        with patch("runtime.flow_agent_runner.open_session", _fake_open), \
             patch("runtime.flow_agent_runner.select_page", return_value=fake_pg), \
             patch("runtime.flow_agent_runner._rename_flow_tile", side_effect=_fake_rename), \
             patch("runtime.flow_agent_runner._click_download_project_zip", side_effect=_seq_dl):
            res = flow_agent_runner.run_flow_agent(
                plan_path,
                timeout_seconds=12,
                poll_seconds=0.01,
                send_gallery=False,
                verify_openings=True,
                vision_fn=_fake_vision,
            )

        # Verify all 2 characters and 3 backgrounds were renamed on the Flow grid with @CHAR and #BGD tags
        self.assertEqual(
            [
                ("u-c1", "@CHAR-01-KABIR"),
                ("u-c2", "@CHAR-02-CHUDAIL"),
                ("u-b1", "#BGD-01-PEEPAL-ROAD"),
                ("u-b2", "#BGD-02-COURTYARD-LANE"),
                ("u-b3", "#BGD-03-COURTYARD-GATE"),
            ],
            rename_calls,
        )
        # Prompts: 1 chars + 1 bgs + 2 scene chunks (6 + 2) + 1 repair batch (Scene 3 only) = 5 turns!
        self.assertEqual(5, len(fake_pg.sent_prompts))
        self.assertIn("batch 1 of 2", fake_pg.sent_prompts[2])
        self.assertIn("batch 2 of 2", fake_pg.sent_prompts[3])
        self.assertIn("STRICT SETTING FIX", fake_pg.sent_prompts[4])
        self.assertIn("background: #BGD-03-COURTYARD-GATE | characters: @CHAR-01-KABIR", fake_pg.sent_prompts[4])
        self.assertEqual(8, len(vlm_calls))
        self.assertEqual("agent", res["flow_mode"])

        _, _, st_after = c.project(plan_path)
        self.assertEqual("verified-vlm", st_after["assets"]["opening-001"]["provenance"]["visual_review"])
        self.assertEqual("verified-vlm-repaired", st_after["assets"]["opening-003"]["provenance"]["visual_review"])
        self.assertIsNotNone(st_after["assets"]["BG-01-PEEPAL-ROAD"]["file"])

    def test_new_flow_agent_ui_sets_image_defaults_to_x1_and_waits_for_send_unlock(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            try:
                page.set_content(
                    """<!doctype html><html><body style="margin:0">
                    <div id="agent-drawer" style="position:fixed;right:0;top:0;width:360px;height:700px">
                        <div id="main-chat">
                            <button aria-label="Agent settings" onclick="openSettings()">settings</button>
                            <button aria-label="Close">right_panel_close</button>
                            <div id="box" role="textbox" contenteditable="true" aria-label="What do you want to create?"
                                oninput="unlockSend()" style="width:300px;height:40px"></div>
                            <button id="send-btn" aria-label="Start generation" disabled
                                onclick="window._agentSent = document.getElementById('box').innerText.trim(); document.getElementById('box').innerText='';">Send</button>
                        </div>
                        <div id="settings-view" style="display:none">
                            <button aria-label="Back" onclick="closeSettings()">arrow_back</button>
                            <button role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true'); window._neverClicked=true;">Never</button>
                            <button id="img-def-btn" onclick="openImgDefaults()">image\nImage defaults\n🍌 Nano Banana 3, 16:9, 2 outputs</button>
                        </div>
                        <div id="img-defaults-view" style="display:none">
                            <button aria-label="Back" onclick="closeImgDefaults()">arrow_back</button>
                            <button aria-label="Aspect ratio: 16:9">16:9 arrow_drop_down</button>
                            <button role="radio" aria-checked="false" onclick="window._agentX1=true; document.getElementById('img-def-btn').innerText='Image defaults\\n🍌 Nano Banana 3, 16:9, 1 output';">x1</button>
                            <button role="radio" aria-checked="true">x2</button>
                        </div>
                    </div>
                    <script>
                    function openSettings() {
                        document.getElementById('main-chat').style.display='none';
                        document.getElementById('settings-view').style.display='block';
                    }
                    function closeSettings() {
                        document.getElementById('settings-view').style.display='none';
                        document.getElementById('main-chat').style.display='block';
                    }
                    function openImgDefaults() {
                        document.getElementById('settings-view').style.display='none';
                        document.getElementById('img-defaults-view').style.display='block';
                    }
                    function closeImgDefaults() {
                        document.getElementById('img-defaults-view').style.display='none';
                        document.getElementById('settings-view').style.display='block';
                    }
                    function unlockSend() {
                        setTimeout(() => { document.getElementById('send-btn').disabled = false; }, 180);
                    }
                    </script></body></html>"""
                )
                flow_agent_runner._ensure_agent_settings(page)
                self.assertTrue(page.evaluate("() => !!window._neverClicked"))
                self.assertTrue(page.evaluate("() => !!window._agentX1"))
                self.assertTrue(page.locator("button[aria-label='Agent settings']").is_visible())

                flow_agent_runner._fill_and_send_side_panel(page, "Create #BGD-01-COURTYARD empty plate")
                self.assertIn("#BGD-01-COURTYARD", page.evaluate("() => window._agentSent || ''"))
            finally:
                context.close()
                browser.close()

    def test_chatgpt_plan_semantic_review_passes_check_plan_and_flow_agent_direct_tile_recovery(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from playwright.sync_api import sync_playwright
        from runtime import plan_checks

        chars = cp.parse_character_prompts(SAMPLE_CHARS_REPLY)[:1]
        bgs = cp.parse_background_prompts(SAMPLE_BGS_REPLY)[:1]
        anim_parsed = cp.parse_animation_prompts(SAMPLE_ANIM_PART1)
        # Keep only Scene 1 for compact test
        anim_parsed["scenes"] = anim_parsed["scenes"][:1]
        base_plan = {
            "format": "antigravity.horror.v1",
            "title": "Semantic & Direct Recovery",
            "target_seconds": 30,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        updated_plan, review_rows, _ = cp.build_chatgpt_plan_from_outputs(
            base_plan,
            idea={"id": "idea-1", "title": "Peepal Night"},
            story_text="रात के बारह बज चुके थे। पीपल के पेड़ के नीचे ठंडी हवा चल रही थी।",
            characters=chars,
            backgrounds=bgs,
            parsed_scenes=anim_parsed,
        )
        sem_doc = {
            "format": "hermes.semantic-review.v1",
            "plan_sha256": c.plan_hash(updated_plan),
            "source": "chatgpt-masterclass",
            "scenes": review_rows,
        }
        chk = plan_checks.check_plan(updated_plan, sem_doc, pre_approval=False)
        self.assertTrue(chk["ready"], msg=str(chk))

        rec_dir = self.projects / "flow-direct-recovery"
        rec_dir.mkdir(parents=True)
        rec_plan_path = rec_dir / "plan.json"
        st_rec = {"created_at": c.now()}
        c.accept_plan(updated_plan, st_rec, "idea-1")
        c.save(rec_plan_path, updated_plan)
        c.save(rec_dir / "state.json", st_rec)
        c.save(rec_dir / "semantic-review.json", sem_doc)
        c.save(
            rec_dir / "browser-context.json",
            {
                "project_id": "proj-direct-1",
                "flow_project_url": "https://flow.google.com/project/proj-direct-1",
                "flow_agent_chars_done": True,
                "flow_agent_char_media": {"CHAR-01-KABIR": "m-char-1"},
                "flow_agent_bgs_done": True,
                "flow_agent_bg_media": {"BG-01-PEEPAL-ROAD": "m-bg-1"},
                "flow_agent_scenes_work_sha": c.plan_hash(updated_plan),
                "flow_agent_scenes_plan_sha": c.plan_hash(updated_plan),
                "flow_agent_done_scenes": [1],
            },
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(rec_plan_path)

        png_buf = self.root / "sample_16x9.png"
        Image.new("RGB", (64, 36), (120, 40, 30)).save(png_buf, format="PNG")
        png_bytes = png_buf.read_bytes()
        sc1_alt = updated_plan["scenes"][0]["still_image_prompt"]
        ch1_alt = chars[0]["reference_prompt"]
        bg1_alt = bgs[0]["empty_prompt"]

        class _DirectHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/img/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png_bytes)))
                    self.end_headers()
                    self.wfile.write(png_bytes)
                    return
                html = f"""<!doctype html><html><body>
                <header style="height:60px;display:flex;justify-content:space-between">
                    <div>
                        <input aria-label="Editable text" value="Peepal Night" />
                        <button aria-label="More options for the project">more_vert</button>
                    </div>
                    <button aria-label="More options" onclick="document.getElementById('hdr-menu').style.display='block'">more_vert</button>
                </header>
                <div id="hdr-menu" style="display:none">
                    <button role="menuitem" onclick="document.getElementById('dl-dlg').style.display='block'">Download project</button>
                </div>
                <div id="dl-dlg" role="dialog" style="display:none">
                    <button onclick="document.getElementById('dl-dlg').style.display='none'; document.getElementById('toast').style.display='block';">Download</button>
                </div>
                <div id="toast" style="display:none">Downloading (0 of 3)... <button>Cancel</button> <button>Dismiss</button></div>
                <main style="height:300px;overflow:auto">
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="Kabir beside ancient peepal tree">
                        <img data-media-id="m-sc-1" src="/img/scene1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="#BGD-01-PEEPAL-ROAD">
                        <img data-media-id="m-bg-1" src="/img/bg1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="@CHAR-01-KABIR">
                        <img data-media-id="m-char-1" src="/img/char1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                </main>
                <aside style="position:fixed;right:0;top:0;width:340px;height:700px">
                    <button aria-label="Agent settings">settings_2</button>
                    <button aria-label="Close">right_panel_close</button>
                    <div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
                    <button aria-label="Start generation">arrow_forward</button>
                    <img src="/img/char1=s1600-rw" alt={json.dumps(ch1_alt)} />
                    <img src="/img/bg1=s1600-rw" alt={json.dumps(bg1_alt)} />
                    <img src="/img/scene1=s1600-rw" alt={json.dumps(sc1_alt)} />
                </aside>
                </body></html>"""
                raw = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base_url = f"http://127.0.0.1:{srv.server_port}/project/proj-direct-1"
        ctx_saved = c.read(rec_dir / "browser-context.json")
        ctx_saved["flow_project_url"] = base_url
        c.save(rec_dir / "browser-context.json", ctx_saved)

        @contextmanager
        def _fake_open_direct(*a, **kw):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, self.root / "dl-direct"
                finally:
                    context.close()
                    browser.close()

        with patch("runtime.flow_agent_runner.open_session", _fake_open_direct), \
             patch("runtime.flow_agent_runner._click_download_project_zip", side_effect=RuntimeError("Flow project ZIP download stalled at 0 of 3 after 15s.")), \
             patch("runtime.flow_runner.run_flow") as std_mock:
            res = flow_agent_runner.run_flow_agent(
                rec_plan_path,
                timeout_seconds=15,
                poll_seconds=0.05,
                send_gallery=False,
                verify_openings=False,
            )

        std_mock.assert_not_called()
        self.assertEqual("agent", res["flow_mode"])
        _, _, st_final = c.project(rec_plan_path)
        self.assertIsNotNone(st_final["assets"]["CHAR-01-KABIR"]["file"])
        self.assertIsNotNone(st_final["assets"]["BG-01-PEEPAL-ROAD"]["file"])
        self.assertEqual(
            "Flow Agent direct tile download",
            st_final["assets"]["opening-001"]["provenance"]["inspection_basis"],
        )

    def test_agent_settings_selects_nano_banana_2_1_and_resume_exports_existing_grid_scenes(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from PIL import Image
        from playwright.sync_api import sync_playwright
        from runtime import plan_checks
        from runtime.visual_prompts import compile_plan

        # 1. Agent settings Image defaults ALREADY has 16:9 + 1 output, ONLY model is Nano Banana 3 -> opens & switches to Nano Banana 2.1!
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 720})
            page = context.new_page()
            try:
                page.set_content(
                    """<!doctype html><html><body style="margin:0">
                    <button aria-label="Settings trigger" disabled>Nano Banana</button>
                    <div id="agent-drawer" style="position:fixed;right:0;top:0;width:360px;height:700px">
                        <div id="main-chat">
                            <button aria-label="Agent settings" onclick="openSettings()">settings</button>
                            <button aria-label="Close">right_panel_close</button>
                            <div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
                        </div>
                        <div id="settings-view" style="display:none">
                            <button aria-label="Back" onclick="closeSettings()">arrow_back</button>
                            <button role="radio" aria-checked="true">Never</button>
                            <button id="img-def-btn" onclick="openImgDefaults()">image\nImage defaults\n🍌 Nano Banana 3, 16:9, 1 output</button>
                        </div>
                        <div id="img-defaults-view" style="display:none">
                            <button aria-label="Back" onclick="closeImgDefaults()">arrow_back</button>
                            <button role="radio" aria-checked="false" onclick="pickModel('Nano Banana 2 Lite')">Nano Banana 2 Lite</button>
                            <button role="radio" aria-checked="false" onclick="pickModel('Nano Banana 2.1')">Nano Banana 2.1</button>
                            <button role="radio" aria-checked="true" onclick="pickModel('Nano Banana 3')">Nano Banana 3</button>
                            <button aria-label="Aspect ratio: 16:9">16:9 arrow_drop_down</button>
                            <button role="radio" aria-checked="true">x1</button>
                        </div>
                    </div>
                    <script>
                    function openSettings() { document.getElementById('main-chat').style.display='none'; document.getElementById('settings-view').style.display='block'; }
                    function closeSettings() { document.getElementById('settings-view').style.display='none'; document.getElementById('main-chat').style.display='block'; }
                    function openImgDefaults() { document.getElementById('settings-view').style.display='none'; document.getElementById('img-defaults-view').style.display='block'; }
                    function closeImgDefaults() { document.getElementById('img-defaults-view').style.display='none'; document.getElementById('settings-view').style.display='block'; }
                    function pickModel(m) {
                        window._pickedAgentModel = m;
                        document.getElementById('img-def-btn').innerText = 'image\\nImage defaults\\n🍌 ' + m + ', 16:9, 1 output';
                    }
                    </script></body></html>"""
                )
                flow_agent_runner._ensure_agent_settings(page)
                self.assertEqual("Nano Banana 2.1", page.evaluate("() => window._pickedAgentModel || ''"))
                self.assertIn("Nano Banana 2.1", page.locator("#img-def-btn").inner_text())
            finally:
                context.close()
                browser.close()

        # 2. Resume of incomplete Flow Agent run (scene 1 done, flow_agent_scenes_plan_sha missing) finds scene 1 already on grid -> downloads without re-prompting!
        chars = cp.parse_character_prompts(SAMPLE_CHARS_REPLY)[:1]
        bgs = cp.parse_background_prompts(SAMPLE_BGS_REPLY)[:1]
        scenes = [
            {
                "scene": 1,
                "title": "Peepal Night",
                "background": bgs[0]["id"],
                "opening": f"{bgs[0]['tag']} with {chars[0]['tag']}",
                "action": "Mist creeps past boots",
                "camera": "Slow push-in",
                "ending": "Hold",
                "effects": "Cold lantern glow",
                "image_prompt": f"2D folk-horror frame with {chars[0]['tag']} inside {bgs[0]['tag']}",
                "still_image_prompt": f"2D folk-horror frame with {chars[0]['tag']} beside ancient peepal tree",
                "motion_prompt": "SCENE 01\nCLIP LENGTH: 5 seconds\nSCENE ACTION\nLantern flickers.\nCAMERA MOVEMENT\nSlow push-in.",
                "opening_characters": [chars[0]["id"]],
                "characters": [chars[0]["id"]],
                "audio_mode": "narration",
                "continuity_from_previous": "Opening beat",
                "sound_cues": [],
                "duration_seconds": 5.0,
            }
        ]
        res_dir = self.projects / "hindi-folk-horror-resume-grid"
        res_dir.mkdir(parents=True)
        res_plan_path = res_dir / "plan.json"
        res_plan = {
            "format": "antigravity.horror.v1",
            "title": "Resume Grid",
            "target_seconds": 45,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [
                {"id": "idea-1", "title": "Resume Grid", "text": "अरे अन्दर कौन है?"},
                {"id": "idea-2", "title": "Alt", "text": "हवा तेज़ थी।"},
            ],
            "script": [{"scene": 1, "speaker": "NARRATOR", "text": "अरे अन्दर कौन है?"}],
            "characters": chars,
            "backgrounds": bgs,
            "scenes": scenes,
        }
        res_state = {"created_at": c.now()}
        c.accept_plan(res_plan, res_state, "idea-1")
        c.save(res_plan_path, res_plan)
        c.save(res_dir / "state.json", res_state)
        c.save(
            res_dir / "semantic-review.json",
            {
                "format": "hermes.semantic-review.v1",
                "plan_sha256": c.plan_hash(res_plan),
                "scenes": [{"scene": 1, "setting_consistent": True, "missing_characters": [], "camera_safe": True}],
            },
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(res_plan_path)
        compile_plan(res_plan_path)
        c.save(
            res_dir / "browser-context.json",
            {
                "project_id": "proj-resume-grid",
                "flow_project_url": "https://flow.google.com/project/proj-resume-grid",
                "flow_agent_chars_done": True,
                "flow_agent_char_media": {chars[0]["id"]: "m-c1"},
                "flow_agent_bgs_done": True,
                "flow_agent_bg_media": {bgs[0]["id"]: "m-b1"},
                "flow_agent_scenes_work_sha": c.plan_hash(res_plan),
                "flow_agent_done_scenes": [],
            },
        )

        png_buf = self.root / "resume_sample.png"
        Image.new("RGB", (64, 36), (40, 60, 80)).save(png_buf, format="PNG")
        png_bytes = png_buf.read_bytes()

        class _ResumeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.startswith("/img/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png_bytes)))
                    self.end_headers()
                    self.wfile.write(png_bytes)
                    return
                html = f"""<!doctype html><html><body>
                <button aria-label="Settings trigger" disabled>Nano Banana</button>
                <main style="height:300px;overflow:auto">
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="Kabir beside ancient peepal tree">
                        <img data-media-id="m-sc1" src="/img/s1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="#BGD-01-PEEPAL-ROAD">
                        <img data-media-id="m-b1" src="/img/b1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                    <FLOW-GRID-TILE-CONTAINER role="group" aria-label="@CHAR-01-KABIR">
                        <img data-media-id="m-c1" src="/img/c1=s1600-rw" alt="Tile displaying a user's image" />
                    </FLOW-GRID-TILE-CONTAINER>
                </main>
                <aside style="position:fixed;right:0;top:0;width:340px;height:700px">
                    <button aria-label="Agent settings">settings_2</button>
                    <button aria-label="Close">right_panel_close</button>
                    <div role="textbox" contenteditable="true" aria-label="What do you want to create?"></div>
                    <img src="/img/c1=s1600-rw" alt={json.dumps(chars[0]["reference_prompt"])} />
                    <img src="/img/b1=s1600-rw" alt={json.dumps(bgs[0]["empty_prompt"])} />
                    <img src="/img/s1=s1600-rw" alt={json.dumps(scenes[0]["still_image_prompt"])} />
                </aside>
                </body></html>"""
                raw = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ResumeHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        ctx_r = c.read(res_plan_path.with_name("browser-context.json"))
        ctx_r["flow_project_url"] = f"http://127.0.0.1:{srv.server_port}/project/proj-resume-grid"
        c.save(res_plan_path.with_name("browser-context.json"), ctx_r)

        @contextmanager
        def _fake_open_resume(*a, **kw):
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context(accept_downloads=True)
                try:
                    yield context, self.root / "dl-resume"
                finally:
                    context.close()
                    browser.close()

        with patch("runtime.flow_agent_runner.open_session", _fake_open_resume), \
             patch("runtime.flow_agent_runner._send_agent_batch_and_wait", side_effect=AssertionError("Must not regenerate existing grid scenes")), \
             patch("runtime.flow_agent_runner._click_download_project_zip", side_effect=RuntimeError("ZIP skip")):
            out = flow_agent_runner.run_flow_agent(
                res_plan_path,
                timeout_seconds=15,
                poll_seconds=0.05,
                send_gallery=False,
                verify_openings=False,
            )

        self.assertEqual("agent", out["flow_mode"])
        st_done = c.project(res_plan_path)[2]
        self.assertIsNotNone(st_done["assets"]["opening-001"]["file"])
        self.assertEqual(c.plan_hash(res_plan), c.read(res_plan_path.with_name("browser-context.json"))["flow_agent_scenes_plan_sha"])

    def test_flow_agent_vlm_progress_updates_escape_cleanup_and_panel_click_retry(self):
        # Verify _tag_agent_tiles presses Escape, _fill_and_send_side_panel recovers from a blocked first click,
        # and VLM consistency audit updates LiveProgress before & during review (never leaving 'Retrying' stuck).
        chars = cp.parse_character_prompts(SAMPLE_CHARS_REPLY)[:1]
        bgs = cp.parse_background_prompts(SAMPLE_BGS_REPLY)[:1]
        res_dir = self.projects / "hindi-folk-horror-vlm-prog"
        res_dir.mkdir(parents=True)
        res_plan_path = res_dir / "plan.json"
        res_plan = {
            "format": "antigravity.horror.v1",
            "title": "VLM Progress",
            "target_seconds": 45,
            "script_source": "scratch",
            "video_provider": "vibes",
            "workflow_mode": "chatgpt",
            "script_options": [
                {"id": "idea-1", "title": "VLM Progress", "text": "रात को दरवाज़ा खुला।"},
                {"id": "idea-2", "title": "Alt", "text": "हवा तेज़ थी।"},
            ],
            "script": [{"scene": 1, "speaker": "NARRATOR", "text": "रात को दरवाज़ा खुला।"}],
            "characters": chars,
            "backgrounds": bgs,
            "scenes": [
                {
                    "scene": 1,
                    "title": "Peepal Night",
                    "background": bgs[0]["id"],
                    "opening": f"{bgs[0]['tag']} with {chars[0]['tag']}",
                    "action": "Mist creeps",
                    "camera": "Slow push-in",
                    "ending": "Hold",
                    "effects": "Cold lantern",
                    "image_prompt": f"2D frame with {chars[0]['tag']} inside {bgs[0]['tag']}",
                    "still_image_prompt": f"2D frame with {chars[0]['tag']} beside ancient peepal tree",
                    "motion_prompt": "SCENE 01\nCLIP LENGTH: 5 seconds\nSCENE ACTION\nLantern flickers.\nCAMERA MOVEMENT\nSlow push-in.",
                    "opening_characters": [chars[0]["id"]],
                    "characters": [chars[0]["id"]],
                    "audio_mode": "narration",
                    "continuity_from_previous": "Opening beat",
                    "sound_cues": [],
                    "duration_seconds": 5.0,
                }
            ],
        }
        res_state = {"created_at": c.now()}
        c.accept_plan(res_plan, res_state, "idea-1")
        c.save(res_plan_path, res_plan)
        c.save(res_dir / "state.json", res_state)
        c.save(
            res_dir / "semantic-review.json",
            {
                "format": "hermes.semantic-review.v1",
                "plan_sha256": c.plan_hash(res_plan),
                "scenes": [{"scene": 1, "setting_consistent": True, "missing_characters": [], "camera_safe": True}],
            },
        )
        lifecycle.control_file().unlink(missing_ok=True)
        lifecycle.bind_new_project(res_plan_path)
        compile_plan(res_plan_path)

        # 1. Verify _fill_and_send_side_panel recovers if first click raises & _tag_agent_tiles sends Escape.
        pressed_keys = []
        click_attempts = {"n": 0}

        class _FlakyBox:
            def click(self, timeout=5000):
                click_attempts["n"] += 1
                if click_attempts["n"] == 1:
                    raise RuntimeError("Intercepted by menu overlay")

            def evaluate(self, _):
                return "TEXTAREA"

            def fill(self, _txt, timeout=15000):
                pass

            def input_value(self):
                return "hello prompt"

            def inner_text(self):
                return "hello prompt"

            def press(self, _k):
                pass

        class _Keyboard:
            def press(self, key):
                pressed_keys.append(key)

        class _FakePage:
            keyboard = _Keyboard()

            def wait_for_timeout(self, _ms):
                pass

            def evaluate(self, _js):
                return []

        send_clicks = []
        fake_box = _FlakyBox()
        with patch("runtime.flow_agent_runner._open_flow_agent_side_panel", return_value=fake_box), \
             patch("runtime.flow_agent_runner._find_side_panel_send", return_value=type("B", (), {"click": lambda self, timeout=10000: send_clicks.append(1)})()), \
             patch("runtime.flow_agent_runner._agent_panel_busy", return_value=True):
            flow_agent_runner._fill_and_send_side_panel(_FakePage(), "hello prompt")
        self.assertEqual(2, click_attempts["n"])
        self.assertIn("Escape", pressed_keys)
        self.assertEqual(1, len(send_clicks))

        pressed_keys.clear()
        with patch("runtime.flow_agent_runner._rename_flow_tile"):
            flow_agent_runner._tag_agent_tiles(
                _FakePage(),
                chars,
                [{"media_id": "m1", "label": "old"}],
                is_bg=False,
            )
        self.assertIn("Escape", pressed_keys)

        # 2. Verify LiveProgress announces VLM audit and gallery prep instead of freezing on Retrying/Generating.
        fake_open_file = res_dir / "assets" / "opening-001.png"
        fake_open_file.parent.mkdir(parents=True, exist_ok=True)
        _make_png(fake_open_file, (50, 60, 70))

        c.save(
            res_dir / "browser-context.json",
            {
                "project_id": "proj-vlm-prog",
                "flow_project_url": "https://flow.google.com/project/proj-vlm-prog",
                "flow_agent_chars_done": True,
                "flow_agent_char_media": {chars[0]["id"]: "m-c1"},
                "flow_agent_bgs_done": True,
                "flow_agent_bg_media": {bgs[0]["id"]: "m-b1"},
                "flow_agent_scenes_work_sha": c.plan_hash(res_plan),
                "flow_agent_done_scenes": [1],
                "flow_agent_scenes_plan_sha": c.plan_hash(res_plan),
            },
        )
        progress_msgs = []

        @contextmanager
        def _noop_session(*a, **kw):
            yield object(), self.root / "dl-vlm"

        def _fake_export(page, dl_dir, path, plan, state, compiled, project_id, flow_url, cmap, bmap, **kw):
            st_cur = c.read(path.with_name("state.json"))
            st_cur.setdefault("assets", {})
            phash = c.plan_hash(plan)
            for ref, mid in ((chars[0], "m-c1"), (bgs[0], "m-b1")):
                st_cur["assets"][ref["id"]] = {
                    "file": None,
                    "sha256": "a" * 64,
                    "plan_sha256": phash,
                    "provider_asset_id": mid,
                    "provenance": {"status": "verified-reference", "sha256": "a" * 64, "provider_project_id": project_id, "provider_media_id": mid, "submission_receipt": "r", "prompt_sha256": c.plan_hash(compiled["images"][ref["id"]]), "dependencies": {}},
                }
            st_cur["assets"]["opening-001"] = {
                "file": "assets/opening-001.png",
                "sha256": c.digest(fake_open_file),
                "plan_sha256": phash,
                "provider_asset_id": "m-s1",
                "provenance": {"status": "verified-original", "sha256": c.digest(fake_open_file), "provider_project_id": project_id, "provider_media_id": "m-s1", "submission_receipt": "r", "prompt_sha256": c.plan_hash(compiled["images"]["opening-001"]), "dependencies": {k: st_cur["assets"][k]["sha256"] for k in compiled["images"]["opening-001"]["references"]}, "visual_review": "not_performed"},
            }
            c.update(path, st_cur)
            state.clear()
            state.update(st_cur)
            return "mock-export"

        with patch("runtime.flow_agent_runner.open_session", _noop_session), \
             patch("runtime.flow_agent_runner.select_page", return_value=object()), \
             patch("runtime.flow_agent_runner._ensure_flow_project", side_effect=lambda *a, **k: c.read(res_dir / "browser-context.json")), \
             patch("runtime.flow_agent_runner._open_flow_agent_side_panel"), \
             patch("runtime.flow_agent_runner._ensure_agent_settings"), \
             patch("runtime.flow_agent_runner._export_and_import_agent_assets", side_effect=_fake_export), \
             patch("runtime.notifications.LiveProgress.update", side_effect=lambda txt: progress_msgs.append(txt)):
            flow_agent_runner.run_flow_agent(
                res_plan_path,
                timeout_seconds=15,
                poll_seconds=0.05,
                send_gallery=False,
                verify_openings=True,
                vision_fn=lambda p, imgs: {"pass": True, "reason": "ok"},
            )
        self.assertTrue(any("Auditing scene consistency (0/1)" in m for m in progress_msgs), progress_msgs)
        self.assertTrue(any("Preparing Telegram scene gallery" in m for m in progress_msgs), progress_msgs)
