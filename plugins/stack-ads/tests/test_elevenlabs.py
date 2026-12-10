"""ElevenLabs: model pick, ranked voice search, speech, captions, errors, dry runs, mux and the doctor line.

Every call goes through FakeHttp: no key is real and nothing reaches the network.
"""
import base64
import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

import helpers
import ads
from adskit import creative, elevenlabs, keys
from adskit.core import AdsError, HttpError, Refused

# Model ids below are fixtures of what GET /v1/models listed on 2026-12-09.
# <!-- example-only -->
V4, V4_TURBO = "eleven_v4", "eleven_v4_turbo"
MODEL_LIST = [
    {"model_id": "eleven_multilingual_v2", "name": "Multilingual v2", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 1.0}},
    {"model_id": "eleven_flash_v2_5", "name": "Flash v2.5", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 0.5}},
    {"model_id": "eleven_turbo_v2_5", "name": "Turbo v2.5", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 0.5}},
    {"model_id": "eleven_v3", "name": "v3", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 1.0}},
    {"model_id": "eleven_v3_conversational", "name": "v3 Conversational", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 0.5}},
    {"model_id": V4_TURBO, "name": "v4 Turbo", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 0.5}},
    {"model_id": V4, "name": "v4", "can_do_text_to_speech": True,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 1.0}},
    {"model_id": "eleven_multilingual_sts_v2", "name": "STS", "can_do_text_to_speech": False,
     "languages": [{"language_id": "en"}], "model_rates": {"character_cost_multiplier": 1.0}},
]
# <!-- /example-only -->

KEY = "elevenlabs-key-example"
PAID = {"tier": "starter", "status": "active", "character_count": 1000, "character_limit": 31000,
        "voice_limit": 10, "voice_slots_used": 2, "can_use_instant_voice_cloning": True}
FREE = dict(PAID, tier="free", voice_limit=3, voice_slots_used=1)


def vid(n):
    return ("v%02d" % n).ljust(20, "x")


def lib(n, **extra):
    row = {"voice_id": vid(n), "public_owner_id": "owner%d" % n, "name": "Library %d" % n, "gender": "female",
           "age": "young", "accent": "standard", "language": "ru", "locale": "ru-RU", "use_case": "advertisement",
           "descriptive": "casual", "category": "high_quality", "free_users_allowed": True, "notice_period": 90,
           "cloned_by_count": 10, "rate": 1.0, "preview_url": "https://example.com/preview-%d.mp3" % n}
    row.update(extra)
    return row


def account(n, **labels):
    base = {"gender": "female", "language": "ru"}
    base.update(labels)
    return {"voice_id": vid(n), "name": "Mine %d" % n, "category": "premade", "labels": base,
            "preview_url": "https://example.com/mine-%d.mp3" % n}


class Api:
    """A scripted ElevenLabs: answers by path and remembers every call."""

    def __init__(self, subscription=PAID, shared=None, mine=None, models=None, speech=b"ID3-audio", alignment=None):
        self.subscription = subscription
        self.shared = shared if shared is not None else []
        self.mine = mine or []
        self.models = MODEL_LIST if models is None else models
        self.speech, self.alignment = speech, alignment
        self.http = helpers.FakeHttp(self.handle)

    def handle(self, method, url, kwargs):
        path = url.split("api.elevenlabs.io", 1)[-1]
        if path == "/v1/user/subscription":
            return self.subscription
        if path == "/v1/models":
            return self.models
        if path == "/v2/voices":
            return {"voices": self.mine}
        if path == "/v1/shared-voices":
            return self.shared(kwargs["params"]) if callable(self.shared) else {"voices": self.shared}
        if path.startswith("/v1/text-to-speech/") and path.endswith("/with-timestamps"):
            return {"audio_base64": base64.b64encode(self.speech).decode(), "alignment": self.alignment}
        if path.startswith("/v1/text-to-speech/"):
            return helpers.Reply(self.speech, headers={"character-cost": "42", "request-id": "req-1"})
        if "example.com" in url:
            return helpers.Reply(b"preview-bytes")
        return {}

    def calls_to(self, fragment):
        return self.http.sent(fragment)


def with_api(api, ws):
    ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
    return mock.patch.object(elevenlabs, "request", api.http)


