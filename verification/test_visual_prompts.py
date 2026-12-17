"""Regression tests for prompt compiler continuity guards and clean still-prompt generation."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from studio import core as c
from runtime.visual_prompts import compile_plan
from verification.adaptive.fixtures import plan


class VisualPromptsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for attr, val in (("ROOT", self.root), ("LOCAL", self.root / ".local"), ("PROJECTS", self.root / "projects")):
            p = patch.object(c, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.proj = self.root / "projects/prompt-check/plan.json"
        self.proj.parent.mkdir(parents=True)

    def _compile(self, plan_data):
        state = {}
        c.accept_plan(plan_data, state, "option-a")
        c.save(self.proj, plan_data)
        c.save(self.proj.with_name("state.json"), state)
        compile_plan(self.proj)
        return c.read(self.proj.with_name("visual-prompts.json"))

    def test_missing_visible_character_in_opening_characters_raises(self):
        p = plan(shots=1)
        p["scenes"][0].update(
            characters=["CHAR-01-MEERA"],
            opening_characters=[],
            opening="Meera watches the door from the hall.",
        )
        with self.assertRaisesRegex(ValueError, "missing from opening_characters"):
            self._compile(p)

    def test_camera_motion_and_sound_cues_do_not_leak_into_opening_still_prompt(self):
        p = plan(shots=1)
        p["scenes"][0].update(
            opening="Vilas beside fallen bicycle, ghungroo bells faintly audible.",
            camera="Medium shot on Vilas, slight pan following the scatter of haldi-chawal toward the tree.",
        )
        compiled = self._compile(p)
        still = compiled["images"]["opening-001"]["prompt"]
        self.assertNotIn("faintly audible", still)
        self.assertNotIn("slight pan following the scatter of haldi-chawal", still)
        self.assertIn("STATIC OPENING CAMERA: Medium shot on Vilas.", still)
        self.assertIn("CLOSED MOUTHS:", still)
        # Motion prompt for Vibes still retains full camera direction.
        self.assertIn("haldi-chawal", compiled["motions"]["1"]["prompt"])

    def test_signboard_prop_drops_self_contradictory_no_writing_ban(self):
        p = plan(shots=1)
        p["scenes"][0].update(
            characters=[],
            opening_characters=[],
            opening='Wooden signboard reading "DO NOT TOUCH LEAVES" hanging from branch.',
        )
        compiled = self._compile(p)
        still = compiled["images"]["opening-001"]["prompt"]
        self.assertIn("ONLY exact requested diegetic prop wording below", still)
        self.assertNotIn("writing or watermark", still)
        self.assertIn("watermark", still)

    def test_compiled_prompts_omit_unrelated_bicycle_facial_hair_and_vibes_bloat(self):
        p = plan(shots=2)
        p["characters"] = [
            {
                "id": "CHAR-01-CHUDEL",
                "name": "Chudail",
                "reference_kind": "creature",
                "reference_prompt": (
                    "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
                    "Indian character design, flat 2D vector art, no text, no watermark, --ar 16:9. "
                    "Female spirit in tattered white saree with silver anklets."
                ),
            }
        ]
        p["backgrounds"] = [
            {
                "id": "BG-01-TREE",
                "name": "Peepal Tree",
                "empty_prompt": (
                    "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, "
                    "flat 2D vector art, no text, no watermark, --ar 16:9. "
                    "Empty ancient peepal tree at night, teal shadows."
                ),
            }
        ]
        p["scenes"][0].update(
            background="BG-01-TREE",
            characters=[],
            opening_characters=[],
            opening="Ancient peepal tree sways under faint amber moonlight.",
            action="Aerial roots tremble as lantern light flickers softly.",
            camera="Wide shot",
            ending="Lantern light settles across the roots.",
            continuity_from_previous="Previous curse of buried murder lingers.",
            motion_prompt="Gentle leaf rustle, mouth hidden, no speech.",
        )
        p["scenes"][1].update(
            background="BG-01-TREE",
            characters=["CHAR-01-CHUDEL"],
            opening_characters=["CHAR-01-CHUDEL"],
            opening="Chudail stands by the trunk holding silver ghungroos.",
            action="Chudail steps slowly forward along the path.",
            camera="Medium shot",
            ending="Chudail pauses near the roots.",
            continuity_from_previous="Trees stand empty.",
            motion_prompt="Slow forward step, saree hems sway.",
        )
        compiled = self._compile(p)

        char_prompt = compiled["images"]["CHAR-01-CHUDEL"]["prompt"]
        self.assertEqual(1, char_prompt.lower().count("2d semi-realistic cartoon illustration"))
        bg_prompt = compiled["images"]["BG-01-TREE"]["prompt"]
        self.assertEqual(1, bg_prompt.lower().count("2d semi-realistic cartoon illustration"))

        open1 = compiled["images"]["opening-001"]["prompt"]
        self.assertNotIn("bicycle", open1.lower())
        self.assertNotIn("CLOSED MOUTHS:", open1)

        open2 = compiled["images"]["opening-002"]["prompt"]
        self.assertNotIn("bicycle", open2.lower())
        self.assertNotIn("moustaches", open2.lower())
        self.assertNotIn("facial hair", open2.lower())
        self.assertIn("CLOSED MOUTHS:", open2)

        motion1 = compiled["motions"]["1"]["prompt"]
        self.assertNotIn("--ar 16:9", motion1)
        self.assertNotIn("SOUND CUES:", motion1)
        self.assertNotIn("CONTINUITY:", motion1)
        self.assertNotIn("murder", motion1.lower())
        self.assertNotIn("mouth hidden", motion1.lower())
        self.assertIn("CAMERA: Wide shot", motion1)

    def test_non_native_speech_and_mouth_opening_are_sanitized_from_vibes_motion(self):
        p = plan(shots=2)
        p["script"][0]["speaker"] = "CHAR-01-MEERA"
        p["scenes"][0].update(
            audio_mode="offscreen",
            offscreen_staging="Rear 3/4 silhouette facing hallway.",
            action="Meera speaks in a chilling whisper, her mouth opening wide toward the doorway.",
            ending="Shadows lengthen across the floor.",
            motion_prompt="Slow push-in as Meera begins speaking softly, mouth opens wide.",
        )
        p["script"][1]["speaker"] = "CHAR-01-MEERA"
        p["scenes"][1].update(
            audio_mode="native",
            action="Meera speaks directly toward the camera.",
            ending="Meera pauses in the dim light.",
            motion_prompt="Subtle push-in as Meera speaks clearly.",
        )
        compiled = self._compile(p)
        offscreen_motion = compiled["motions"]["1"]["prompt"]
        self.assertNotIn("speaks", offscreen_motion.lower())
        self.assertNotIn("speaking", offscreen_motion.lower())
        self.assertNotIn("mouth opening", offscreen_motion.lower())
        self.assertNotIn("mouth opens", offscreen_motion.lower())
        self.assertIn("mouths calmly closed", offscreen_motion.lower())

        native_motion = compiled["motions"]["2"]["prompt"]
        self.assertIn("speaks", native_motion.lower())

    def test_trailing_style_lock_and_redundant_motion_clauses_are_stripped(self):
        p = plan(shots=1)
        p["characters"][0]["reference_prompt"] = (
            "Young woman in dark green cotton saree, 2D semi-realistic cartoon illustration, "
            "bold clean outlines, smooth flat cel shading, flat 2D vector art, no text, no watermark, --ar 16:9."
        )
        p["backgrounds"][0]["empty_prompt"] = (
            "Rainy veranda with flickering brass lamp, 2D semi-realistic cartoon illustration, "
            "bold clean outlines, smooth flat cel shading, flat 2D vector art, no text, no watermark, --ar 16:9."
        )
        p["scenes"][0].update(
            action="Priya lifts the wooden trunk lid slowly while dark blood stains and a 180-degree neck turn lurk behind",
            ending="Priya lifts the wooden trunk lid slowly in the room",
            motion_prompt="Priya lifts the wooden trunk lid slowly; blood drips near a corpse and neck turns 180 degrees unnaturally.",
        )
        # Verify compile directly accepts & cleans both trailing style locks and risky/duplicate motion text.
        state = {}
        c.accept_plan(p, state, "option-a")
        c.save(self.proj, p)
        c.save(self.proj.with_name("state.json"), state)
        compile_plan(self.proj)
        compiled = c.read(self.proj.with_name("visual-prompts.json"))
        char_p = compiled["images"]["CHAR-01-MEERA"]["prompt"]
        bg_p = compiled["images"]["BG-01-ROOM"]["prompt"]
        self.assertEqual(1, char_p.count("--ar 16:9"))
        self.assertEqual(1, bg_p.count("--ar 16:9"))
        motion_p = compiled["motions"]["1"]["prompt"]
        self.assertNotIn("ENDING:", motion_p)
        self.assertNotIn("blood", motion_p.lower())
        self.assertNotIn("corpse", motion_p.lower())
        self.assertNotIn("180 degrees", motion_p.lower())

    def test_sound_only_phrases_are_stripped_from_vibes_motion_prompt(self):
        p = plan(shots=2)
        p["scenes"][0].update(
            action="Sudden knocking echoes from the corridor while lantern flame flickers.",
            ending="Shadow shifts near the wooden door.",
            motion_prompt="Knocking echoes loudly outside as dust drifts through the warm beam.",
        )
        p["scenes"][1].update(
            action="Eerie knocking echoes from the hallway.",
            ending="Knock echoes faintly again.",
            motion_prompt="Sound of footsteps echoes outside.",
        )
        compiled = self._compile(p)
        m1 = compiled["motions"]["1"]["prompt"].lower()
        m2 = compiled["motions"]["2"]["prompt"].lower()
        self.assertNotIn("echo", m1)
        self.assertNotIn("echo", m2)
        self.assertNotIn("sound of", m2)
        self.assertIn("lantern flame flickers", m1)
        self.assertIn("subtle ambient shadow movement", m2)

    def test_structured_vibes_motion_sections_effects_and_neutral_grey_cleanup(self):
        p = plan(shots=1)
        p["characters"][0].update(
            look_summary="Early-20s Indian woman in dark green cotton saree with silver nose stud",
            reference_prompt=(
                "Early-20s lean Indian woman, oval jawline, deep brown almond eyes, dark green cotton saree, "
                "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, plain white background."
            ),
        )
        p["backgrounds"][0].update(
            look_summary="Clay mud walls, sagging wooden beam, warm amber oil lamp in cool teal shadows",
            empty_prompt=(
                "Empty rustic village room at night, clay walls foreground, wooden bed midground, teal window rain, "
                "2D semi-realistic cartoon illustration, bold clean outlines, smooth flat cel shading, empty background, no people."
            ),
        )
        p["scenes"][0].update(
            opening="Meera stands at center doorway holding unlit brass lantern, relaxed closed mouth, warm amber light across her right shoulder.",
            action="Meera slowly raises the brass lantern toward the dark hall beam.",
            effects="Slanted rain streaks outside window, oil flame flicker on wall, loose cotton saree hem shifting gently.",
            camera="Medium close-up from doorway; slow dolly push-in toward the lantern.",
            ending="Lantern beam settles steadily on scratched wooden beam.",
            motion_prompt="Slow steady arm raise with natural fabric weight and creeping camera approach.",
        )
        compiled = self._compile(p)

        char_p = compiled["images"]["CHAR-01-MEERA"]["prompt"]
        self.assertEqual(1, char_p.lower().count("2d semi-realistic cartoon illustration"))
        self.assertNotIn("plain white background", char_p.lower())
        self.assertIn("neutral grey studio background", char_p.lower())

        bg_p = compiled["images"]["BG-01-ROOM"]["prompt"]
        self.assertEqual(1, bg_p.lower().count("2d semi-realistic cartoon illustration"))
        self.assertIn("Layered foreground, midground, and background depth", bg_p)

        open_p = compiled["images"]["opening-001"]["prompt"]
        self.assertIn("Clay mud walls", open_p)
        self.assertIn("Early-20s Indian woman in dark green cotton saree", open_p)
        self.assertIn("STATIC OPENING CAMERA: Medium close-up from doorway.", open_p)
        self.assertNotIn("slow dolly push-in", open_p)

        motion_p = compiled["motions"]["1"]["prompt"]
        self.assertEqual("2", compiled.get("compiler_version"))
        self.assertNotIn("### SYSTEM & ENVIRONMENT", motion_p)
        self.assertNotIn("Indian folk-horror", motion_p)
        self.assertNotIn("NEGATIVE RESTRICTIONS:", motion_p)
        self.assertIn("2D semi-realistic cel-shaded cartoon illustration", motion_p)
        self.assertIn("PHYSICS & EFFECTS: Slanted rain streaks outside window", motion_p)
        self.assertIn("CAMERA: Medium close-up from doorway; slow dolly push-in toward the lantern.", motion_p)
        self.assertIn("PERFORMANCE RULE:", motion_p)
        self.assertIn("mouths calmly closed", motion_p.lower())
        self.assertLess(len(motion_p), 720)
        self.assertNotIn("CONTINUITY:", motion_p)
        self.assertNotIn("SOUND CUES:", motion_p)
        self.assertNotIn("--ar 16:9", motion_p)

    def test_vibes_motion_sanitizes_camera_and_avoids_double_pale(self):
        p = plan(shots=1)
        p["scenes"][0].update(
            action="Pale ghost child stands silently beside the hanging chain.",
            camera="Locked medium wide shot, slow push-in toward the ghost child in the left corner.",
            ending="Pale ghost child points slowly toward the floor.",
            motion_prompt="Pale ghost child points gently toward floor, slow push-in.",
        )
        compiled = self._compile(p)
        motion_p = compiled["motions"]["1"]["prompt"]
        self.assertNotIn("ghost child", motion_p.lower())
        self.assertNotIn("pale pale", motion_p.lower())
        self.assertNotIn("hanging chain", motion_p.lower())
        self.assertIn("pale floating figure", motion_p.lower())
        self.assertIn("suspended brass fixture", motion_p.lower())

    def test_animation_template_and_chatgpt_sanitizer_strip_policy_triggers_and_bloat(self):
        from pathlib import Path
        from runtime.visual_prompts import sanitize_chatgpt_vibes_motion

        tpl = (Path(__file__).resolve().parents[1] / "prompts/chatgpt/6-animation-prompts.txt").read_text(encoding="utf-8")
        examples_tpl = tpl.split("WORKED EXAMPLES", 1)[1].lower()
        for bad_example in ("stands frozen", "tight with fear", "frozen mid-step", "stays stiff", "no dialogue or lip movement"):
            self.assertNotIn(bad_example, examples_tpl)

        bloated = (
            "SCENE 02 — Empty Bed\n"
            "CLIP LENGTH: 6 seconds\n"
            "SCENE ACTION: @CHAR-02-MAA sits motionless on the bed looking worried and frightened as she stands frozen beside the empty bed "
            "while Bound Pret slowly emerges from darkness and warm lantern light flickers across the patterned curtains with soft night wind "
            "drifting over every wooden beam in the quiet ancestral room across the courtyard before the evening clock finishes winding down slowly.\n"
            "MOUTH / DIALOGUE RULE: All characters keep their mouths completely closed with no lip movement. No dialogue.\n"
            "CAMERA MOVEMENT: Slow cinematic push-in toward @CHAR-02-MAA."
        )
        cleaned = sanitize_chatgpt_vibes_motion(bloated, "narration")
        low = cleaned.lower()
        for banned in ("on the bed", "empty bed", "stands frozen", "worried", "frightened", "emerges from darkness", "no lip movement", "no dialogue"):
            self.assertNotIn(banned, low)
        self.assertIn("All characters keep relaxed closed mouths in quiet silence.", cleaned)
        self.assertIn("CAMERA MOVEMENT: Slow cinematic push-in toward @CHAR-02-MAA.", cleaned)
        self.assertLessEqual(len(cleaned), 580)

        native_prompt = (
            "CLIP LENGTH: 6 seconds\n"
            "SCENE ACTION: @CHAR-01-KABIR turns nervously toward the lantern.\n"
            "MOUTH / DIALOGUE RULE: Only @CHAR-01-KABIR speaks in native Indian Hindi accent: \"कौन है वहाँ?\".\n"
            "CAMERA MOVEMENT: Slow push-in."
        )
        cleaned_native = sanitize_chatgpt_vibes_motion(native_prompt, "native")
        self.assertIn("कौन है वहाँ?", cleaned_native)
        self.assertNotIn("nervously", cleaned_native.lower())

    def test_prompt_diagnosis_catches_horror_triggers_preserves_char_tags_and_enforces_460_budget(self):
        from runtime.visual_prompts import diagnose_vibes_prompt, sanitize_opening_still_prompt

        bad = (
            "SCENE 03 — Haunted Shrine\n\n"
            "CLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-02-CHUDAIL as a terrifying witch stumbles backward and shivers while the cursed demon rushes forward "
            "past the flickering lantern beam across the courtyard pathway and dusty stones near the old shrine pillars while leaves flutter.\n"
            "MOUTH / DIALOGUE RULE: Never open mouth. No dialogue.\n"
            "CAMERA MOVEMENT: Whip pan toward @CHAR-02-CHUDAIL."
        )
        diag = diagnose_vibes_prompt(bad, audio_mode="narration", apply_fix=True)
        self.assertFalse(diag["ok"])
        self.assertIn("policy_trigger_term", diag["issues"])
        self.assertIn("negative_rule_phrase", diag["issues"])
        fixed = diag["fixed_prompt"]
        self.assertIn("@CHAR-02-CHUDAIL", fixed)
        self.assertNotIn("witch", fixed.lower())
        self.assertNotIn("demon", fixed.lower())
        self.assertNotIn("stumbles backward", fixed.lower())
        self.assertNotIn("shivers", fixed.lower())
        self.assertNotIn("rushes forward", fixed.lower())
        self.assertNotIn("whip pan", fixed.lower())
        self.assertNotIn("never open mouth", fixed.lower())
        self.assertIn("All characters keep relaxed closed mouths in quiet silence.", fixed)
        self.assertLessEqual(len(fixed), 460)

        recheck = diagnose_vibes_prompt(fixed, audio_mode="narration", apply_fix=False)
        self.assertTrue(recheck["ok"], f"Expected repaired prompt to pass diagnosis, got: {recheck['issues']}")

        still = sanitize_opening_still_prompt(
            "2D semi-realistic cartoon illustration, @CHAR-02-CHUDAIL watching @CHAR-01-KABIR tight with fear beside blood stain, --ar 16:9."
        )
        self.assertIn("@CHAR-02-CHUDAIL", still)
        self.assertNotIn("tight with fear", still.lower())
        self.assertNotIn("blood", still.lower())

    def test_8edb06b0_triggers_tears_saree_pallu_exposed_roots_cleaned_and_step6_hardened(self):
        from pathlib import Path
        from runtime.visual_prompts import diagnose_vibes_prompt, sanitize_chatgpt_vibes_motion, sanitize_opening_still_prompt

        tpl = (Path(__file__).resolve().parents[1] / "prompts/chatgpt/6-animation-prompts.txt").read_text(encoding="utf-8")
        tpl_low = tpl.lower()
        self.assertIn("saree pallu", tpl_low)
        self.assertIn("exposed", tpl_low)
        self.assertIn("tears", tpl_low)
        self.assertIn("420 characters", tpl_low)

        failing_cases = [
            (
                "SCENE 03 — Chhupa Hua Raaz\nCLIP LENGTH: 5 seconds\n"
                "SCENE ACTION: @CHAR-02-MEERA slowly turns her gaze away from @CHAR-01-RAVI while her saree pallu moves gently in the breeze.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow push-in toward @CHAR-02-MEERA.",
                ("saree pallu", "pallu"),
                "loose hair strands sway gently",
            ),
            (
                "SCENE 07 — Wapas Usi Ped Par\nCLIP LENGTH: 5 seconds\n"
                "SCENE ACTION: @CHAR-01-RAVI slowly turns his head toward the tree as thin fog drifts between its exposed roots and leaves sway gently.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow tracking shot toward @CHAR-01-RAVI.",
                ("exposed",),
                "gnarled tree roots",
            ),
            (
                "SCENE 08 — Meera Ke Aansu\nCLIP LENGTH: 5 seconds\n"
                "SCENE ACTION: @CHAR-02-MEERA gently lowers her gaze as a tear rolls down her cheek and her long hair sways in the breeze.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow push-in toward @CHAR-02-MEERA's face.",
                ("tear rolls", "tear"),
                "her long hair sways in the breeze",
            ),
            (
                "SCENE 09 — Adhoora Vaada\nCLIP LENGTH: 5 seconds\n"
                "SCENE ACTION: @CHAR-02-MEERA gently looks down at the wedding garland in her hands as her saree pallu sways and dry leaves drift across the ground.\n"
                "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
                "CAMERA MOVEMENT: Slow lateral cinematic pan toward @CHAR-02-MEERA.",
                ("saree pallu", "pallu"),
                "dry leaves drift across the ground",
            ),
        ]
        for raw, banned_terms, expected_phrase in failing_cases:
            cleaned = sanitize_chatgpt_vibes_motion(raw, "narration")
            low = cleaned.lower()
            for term in banned_terms:
                self.assertNotIn(term, low, msg=f"{term!r} remained in {cleaned!r}")
            self.assertIn(expected_phrase, low)
            diag = diagnose_vibes_prompt(cleaned, audio_mode="narration", apply_fix=False)
            self.assertTrue(diag["ok"], f"Expected repaired prompt to pass diagnosis, got {diag['issues']} for {cleaned!r}")

        still_cleaned = sanitize_opening_still_prompt(
            "2D illustration, @CHAR-02-MEERA in tattered cotton blouse with torn sleeve and tears rolling down her cheeks."
        )
        self.assertNotIn("torn sleeve", still_cleaned.lower())
        self.assertNotIn("tears rolling", still_cleaned.lower())
        self.assertIn("weathered sleeve", still_cleaned.lower())
        self.assertIn("glistening wistful eyes", still_cleaned.lower())

    def test_vibes_face_crop_skeletal_wrist_and_title_triggers_cleaned_before_first_submit(self):
        from runtime.visual_prompts import build_motion_prompt, diagnose_vibes_prompt, sanitize_chatgpt_vibes_motion

        sc8_attempt2 = (
            "SCENE 08 — Meera Ke Aansu\n\n"
            "CLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-02-MEERA gently lowers her gaze while her long hair sways softly.\n"
            "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
            "CAMERA MOVEMENT: Smooth, slow push-in toward @CHAR-02-MEERA's face."
        )
        diag_sc8 = diagnose_vibes_prompt(sc8_attempt2, audio_mode="narration", apply_fix=True)
        self.assertFalse(diag_sc8["ok"])
        fixed8 = diag_sc8["fixed_prompt"]
        self.assertNotIn("'s face", fixed8.lower())
        self.assertNotIn("aansu", fixed8.lower())
        self.assertIn("toward @CHAR-02-MEERA.", fixed8)
        self.assertTrue(diagnose_vibes_prompt(fixed8, audio_mode="narration", apply_fix=False)["ok"])

        sc11_8850555d = (
            "SCENE 11 — Pehli Pakad\n\n"
            "CLIP LENGTH: 5 seconds\n"
            "SCENE ACTION: @CHAR-03-RAAKH-PISHACH slowly closes its skeletal fingers around @CHAR-01-ARJUN's wrist as ash drifts.\n"
            "MOUTH / DIALOGUE RULE: All characters keep relaxed closed mouths in quiet silence.\n"
            "CAMERA MOVEMENT: Slow close-up push toward the skeletal hand."
        )
        cleaned11 = sanitize_chatgpt_vibes_motion(sc11_8850555d, "narration")
        self.assertNotIn("skeletal", cleaned11.lower())
        self.assertNotIn("wrist", cleaned11.lower())
        self.assertIn("gently reaches forward in the dim mist", cleaned11.lower())
        self.assertIn("pale weathered hand", cleaned11.lower())
        self.assertLessEqual(len(cleaned11), 460)
        self.assertTrue(diagnose_vibes_prompt(cleaned11, audio_mode="narration", apply_fix=False)["ok"])

        legacy_scene = {
            "scene": 1,
            "action": "A corpse lies buried near the cursed altar while blood stains gleam and shadows lunge forward across the veranda flagstones.",
            "camera": "Slow dolly push-in toward @CHAR-01-KABIR's face.",
            "ending": "Rain patters softly across the empty stone courtyard steps beyond the open wooden archway.",
            "motion_prompt": "Slow dolly approach with subtle oil lamp flicker across the wet courtyard threshold stones.",
            "effects": "Soft mist drifts across weathered stone floor while distant lamp flame flickers gently.",
            "opening_characters": ["CHAR-01-KABIR"],
        }
        built = build_motion_prompt(legacy_scene, "narration")
        self.assertLessEqual(len(built), 680)
        self.assertNotIn("skeletal", built.lower())
        self.assertNotIn("'s face", built.lower())
        self.assertNotIn("buried", built.lower())
        self.assertNotIn("curse", built.lower())

