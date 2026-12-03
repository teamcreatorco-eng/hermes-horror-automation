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
