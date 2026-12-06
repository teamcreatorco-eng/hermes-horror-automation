"""Offline tests for fast parallel storyboard generation, option drafting, and NVIDIA non-thinking calls."""
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from studio import cli, core as c
from runtime import plan_checks, storyboard_builder


class StoryboardBuilderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)
        (self.root / ".env").write_text("NVIDIA_API_KEY=nvapi-test\nTELEGRAM_BOT_TOKEN=123:tok\n", encoding="utf-8")

    def test_call_nvidia_json_disables_thinking_and_retries_without_kwarg_if_rejected(self):
        ok_resp = MagicMock(status_code=200, ok=True, headers={})
        ok_resp.json.return_value = {"choices": [{"message": {"content": '{"options": [{"title": "x"}]}'}}]}

        with patch("requests.post", return_value=ok_resp) as post:
            out = storyboard_builder.call_nvidia_json("hi", max_tokens=200)
        self.assertEqual({"options": [{"title": "x"}]}, out)
        sent_payload = post.call_args.kwargs["json"]
        self.assertEqual({"enable_thinking": False}, sent_payload["chat_template_kwargs"])

        bad_resp = MagicMock(status_code=400, ok=False, text="unsupported field: chat_template_kwargs", headers={})
        with patch("requests.post", side_effect=[bad_resp, ok_resp]) as post2:
            out2 = storyboard_builder.call_nvidia_json("hi", max_tokens=200)
        self.assertEqual({"options": [{"title": "x"}]}, out2)
        self.assertEqual(2, post2.call_count)
        self.assertNotIn("chat_template_kwargs", post2.call_args.kwargs["json"])

    def test_draft_options_and_10min_parallel_build_storyboard_with_repair(self):
        proj_dir = self.root / "projects" / "fast-10m"
        proj_dir.mkdir(parents=True)
        proj = proj_dir / "plan.json"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Hindi Folk Horror",
            "target_seconds": 600,
            "script_source": "scratch",
            "script_options": [],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(proj, plan)
        c.save(proj_dir / "state.json", {"created_at": "2026-12-03T00:00:00Z"})

        def fake_llm(prompt, *, system="", max_tokens=4096, temperature=0.45):
            if "TWO completely different" in prompt:
                return {
                    "options": [
                        {"title": "पीपल की छाया", "summary": "पीपल के नीचे परछाईं अलग हो जाती है।", "text": "रात को रोहन पुराने पीपल के नीचे खड़ा था और उसकी परछाईं अचानक खुद हिलने लगी।"},
                        {"title": "बंद हवेली", "summary": "ताले के起初 पीछे से दस्तक आती है।", "text": "हवेली के बंद कमरे में हर रात ठीक बारह बजे कदमों की आहट सुनाई देती थी।"},
                    ]
                }
            if "Design the locked cast" in prompt:
                return {
                    "characters": [
                        {"id": "CHAR-01-ROHAN", "name": "Rohan", "reference_kind": "human", "reference_prompt": "Young Indian man in navy jacket on grey studio backdrop."},
                    ],
                    "backgrounds": [
                        {"id": "BG-01-COURTYARD-WIDE", "name": "Courtyard Wide", "empty_prompt": "Empty moonlit courtyard at night with amber lantern."},
                        {"id": "BG-02-DOOR-CLOSE", "name": "Door Close", "empty_prompt": "Empty weathered wooden door at night under warm lantern glow."},
                    ],
                }
            if "Write sequential ordered visual beats" in prompt:
                import re
                m = re.search(r"scenes (\d+)\.\.(\d+)", prompt)
                start_n, end_n = int(m.group(1)), int(m.group(2))
                return {
                    "beats": [
                        {"scene": i, "speaker": "NARRATOR", "bg": "BG-01-COURTYARD-WIDE" if i % 2 else "BG-02-DOOR-CLOSE", "beat": f"Suspense escalates sharply in beat {i}."}
                        for i in range(start_n, end_n + 1)
                    ]
                }
            if "Generate scenes for these exact beats:" in prompt:
                chunk_beats = json.loads(prompt.split("Generate scenes for these exact beats:\n", 1)[1].split("\n\nStrict rules:", 1)[0])
                scenes = []
                for b in chunk_beats:
                    n = b["scene"]
                    # Intentionally trigger sanitization + non-empty fallback on scene 3 and scene 4.
                    if n == 3:
                        act = f"Rohan steps forward carefully with lantern in beat {n}, knocking echoes from hall."
                    elif n == 4:
                        act = "Knocking echoes loudly outside."
                    else:
                        act = f"Rohan lifts lantern slowly across courtyard beat {n}."
                    scenes.append(
                        {
                            "scene": n,
                            "speaker": "NARRATOR",
                            "text": f"रात के सन्नाटे में रोहन ने सामने की दीवार पर हिलती काली परछाईं देखी दृश्य {n}।",
                            "background": b["bg"],
                            "characters": ["CHAR-01-ROHAN"],
                            "opening_characters": ["CHAR-01-ROHAN"],
                            "audio_mode": "narration",
                            "opening": f"Rohan stands near wooden doorway holding lantern in angle {n}.",
                            "action": act,
                            "camera": "Medium shot.",
                            "ending": f"Lantern beam flickers over threshold at end of shot {n}.",
                            "motion_prompt": f"Rohan raises lantern slowly in shot {n}, mouth hidden in shadow, slow push-in.",
                        }
                    )
                return {"scenes": scenes}
            raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

        drafted = storyboard_builder.draft_story_options(proj, llm_fn=fake_llm)
        self.assertEqual(2, len(drafted["options"]))
        self.assertNotIn("起初", drafted["options"][1].get("summary", ""))

        with patch("runtime.visual_prompts.style_lock", return_value="2D semi-realistic cartoon illustration, flat 2D cel shading"):
            result = storyboard_builder.build_storyboard(proj, source="option-a", llm_fn=fake_llm, max_workers=4)

        self.assertTrue(result["ready_for_flow"])
        self.assertEqual(120, result["scenes"])
        self.assertGreaterEqual(result["words"], 545)
        saved_plan = c.read(proj)
        saved_state = c.read(proj_dir / "state.json")
        self.assertEqual(c.plan_hash(saved_plan), saved_state["approval"]["plan_sha256"])
        self.assertNotIn("mouth hidden", saved_plan["scenes"][2]["motion_prompt"].lower())
        self.assertNotIn("echoes", saved_plan["scenes"][2]["action"].lower())
        self.assertTrue((proj_dir / "visual-prompts.json").is_file())
        check = plan_checks.check_plan(saved_plan, c.read(proj_dir / "semantic-review.json"), pre_approval=True)
        self.assertTrue(check["ready"])

    def test_supplied_script_is_preserved_verbatim_in_build_storyboard(self):
        proj_dir = self.root / "projects" / "fast-supplied"
        proj_dir.mkdir(parents=True)
        proj = proj_dir / "plan.json"
        raw_supplied = "दरवाज़ा धीरे से खुला। लालटेन अचानक बुझ गई।"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Supplied Test",
            "target_seconds": None,
            "script_source": "supplied",
            "script_options": [{"title": "Supplied", "text": raw_supplied}],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(proj, plan)
        c.save(proj_dir / "state.json", {"created_at": "2026-12-03T00:00:00Z"})

        with patch("runtime.storyboard_builder.call_nvidia_json") as mock_api, \
             patch("runtime.visual_prompts.style_lock", return_value="2D flat cel shading"), \
             patch("runtime.run_lifecycle.require_active"):
            mock_api.side_effect = [
                {
                    "characters": [{"id": "CHAR-01-MEERA", "name": "Meera", "reference_kind": "human", "reference_prompt": "Woman in saree on grey background."}],
                    "backgrounds": [{"id": "BG-01-HALL-WIDE", "name": "Hall", "empty_prompt": "Empty hall at night."}],
                    "beats": [{"scene": 1, "speaker": "NARRATOR", "bg": "BG-01-HALL-WIDE", "beat": "Door creaks open"}, {"scene": 2, "speaker": "NARRATOR", "bg": "BG-01-HALL-WIDE", "beat": "Lantern goes out"}],
                },
                {
                    "scenes": [
                        {"scene": 1, "speaker": "NARRATOR", "text": "wrong text should be ignored", "background": "BG-01-HALL-WIDE", "characters": [], "opening_characters": [], "audio_mode": "narration", "opening": "Heavy wooden door in hall.", "action": "Door swings inward slowly.", "camera": "Wide shot.", "ending": "Door stands ajar.", "motion_prompt": "Door swings inward slowly with gentle camera push."},
                        {"scene": 2, "speaker": "NARRATOR", "text": "wrong 2", "background": "BG-01-HALL-WIDE", "characters": [], "opening_characters": [], "audio_mode": "narration", "opening": "Brass lantern glows on table.", "action": "Flame shrinks suddenly.", "camera": "Close-up.", "ending": "Room falls dark.", "motion_prompt": "Flame fades out cleanly."},
                    ]
                },
            ]
            out_buf = io.StringIO()
            with patch.object(sys, "argv", ["studio.py", "build-storyboard", "--project", str(proj), "--source", "supplied"]), \
                 contextlib.redirect_stdout(out_buf):
                cli.main()

        built = json.loads(out_buf.getvalue())
        self.assertTrue(built["ready_for_flow"])
        saved = c.read(proj)
        self.assertEqual(raw_supplied, " ".join(r["text"] for r in saved["script"]))

    def test_hinglish_mixed_words_survive_and_short_plan_requests_inline_beats(self):
        proj_dir = self.root / "projects" / "fast-hinglish-60s"
        proj_dir.mkdir(parents=True)
        proj = proj_dir / "plan.json"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Mirror Room Horror",
            "target_seconds": 60,
            "script_source": "scratch",
            "script_options": [
                {
                    "title": "Mirror का Secret",
                    "text": "प्रिया ने अपने room का door lock किया और mirror में देखने लगी।",
                },
                {
                    "title": "Stairs पर Shadow",
                    "text": "रात को stairs पर किसी के चलने की voice आ रही थी।",
                },
            ],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(proj, plan)
        c.save(proj_dir / "state.json", {"created_at": "2026-12-03T00:00:00Z"})

        seen_prompts = []

        def fake_llm(prompt, *, system="", max_tokens=4096, temperature=0.45):
            seen_prompts.append(prompt)
            if "Design the locked cast" in prompt:
                return {
                    "characters": [{"id": "CHAR-01-PRIYA", "name": "Priya", "reference_kind": "human", "reference_prompt": "Woman in red kurti on grey backdrop."}],
                    "backgrounds": [{"id": "BG-01-ROOM-WIDE", "name": "Room Wide", "empty_prompt": "Empty bedroom at night under warm lamp."}],
                    "beats": [{"scene": i, "speaker": "NARRATOR", "bg": "BG-01-ROOM-WIDE", "beat": f"Priya checks mirror {i}."} for i in range(1, 13)],
                }
            if "Generate scenes for these exact beats:" in prompt:
                chunk_beats = json.loads(prompt.split("Generate scenes for these exact beats:\n", 1)[1].split("\n\nStrict rules:", 1)[0])
                return {
                    "scenes": [
                        {
                            "scene": b["scene"],
                            "text": f"प्रिया ने mirror में देखा तो पीछे black shadow खड़ी थी shot {b['scene']}।",
                            "characters": ["CHAR-01-PRIYA"],
                            "opening_characters": ["CHAR-01-PRIYA"],
                            "opening": f"Priya stands before bedroom mirror in angle {b['scene']}.",
                            "action": f"Priya checks phone screen slowly in shot {b['scene']}.",
                            "camera": "Medium shot.",
                            "ending": f"Shadow lingers near door at end of shot {b['scene']}.",
                            "motion_prompt": f"Priya turns head slowly toward mirror in shot {b['scene']}.",
                        }
                        for b in chunk_beats
                    ]
                }
            raise AssertionError(f"Unexpected extra prompt: {prompt[:120]}")

        with patch("runtime.visual_prompts.style_lock", return_value="2D flat cel shading"), \
             patch("runtime.run_lifecycle.require_active"):
            res = storyboard_builder.build_storyboard(proj, source="option-a", llm_fn=fake_llm, max_workers=4)

        self.assertEqual(12, res["scenes"])
        self.assertIn('"beats":', seen_prompts[0])
        self.assertFalse(any("Write sequential ordered visual beats" in p for p in seen_prompts))
        saved = c.read(proj)
        self.assertIn("mirror", saved["script"][0]["text"])
        self.assertIn("black shadow", saved["script"][0]["text"])

    def test_storyboard_builder_preserves_camera_motion_effects_neutral_grey_and_deduped_image_prompt(self):
        proj_dir = self.root / "projects" / "rich-prompts"
        proj_dir.mkdir(parents=True)
        proj = proj_dir / "plan.json"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Rich Prompt Test",
            "target_seconds": 60,
            "script_source": "scratch",
            "script_options": [
                {"title": "रात का ताला", "text": "प्रिया ने अपने room का door lock किया और lamp उठाया।"},
                {"title": "पुरानी हवेली", "text": "हवेली के बाहर तेज़ बारिश में कोई खड़ा था।"},
            ],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(proj, plan)
        c.save(proj_dir / "state.json", {"created_at": "2026-12-03T00:00:00Z"})

        def fake_llm(prompt, *, system="", max_tokens=4096, temperature=0.45):
            if "Design the locked cast" in prompt:
                return {
                    "characters": [
                        {
                            "id": "CHAR-01-PRIYA",
                            "name": "Priya",
                            "reference_kind": "human",
                            "look_summary": "Mid-20s Indian woman in maroon salwar kameez with small black bindi",
                            "reference_prompt": "Mid-20s slim Indian woman, warm wheatish skin, oval jawline, sharp eyes, long black braided hair, small bindi, maroon cotton salwar kameez, plain white background.",
                        }
                    ],
                    "backgrounds": [
                        {
                            "id": "BG-01-VERANDA-WIDE",
                            "name": "Veranda Wide",
                            "look_summary": "Wet stone veranda, carved pillar, warm brass lantern vs teal night rain",
                            "empty_prompt": "Empty Indian stone veranda at night, wet floor foreground, carved pillar midground, stormy teal sky background, warm amber hanging lantern, no people.",
                        }
                    ],
                    "beats": [{"scene": i, "speaker": "NARRATOR", "bg": "BG-01-VERANDA-WIDE", "beat": f"Beat {i}"} for i in range(1, 13)],
                }
            if "Generate scenes for these exact beats:" in prompt:
                chunk_beats = json.loads(prompt.split("Generate scenes for these exact beats:\n", 1)[1].split("\n\nStrict rules:", 1)[0])
                return {
                    "scenes": [
                        {
                            "scene": b["scene"],
                            "text": f"प्रिया ने अपनी wall पर lantern की रोशनी में हलचल देखी दृश्य {b['scene']}।",
                            "characters": ["CHAR-01-PRIYA"],
                            "opening_characters": ["CHAR-01-PRIYA"],
                            "opening": f"Priya stands left of center holding a brass lantern before the carved wooden door in shot {b['scene']}, relaxed closed mouth.",
                            "action": f"Priya slowly steps forward lifting the glowing brass lantern toward the threshold in shot {b['scene']}.",
                            "effects": "Slanted rain droplets across veranda edge, lantern flame flicker, maroon dupatta hem swaying gently.",
                            "camera": "Medium two-shot at eye level, slow dolly push-in toward the lantern.",
                            "ending": f"Warm amber light reveals muddy footprints along the wet threshold in shot {b['scene']}.",
                            "motion_prompt": f"Priya steps forward smoothly holding the lantern steady while wet stone reflections shimmer in shot {b['scene']}.",
                        }
                        for b in chunk_beats
                    ]
                }
            raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

        lock = (
            "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
            "moody teal-blue rainy night lighting, flat 2D vector art, no text, no watermark, --ar 16:9"
        )
        with patch("runtime.visual_prompts.style_lock", return_value=lock), patch("runtime.run_lifecycle.require_active"):
            res = storyboard_builder.build_storyboard(proj, source="option-a", llm_fn=fake_llm, max_workers=4)

        self.assertTrue(res["ready_for_flow"])
        saved = c.read(proj)
        self.assertNotIn("plain white background", saved["characters"][0]["reference_prompt"].lower())
        self.assertIn("solid neutral grey studio background", saved["characters"][0]["reference_prompt"].lower())
        self.assertEqual("Mid-20s Indian woman in maroon salwar kameez with small black bindi", saved["characters"][0]["look_summary"])
        sc0 = saved["scenes"][0]
        self.assertIn("slow dolly push-in", sc0["camera"])
        self.assertIn("lantern flame flicker", sc0["effects"])
        self.assertEqual(1, sc0["image_prompt"].count("--ar 16:9"))
        self.assertNotIn("slow dolly push-in", sc0["image_prompt"])

        compiled = c.read(proj_dir / "visual-prompts.json")
        self.assertIn("PHYSICS & EFFECTS: Slanted rain droplets across veranda edge", compiled["motions"]["1"]["prompt"])
        self.assertIn("slow dolly push-in toward the lantern.", compiled["motions"]["1"]["prompt"])
        self.assertIn("MOTION DETAILS:", compiled["motions"]["1"]["prompt"])

    def test_consecutive_scenes_preserve_true_location_keep_driver_and_preserve_motion(self):
        proj_dir = self.root / "projects" / "bus-location-lock"
        proj_dir.mkdir(parents=True)
        proj = proj_dir / "plan.json"
        plan = {
            "format": "antigravity.horror.v1",
            "title": "Bus Loop Test",
            "target_seconds": 60,
            "script_source": "scratch",
            "script_options": [
                {"title": "बंद बस", "text": "सना बस स्टॉप पर खड़ी थी और बस अंदर से बंद थी।"},
                {"title": "दोबारा बस", "text": "रात को खाली बस वापस आई।"},
            ],
            "script": [],
            "characters": [],
            "backgrounds": [],
            "scenes": [],
        }
        c.save(proj, plan)
        c.save(proj_dir / "state.json", {"created_at": "2026-12-03T00:00:00Z"})

        def fake_llm(prompt, *, system="", max_tokens=4096, temperature=0.45):
            if "Design the locked cast" in prompt:
                return {
                    "characters": [
                        {"id": "CHAR-01-SANA", "name": "Sana", "reference_kind": "human", "reference_prompt": "22yo woman in navy kurta on neutral grey backdrop."},
                        {"id": "CHAR-02-DRIVER", "name": "Bus Driver", "reference_kind": "human", "reference_prompt": "Middle-aged driver in khaki shirt on neutral grey backdrop."},
                    ],
                    "backgrounds": [
                        {"id": "BG-01-BUS-STOP-EXTERIOR", "name": "Bus Stop", "empty_prompt": "Empty rural bus stop shelter on asphalt road at night, moody teal rain, no people."},
                        {"id": "BG-02-BUS-INTERIOR-WIDE", "name": "Bus Interior", "empty_prompt": "Empty interior of an old bus with vinyl seats, dashboard, and steering wheel, no people."},
                        {"id": "BG-03-HOME-DOORWAY", "name": "Sana's Home Doorway", "empty_prompt": "Empty traditional Indian wooden house doorway and veranda at night, no people."},
                    ],
                    "beats": [
                        {"scene": i, "speaker": "NARRATOR", "bg": "BG-01-BUS-STOP-EXTERIOR" if i in (1, 2, 7, 10) else ("BG-03-HOME-DOORWAY" if i >= 11 else "BG-02-BUS-INTERIOR-WIDE"), "beat": f"Beat {i}"}
                        for i in range(1, 13)
                    ],
                }
            if "Generate scenes for these exact beats:" in prompt:
                chunk_beats = json.loads(prompt.split("Generate scenes for these exact beats:\n", 1)[1].split("\n\nStrict rules:", 1)[0])
                out = []
                for b in chunk_beats:
                    n = b["scene"]
                    if n == 6:
                        # Intentionally propose wrong BG-03-HOME-DOORWAY and omit CHAR-02-DRIVER; builder must keep bus + attach driver!
                        out.append({
                            "scene": 6,
                            "background": "BG-03-HOME-DOORWAY",
                            "text": "ड्राइवर ने धीरे से कहा कि वह उसे घर तक छोड़ देगा।",
                            "characters": ["CHAR-02-DRIVER"],
                            "opening_characters": ["CHAR-02-DRIVER"],
                            "opening": "The driver sits center-left holding the steering wheel facing right toward Sana under dashboard glow.",
                            "action": "Driver turns head slightly toward the rear aisle while hands grip wheel.",
                            "camera": "Locked medium shot at eye level, slow pan right.",
                            "ending": "Driver stays facing rearward as dashboard gauges glow steadily.",
                            "motion_prompt": "Driver rotates shoulders slightly, fingers tighten on dark steering rim, rain streaks past windshield.",
                        })
                    elif n == 5:
                        out.append({
                            "scene": 5,
                            "background": "BG-02-BUS-INTERIOR-WIDE",
                            "text": "सना बुरी तरह घबरा गई और बस के दरवाजे बंद थे।",
                            "characters": ["CHAR-01-SANA"],
                            "opening_characters": ["CHAR-01-SANA"],
                            "opening": "Sana stands beside the closed folding bus door inside aisle gripping metal door handle.",
                            "action": "Sana rattles the metal door handle frantically trying to force it open.",
                            "camera": "Medium close-up at eye level, slow zoom in.",
                            "ending": "Folding bus door stays shut while Sana stares through frosted glass.",
                            "motion_prompt": "Sana pulls metal door handle rapidly back and forth, folding door shudders faintly in frame.",
                        })
                    elif n >= 11:
                        out.append({
                            "scene": n,
                            "background": "BG-03-HOME-DOORWAY",
                            "text": "उसके हाथ में दस साल पुरानी बस की टिकट अभी भी थी।",
                            "characters": ["CHAR-01-SANA"],
                            "opening_characters": ["CHAR-01-SANA"],
                            "opening": f"Sana stands in wooden home doorway holding old ticket in hand {n}.",
                            "action": f"Sana turns paper ticket in warm veranda lantern light {n}.",
                            "camera": "Locked medium shot, slow pan.",
                            "ending": f"Sana stares at faded ink on ticket at veranda threshold {n}.",
                            "motion_prompt": f"Fingers rotate paper ticket gently under veranda amber glow in shot {n}.",
                        })
                    else:
                        out.append({
                            "scene": n,
                            "background": b["bg"],
                            "text": f"अंधेरे में सना ने खिड़की के बाहर खाली बस स्टॉप को देखा {n}।",
                            "characters": ["CHAR-01-SANA"],
                            "opening_characters": ["CHAR-01-SANA"],
                            "opening": f"Sana sits near bus interior window holding her bag strap in shot {n}." if b["bg"] == "BG-02-BUS-INTERIOR-WIDE" else f"Sana stands beside the empty bus stop bench in rain in shot {n}.",
                            "action": f"Sana leans gently forward watching dark rain through frame in shot {n}.",
                            "camera": "Locked medium shot, subtle push-in.",
                            "ending": f"Teal rain streaks across frame around Sana at end of shot {n}.",
                            "motion_prompt": f"Sana leans forward slightly while rain ripples outside and kurta hem sways in shot {n}.",
                        })
                return {"scenes": out}
            raise AssertionError(f"Unexpected prompt: {prompt[:120]}")

        lock = "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, moody teal-blue rainy night lighting, flat 2D vector art, no text, no watermark, --ar 16:9"
        with patch("runtime.visual_prompts.style_lock", return_value=lock), patch("runtime.run_lifecycle.require_active"):
            res = storyboard_builder.build_storyboard(proj, source="option-a", llm_fn=fake_llm, max_workers=4)

        self.assertTrue(res["ready_for_flow"])
        saved = c.read(proj)
        # Consecutive inside-bus beats (3, 4, 5, 6) ALL keep BG-02-BUS-INTERIOR-WIDE; zero leaked BG-03-HOME-DOORWAY!
        self.assertEqual("BG-02-BUS-INTERIOR-WIDE", saved["scenes"][2]["background"])
        self.assertEqual("BG-02-BUS-INTERIOR-WIDE", saved["scenes"][3]["background"])
        self.assertEqual("BG-02-BUS-INTERIOR-WIDE", saved["scenes"][4]["background"])
        self.assertEqual("BG-02-BUS-INTERIOR-WIDE", saved["scenes"][5]["background"])
        # Scene 6 retains CHAR-02-DRIVER in opening_characters (never wiped by 'toward Sana').
        self.assertIn("CHAR-02-DRIVER", saved["scenes"][5]["opening_characters"])
        # Scene 5 camera avoids slow zoom in onto face during close door-handle action.
        self.assertNotIn("slow zoom in", saved["scenes"][4]["camera"].lower())
        compiled = c.read(proj_dir / "visual-prompts.json")
        self.assertIn("MOTION DETAILS:", compiled["motions"]["5"]["prompt"])
        self.assertIn("ENDING:", compiled["motions"]["6"]["prompt"])
