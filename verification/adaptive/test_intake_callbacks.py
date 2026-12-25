"""Tests for Telegram intake buttons, story option picker, and single-message live progress updates."""
from dataclasses import dataclass
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from runtime import intake_callbacks, notifications, run_lifecycle as lifecycle
from runtime.gallery_patch import apply as apply_gallery_patch
from studio import core as c
from verification.adaptive.fixtures import plan


@dataclass
class _Event:
    text: str
    source: object
    message_id: str = "1"
    internal: bool = False
    media_urls: object = None


class IntakeAndProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.local = self.root / ".local"
        self.projects = self.root / "projects"
        self.projects.mkdir(parents=True)
        for name, val in (("ROOT", self.root), ("LOCAL", self.local), ("PROJECTS", self.projects)):
            p = patch.object(c, name, val)
            p.start()
            self.addCleanup(p.stop)
        (self.root / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz\n"
            "TELEGRAM_ALLOWED_USERS=42\n",
            encoding="utf-8",
        )
        self.proj = self.projects / "story-1/plan.json"
        self.proj.parent.mkdir(parents=True)
        p_data = plan()
        p_data["script_options"] = [
            {"title": "Option A Title", "summary": "Haunted lantern in the haveli."},
            {"title": "Option B Title", "summary": "Whispering peepal tree by the well."},
        ]
        c.save(self.proj, p_data)
        c.save(self.proj.with_name("state.json"), {})

    def test_live_progress_sends_once_and_edits_in_place_without_spam(self):
        calls = []

        def fake_call(self, method, data=None, files=None):
            calls.append((method, dict(data or {})))
            if method == "sendMessage":
                return {"message_id": 777}
            return {"message_id": 777}

        with patch("runtime.notifications.Telegram.call", fake_call):
            lp = notifications.LiveProgress(self.proj, "images")
            self.assertTrue(lp.update("Generating images: 0 / 5 done"))
            self.assertFalse(lp.update("Generating images: 0 / 5 done"))  # Same text skipped cleanly.
            self.assertTrue(lp.update("Generating images: 2 / 5 done"))
            self.assertTrue(lp.update("Generating images: 5 / 5 done"))

        self.assertEqual(
            [
                ("sendMessage", "Generating images: 0 / 5 done"),
                ("editMessageText", "Generating images: 2 / 5 done"),
                ("editMessageText", "Generating images: 5 / 5 done"),
            ],
            [(m, d["text"]) for m, d in calls],
        )
        self.assertEqual(777, calls[1][1]["message_id"])

    def test_stage_notice_and_options_card_deduplicate_and_send_clickable_buttons(self):
        lifecycle.bind_new_project(self.proj)
        calls = []

        def fake_call(self, method, data=None, files=None):
            calls.append((method, dict(data or {})))
            return {"message_id": len(calls) + 100}

        with patch("runtime.notifications.Telegram.call", fake_call), \
             patch("runtime.intake_callbacks.Telegram.call", fake_call):
            r1 = notifications.notify("stage", project=str(self.proj), name="storyboard")
            r2 = notifications.notify("stage", project=str(self.proj), name="storyboard")
            opts = notifications.notify("options", project=str(self.proj))

        self.assertTrue(r1["sent"])
        self.assertFalse(r2["sent"])
        self.assertTrue(r2["duplicate"])
        self.assertTrue(opts["sent"])
        self.assertEqual("Generating your storyboard...", calls[0][1]["text"])
        markup = json.loads(calls[1][1]["reply_markup"])
        btn_texts = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertEqual(["Pick Option 1", "Pick Option 2", "Use my own script"], btn_texts)

    async def test_bare_new_sends_start_card_with_duration_and_script_buttons(self):
        sent_cards = []

        def fake_call(self, method, data=None, files=None):
            sent_cards.append((method, dict(data or {})))
            return {"message_id": 501}

        events = []

        class Adapter:
            def build_source(self, **kw):
                return NS(platform="telegram", **kw)

            async def handle_message(self, ev):
                events.append((ev.text, getattr(ev, "_horror_silent_reset", False)))

        source = NS(platform="telegram", chat_type="dm", chat_id="42", user_id="42")
        ev = _Event(text="start", source=source, message_id="m1")

        with patch("runtime.intake_callbacks.Telegram.call", fake_call):
            handled = await lifecycle.route(Adapter(), ev)

        self.assertTrue(handled)
        self.assertEqual([("/new", True)], events)  # Reset runs silently without extra session/welcome message.
        self.assertEqual(1, len(sent_cards))
        self.assertIn("Pick a video duration", sent_cards[0][1]["text"])
        self.assertNotIn("Started a new", sent_cards[0][1]["text"])
        markup = json.loads(sent_cards[0][1]["reply_markup"])
        labels = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertEqual(["1 min (60s)", "2 min (120s)", "5 min (300s)", "10 min (600s)", "I have my own script"], labels)

        ctrl = c.read(lifecycle.control_file())
        tok = ctrl["intake_token"]

        # Reject non-owner click cleanly without mutating state.
        bad_query = NS(
            data=f"hi:{tok}:d:120",
            id="qbad",
            from_user=NS(id=99, first_name="Intruder"),
            message=NS(chat_id=99, chat=NS(type="private"), message_id=501, message_thread_id=None),
            answer=AsyncMock(),
        )
        await intake_callbacks.handle(NS(_is_callback_user_authorized=lambda *a, **k: False, handle_message=AsyncMock()), NS(callback_query=bad_query))
        bad_query.answer.assert_awaited()
        self.assertFalse(c.read(lifecycle.control_file())["followup_dispatched"])

        ok_adapter = NS(
            _is_callback_user_authorized=lambda *a, **k: True,
            build_source=lambda **k: NS(**k),
            handle_message=AsyncMock(),
        )

        # Removed generator picker (pavo) is rejected cleanly if ever sent.
        bad_prov_q = NS(
            data=f"hi:{tok}:v:pavo",
            id="qvpavo",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=501, message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        await intake_callbacks.handle(ok_adapter, NS(callback_query=bad_prov_q, update_id=21))
        bad_prov_q.answer.assert_awaited()
        self.assertIn("unavailable", bad_prov_q.answer.call_args.kwargs.get("text", "").lower())
        ok_adapter.handle_message.assert_not_awaited()

        # Valid owner click on "2 min (120s)" updates card in-place with Vibes.ai / Muse.ai choice before dispatching.
        good_query = NS(
            data=f"hi:{tok}:d:120",
            id="qok",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=501, message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        with patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await intake_callbacks.handle(ok_adapter, NS(callback_query=good_query, update_id=22))
        ok_adapter.handle_message.assert_not_awaited()
        self.assertIn("Which video generator", good_query.edit_message_text.call_args.kwargs["text"])
        prov_markup = good_query.edit_message_text.call_args.kwargs["reply_markup"]
        prov_texts = [btn.text for row in prov_markup.inline_keyboard for btn in row]
        self.assertEqual(["🎥 Vibes.ai", "🎬 Muse.ai"], prov_texts)

        # Clicking Muse.ai dispatches --video-provider muse cleanly.
        muse_query = NS(
            data=f"hi:{tok}:v:muse",
            id="qvmuse",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=501, message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )
        with patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await intake_callbacks.handle(ok_adapter, NS(callback_query=muse_query, update_id=23))
        ok_adapter.handle_message.assert_awaited_once()
        dispatched_ev = ok_adapter.handle_message.call_args.args[0]
        self.assertTrue(str(dispatched_ev.message_id).isdigit())
        self.assertIn("duration = 120 seconds", dispatched_ev.text)
        self.assertIn("--video-provider muse", dispatched_ev.text)
        self.assertIn("[[SILENT]]", dispatched_ev.text)
        self.assertIn("Duration selected: 2 min (120s) via Muse.ai.", muse_query.edit_message_text.call_args.kwargs["text"])

    async def test_own_script_button_and_option_pick_callbacks(self):
        sent_cards = []

        def fake_call(self, method, data=None, files=None):
            sent_cards.append((method, dict(data or {})))
            return {"message_id": 601}

        adapter = NS(
            _is_callback_user_authorized=lambda *a, **k: True,
            build_source=lambda **k: NS(platform="telegram", **k),
            handle_message=AsyncMock(),
        )
        source = NS(platform="telegram", chat_type="dm", chat_id="42", user_id="42")
        with patch("runtime.intake_callbacks.Telegram.call", fake_call), \
             patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await lifecycle.route(adapter, _Event(text="/new", source=source, message_id="m2"))
            ctrl = c.read(lifecycle.control_file())
            script_q = NS(
                data=f"hi:{ctrl['intake_token']}:s:supplied",
                id="qs",
                from_user=NS(id=42, full_name="Owner", first_name="Owner"),
                message=NS(chat_id=42, chat=NS(type="private"), message_id=601, message_thread_id=None),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await intake_callbacks.handle(adapter, NS(callback_query=script_q, update_id=21))
            script_ev = _Event(text="मेरी अपनी कहानी की पहली लाइन\nदूसरी लाइन", source=source, message_id="m3")
            handled = await lifecycle.route(adapter, script_ev)
            self.assertTrue(handled)
            self.assertTrue(any("Which video generator" in item[1].get("text", "") for item in sent_cards))
            prov_q = NS(
                data=f"hi:{ctrl['intake_token']}:v:vibes",
                id="qv2",
                from_user=NS(id=42, full_name="Owner", first_name="Owner"),
                message=NS(chat_id=42, chat=NS(type="private"), message_id=601, message_thread_id=None),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await intake_callbacks.handle(adapter, NS(callback_query=prov_q, update_id=22))

        self.assertIn("OWN SCRIPT", adapter.handle_message.call_args.args[0].text)
        self.assertIn("--video-provider vibes", adapter.handle_message.call_args.args[0].text)

        # Now bind project and test Option 1 click -> dispatches option-a + "Generating your storyboard..."
        lifecycle.bind_new_project(self.proj, ctrl["id"])
        with patch("runtime.intake_callbacks.Telegram.call", fake_call):
            intake_callbacks.send_story_options_card(self.proj, "Opt 1", "Summary 1", "Opt 2", "Summary 2")
        ctrl2 = c.read(lifecycle.control_file())
        opt_q = NS(
            data=f"hi:{ctrl2['options_token']}:o:a",
            id="qo1",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=601, message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        with patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await intake_callbacks.handle(adapter, NS(callback_query=opt_q, update_id=22))
        self.assertEqual("Generating your storyboard...", opt_q.edit_message_text.call_args.kwargs["text"])
        self.assertIn("--source option-a", adapter.handle_message.call_args.args[0].text)

    def test_gallery_patch_routes_both_hg_and_hi_idempotently(self):
        target = self.root / "gateway/platforms/telegram.py"
        target.parent.mkdir(parents=True)
        target.write_text('        # --- Model picker callbacks ---\n        if data.startswith(("mp:",)):\n            return\n', encoding="utf-8")
        res = apply_gallery_patch(self.root)
        first = target.read_text(encoding="utf-8")
        apply_gallery_patch(self.root)
        self.assertEqual(first, target.read_text(encoding="utf-8"))
        self.assertTrue(res["telegram_scene_multiselect"])
        self.assertTrue(res["telegram_intake_buttons"])
        self.assertIn('data.startswith("hg:")', first)
        self.assertIn('data.startswith("hi:")', first)

    async def test_vibes_reset_card_dispatches_fresh_vibes_in_both_chromes_preserving_images(self):
        p_full = plan()
        c.accept_plan(p_full, {}, "option-a")
        c.save(self.proj, p_full)
        adapter = NS(
            _is_callback_user_authorized=lambda *a, **k: True,
            build_source=lambda **k: NS(platform="telegram", **k),
            handle_message=AsyncMock(),
        )
        sent = []

        def fake_call(self, method, data=None, files=None):
            sent.append((method, dict(data or {})))
            return {"message_id": 888}

        with patch("runtime.intake_callbacks.Telegram.call", fake_call):
            res = notifications.notify("vibes-reset", project=str(self.proj), text="Testing fresh Vibes")
        self.assertTrue(res["sent"])
        ctrl = c.read(lifecycle.control_file())
        q_all = NS(
            data=f"hi:{ctrl['vibes_reset_token']}:f:all",
            id="qf1",
            from_user=NS(id=42, full_name="Owner", first_name="Owner"),
            message=NS(chat_id=42, chat=NS(type="private"), message_id=888, message_thread_id=None),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        with patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            await intake_callbacks.handle(adapter, NS(callback_query=q_all, update_id=31))
        dispatched = adapter.handle_message.call_args.args[0].text
        self.assertIn("--fresh-vibes --all-scenes", dispatched)
        self.assertIn(str(self.proj), dispatched)
        self.assertEqual("active", c.read(lifecycle.control_file())["status"])

    async def test_typed_muse_preference_on_provider_prompt_and_start_command(self):
        sent_cards = []

        def fake_call(self, method, data=None, files=None):
            sent_cards.append((method, dict(data or {})))
            return {"message_id": 701}

        dispatched = []

        class Adapter:
            def _is_callback_user_authorized(self, *a, **k):
                return True

            def build_source(self, **kw):
                return NS(platform="telegram", **kw)

            async def handle_message(self, ev):
                dispatched.append(ev.text)

        source = NS(platform="telegram", chat_type="dm", chat_id="42", user_id="42")
        with patch("runtime.intake_callbacks.Telegram.call", fake_call), \
             patch.dict(sys.modules, {"gateway.platforms.base": NS(MessageEvent=lambda **k: NS(**k))}):
            # 1) Normal /new -> click 1 min -> type natural-language "Instead of Vibes.ai, I can use Muse AI"
            await lifecycle.route(Adapter(), _Event(text="/new", source=source, message_id="m10"))
            tok1 = c.read(lifecycle.control_file())["intake_token"]
            dur_q = NS(
                data=f"hi:{tok1}:d:60",
                id="qd60",
                from_user=NS(id=42, full_name="Owner", first_name="Owner"),
                message=NS(chat_id=42, chat=NS(type="private"), message_id=701, message_thread_id=None),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await intake_callbacks.handle(Adapter(), NS(callback_query=dur_q, update_id=30))
            handled = await lifecycle.route(
                Adapter(),
                _Event(text="Instead of Vibes.ai, I can use Muse AI", source=source, message_id="m11"),
            )
            self.assertTrue(handled)
            self.assertIn("--video-provider muse", dispatched[-1])

            # 2) Upfront "start with Muse AI" -> presets Muse -> duration tap dispatches immediately without second question.
            dispatched.clear()
            await lifecycle.route(Adapter(), _Event(text="start with Muse AI", source=source, message_id="m12"))
            self.assertIn("Muse.ai selected", sent_cards[-1][1]["text"])
            tok2 = c.read(lifecycle.control_file())["intake_token"]
            dur_q2 = NS(
                data=f"hi:{tok2}:d:120",
                id="qd120",
                from_user=NS(id=42, full_name="Owner", first_name="Owner"),
                message=NS(chat_id=42, chat=NS(type="private"), message_id=701, message_thread_id=None),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            await intake_callbacks.handle(Adapter(), NS(callback_query=dur_q2, update_id=31))
            self.assertIn("--video-provider muse", dispatched[-1])
            self.assertIn("Muse.ai", dur_q2.edit_message_text.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()