def run_cli(ws, *argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ads.main(["--dir", str(ws.project / "ads")] + list(argv))
    return code, out.getvalue(), err.getvalue()


def add_key(ws):
    with (ws.project / "ads" / ".env").open("a") as fh:
        fh.write("ELEVENLABS_API_KEY=%s\n" % KEY)


class Models(unittest.TestCase):
    def test_calls_carry_the_key_header_and_go_to_the_api_host(self):
        api = Api()
        with helpers.Workspace() as ws, with_api(api, ws):
            elevenlabs.models(ws.ctx)
        method, url, kwargs = api.http.calls[0]
        self.assertEqual((method, url), ("GET", "https://api.elevenlabs.io/v1/models"))
        self.assertEqual(kwargs["headers"]["xi-api-key"], KEY)

    def test_only_text_to_speech_models_are_listed(self):
        api = Api()
        with helpers.Workspace() as ws, with_api(api, ws):
            ids = [r["id"] for r in elevenlabs.models(ws.ctx)]
        self.assertNotIn("eleven_multilingual_sts_v2", ids)
        self.assertIn(V4, ids)

    def test_pick_chooses_the_newest_family_not_its_fast_or_deprecated_variants(self):
        api = Api()
        with helpers.Workspace() as ws, with_api(api, ws):
            self.assertEqual(creative.pick(ws.ctx, "elevenlabs", "speech"), V4)
            # without v4 the answer is the plain v3, never turbo, flash or conversational
            api.models = [m for m in MODEL_LIST if not m["model_id"].startswith("eleven_v4")]
            self.assertEqual(creative.pick(ws.ctx, "elevenlabs", "speech"), "eleven_v3")
            api.models = [m for m in MODEL_LIST if "turbo_v2" in m["model_id"] or "flash" in m["model_id"]
                          or "multilingual_v2" in m["model_id"]]
            self.assertEqual(creative.pick(ws.ctx, "elevenlabs", "speech"), "eleven_multilingual_v2")

    def test_models_pick_command_saves_the_speech_model_for_elevenlabs_first(self):
        api = Api()
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", api.http):
            add_key(ws)
            code, out, _ = run_cli(ws, "models", "--provider", "elevenlabs", "--kind", "speech", "--pick")
            self.assertEqual(code, 0)
            saved = json.loads((ws.project / "ads" / "config.json").read_text())
        self.assertEqual(saved["models"]["speech"], {"provider": "elevenlabs", "model": V4})

    def test_draft_model_is_the_turbo_of_the_picked_family_else_the_cheapest_of_its_version(self):
        rows = [dict(r, cost_multiplier=r["model_rates"]["character_cost_multiplier"], id=r["model_id"])
                for r in MODEL_LIST if r["can_do_text_to_speech"]]
        self.assertEqual(elevenlabs.draft_model(rows, V4), V4_TURBO)
        no_turbo = [r for r in rows if r["id"] != V4_TURBO]
        self.assertEqual(elevenlabs.draft_model(no_turbo, V4), V4)       # nothing cheaper of that version
        self.assertEqual(elevenlabs.draft_model(no_turbo, "eleven_v3"), "eleven_v3_conversational")


class Search(unittest.TestCase):
    def search(self, api, **kw):
        with helpers.Workspace() as ws, with_api(api, ws):
            return elevenlabs.search(ws.ctx, kw.pop("language", "ru"), **kw)

    def test_both_sources_are_asked_with_the_brief(self):
        api = Api(shared=[lib(1), lib(2), lib(3)], mine=[account(9)])
        self.search(api, gender="Female", age="young", accent="moscow", tones=["Soft"], query="calm")
        mine = api.calls_to("/v2/voices")[0][2]["params"]
        shared = api.calls_to("/v1/shared-voices")[0][2]["params"]
        self.assertEqual(mine, {"page_size": 100, "search": "calm"})
        self.assertEqual(shared, {"page_size": 30, "sort": "trending", "include_custom_rates": "false",
                                  "include_live_moderated": "false", "language": "ru", "gender": "female",
                                  "age": "young", "accent": "moscow", "use_cases": "advertisement",
                                  "descriptives": ["soft"], "search": "calm"})

    def test_too_few_hits_relax_tones_then_age_then_use_case_then_accent_and_say_so(self):
        seen = []

        def shared(params):
            seen.append(sorted(k for k in params if k in ("descriptives", "age", "use_cases", "accent")))
            return {"voices": []}

        found = self.search(Api(shared=shared), gender="male", age="old", accent="moscow", tones=["deep"])
        self.assertEqual(found["dropped"], ["tones", "age", "use_case", "accent"])
        self.assertEqual(seen, [["accent", "age", "descriptives", "use_cases"], ["accent", "age", "use_cases"],
                                ["accent", "use_cases"], ["accent"], []])
        self.assertTrue(any("tones, age, use_case, accent" in n for n in found["notes"]))

    def test_account_voices_that_only_speak_the_language_do_not_stop_the_search_for_natives(self):
        """Three account voices verified for Russian stopped the relaxation, so no native library voice was listed
        (seen live on 2026-12-09)."""
        mine = [dict(account(n, language="pl"), verified_languages=[{"language": "ru"}]) for n in (7, 8, 9)]

        def shared(params):
            return {"voices": [lib(1, descriptive="casual"), lib(2), lib(3)] if "descriptives" not in params else []}

        found = self.search(Api(shared=shared, mine=mine), tones=["warm"])
        self.assertEqual(found["dropped"], ["tones"])
        self.assertEqual(found["voices"][0]["source"], "library")

    def test_relaxing_stops_as_soon_as_enough_voices_match(self):
        def shared(params):
            return {"voices": [lib(1), lib(2), lib(3)] if "descriptives" not in params else []}

        found = self.search(Api(shared=shared), tones=["deep"], age="young")
        self.assertEqual(found["dropped"], ["tones"])
        self.assertEqual(len(found["voices"]), 3)

    def test_ranking_prefers_tone_professional_popular_and_penalises_a_custom_rate(self):
        best = lib(1, name="Best", descriptive="soft", category="professional", cloned_by_count=5000, notice_period=730)
        plain = lib(2, name="Plain", descriptive="deep", category="high_quality", cloned_by_count=3, notice_period=30)
        costly = lib(3, name="Costly", descriptive="soft", category="professional", cloned_by_count=5000, notice_period=730,
                     rate=1.5)
        found = self.search(Api(shared=[plain, costly, best]), tones=["soft"], gender="female")
        names = [r["name"] for r in found["voices"]]
        self.assertEqual(names, ["Best", "Costly", "Plain"])
        top = found["voices"][0]
        for part in ("language ru", "use case advertisement", "tone soft", "professional voice", "5000 clones",
                     "730 day notice period"):
            self.assertIn(part, top["why"])
        self.assertIn("costs 1.5x credits", found["voices"][1]["why"])
        self.assertEqual(top["preview_url"], "https://example.com/preview-1.mp3")

    def test_a_voice_already_in_the_account_ranks_above_an_equal_library_voice(self):
        mine = account(7, use_case="advertisement")
        found = self.search(Api(shared=[lib(1, category="premade")], mine=[mine]))
        self.assertEqual(found["voices"][0]["source"], "account")
        self.assertIn("already in your account", found["voices"][0]["why"])

    def test_account_voices_of_another_language_or_gender_are_dropped(self):
        mine = [account(1, language="de"), account(2, gender="male"), account(3)]
        found = self.search(Api(mine=mine, shared=[]), gender="female")
        self.assertEqual([r["voice_id"] for r in found["voices"]], [vid(3)])

    def test_free_plan_skips_the_library_and_says_why(self):
        api = Api(subscription=FREE, shared=[lib(1)], mine=[account(5)])
        found = self.search(api)
        self.assertEqual(api.calls_to("/v1/shared-voices"), [])
        self.assertEqual([r["source"] for r in found["voices"]], ["account"])
        self.assertTrue(any("free plan" in n for n in found["notes"]))

    def test_a_language_is_required(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            with self.assertRaises(Refused):
                elevenlabs.search(ws.ctx, "")

    def test_previews_are_downloaded_without_the_key(self):
        api = Api(shared=[lib(1)])
        with helpers.Workspace() as ws, with_api(api, ws):
            rows = elevenlabs.search(ws.ctx, "ru")["voices"]
            done = elevenlabs.previews(ws.ctx, rows)
            self.assertTrue(Path(done[0]["preview_file"]).read_bytes() == b"preview-bytes")
            self.assertIn("voice-previews", done[0]["preview_file"])
        fetch = api.calls_to("example.com/preview-1.mp3")[0][2]
        self.assertNotIn("xi-api-key", fetch.get("headers", {}))

    def test_command_prints_why_and_json(self):
        api = Api(shared=[lib(1), lib(2), lib(3)])
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", api.http):
            add_key(ws)
            ws.ctx.config["project"]["languages"] = ["ru"]
            (ws.project / "ads" / "config.json").write_text(json.dumps(ws.ctx.config))
            code, out, _ = run_cli(ws, "voices", "search", "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["voices"][0]["source"], "library")
            code, out, _ = run_cli(ws, "voices", "search", "--tone", "casual")
            self.assertIn("language ru", out)


class Speech(unittest.TestCase):
    def speech(self, api, ws, text="Hello there", **kw):
        with with_api(api, ws):
            return creative.speech(ws.ctx, text, **kw)

    def test_elevenlabs_is_the_default_speech_provider_only_when_its_key_is_set(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["GEMINI_API_KEY"] = "gemini-example"
            self.assertEqual(creative.default_provider(ws.ctx, "speech"), "gemini")
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            self.assertEqual(creative.default_provider(ws.ctx, "speech"), "elevenlabs")
            self.assertEqual(creative.default_provider(ws.ctx, "speech", "gemini"), "gemini")
            self.assertEqual(creative.default_provider(ws.ctx, "music"), "gemini")

    def test_body_has_no_style_or_speed_and_voice_settings_only_with_given_fields(self):
        api = Api()
        with helpers.Workspace() as ws:
            self.speech(api, ws, voice=vid(1), language="en")
            body = api.calls_to("/v1/text-to-speech/%s" % vid(1))[0][2]["json_body"]
            self.assertEqual(body, {"text": "Hello there", "model_id": V4, "language_code": "en"})
            self.speech(api, ws, voice=vid(1), language="en", stability=0.3, seed=7)
            body = api.calls_to("/v1/text-to-speech/")[-1][2]["json_body"]
        self.assertEqual(body["voice_settings"], {"stability": 0.3})
        self.assertEqual(body["seed"], 7)
        for forbidden in ("style", "speed"):
            self.assertNotIn(forbidden, body)
            self.assertNotIn(forbidden, body["voice_settings"])

    def test_language_code_is_left_out_when_no_language_flag_was_given(self):
        api = Api()
        with helpers.Workspace() as ws:
            self.speech(api, ws, voice=vid(1))
            body = api.calls_to("/v1/text-to-speech/")[0][2]["json_body"]
        self.assertNotIn("language_code", body)

    def test_audio_is_requested_as_audio_and_cost_and_request_id_are_read(self):
        api = Api(speech=b"MP3DATA")
        with helpers.Workspace() as ws:
            out = self.speech(api, ws, voice=vid(1), language="en")
            call = api.calls_to("/v1/text-to-speech/")[0]
            self.assertEqual(call[2]["headers"]["Accept"], "audio/mpeg")
            self.assertEqual(Path(out["files"][0]).read_bytes(), b"MP3DATA")
            manifest = (ws.ctx.ws / "creatives" / "manifest.jsonl").read_text()
        self.assertEqual((out["characters"], out["request_id"]), (42, "req-1"))
        self.assertIn('"provider": "elevenlabs"', manifest)
        self.assertIn(vid(1), manifest)

    def test_draft_uses_the_turbo_model_of_the_same_family(self):
        api = Api()
        with helpers.Workspace() as ws:
            out = self.speech(api, ws, voice=vid(1), draft=True)
            self.assertEqual(out["model"], V4_TURBO)
            body = api.calls_to("/v1/text-to-speech/")[0][2]["json_body"]
            self.assertEqual(body["model_id"], V4_TURBO)
            final = self.speech(api, ws, voice=vid(1))
        self.assertEqual(final["model"], V4)

    def test_a_saved_voice_for_the_language_wins_over_any_search(self):
        api = Api(shared=[lib(1)])
        with helpers.Workspace() as ws:
            ws.ctx.config["voices"] = {"ru": {"voice_id": vid(5), "name": "Saved", "source": "account"}}
            out = self.speech(api, ws, language="ru")
        self.assertEqual(api.calls_to("/v1/shared-voices"), [])
        self.assertEqual(out["voice"]["voice_id"], vid(5))
        self.assertTrue(api.calls_to("/v1/text-to-speech/" + vid(5)))

    def test_without_a_saved_voice_the_top_search_hit_speaks_and_two_runner_ups_are_named(self):
        api = Api(shared=[lib(1, cloned_by_count=900), lib(2, cloned_by_count=50), lib(3, cloned_by_count=5),
                          lib(4, cloned_by_count=1)])
        with helpers.Workspace() as ws:
            ws.ctx.config["project"]["languages"] = ["ru-RU"]
            out = self.speech(api, ws, tone="casual,soft")
        self.assertEqual(out["voice"]["voice_id"], vid(1))
        self.assertEqual(out["language"], "ru")
        self.assertEqual([r["voice_id"] for r in out["runner_ups"]], [vid(2), vid(3)])
        self.assertTrue(all(r["preview_url"] for r in out["runner_ups"]))
        self.assertEqual(api.calls_to("/v1/shared-voices")[0][2]["params"]["language"], "ru")
        # the language came from the project: it is not forced on the model
        self.assertNotIn("language_code", api.calls_to("/v1/text-to-speech/")[0][2]["json_body"])

    def test_auto_voice_without_any_language_is_refused_with_a_hint(self):
        with helpers.Workspace() as ws:
            with self.assertRaises(Refused) as caught:
                self.speech(Api(), ws)
        self.assertIn("project.languages", caught.exception.hint)

    def test_a_voice_name_is_looked_up_among_the_account_voices(self):
        api = Api(mine=[account(1), account(2)])
        with helpers.Workspace() as ws:
            out = self.speech(api, ws, voice="mine 2")
            self.assertEqual(out["voice"]["voice_id"], vid(2))
            with self.assertRaises(Refused):
                self.speech(api, ws, voice="Nobody")

    def test_a_library_voice_that_fails_gets_the_add_it_hint(self):
        def handler(method, url, kwargs):
            if "/v1/text-to-speech/" in url:
                return helpers.http_error(404, {"detail": {"type": "not_found", "code": "voice_not_found",
                                                           "message": "A voice with the voice_id was not found."}})
            return Api(shared=[lib(1), lib(2), lib(3)]).handle(method, url, kwargs)

        http = helpers.FakeHttp(handler)
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", http):
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            ws.ctx.config["project"]["languages"] = ["ru"]
            with self.assertRaises(AdsError) as caught:
                creative.speech(ws.ctx, "Hi")
        self.assertIn("voices pick", caught.exception.hint)
        self.assertIn("owner1", caught.exception.hint)

    def test_elevenlabs_only_flags_are_refused_on_other_providers(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["GEMINI_API_KEY"] = "gemini-example"
            with self.assertRaises(Refused) as caught:
                creative.speech(ws.ctx, "Hi", provider="gemini", language="en", captions=True)
        self.assertIn("--language", caught.exception.message)
        self.assertIn("--captions", caught.exception.message)

    def test_stability_outside_zero_to_one_is_refused(self):
        with helpers.Workspace() as ws:
            with self.assertRaises(Refused):
                self.speech(Api(), ws, voice=vid(1), stability=1.5)


class Captions(unittest.TestCase):
    ALIGNMENT = {"characters": list("[excited] Buy now. It is cold and clear today!"),
                 "character_start_times_seconds": [i * 0.1 for i in range(45)],
                 "character_end_times_seconds": [i * 0.1 + 0.1 for i in range(45)]}

    def test_srt_groups_words_into_short_lines_and_drops_audio_tags(self):
        text = elevenlabs.srt(self.ALIGNMENT)
        blocks = [b.split("\n") for b in text.strip().split("\n\n")]
        self.assertEqual(blocks[0][0], "1")
        self.assertRegex(blocks[0][1], r"^\d\d:\d\d:\d\d,\d{3} --> \d\d:\d\d:\d\d,\d{3}$")
        lines = [b[2] for b in blocks]
        self.assertEqual(lines[0], "Buy now.")             # a sentence end closes the cue
        self.assertNotIn("excited", text)
        self.assertTrue(all(len(line) <= 32 for line in lines), lines)
        for block in blocks:
            start, end = block[1].split(" --> ")
            self.assertLess(start, end)

    def test_a_cue_never_runs_longer_than_two_and_a_half_seconds(self):
        words = " ".join(["word"] * 30)
        n = len(words)
        alignment = {"characters": list(words), "character_start_times_seconds": [i * 0.2 for i in range(n)],
                     "character_end_times_seconds": [i * 0.2 + 0.2 for i in range(n)]}
        for block in elevenlabs.srt(alignment).strip().split("\n\n"):
            start, end = block.split("\n")[1].split(" --> ")
            to_s = lambda t: int(t[:2]) * 3600 + int(t[3:5]) * 60 + int(t[6:8]) + int(t[9:]) / 1000.0
            self.assertLessEqual(to_s(end) - to_s(start), 2.5 + 0.9)

    def test_captions_use_the_timestamps_endpoint_and_write_an_srt_next_to_the_audio(self):
        api = Api(speech=b"MP3", alignment=self.ALIGNMENT)
        with helpers.Workspace() as ws, with_api(api, ws):
            out = creative.speech(ws.ctx, "Buy now.", voice=vid(1), language="en", captions=True,
                                  out=str(ws.project / "ads" / "creatives" / "vo.mp3"))
            self.assertEqual([Path(f).suffix for f in out["files"]], [".mp3", ".srt"])
            self.assertEqual(Path(out["files"][0]).read_bytes(), b"MP3")
            self.assertIn("-->", Path(out["files"][1]).read_text())
        self.assertTrue(api.calls_to("/with-timestamps"))
        self.assertNotEqual(api.calls_to("/with-timestamps")[0][2]["headers"].get("Accept"), "audio/mpeg")


class Errors(unittest.TestCase):
    def error(self, status, payload):
        return elevenlabs._error(helpers.http_error(status, payload))

    def test_every_documented_failure_has_its_code_and_an_actionable_hint(self):
        cases = [
            (401, {"detail": {"type": "authentication_error", "code": "invalid_api_key", "message": "bad key"}}, "api-keys"),
            (402, {"detail": {"type": "payment_required", "code": "insufficient_credits", "message": "no credits"}}, "doctor"),
            (403, {"detail": {"type": "authorization_error", "code": "insufficient_permissions", "message": "x"}},
             "Voice Generation"),
            (403, {"detail": {"type": "authorization_error", "code": "subscription_required", "message": "x"}},
             "free plan"),
            (404, {"detail": {"type": "not_found", "code": "voice_not_found", "message": "x"}}, "voices search"),
            (429, {"detail": {"type": "rate_limit_error", "code": "concurrent_limit_exceeded", "message": "x"}}, "wait"),
        ]
        for status, payload, hint in cases:
            error = self.error(status, payload)
            self.assertIn(payload["detail"]["code"], error.message)
            self.assertIn(hint, error.hint, payload["detail"]["code"])

    def test_the_422_list_shape_names_the_field(self):
        error = self.error(422, {"detail": [{"loc": ["body", "voice_settings", "stability"], "msg": "ensure value <= 1",
                                             "type": "value_error"}]})
        self.assertIn("body.voice_settings.stability", error.message)
        self.assertIn("ensure value <= 1", error.message)
        self.assertTrue(error.hint)

    def test_the_request_id_is_kept(self):
        error = self.error(400, {"detail": {"type": "validation_error", "code": "text_too_long", "message": "long",
                                            "request_id": "abc123"}})
        self.assertIn("abc123", error.message)

    def test_http_failures_of_a_call_become_ads_errors(self):
        def handler(method, url, kwargs):
            return helpers.http_error(402, {"detail": {"type": "payment_required", "code": "insufficient_credits",
                                                        "message": "out"}})

        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", helpers.FakeHttp(handler)):
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            with self.assertRaises(AdsError) as caught:
                elevenlabs.tts(ws.ctx, vid(1), "Hi", V4)
        self.assertIn("insufficient_credits", caught.exception.message)


class Writes(unittest.TestCase):
    def test_adding_a_library_voice_is_a_dry_run_without_yes(self):
        api = Api()
        with helpers.Workspace() as ws, with_api(api, ws):
            dry = elevenlabs.add(ws.ctx, "owner1", vid(1), "Jane Voice")
            self.assertTrue(dry["dry_run"])
            self.assertEqual(api.calls_to("/v1/voices/add"), [])
            self.assertIn("/v1/voices/add/owner1/%s" % vid(1), dry["would_send"]["path"])
            done = elevenlabs.add(ws.ctx, "owner1", vid(1), "Jane Voice", yes=True)
        call = api.calls_to("/v1/voices/add/owner1/%s" % vid(1))[0]
        self.assertEqual((call[0], call[2]["json_body"]), ("POST", {"new_name": "Jane Voice"}))
        self.assertFalse(done["dry_run"])

    def test_voices_pick_saves_a_voice_of_the_account_without_a_write(self):
        api = Api()
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", api.http):
            add_key(ws)
            code, out, _ = run_cli(ws, "voices", "pick", "--voice-id", vid(4), "--language", "de-DE", "--name", "Jane")
            self.assertEqual(code, 0)
            saved = json.loads((ws.project / "ads" / "config.json").read_text())
        self.assertEqual(saved["voices"]["de"], {"voice_id": vid(4), "name": "Jane", "source": "account"})
        self.assertFalse([c for c in api.http.calls if c[0] == "POST"])

    def test_voices_pick_of_a_library_voice_prints_a_dry_run_and_saves_nothing_until_yes(self):
        def handler(method, url, kwargs):
            if "/v1/voices/add/" in url:
                return {"voice_id": "added" + "x" * 15}
            return {}

        http = helpers.FakeHttp(handler)
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", http):
            add_key(ws)
            args = ("voices", "pick", "--voice-id", vid(4), "--owner", "owner4", "--name", "Jane Voice", "--language", "ru")
            code, out, _ = run_cli(ws, *args)
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["dry_run"])
            self.assertEqual(http.calls, [])
            self.assertNotIn("voices", json.loads((ws.project / "ads" / "config.json").read_text()))
            code, out, _ = run_cli(ws, *args, "--yes")
            saved = json.loads((ws.project / "ads" / "config.json").read_text())
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(saved["voices"]["ru"], {"voice_id": "added" + "x" * 15, "name": "Jane Voice", "source": "library",
                                                 "public_owner_id": "owner4"})

    def test_a_library_voice_needs_a_name_to_be_added(self):
        with helpers.Workspace() as ws:
            add_key(ws)
            code, _, err = run_cli(ws, "voices", "pick", "--voice-id", vid(4), "--owner", "owner4", "--language", "ru")
        self.assertEqual(code, 2)
        self.assertIn("--name", err)

    def test_design_is_a_dry_run_with_an_estimate_until_yes(self):
        api = Api()
        description = "A calm middle-aged woman, warm and clear, suited to outdoor gear ads"
        text = "x" * 120
        preview = base64.b64encode(b"audio").decode()

        def handler(method, url, kwargs):
            if url.endswith("/v1/text-to-voice/design"):
                return {"previews": [{"audio_base_64": preview, "generated_voice_id": "gen%d" % i, "duration_secs": 4.0}
                                     for i in range(3)], "text": text}
            return api.handle(method, url, kwargs)

        http = helpers.FakeHttp(handler)
        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", http):
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            dry = elevenlabs.design(ws.ctx, description, text)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["estimated_characters"], 120)
            self.assertIn("2 of 10", dry["voice_slots"])
            self.assertEqual(http.sent("text-to-voice/design"), [])
            done = elevenlabs.design(ws.ctx, description, text, yes=True)
            self.assertEqual([p["generated_voice_id"] for p in done["previews"]], ["gen0", "gen1", "gen2"])
            self.assertEqual(Path(done["previews"][0]["file"]).read_bytes(), b"audio")
        body = http.sent("text-to-voice/design")[0][2]["json_body"]
        self.assertEqual(body, {"voice_description": description, "text": text})

    def test_design_checks_the_length_limits_of_the_api(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            with self.assertRaises(Refused):
                elevenlabs.design(ws.ctx, "too short")
            with self.assertRaises(Refused):
                elevenlabs.design(ws.ctx, "d" * 40, "short text")

    def test_save_is_a_dry_run_that_shows_the_slots_until_yes(self):
        api = Api()
        with helpers.Workspace() as ws, with_api(api, ws):
            args = (ws.ctx, "gen1", "Jane Designed", "A calm middle-aged woman, warm and clear, outdoor gear")
            dry = elevenlabs.save_design(*args)
            self.assertTrue(dry["dry_run"])
            self.assertIn("slot", dry["note"])
            self.assertIn("2 of 10", dry["voice_slots"])
            self.assertEqual(api.calls_to("/v1/text-to-voice"), [])
            elevenlabs.save_design(*args, yes=True)
        call = api.calls_to("/v1/text-to-voice")[0]
        self.assertEqual(call[2]["json_body"], {"voice_name": "Jane Designed", "generated_voice_id": "gen1",
                                                "voice_description": "A calm middle-aged woman, warm and clear, outdoor gear"})

    def test_save_refuses_when_no_voice_slot_is_left(self):
        api = Api(subscription=dict(PAID, voice_limit=3, voice_slots_used=3))
        with helpers.Workspace() as ws, with_api(api, ws):
            with self.assertRaises(Refused) as caught:
                elevenlabs.save_design(ws.ctx, "gen1", "Jane", "d" * 30, yes=True)
        self.assertIn("slot", caught.exception.message)
        self.assertEqual(api.calls_to("/v1/text-to-voice"), [])


class FakeRun:
    """Stands in for subprocess.run: ffprobe answers durations, ffmpeg -filters lists filters, ffmpeg records its command."""

    def __init__(self, durations, filters=" T.. subtitles  V->V  Render text subtitles\n", sound=False, fail=False):
        self.durations, self.filters, self.sound, self.fail = durations, filters, sound, fail
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        tool = Path(cmd[0]).name
        done = mock.Mock(returncode=0, stdout="", stderr="")
        if tool == "ffprobe":
            if "format=duration" in " ".join(cmd):
                done.stdout = "%s\n" % self.durations[Path(cmd[-1]).name]
            else:
                done.stdout = "0\n" if self.sound else ""
        elif "-filters" in cmd:
            done.stdout = self.filters
        elif self.fail:
            done.returncode, done.stderr = 1, "boom"
        return done

    def render(self):
        return [c for c in self.calls if "-filter_complex" in c][0]


class Mux(unittest.TestCase):
    def setup(self, ws, **durations):
        folder = ws.project / "ads" / "creatives"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("clip.mp4", "vo.mp3", "bed.mp3", "cap.srt"):
            (folder / name).write_bytes(b"x")
        return folder, FakeRun(dict({"clip.mp4": 15.0, "vo.mp3": 14.2}, **durations))

    def mux(self, ws, run, folder, **kw):
        with mock.patch.object(creative.shutil, "which", lambda name: "/usr/bin/" + name), \
                mock.patch.object(creative.subprocess, "run", run):
            return creative.mux(ws.ctx, str(folder / "clip.mp4"), str(folder / "vo.mp3"), **kw)

    def test_voice_only_normalises_loudness_copies_the_picture_and_drops_the_clip_sound(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            out = self.mux(ws, run, folder)
            cmd = run.render()
            graph = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("loudnorm=I=-14:TP=-1.5", graph)
            self.assertIn("apad=whole_dur=15.000", graph)
            self.assertNotIn("sidechaincompress", graph)
            self.assertNotIn("[0:a]", graph)
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertEqual(cmd[cmd.index("-ar") + 1], "48000")
            self.assertEqual(cmd[cmd.index("-b:a") + 1], "192k")
            self.assertEqual(cmd[cmd.index("-t") + 1], "15.000")
            self.assertEqual(cmd[cmd.index("-map") + 1], "0:v:0")
            self.assertTrue(out["file"].endswith("clip-voiced.mp4"))
            manifest = (ws.ctx.ws / "creatives" / "manifest.jsonl").read_text()
        self.assertIn('"derived_from"', manifest)
        self.assertIn("clip.mp4", manifest)

    def test_music_is_ducked_under_the_voice_at_the_given_level(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            self.mux(ws, run, folder, music=str(folder / "bed.mp3"), music_db=-24)
            cmd = run.render()
            graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("volume=-24dB", graph)
        self.assertIn("sidechaincompress", graph)
        self.assertIn("amix=inputs=2:duration=first", graph)
        self.assertIn("-stream_loop", cmd)

    def test_the_clip_sound_stays_only_with_keep_sound_and_only_when_it_exists(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            run.sound = True
            self.mux(ws, run, folder, keep_sound=True)
            self.assertIn("[0:a]volume=-18dB", run.render()[run.render().index("-filter_complex") + 1])
            folder, silent = self.setup(ws)
            result = self.mux(ws, silent, folder, keep_sound=True, out=str(folder / "second.mp4"))
        self.assertFalse(result["kept_original_sound"])
        self.assertNotIn("[0:a]", silent.render()[silent.render().index("-filter_complex") + 1])

    def test_a_voice_over_longer_than_the_clip_is_refused_with_a_hint(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws, **{"vo.mp3": 15.4})
            with self.assertRaises(Refused) as caught:
                self.mux(ws, run, folder)
            self.assertIn("2.5 words per second", caught.exception.hint)
            self.assertFalse([c for c in run.calls if "-filter_complex" in c])
            folder, ok = self.setup(ws, **{"vo.mp3": 15.3})          # within the 0.3 s allowance
            self.mux(ws, ok, folder)

    def test_missing_ffmpeg_is_refused_with_an_install_hint(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            with mock.patch.object(creative.shutil, "which", lambda name: None):
                with self.assertRaises(Refused) as caught:
                    creative.mux(ws.ctx, str(folder / "clip.mp4"), str(folder / "vo.mp3"))
        self.assertIn("install ffmpeg", caught.exception.hint)

    def test_burning_captions_needs_the_subtitles_filter_and_re_encodes_the_picture(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            self.mux(ws, run, folder, burn=str(folder / "cap.srt"))
            cmd = run.render()
            self.assertIn("subtitles=", cmd[cmd.index("-vf") + 1])
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
            folder, bare = self.setup(ws)
            bare.filters = " T.. scale  V->V  Scale video\n"
            with self.assertRaises(Refused) as caught:
                self.mux(ws, bare, folder, burn=str(folder / "cap.srt"))
        self.assertIn("libass", caught.exception.hint)

    def test_a_failing_ffmpeg_is_reported_with_its_message(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            run.fail = True
            with self.assertRaises(AdsError) as caught:
                self.mux(ws, run, folder)
        self.assertIn("boom", caught.exception.message)

    def test_missing_input_files_are_refused_before_ffmpeg_runs(self):
        with helpers.Workspace() as ws:
            folder, run = self.setup(ws)
            (folder / "vo.mp3").unlink()
            with self.assertRaises(Refused):
                self.mux(ws, run, folder)
        self.assertEqual(run.calls, [])


class Doctor(unittest.TestCase):
    def test_the_service_is_registered_with_its_key_guide_and_hint(self):
        service = keys.BY_NAME["elevenlabs"]
        self.assertEqual(service["keys"], ["ELEVENLABS_API_KEY"])
        self.assertIn("elevenlabs.io/app/developers/api-keys", service["where"])
        self.assertIn("ELEVENLABS_API_KEY", keys.all_keys())
        self.assertIn("Voice Generation", keys.hint_for("ELEVENLABS_API_KEY"))

    def test_a_missing_key_is_reported_as_not_configured(self):
        with helpers.Workspace() as ws:
            row = keys.doctor(ws.ctx, live=True, only="elevenlabs")[0]
        self.assertEqual(row["state"], "not configured")

    def test_live_line_names_plan_characters_licence_and_slots(self):
        api = Api(subscription=PAID)
        with helpers.Workspace() as ws, with_api(api, ws):
            row = keys.doctor(ws.ctx, live=True, only="elevenlabs")[0]
        self.assertEqual(row["state"], "working")
        self.assertEqual(row["detail"], "plan starter, 30,000 characters left, commercial licence yes, voice slots 2/10")

    def test_a_free_plan_gets_a_warning_about_commercial_use_and_library_voices(self):
        api = Api(subscription=FREE)
        with helpers.Workspace() as ws, with_api(api, ws):
            row = keys.doctor(ws.ctx, live=True, only="elevenlabs")[0]
        self.assertIn("commercial licence no", row["detail"])
        self.assertIn("WARNING", row["detail"])

    def test_a_rejected_key_shows_the_next_step(self):
        def handler(method, url, kwargs):
            return helpers.http_error(401, {"detail": {"type": "authentication_error", "code": "invalid_api_key",
                                                        "message": "bad"}})

        with helpers.Workspace() as ws, mock.patch.object(elevenlabs, "request", helpers.FakeHttp(handler)):
            ws.ctx.env["ELEVENLABS_API_KEY"] = KEY
            row = keys.doctor(ws.ctx, live=True, only="elevenlabs")[0]
        self.assertEqual(row["state"], "rejected")
        self.assertIn("api-keys", row["next"])


if __name__ == "__main__":
    unittest.main()
