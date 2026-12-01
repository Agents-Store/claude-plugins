"""LinkedIn Ads: the guard rails, the client, the launch engine, the audit and the command line.

Everything runs against a fake of the LinkedIn REST API (fictional ids, example.com addresses); no live call.
"""
import contextlib
import datetime
import io
import json
import time
import unittest
import urllib.parse
from unittest import mock

import helpers  # first: it puts the toolkit on the import path
import ads  # noqa: E402
from test_diagnose import day, ago, one, read_only, record  # noqa: E402
from adskit import diagnose, guards, keys, launch, linkedin  # noqa: E402
from adskit.core import DEFAULT_CONFIG, AdsError, MissingKey, Refused, append_jsonl, read_jsonl  # noqa: E402

ACCOUNT = "555666777"
ORG = "888999000"
BASE = "https://api.linkedin.com/rest/"
GROUP, CAMPAIGN, CREATIVE, POST = "501", "601", "urn:li:sponsoredCreative:701", "urn:li:share:801"
CREATIVE_PATH = "urn%3Ali%3AsponsoredCreative%3A701"
TODAY = datetime.date(2026, 11, 29)
CONFIG = DEFAULT_CONFIG


def budget(amount, code="USD"):
    return {"amount": amount, "currencyCode": code}


def group_body(**over):
    body = {"account": "urn:li:sponsoredAccount:" + ACCOUNT, "name": "Example group", "status": "DRAFT",
            "runSchedule": {"start": 1796000000000}}
    body.update(over)
    return body


def campaign_body(**over):
    body = {"account": "urn:li:sponsoredAccount:" + ACCOUNT, "campaignGroup": "urn:li:sponsoredCampaignGroup:" + GROUP,
            "name": "Example campaign", "status": "DRAFT", "type": "SPONSORED_UPDATES", "costType": "CPM",
            "unitCost": budget("30.00"), "dailyBudget": budget("20.00"), "locale": {"country": "US", "language": "en"},
            "offsiteDeliveryEnabled": False, "politicalIntent": "NOT_POLITICAL",
            "targetingCriteria": {"include": {"and": [{"or": {"urn:li:adTargetingFacet:locations": ["urn:li:geo:103644278"]}}]}}}
    body.update(over)
    return body


def post_body(**over):
    body = {"author": "urn:li:organization:" + ORG,
            "adContext": {"dscAdAccount": "urn:li:sponsoredAccount:" + ACCOUNT, "dscStatus": "ACTIVE"},
            "commentary": "Example copy", "visibility": "PUBLIC", "distribution": {"feedDistribution": "NONE"},
            "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": True}
    body.update(over)
    return body


def creative_body(**over):
    body = {"campaign": "urn:li:sponsoredCampaign:" + CAMPAIGN, "content": {"reference": POST}, "intendedStatus": "DRAFT"}
    body.update(over)
    return body


def check(method, path, body, config=CONFIG, **kwargs):
    kwargs.setdefault("account", ACCOUNT)
    return guards.linkedin_request(method, path, body, config, **kwargs)


# ── guard rails ──────────────────────────────────────────────────────────

class Paths(unittest.TestCase):
    def test_plain_paths_pass(self):
        for path in ("adAccounts/{account}/adCampaigns", "/adAccounts/555666777/adCampaigns/601/", "posts",
                     "adAccounts/{account}/creatives/urn%3Ali%3AsponsoredCreative%3A701", "adAnalytics",
                     "images?action=initializeUpload"):
            self.assertEqual(guards.linkedin_path(path), path.strip("/"))

    def test_other_paths_are_refused(self):
        for path in ("", "/", "adAccounts/../me", "adAccounts//x", "adAccounts/x?q=analytics", "a b", "./x",
                     "adCampaigns?action=a&b=c", "https://api.linkedin.com/rest/posts", "adAccounts/{account}/x#y"):
            with self.assertRaises(Refused, msg=path):
                guards.linkedin_path(path)


class CreatesAreDrafts(unittest.TestCase):
    def test_a_campaign_group_and_a_campaign_are_born_as_drafts(self):
        for path, make in (("adAccounts/{account}/adCampaignGroups", group_body),
                           ("adAccounts/{account}/adCampaigns", campaign_body)):
            summary = check("POST", path, make())
            self.assertEqual(summary["creates"], "campaignGroup" if "Groups" in path else "campaign")
            self.assertFalse(summary["activates"])
            for status in ("ACTIVE", "PAUSED", "active", "", None, 1):
                with self.assertRaises(Refused, msg=(path, status)):
                    check("POST", path, make(status=status))
            body = make()
            del body["status"]
            with self.assertRaises(Refused):
                check("POST", path, body)

    def test_a_creative_is_born_as_a_draft_by_its_intended_status(self):
        path = "adAccounts/{account}/creatives"
        self.assertEqual(check("POST", path, creative_body())["creates"], "creative")
        for status in ("ACTIVE", "PAUSED", None):
            with self.assertRaises(Refused, msg=status):
                check("POST", path, creative_body(intendedStatus=status))
        body = creative_body()
        del body["intendedStatus"]
        with self.assertRaises(Refused):
            check("POST", path, body)

    def test_a_status_nested_in_the_body_counts_as_well(self):
        with self.assertRaises(Refused):
            check("POST", "adAccounts/{account}/creatives", creative_body(content={"reference": POST, "status": "ACTIVE"}))

    def test_values_linkedin_refused_live_are_refused_before_the_call(self):
        """WEBSITE_VISITS and dscAdType were refused with 422 on the test ad account (2026-12-01)."""
        path = "adAccounts/{account}/adCampaigns"
        self.assertEqual(check("POST", path, campaign_body(objectiveType="WEBSITE_VISIT"))["creates"], "campaign")
        for wrong, right in (("WEBSITE_VISITS", "WEBSITE_VISIT"), ("VIDEO_VIEWS", "VIDEO_VIEW")):
            with self.assertRaises(Refused) as caught:
                check("POST", path, campaign_body(objectiveType=wrong))
            self.assertIn(right, caught.exception.hint)
        context = {"dscAdAccount": "urn:li:sponsoredAccount:" + ACCOUNT, "dscAdType": "STANDARD", "dscStatus": "ACTIVE"}
        with self.assertRaises(Refused):
            check("POST", "posts", post_body(adContext=context))

    def test_a_lifetime_budget_below_the_bid_is_refused(self):
        """Activation failed with "totalBudget ... cannot be lower than 70.0" for a 10 USD total and a 70 USD bid (2026-12-01)."""
        path = "adAccounts/{account}/adCampaigns"
        config = {"guardrails": {"max_daily_budget": 50, "max_total_budget": 100}, "project": {"currency": "USD"}}
        with self.assertRaises(Refused) as caught:
            guards.linkedin_request("POST", path, campaign_body(totalBudget=budget("10.00"), unitCost=budget("70.00")), config)
        self.assertIn("unitCost", caught.exception.hint)
        made = guards.linkedin_request("POST", path, campaign_body(totalBudget=budget("10.00"), unitCost=budget("10.00")), config)
        self.assertEqual(made["creates"], "campaign")

    def test_a_post_is_a_dark_post(self):
        self.assertEqual(check("POST", "posts", post_body())["creates"], "post")
        for distribution in ({"feedDistribution": "MAIN_FEED"}, {}, None):
            with self.assertRaises(Refused, msg=distribution):
                check("POST", "posts", post_body(distribution=distribution))

    def test_only_a_test_ad_account_is_created(self):
        body = {"name": "Example test", "currency": "USD", "type": "BUSINESS", "reference": "urn:li:organization:" + ORG,
                "test": True}
        self.assertFalse(check("POST", "adAccounts", body)["activates"])
        for flag in (False, None, "true"):
            with self.assertRaises(Refused, msg=flag):
                check("POST", "adAccounts", dict(body, test=flag))


class Activation(unittest.TestCase):
    def patch(self, **fields):
        return {"patch": {"$set": fields}}

    def test_switching_on_needs_activate(self):
        for path, field in (("adAccounts/{account}/adCampaigns/601", "status"),
                            ("adAccounts/{account}/adCampaignGroups/501", "status"),
                            ("adAccounts/{account}/creatives/" + CREATIVE_PATH, "intendedStatus")):
            for status in ("ACTIVE", "ENABLED", "something-new"):
                with self.assertRaises(Refused, msg=(path, status)):
                    check("PARTIAL_UPDATE", path, self.patch(**{field: status}))
                self.assertTrue(check("PARTIAL_UPDATE", path, self.patch(**{field: status}), activate=True)["activates"])
            for status in ("PAUSED", "DRAFT", "ARCHIVED", "CANCELED"):
                self.assertFalse(check("PARTIAL_UPDATE", path, self.patch(**{field: status}))["activates"])

    def test_an_update_has_the_patch_form(self):
        for body in ({}, {"status": "PAUSED"}, {"patch": {}}, {"patch": {"$set": []}}, {"patch": "x"}):
            with self.assertRaises(Refused, msg=body):
                check("PARTIAL_UPDATE", "adAccounts/{account}/adCampaigns/601", body)

    def test_a_launch_plan_only_creates(self):
        for method, path, body in (("PARTIAL_UPDATE", "adAccounts/{account}/adCampaigns/601", self.patch(status="PAUSED")),
                                   ("DELETE", "adAccounts/{account}/adCampaigns/601", None)):
            with self.assertRaises(Refused, msg=method) as caught:
                check(method, path, body, plan=True)
            self.assertIn("only creates", caught.exception.message)

    def test_a_delete_names_a_campaign_object_of_the_account(self):
        for path in ("adAccounts/{account}/adCampaigns/601", "adAccounts/{account}/adCampaignGroups/501",
                     "adAccounts/555666777/creatives/" + CREATIVE_PATH):
            self.assertFalse(check("DELETE", path, None)["activates"])
        for path in ("adAccounts/{account}", "adAccounts/{account}/adCampaigns", "posts/urn%3Ali%3Ashare%3A801", "adAccounts"):
            with self.assertRaises(Refused, msg=path):
                check("DELETE", path, None)

    def test_an_unknown_method_is_refused(self):
        with self.assertRaises(Refused):
            check("PUT", "posts", {})


class Budgets(unittest.TestCase):
    PATH = "adAccounts/{account}/adCampaigns"

    def test_the_daily_budget_is_read_against_the_ceiling(self):
        self.assertEqual(check("POST", self.PATH, campaign_body(dailyBudget=budget("10.00")))["daily_budget"], 10.0)
        self.assertEqual(check("POST", self.PATH, campaign_body(dailyBudget=budget("50")))["daily_budget"], 50.0)
        with self.assertRaises(Refused) as caught:
            check("POST", self.PATH, campaign_body(dailyBudget=budget("50.01")))
        self.assertIn("ceiling of 50", caught.exception.message)

    def test_a_budget_that_is_not_a_plain_number_is_refused(self):
        for amount in ("-5", "abc", "nan", "inf", None, True, [], ""):
            with self.assertRaises(Refused, msg=amount):
                check("POST", self.PATH, campaign_body(dailyBudget=budget(amount)))
        for value in ("20", 20, [20], {"currencyCode": "USD"}):
            with self.assertRaises(Refused, msg=value):
                check("POST", self.PATH, campaign_body(dailyBudget=value))

    def test_the_currency_of_the_budget_is_the_currency_of_the_ceiling(self):
        with self.assertRaises(Refused) as caught:
            check("POST", self.PATH, campaign_body(dailyBudget=budget("10.00", "EUR")))
        self.assertIn("EUR", caught.exception.message)
        with self.assertRaises(Refused):
            check("POST", self.PATH, campaign_body(dailyBudget={"amount": "10.00"}))
        config = guards.for_platform({"project": {"currency": "USD", "currencies": {"linkedin": "EUR"}},
                                      "guardrails": {"max_daily_budget": {"linkedin": 30}}}, "linkedin")
        self.assertEqual(check("POST", self.PATH, campaign_body(dailyBudget=budget("30.00", "EUR")), config)["daily_budget"], 30.0)
        with self.assertRaises(Refused):
            check("POST", self.PATH, campaign_body(dailyBudget=budget("31.00", "EUR")), config)

    def test_a_ceiling_per_platform_without_linkedin_refuses_every_budget(self):
        config = guards.for_platform({"project": {"currency": "USD"}, "guardrails": {"max_daily_budget": {"meta": 50}}}, "linkedin")
        with self.assertRaises(Refused) as caught:
            check("POST", self.PATH, campaign_body(), config)
        self.assertIn("linkedin", caught.exception.message)

    def test_a_lifetime_budget_needs_a_ceiling(self):
        body = campaign_body(totalBudget=budget("300.00"))
        del body["dailyBudget"]
        with self.assertRaises(Refused) as caught:
            check("POST", self.PATH, body)
        self.assertIn("lifetime", caught.exception.message)
        config = guards.for_platform({"project": {"currency": "USD"}, "guardrails": {"max_daily_budget": 50, "max_total_budget": 500}},
                                     "linkedin")
        self.assertEqual(check("POST", self.PATH, body, config)["total_budget"], 300.0)
        with self.assertRaises(Refused):
            check("POST", self.PATH, campaign_body(totalBudget=budget("501.00")), config)
        with self.assertRaises(Refused):
            check("POST", "adAccounts/{account}/adCampaignGroups", group_body(totalBudget=budget("300.00")))
        self.assertEqual(check("POST", "adAccounts/{account}/adCampaignGroups", group_body(totalBudget=budget("300.00")),
                               config)["total_budget"], 300.0)

    def test_an_update_is_read_the_same_way(self):
        patch = {"patch": {"$set": {"dailyBudget": budget("90.00")}}}
        with self.assertRaises(Refused):
            check("PARTIAL_UPDATE", "adAccounts/{account}/adCampaigns/601", patch)
        with self.assertRaises(Refused):
            check("PARTIAL_UPDATE", "adAccounts/{account}/adCampaigns/601", {"patch": {"$set": {"dailyBudget.amount": "5.00"}}})
        patch["patch"]["$set"]["dailyBudget"] = budget("9.00")
        self.assertEqual(check("PARTIAL_UPDATE", "adAccounts/{account}/adCampaigns/601", patch)["daily_budget"], 9.0)


class PlanRoutes(unittest.TestCase):
    def test_a_plan_creates_groups_campaigns_posts_and_creatives(self):
        for path, body in (("adAccounts/{account}/adCampaignGroups", group_body()),
                           ("adAccounts/555666777/adCampaigns", campaign_body()),
                           ("adAccounts/{account}/creatives", creative_body()), ("posts", post_body()),
                           ("images?action=initializeUpload", {"initializeUploadRequest": {"owner": "urn:li:organization:" + ORG}})):
            check("POST", path, body, plan=True)
            self.assertTrue(path.split("?")[0] in "".join(guards.LINKEDIN_PLAN_ROUTES) or "{account}" in path
                            or "555666777" in path)

    def test_everything_else_is_a_single_command(self):
        for path in ("adAccounts/{account}/adTargetingTemplates", "adAccounts", "adAccountUsers", "conversions",
                     "adAccounts/{account}/adCampaigns/601", "images", "adAccounts/{account}"):
            with self.assertRaises(Refused, msg=path) as caught:
                check("POST", path, {"test": True}, plan=True)
            self.assertIn("only creates", caught.exception.message)
        self.assertEqual(check("POST", "adAccounts/{account}/adTargetingTemplates", {"name": "Example"})["creates"], None)

    def test_another_ad_account_is_refused(self):
        with self.assertRaises(Refused) as caught:
            check("POST", "adAccounts/999000111/adCampaigns", campaign_body())
        self.assertIn("another", caught.exception.message)
        with self.assertRaises(Refused):
            check("POST", "adAccounts/{account}/adCampaigns", campaign_body(account="urn:li:sponsoredAccount:999000111"))
        with self.assertRaises(Refused):
            check("POST", "posts", post_body(adContext={"dscAdAccount": "urn:li:sponsoredAccount:999000111", "dscStatus": "ACTIVE"}))
        with self.assertRaises(Refused):
            check("PARTIAL_UPDATE", "adAccounts/999000111/adCampaigns/601", {"patch": {"$set": {"status": "PAUSED"}}})
        with self.assertRaises(Refused):
            check("DELETE", "adAccounts/999000111/adCampaigns/601", None)
        # without a configured account any digits pass; {account} always does
        check("POST", "adAccounts/999000111/adCampaigns", campaign_body(account="urn:li:sponsoredAccount:999000111"), account=None)
        check("POST", "adAccounts/{account}/adCampaigns", campaign_body(account="urn:li:sponsoredAccount:{account}"))


# ── the client ───────────────────────────────────────────────────────────

def ok_account(**over):
    info = {"id": int(ACCOUNT), "name": "Example Ad Account", "currency": "USD", "status": "ACTIVE", "type": "BUSINESS",
            "servingStatuses": ["RUNNABLE"], "test": False}
    info.update(over)
    return info


class Fake:
    """A small LinkedIn: objects with statuses, ids in the response headers, empty bodies on writes."""

    def __init__(self, **world):
        self.world = {"account": ok_account(), "analytics": [], "created": {}, "status": {}, "review": {}, "serving": {},
                      "fail": {}}
        self.world.update(world)
        self.gone = []
        self.http = helpers.FakeHttp(self)

    def __call__(self, method, url, kwargs):
        if "oauth/v2/accessToken" in url:
            return self.world.get("token", {"access_token": "new-token-example", "expires_in": 5184000})
        if "example.com/upload" in url:
            return helpers.Reply(b"", 201)
        route = url.split("/rest/", 1)[1]
        path, _, query = route.partition("?")
        for needle, error in self.world["fail"].items():
            if needle in (method + " " + path):
                return error
        parts = path.split("/")
        sent = kwargs.get("headers", {})
        if method == "GET":
            return self.read(parts, query)
        if method == "DELETE":
            self.gone.append(parts[-1])
            return helpers.Reply(b"", 204)
        if sent.get("X-RestLi-Method") == "PARTIAL_UPDATE":
            fields = kwargs["json_body"]["patch"]["$set"]
            short = urllib.parse.unquote(parts[-1]).rsplit(":", 1)[-1]
            self.world["status"][short] = fields.get("status") or fields.get("intendedStatus") or self.world["status"].get(short)
            return helpers.Reply(b"", 204)
        if route == "images?action=initializeUpload":
            return {"value": {"uploadUrl": "https://example.com/upload/abc", "image": "urn:li:image:C4E00", "uploadUrlExpiresAt": 1}}
        if route == "adAccounts":
            return helpers.Reply(b"", 201, {"x-restli-id": "123123123"})
        made = {"adCampaignGroups": GROUP, "adCampaigns": CAMPAIGN, "creatives": CREATIVE, "posts": POST}[parts[-1]]
        self.world["status"].setdefault(made.rsplit(":", 1)[-1], "DRAFT")
        return helpers.Reply(b"", 201, {"X-RestLi-Id": made})

    def read(self, parts, query):
        if parts == ["adAccounts", ACCOUNT]:
            return self.world["account"]
        if parts[0] == "adAnalytics":
            return {"paging": {"start": 0, "count": 10, "links": []}, "elements": self.world["analytics"]}
        if len(parts) == 4 and parts[0] == "adAccounts":
            kind, ident = parts[2], urllib.parse.unquote(parts[3])
            short = ident.rsplit(":", 1)[-1]
            status = self.world["status"].get(short, "DRAFT")
            if kind == "creatives":
                row = {"id": ident, "intendedStatus": status, "isServing": status == "ACTIVE", "name": "Example creative"}
                row.update(self.world["review"].get(short, {}))
                return row
            row = {"id": int(short), "name": "Example " + kind, "status": status,
                   "servingStatuses": self.world["serving"].get(short, ["RUNNABLE"] if status == "ACTIVE" else ["STOPPED"]),
                   "runSchedule": {"start": int((time.time() - 30 * 3600) * 1000)}, "dailyBudget": budget("20.00")}
            row.update(self.world["review"].get(short, {}))
            return row
        raise AssertionError("unexpected read %s" % "/".join(parts))


def call_of(http, fragment, method=None):
    found = [c for c in http.calls if fragment in c[1] and (method is None or c[0] == method)]
    assert found, (fragment, [(c[0], c[1]) for c in http.calls])
    return found[0]


class Requests(unittest.TestCase):
    def test_a_read_carries_the_version_and_the_protocol_headers(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            info = linkedin.get(ws.ctx, "adAccounts/{account}")
            self.assertEqual(info["name"], "Example Ad Account")
            method, url, kwargs = fake.http.calls[0]
            self.assertEqual((method, url), ("GET", BASE + "adAccounts/" + ACCOUNT))
            self.assertEqual(kwargs["headers"], {"Authorization": "Bearer linkedin-token-example", "LinkedIn-Version": "202611",
                                                 "X-Restli-Protocol-Version": "2.0.0"})
            ws.ctx.config["api"]["linkedin"] = "202701"
            linkedin.get(ws.ctx, "adAccounts/{account}")
            self.assertEqual(fake.http.calls[1][2]["headers"]["LinkedIn-Version"], "202701")
        self.assertEqual(DEFAULT_CONFIG["api"]["linkedin"], "202611")

    def test_placeholders_become_the_ids_of_the_env_file(self):
        with helpers.Workspace() as ws:
            self.assertEqual(linkedin.account_urn(ws.ctx), "urn:li:sponsoredAccount:" + ACCOUNT)
            self.assertEqual(linkedin.organization_urn(ws.ctx), "urn:li:organization:" + ORG)
            self.assertEqual(linkedin.expand_all(ws.ctx, {"a": ["{account}", "{account_urn}"], "b": {"c": "{organization_urn}x"}, "d": 3}),
                             {"a": [ACCOUNT, "urn:li:sponsoredAccount:" + ACCOUNT], "b": {"c": "urn:li:organization:%sx" % ORG}, "d": 3})
            ws.ctx.env["LINKEDIN_AD_ACCOUNT_ID"] = "urn:li:sponsoredAccount:123123123"
            self.assertEqual(linkedin.account(ws.ctx), "123123123")
            del ws.ctx.env["LINKEDIN_ORGANIZATION_ID"]
            with self.assertRaises(MissingKey):
                linkedin.organization_urn(ws.ctx)

    def test_a_query_keeps_its_delimiters_and_encodes_the_rest(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with mock.patch.object(Fake, "read", lambda self, parts, query: {"q": query}):
                out = linkedin.get(ws.ctx, "adTargetingEntities", {
                    "q": "typeahead", "facet": "urn:li:adTargetingFacet:locations", "query": "New York & Co",
                    "locale": "(language:en,country:US)", "campaigns": "List(urn%3Ali%3AsponsoredCampaign%3A601)"})
        self.assertEqual(out["q"], "q=typeahead&facet=urn:li:adTargetingFacet:locations&query=New%20York%20%26%20Co"
                                   "&locale=(language:en,country:US)&campaigns=List(urn%3Ali%3AsponsoredCampaign%3A601)")

    def test_a_read_with_a_query_in_the_path_is_refused(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            with self.assertRaises(Refused):
                linkedin.get(ws.ctx, "adAccounts?q=search")

    def test_an_error_names_the_code_the_input_and_the_next_step(self):
        payload = {"status": 400, "serviceErrorCode": 100, "code": "INVALID_VALUE", "message": "Invalid request body",
                   "errorDetails": {"inputErrors": [{"description": "dailyBudget below the minimum",
                                                     "input": {"inputPath": {"fieldPath": "/dailyBudget/amount"}}}]}}
        fake = Fake(fail={"GET adAccounts": helpers.http_error(400, payload)})
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(AdsError) as caught:
                linkedin.get(ws.ctx, "adAccounts/{account}")
        message = caught.exception.message
        for word in ("400", "INVALID_VALUE", "Invalid request body", "dailyBudget below the minimum", "/dailyBudget/amount"):
            self.assertIn(word, message)
        self.assertEqual(caught.exception.http_status, 400)
        self.assertFalse(getattr(caught.exception, "uncertain", False))

    def test_a_rejected_token_says_to_log_in_again(self):
        fake = Fake(fail={"GET": helpers.http_error(401, {"status": 401, "code": "REVOKED_ACCESS_TOKEN", "message": "The token has been revoked"})})
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(AdsError) as caught:
                linkedin.get(ws.ctx, "adAccounts/{account}")
        self.assertIn("linkedin login", caught.exception.hint)
        self.assertNotIn("linkedin-token-example", caught.exception.message + caught.exception.hint)

    def test_an_error_that_is_not_linkedin_json_passes_through(self):
        fake = Fake(fail={"GET": helpers.http_error(502, {"x": 1})})
        fake.world["fail"]["GET"].body = "<html>bad gateway</html>"
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(AdsError) as caught:
                linkedin.get(ws.ctx, "adAccounts/{account}")
        self.assertIn("502", caught.exception.message)

    def test_a_server_error_on_a_write_may_have_landed(self):
        fake = Fake(fail={"POST": helpers.http_error(503, {"status": 503, "message": "Service unavailable"})})
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(AdsError) as caught:
                linkedin.post(ws.ctx, "adAccounts/{account}/adCampaignGroups", group_body(), yes=True)
        self.assertTrue(caught.exception.uncertain)


class Writes(unittest.TestCase):
    PATH = "adAccounts/{account}/adCampaigns"

    def test_a_create_is_shown_until_yes(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            out = linkedin.post(ws.ctx, self.PATH, campaign_body(account="{account_urn}"))
        self.assertEqual(fake.http.calls, [])
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["would_send"]["path"], "adAccounts/%s/adCampaigns" % ACCOUNT)
        self.assertEqual(out["would_send"]["body"]["account"], "urn:li:sponsoredAccount:" + ACCOUNT)
        self.assertEqual(out["summary"]["creates"], "campaign")
        self.assertIn("no validate", out["note"])

    def test_a_create_with_yes_sends_json_and_returns_the_id_from_the_header(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            out = linkedin.post(ws.ctx, self.PATH, campaign_body(), yes=True)
        method, url, kwargs = fake.http.calls[0]
        self.assertEqual((method, url), ("POST", BASE + "adAccounts/%s/adCampaigns" % ACCOUNT))
        self.assertEqual(kwargs["json_body"]["name"], "Example campaign")
        self.assertNotIn("X-RestLi-Method", kwargs["headers"])
        self.assertEqual((out["id"], out["data"]), (CAMPAIGN, {}))

    def test_both_id_headers_are_read(self):
        for name in ("x-restli-id", "X-RestLi-Id", "x-linkedin-id", "X-LinkedIn-Id"):
            self.assertEqual(linkedin.created_id({name: "42"}), "42")
        self.assertIsNone(linkedin.created_id({}))

    def test_a_create_refused_by_the_guards_sends_nothing(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(Refused):
                linkedin.post(ws.ctx, self.PATH, campaign_body(status="ACTIVE"), yes=True, activate=True)
            with self.assertRaises(Refused):
                linkedin.post(ws.ctx, "adAccounts/999000111/adCampaigns", campaign_body(), yes=True)
            with self.assertRaises(Refused):
                linkedin.post(ws.ctx, self.PATH, campaign_body(account="urn:li:sponsoredAccount:999000111"), yes=True)
        self.assertEqual(fake.http.calls, [])

    def test_a_partial_update_is_a_post_with_the_method_header(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            body = {"patch": {"$set": {"status": "PAUSED"}}}
            dry = linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body)
            self.assertTrue(dry["dry_run"] and not fake.http.calls)
            out = linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body, yes=True)
        method, url, kwargs = fake.http.calls[0]
        self.assertEqual((method, url), ("POST", BASE + "adAccounts/%s/adCampaigns/601" % ACCOUNT))
        self.assertEqual(kwargs["headers"]["X-RestLi-Method"], "PARTIAL_UPDATE")
        self.assertEqual(kwargs["json_body"], body)
        self.assertEqual(out["data"], {})

    def test_activating_needs_the_flag_and_a_preview_says_so(self):
        fake = Fake()
        body = {"patch": {"$set": {"status": "ACTIVE"}}}
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            with self.assertRaises(Refused):
                linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body, yes=True)
            preview = linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body, preview=True)
            self.assertIn("--activate", preview["note"])
            with self.assertRaises(Refused):
                linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body, yes=True, preview=True)
            linkedin.patch(ws.ctx, "adAccounts/{account}/adCampaigns/601", body, yes=True, activate=True)
        self.assertEqual(len(fake.http.calls), 1)

    def test_a_delete_is_shown_until_yes(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            dry = linkedin.delete(ws.ctx, "adAccounts/{account}/adCampaigns/601")
            self.assertTrue(dry["dry_run"] and not fake.http.calls)
            linkedin.delete(ws.ctx, "adAccounts/{account}/adCampaigns/601", yes=True)
            with self.assertRaises(Refused):
                linkedin.delete(ws.ctx, "adAccounts/{account}", yes=True)
        self.assertEqual([(c[0], c[1]) for c in fake.http.calls], [("DELETE", BASE + "adAccounts/%s/adCampaigns/601" % ACCOUNT)])

    def test_a_test_account_is_created_for_the_organization(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            dry = linkedin.create_test_account(ws.ctx, "Example test", "EUR")
            self.assertTrue(dry["dry_run"] and not fake.http.calls)
            out = linkedin.create_test_account(ws.ctx, "Example test", "EUR", yes=True)
            del ws.ctx.env["LINKEDIN_ORGANIZATION_ID"]
            with self.assertRaises(MissingKey):
                linkedin.create_test_account(ws.ctx, None, None)
        sent = fake.http.calls[0][2]["json_body"]
        self.assertEqual(sent, {"name": "Example test", "currency": "EUR", "type": "BUSINESS", "test": True,
                                "reference": "urn:li:organization:" + ORG})
        self.assertEqual(out["id"], "123123123")
        self.assertIn("LINKEDIN_AD_ACCOUNT_ID", out["note"])


class Uploads(unittest.TestCase):
    def image(self, ws):
        file = ws.project / "hero.png"
        file.write_bytes(b"\x89PNG fake image")
        return str(file)

    def test_an_image_goes_through_the_upload_url(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = self.image(ws)
            dry = linkedin.upload_image(ws.ctx, path)
            self.assertEqual((dry["dry_run"], dry["bytes"], fake.http.calls), (True, 15, []))
            out = linkedin.upload_image(ws.ctx, path, yes=True)
        self.assertEqual(out, {"image": "urn:li:image:C4E00", "bytes": 15})
        start, put = fake.http.calls
        self.assertEqual((start[0], start[1]), ("POST", BASE + "images?action=initializeUpload"))
        self.assertEqual(start[2]["json_body"], {"initializeUploadRequest": {"owner": "urn:li:organization:" + ORG}})
        self.assertEqual((put[0], put[1], put[2]["data"]), ("PUT", "https://example.com/upload/abc", b"\x89PNG fake image"))
        self.assertEqual(put[2]["headers"]["Authorization"], "Bearer linkedin-token-example")

    def test_an_image_needs_an_organization_and_a_file(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            with self.assertRaises(Refused):
                linkedin.upload_image(ws.ctx, str(ws.project / "missing.png"))
            del ws.ctx.env["LINKEDIN_ORGANIZATION_ID"]
            with self.assertRaises(MissingKey):
                linkedin.upload_image(ws.ctx, self.image(ws), yes=True)


class Reports(unittest.TestCase):
    ROWS = [{"pivotValues": ["urn:li:sponsoredCampaign:601"], "impressions": 1200, "clicks": 31,
             "costInLocalCurrency": "42.17", "dateRange": {"start": {"year": 2026, "month": 11, "day": 1},
                                                           "end": {"year": 2026, "month": 11, "day": 28}}}]

    def test_the_analytics_finder_is_asked_in_restli_syntax(self):
        fake = Fake(analytics=self.ROWS)
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            rows = linkedin.report(ws.ctx, "2026-11-01", "2026-11-28", "CAMPAIGN", "impressions,clicks,costInLocalCurrency")
        url = fake.http.calls[0][1]
        for fragment in ("adAnalytics?q=analytics", "pivot=CAMPAIGN", "timeGranularity=ALL",
                         "dateRange=(start:(year:2026,month:11,day:1),end:(year:2026,month:11,day:28))",
                         "accounts=List(urn%3Ali%3AsponsoredAccount%3A" + ACCOUNT + ")",
                         "fields=impressions,clicks,costInLocalCurrency,pivotValues,dateRange"):
            self.assertIn(fragment, url)
        self.assertEqual(rows, [{"pivot": "urn:li:sponsoredCampaign:601", "id": "601", "start": "2026-11-01", "end": "2026-11-28",
                                 "impressions": 1200, "clicks": 31, "costInLocalCurrency": "42.17"}])

    def test_the_arguments_are_checked_before_anything_is_sent(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            for args in (("2026-13-01", "2026-11-28", "CAMPAIGN"), ("2026-11-01", "11/28/2026", "CAMPAIGN"),
                         ("2026-11-28", "2026-11-01", "CAMPAIGN"), ("2026-11-01", "2026-11-28", "campaign"),
                         ("2026-11-01", "2026-11-28", "CAMPAIGN&x=1")):
                with self.assertRaises(Refused, msg=args):
                    linkedin.report(ws.ctx, *args)
            with self.assertRaises(Refused):
                linkedin.report(ws.ctx, "2026-11-01", "2026-11-28", "CAMPAIGN", "impressions,clicks&x=1")
            with self.assertRaises(Refused):
                linkedin.report(ws.ctx, "2026-11-01", "2026-11-28", "CAMPAIGN", None, "DAILYISH")
        self.assertEqual(fake.http.calls, [])

    def test_the_campaign_id_and_the_dates_are_always_asked_for(self):
        """Without pivotValues the rows came back without an id, and launch diagnose read 974 impressions as 0 (2026-12-01)."""
        fake = Fake(analytics=self.ROWS)
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            linkedin.report(ws.ctx, "2026-11-01", "2026-11-28", "CAMPAIGN", "impressions,pivotValues")
            linkedin.report(ws.ctx, "2026-11-01", "2026-11-28")
        self.assertIn("fields=impressions,pivotValues,dateRange", fake.http.calls[0][1])
        self.assertTrue(fake.http.calls[1][1].endswith(",pivotValues,dateRange"))

    def test_a_row_without_a_pivot_keeps_its_numbers(self):
        fake = Fake(analytics=[{"impressions": 5, "dateRange": {"start": {"year": 2026, "month": 11, "day": 1}}}])
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            rows = linkedin.report(ws.ctx, "2026-11-01", "2026-11-28", "ACCOUNT", None, "DAILY")
        self.assertEqual(rows[0]["impressions"], 5)
        self.assertIn("timeGranularity=DAILY", fake.http.calls[0][1])


# ── sign-in ──────────────────────────────────────────────────────────────

class SignIn(unittest.TestCase):
    def test_the_consent_link_asks_for_the_four_scopes(self):
        with helpers.Workspace() as ws:
            link = linkedin.login_url(ws.ctx)
        parts = urllib.parse.urlsplit(link)
        self.assertEqual("%s://%s%s" % (parts.scheme, parts.netloc, parts.path), "https://www.linkedin.com/oauth/v2/authorization")
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["client_id"], ["linkedin-client-example"])
        self.assertEqual(query["redirect_uri"], ["https://example.com/"])
        self.assertEqual(query["scope"], ["rw_ads r_ads r_ads_reporting w_organization_social"])
        self.assertTrue(query["state"][0])

    def test_the_redirect_address_comes_from_the_env_file(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["LINKEDIN_REDIRECT_URI"] = "https://shop.example.com/callback"
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(linkedin.login_url(ws.ctx)).query)
        self.assertEqual(query["redirect_uri"], ["https://shop.example.com/callback"])

    def exchange(self, ws, address, token=None, fake=None):
        fake = fake or Fake(token=token or {"access_token": "new-token-example", "expires_in": 5184000,
                                            "refresh_token": "new-refresh-example", "refresh_token_expires_in": 31536000,
                                            "scope": "r_ads,rw_ads"})
        with mock.patch.object(linkedin, "request", fake.http), mock.patch.object(linkedin, "today", lambda: TODAY):
            return linkedin.login_exchange(ws.ctx, address), fake

    def state(self, ws):
        return urllib.parse.parse_qs(urllib.parse.urlsplit(linkedin.login_url(ws.ctx)).query)["state"][0]

    def test_the_pasted_address_is_traded_for_the_tokens_and_the_expiry_date(self):
        with helpers.Workspace() as ws:
            out, fake = self.exchange(ws, "https://example.com/?code=AQCODE&state=" + self.state(ws))
            sent = fake.http.calls[0]
            self.assertEqual((sent[0], sent[1]), ("POST", "https://www.linkedin.com/oauth/v2/accessToken"))
            self.assertEqual(sent[2]["data"], {"grant_type": "authorization_code", "code": "AQCODE",
                                               "client_id": "linkedin-client-example", "client_secret": "linkedin-secret-example",
                                               "redirect_uri": "https://example.com/"})
            self.assertEqual(ws.ctx.env["LINKEDIN_ACCESS_TOKEN"], "new-token-example")
            self.assertEqual(ws.ctx.env["LINKEDIN_REFRESH_TOKEN"], "new-refresh-example")
            self.assertEqual(ws.ctx.env["LINKEDIN_TOKEN_EXPIRES"], "2027-01-28")
            text = (ws.project / "ads" / ".env").read_text()
            self.assertIn("LINKEDIN_ACCESS_TOKEN=new-token-example", text)
            self.assertIn("LINKEDIN_TOKEN_EXPIRES=2027-01-28", text)
            self.assertIn("LINKEDIN_AD_ACCOUNT_ID=" + ACCOUNT, text)
            self.assertEqual(out["expires"], "2027-01-28")
            self.assertTrue(out["refresh_token"])
            self.assertNotIn("new-token-example", json.dumps(out))

    def test_without_a_refresh_token_the_date_to_log_in_again_is_named(self):
        with helpers.Workspace() as ws:
            ws.ctx.env["LINKEDIN_REFRESH_TOKEN"] = "old-refresh-example"
            out, _ = self.exchange(ws, "AQCODE", token={"access_token": "new-token-example", "expires_in": 5184000})
            self.assertFalse(out["refresh_token"])
            self.assertIn("2027-01-28", out["note"])
            self.assertIn("linkedin login", out["note"])
            self.assertNotIn("LINKEDIN_REFRESH_TOKEN", ws.ctx.env)
            self.assertNotIn("old-refresh-example", (ws.project / "ads" / ".env").read_text())

    def test_a_wrong_state_a_refusal_and_a_rejected_code_stop_with_a_next_step(self):
        with helpers.Workspace() as ws:
            with self.assertRaises(Refused):
                self.exchange(ws, "https://example.com/?code=AQCODE&state=forged")
            with self.assertRaises(AdsError) as denied:
                self.exchange(ws, "https://example.com/?error=user_cancelled_authorize&error_description=The+user+cancelled")
            self.assertIn("linkedin login", denied.exception.hint)
            with self.assertRaises(Refused):
                self.exchange(ws, "https://example.com/")
            fake = Fake(fail={"": helpers.http_error(400, {"error": "invalid_request", "error_description": "authorization code expired"})})
            fake.world["fail"] = {}
            fake.__class__ = type("Rejecting", (Fake,), {"__call__": lambda self, m, u, k: helpers.http_error(400, {
                "error": "invalid_request", "error_description": "authorization code expired"})})
            fake.http = helpers.FakeHttp(fake)
            with self.assertRaises(AdsError) as expired:
                self.exchange(ws, "AQCODE", fake=fake)
            self.assertIn("authorization code expired", expired.exception.message)
            self.assertIn("fresh", expired.exception.hint)
            self.assertNotIn("new-token-example", (ws.project / "ads" / ".env").read_text())


class Refresh(unittest.TestCase):
    def run_call(self, ws, fake, **env):
        ws.ctx.env.update(env)
        with mock.patch.object(linkedin, "request", fake.http), mock.patch.object(linkedin, "today", lambda: TODAY):
            return linkedin.get(ws.ctx, "adAccounts/{account}")

    def test_a_token_that_is_still_valid_is_used_as_it_is(self):
        fake = Fake()
        with helpers.Workspace() as ws:
            self.run_call(ws, fake, LINKEDIN_TOKEN_EXPIRES="2026-12-30", LINKEDIN_REFRESH_TOKEN="refresh-example")
        self.assertEqual(len(fake.http.calls), 1)
        self.assertEqual(fake.http.calls[0][2]["headers"]["Authorization"], "Bearer linkedin-token-example")

    def test_an_expired_token_is_refreshed_and_the_new_one_is_stored(self):
        fake = Fake(token={"access_token": "fresh-token-example", "expires_in": 5184000, "refresh_token": "fresh-refresh-example"})
        with helpers.Workspace() as ws:
            self.run_call(ws, fake, LINKEDIN_TOKEN_EXPIRES="2026-11-29", LINKEDIN_REFRESH_TOKEN="refresh-example")
            refresh, read = fake.http.calls
            self.assertEqual(refresh[2]["data"], {"grant_type": "refresh_token", "refresh_token": "refresh-example",
                                                  "client_id": "linkedin-client-example", "client_secret": "linkedin-secret-example"})
            self.assertEqual(read[2]["headers"]["Authorization"], "Bearer fresh-token-example")
            text = (ws.project / "ads" / ".env").read_text()
            self.assertIn("LINKEDIN_ACCESS_TOKEN=fresh-token-example", text)
            self.assertIn("LINKEDIN_REFRESH_TOKEN=fresh-refresh-example", text)
            self.assertIn("LINKEDIN_TOKEN_EXPIRES=2027-01-28", text)

    def test_an_expired_token_without_a_refresh_token_says_to_log_in_again(self):
        fake = Fake()
        with helpers.Workspace() as ws:
            with self.assertRaises(AdsError) as caught:
                self.run_call(ws, fake, LINKEDIN_TOKEN_EXPIRES="2026-11-01")
        self.assertIn("2026-11-01", caught.exception.message)
        self.assertIn("python3 ads/tools/ads.py linkedin login", caught.exception.hint)
        self.assertEqual(fake.http.calls, [])

    def test_a_refusal_to_refresh_says_to_log_in_again(self):
        fake = Fake(fail={"": None})
        fake.world["fail"] = {}
        fake.__class__ = type("Rejecting", (Fake,), {"__call__": lambda self, m, u, k: helpers.http_error(400, {
            "error": "invalid_grant", "error_description": "The refresh token is invalid or expired"})})
        fake.http = helpers.FakeHttp(fake)
        with helpers.Workspace() as ws:
            with self.assertRaises(AdsError) as caught:
                self.run_call(ws, fake, LINKEDIN_TOKEN_EXPIRES="2026-11-01", LINKEDIN_REFRESH_TOKEN="refresh-example")
        self.assertIn("linkedin login", caught.exception.hint)
        self.assertIn("invalid or expired", caught.exception.message)

    def test_the_check_names_the_day_the_token_runs_out(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http), mock.patch.object(linkedin, "today", lambda: TODAY):
            quiet = linkedin.check(ws.ctx)
            ws.ctx.env["LINKEDIN_TOKEN_EXPIRES"] = "2026-12-03"
            soon = linkedin.check(ws.ctx)
            ws.ctx.env["LINKEDIN_REFRESH_TOKEN"] = "refresh-example"
            with_refresh = linkedin.check(ws.ctx)
        self.assertIn("Example Ad Account", quiet)
        self.assertNotIn("expires", quiet)
        self.assertIn("2026-12-03", soon)
        self.assertIn("linkedin login", soon)
        self.assertNotIn("linkedin login", with_refresh)


class Account(unittest.TestCase):
    def test_the_account_line_names_name_currency_and_state(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            info = linkedin.account_info(ws.ctx)
        self.assertEqual(info["currency"], "USD")
        for word in ("Example Ad Account", "USD", "ACTIVE", "RUNNABLE"):
            self.assertIn(word, info["note"])

    def test_a_test_account_says_so(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake(account=ok_account(test=True)).http):
            self.assertIn("test account", linkedin.account_info(ws.ctx)["note"])


class Status(unittest.TestCase):
    def test_a_group_a_campaign_and_a_creative_are_switched_through_a_patch(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            linkedin.set_status(ws.ctx, "campaignGroup", GROUP, "ACTIVE", yes=True)
            linkedin.set_status(ws.ctx, "campaign", CAMPAIGN, "ACTIVE", yes=True)
            linkedin.set_status(ws.ctx, "creative", CREATIVE, "ACTIVE", yes=True)
            with self.assertRaises(Refused):
                linkedin.set_status(ws.ctx, "post", POST, "ACTIVE", yes=True)
        sent = [(c[1][len(BASE):], c[2]["json_body"]["patch"]["$set"]) for c in fake.http.calls]
        self.assertEqual(sent, [("adAccounts/%s/adCampaignGroups/501" % ACCOUNT, {"status": "ACTIVE"}),
                                ("adAccounts/%s/adCampaigns/601" % ACCOUNT, {"status": "ACTIVE"}),
                                ("adAccounts/%s/creatives/%s" % (ACCOUNT, CREATIVE_PATH), {"intendedStatus": "ACTIVE"})])

    def test_a_draft_is_not_paused_it_does_not_serve_already(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            out = linkedin.set_status(ws.ctx, "campaign", CAMPAIGN, "PAUSED", yes=True)
            self.assertIn("DRAFT", out["skipped"])
            self.assertEqual([c[0] for c in fake.http.calls], ["GET"])
            fake.world["status"][CAMPAIGN] = "ACTIVE"
            linkedin.set_status(ws.ctx, "campaign", CAMPAIGN, "PAUSED", yes=True)
        self.assertEqual(fake.http.calls[-1][2]["json_body"], {"patch": {"$set": {"status": "PAUSED"}}})

    def test_a_removal_deletes_a_draft_and_archives_anything_else(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            linkedin.remove(ws.ctx, "campaign", CAMPAIGN, yes=True)
            fake.world["status"]["701"] = "ACTIVE"
            linkedin.remove(ws.ctx, "creative", CREATIVE, yes=True)
            dry = linkedin.remove(ws.ctx, "campaignGroup", GROUP)
        self.assertEqual(fake.gone, ["601"])
        self.assertEqual(fake.http.calls[-2][2]["json_body"]["patch"]["$set"], {"intendedStatus": "ARCHIVED"})
        self.assertTrue(dry["dry_run"] and "DELETE" in dry["would"])
        self.assertEqual(fake.gone, ["601"])


# ── launch ───────────────────────────────────────────────────────────────

def li_plan(ws, **over):
    image = ws.project / "ads" / "creatives" / "hero.png"
    image.write_bytes(b"\x89PNG fake")
    plan = {
        "name": "li-b2b", "platform": "linkedin", "objective": "Traffic from decision makers",
        "budget": {"daily": 20, "currency": "USD"}, "landing_url": "https://example.com/",
        "steps": [
            {"id": "image", "do": "linkedin.upload_image", "with": {"file": str(image)}},
            {"id": "group", "do": "linkedin.post", "with": {"path": "adAccounts/{account}/adCampaignGroups", "body": {
                "account": "{account_urn}", "name": "Example group", "status": "DRAFT", "runSchedule": {"start": 1796000000000}}}},
            {"id": "campaign", "do": "linkedin.post", "with": {"path": "adAccounts/{account}/adCampaigns", "body": campaign_body(
                account="{account_urn}", campaignGroup="urn:li:sponsoredCampaignGroup:{{group.id}}")}},
            {"id": "post", "do": "linkedin.post", "with": {"path": "posts", "body": post_body(
                author="{organization_urn}", adContext={"dscAdAccount": "{account_urn}", "dscStatus": "ACTIVE"},
                content={"media": {"id": "{{image.image}}"}})}},
            {"id": "creative", "do": "linkedin.post", "with": {"path": "adAccounts/{account}/creatives", "body": {
                "campaign": "urn:li:sponsoredCampaign:{{campaign.id}}", "content": {"reference": "{{post.id}}"},
                "intendedStatus": "DRAFT"}}},
        ],
    }
    plan.update(over)
    return plan


def planned(ws, path):
    text, problems = launch.plan(ws.ctx, path)
    assert problems == [], problems
    return text


def patches(http):
    return [(c[1].rsplit("/", 1)[-1], c[2]["json_body"]["patch"]["$set"]) for c in http.calls
            if c[0] == "POST" and c[2].get("headers", {}).get("X-RestLi-Method") == "PARTIAL_UPDATE"]


class Launch(unittest.TestCase):
    def test_the_dry_run_prints_the_blocks_and_sends_no_write(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            text = planned(ws, path)
        for block in ("TARGET", "PRECHECK", "CHANGE", "BACKUP", "IMPACT", "VALIDATE", "ROLLBACK", "APPLY"):
            self.assertIn(block, text)
        self.assertIn("LinkedIn ad account " + ACCOUNT, text)
        self.assertIn("account reachable: ad account Example Ad Account", text)
        self.assertIn("up to 20 USD per day", text)
        self.assertIn("no validate", text)
        self.assertEqual([c[0] for c in fake.http.calls], ["GET"])
        self.assertNotIn("linkedin-token-example", text)

    def test_the_dry_run_reports_what_the_guards_refuse(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            plan = li_plan(ws)
            plan["steps"][1]["with"]["body"]["status"] = "ACTIVE"
            plan["steps"][2]["with"]["body"]["dailyBudget"] = budget("80.00")
            plan["steps"][3]["with"]["body"]["distribution"] = {"feedDistribution": "MAIN_FEED"}
            plan["steps"][4]["with"]["body"]["intendedStatus"] = "ACTIVE"
            text, problems = launch.plan(ws.ctx, ws.write_plan(plan))
        joined = " | ".join(problems)
        self.assertIn("created with status 'ACTIVE'", joined)
        self.assertIn("ceiling of 50", joined)
        self.assertIn("feed", joined)
        self.assertIn("blocked", text)
        self.assertEqual(len([p for p in problems if "ceiling of 50" in p]), 2)   # the step and the sum of the plan

    def test_the_account_of_the_dry_run_must_bill_in_the_currency_of_the_plan(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake(account=ok_account(currency="EUR")).http):
            text, problems = launch.plan(ws.ctx, ws.write_plan(li_plan(ws)))
        self.assertTrue(any("EUR" in p and "USD" in p for p in problems), problems)

    def test_a_step_of_another_platform_or_account_is_refused(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws)
            plan["steps"][1]["do"] = "tiktok.post"
            with self.assertRaises(Refused):
                launch.load_plan(ws.write_plan(plan))
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            plan = li_plan(ws)
            plan["steps"][1]["with"]["path"] = "adAccounts/999000111/adCampaignGroups"
            text, problems = launch.plan(ws.ctx, ws.write_plan(plan))
        self.assertTrue(any("another" in p for p in problems), problems)

    def test_the_budgets_are_read_in_major_units_in_every_currency(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws)
            self.assertEqual(launch.plan_budgets(ws.ctx, plan), (20.0, 0.0))
            ws.ctx.config["project"]["currency"] = "JPY"
            plan["steps"][2]["with"]["body"]["dailyBudget"] = budget("2000", "JPY")
            self.assertEqual(launch.plan_budgets(ws.ctx, plan), (2000.0, 0.0))

    def test_a_group_budget_caps_the_campaigns_below_it(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws)
            plan["steps"][1]["with"]["body"]["totalBudget"] = budget("300.00")
            plan["steps"][2]["with"]["body"]["totalBudget"] = budget("200.00")
            self.assertEqual(launch.plan_budgets(ws.ctx, plan), (20.0, 300.0))
            plan["steps"][1]["with"]["body"].pop("totalBudget")
            self.assertEqual(launch.plan_budgets(ws.ctx, plan), (20.0, 200.0))
            ws.ctx.config["guardrails"]["max_total_budget"] = 500
            plan["budget"] = {"daily": 20, "total": 200, "currency": "USD"}
            with mock.patch.object(linkedin, "request", Fake().http):
                text, problems = launch.plan(ws.ctx, ws.write_plan(plan))
            self.assertEqual(problems, [])
            self.assertIn("200 USD in total", text)

    def test_a_campaign_no_budget_limits_is_refused(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws)
            body = plan["steps"][2]["with"]["body"]
            del body["dailyBudget"]
            self.assertTrue(any("without a limit" in p for p in launch.uncapped(plan)), launch.uncapped(plan))
            plan["steps"][1]["with"]["body"]["totalBudget"] = budget("300.00")
            self.assertEqual(launch.uncapped(plan), [])
            plan["steps"][4]["with"]["body"]["campaign"] = "urn:li:sponsoredCampaign:999"
            self.assertTrue(any("creative" in p and "does not create" in p for p in launch.uncapped(plan)))

    def test_apply_creates_everything_as_a_draft_and_fills_the_references(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            with self.assertRaises(Refused):
                launch.apply(ws.ctx, path, yes=True)       # no dry run on record
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            kinds = [(e["platform"], e["type"], e["id"]) for e in launch.entities(ws.ctx, "li-b2b")]
            self.assertEqual(kinds, [("linkedin", "image", "urn:li:image:C4E00"), ("linkedin", "campaignGroup", GROUP),
                                     ("linkedin", "campaign", CAMPAIGN), ("linkedin", "post", POST), ("linkedin", "creative", CREATIVE)])
            sent = {c[1][len(BASE):]: c[2]["json_body"] for c in fake.http.calls if c[0] == "POST" and c[2].get("json_body")}
        group = sent["adAccounts/%s/adCampaignGroups" % ACCOUNT]
        self.assertEqual((group["account"], group["status"]), ("urn:li:sponsoredAccount:" + ACCOUNT, "DRAFT"))
        self.assertEqual(sent["adAccounts/%s/adCampaigns" % ACCOUNT]["campaignGroup"], "urn:li:sponsoredCampaignGroup:501")
        self.assertEqual(sent["posts"]["content"], {"media": {"id": "urn:li:image:C4E00"}})
        self.assertEqual(sent["posts"]["author"], "urn:li:organization:" + ORG)
        creative = sent["adAccounts/%s/creatives" % ACCOUNT]
        self.assertEqual((creative["campaign"], creative["content"]["reference"], creative["intendedStatus"]),
                         ("urn:li:sponsoredCampaign:601", POST, "DRAFT"))
        self.assertEqual(patches(fake.http), [])

    def test_the_ledger_holds_no_key(self):
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", Fake().http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            text = launch.ledger_file(ws.ctx).read_text()
        for secret in ("linkedin-token-example", "linkedin-secret-example"):
            self.assertNotIn(secret, text)

    def test_a_second_apply_sends_nothing(self):
        with helpers.Workspace() as ws:
            path = ws.write_plan(li_plan(ws))
            with mock.patch.object(linkedin, "request", Fake().http):
                planned(ws, path)
                launch.apply(ws.ctx, path, yes=True)
            again = Fake()
            with mock.patch.object(linkedin, "request", again.http):
                log = launch.apply(ws.ctx, path, yes=True)
        self.assertEqual(again.http.calls, [])
        self.assertEqual(log.count("skip"), 5)

    def test_a_server_error_marks_the_step_uncertain(self):
        fake = Fake(fail={"POST adAccounts/%s/adCampaigns" % ACCOUNT: helpers.http_error(503, {"status": 503, "message": "Unavailable"})})
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            with self.assertRaises(AdsError) as caught:
                launch.apply(ws.ctx, path, yes=True)
            self.assertIn("may have created", caught.exception.hint)
            entry = [e for e in read_jsonl(launch.ledger_file(ws.ctx)) if e.get("step") == "campaign"][-1]
            self.assertEqual((entry["ok"], entry["uncertain"]), (False, True))

    def test_status_reads_back_the_objects_of_the_plan(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            rows = launch.status(ws.ctx, path)
        by_type = {r["type"]: r for r in rows}
        self.assertEqual(by_type["campaign"]["status"], "DRAFT")
        self.assertEqual(by_type["campaign"]["name"], "Example adCampaigns")
        self.assertEqual(by_type["creative"]["status"], "DRAFT")
        self.assertNotIn("error", json.dumps(rows))
        self.assertNotIn("status", by_type["post"])

    def test_activate_pause_and_remove(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            fake.http.calls.clear()
            self.assertIn("nothing changed", launch.activate(ws.ctx, path))
            self.assertEqual(patches(fake.http), [])
            launch.activate(ws.ctx, path, yes=True)
            self.assertEqual(patches(fake.http), [("501", {"status": "ACTIVE"}), ("601", {"status": "ACTIVE"}),
                                                  (CREATIVE_PATH, {"intendedStatus": "ACTIVE"})])
            fake.http.calls.clear()
            launch.rollback(ws.ctx, path, yes=True)
            self.assertEqual(patches(fake.http), [(CREATIVE_PATH, {"intendedStatus": "PAUSED"}), ("601", {"status": "PAUSED"}),
                                                  ("501", {"status": "PAUSED"})])
            self.assertEqual(len(launch.entities(ws.ctx, "li-b2b")), 5)
            fake.http.calls.clear()
            preview = launch.rollback(ws.ctx, path, remove=True)
            self.assertIn("would archive creative", preview)
            self.assertNotIn("would delete", preview)
            fake.http.calls.clear()
            log = launch.rollback(ws.ctx, path, remove=True, yes=True)
            # the log said "deleted" for objects LinkedIn archived (2026-12-01)
            self.assertIn("archived campaign 601", log)
            self.assertNotIn("deleted", log)
            # switched on once: nothing is a draft any more, so each one is archived, children first
            self.assertEqual(patches(fake.http), [(CREATIVE_PATH, {"intendedStatus": "ARCHIVED"}), ("601", {"status": "ARCHIVED"}),
                                                  ("501", {"status": "ARCHIVED"})])
            self.assertEqual(fake.gone, [])
            self.assertEqual(launch.entities(ws.ctx, "li-b2b"), [])

    def test_removing_a_plan_that_never_ran_deletes_the_drafts(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            fake.http.calls.clear()
            self.assertIn("would delete", launch.rollback(ws.ctx, path, remove=True))
            self.assertEqual([c for c in fake.http.calls if c[0] != "GET"], [])
            self.assertIn("deleted campaign 601", launch.rollback(ws.ctx, path, remove=True, yes=True))
            self.assertEqual([c[1].rsplit("/", 1)[-1] for c in fake.http.calls if c[0] == "DELETE"], [CREATIVE_PATH, "601", "501"])
            self.assertEqual(launch.entities(ws.ctx, "li-b2b"), [])

    def test_an_object_that_is_gone_is_skipped_on_removal(self):
        fake = Fake(fail={"GET adAccounts/%s/creatives" % ACCOUNT: helpers.http_error(404, {"status": 404, "message": "Not found"})})
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            log = launch.rollback(ws.ctx, path, remove=True, yes=True)
        self.assertIn("no longer exists", log)
        self.assertEqual(fake.gone, ["601", "501"])

    def test_an_activation_failure_stops_before_the_children(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            path = ws.write_plan(li_plan(ws))
            planned(ws, path)
            launch.apply(ws.ctx, path, yes=True)
            fake.world["fail"] = {"POST adAccounts/%s/adCampaigns/601" % ACCOUNT: helpers.http_error(
                400, {"status": 400, "code": "INVALID_VALUE", "message": "Targeting audience is too small"})}
            with self.assertRaises(AdsError) as caught:
                launch.activate(ws.ctx, path, yes=True)
        self.assertIn("could not enable campaign 601", caught.exception.message)
        self.assertIn("audience is too small", caught.exception.message)
        self.assertEqual([p[0] for p in patches(fake.http)], ["501", "601"])      # the creative was never tried


class PlatformsAreExplicit(unittest.TestCase):
    """No branch falls through to TikTok: an unknown platform is refused where each one is handled."""

    def test_the_platform_of_a_plan_is_checked(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws, platform="snapchat")
            with self.assertRaises(Refused) as caught:
                launch.load_plan(ws.write_plan(plan))
            self.assertIn("linkedin", caught.exception.message)

    def test_every_platform_has_a_line_a_switch_order_and_account_keys(self):
        with helpers.Workspace() as ws:
            for platform in ("google", "meta", "tiktok", "linkedin"):
                self.assertTrue(launch.account_line(ws.ctx, platform), platform)
                self.assertIn(platform, launch.SWITCHED)
                self.assertIn(platform, launch.ACCOUNT_KEYS)
            self.assertEqual(launch.SWITCHED["linkedin"], ("campaignGroup", "campaign", "creative"))
            self.assertIn("LINKEDIN_AD_ACCOUNT_ID", launch.ACCOUNT_KEYS["linkedin"])
            self.assertEqual(launch.account_line(ws.ctx, "linkedin"), "LinkedIn ad account " + ACCOUNT)

    def test_an_unknown_platform_raises_where_the_branches_split(self):
        with helpers.Workspace() as ws:
            item = {"platform": "snapchat", "type": "campaign", "id": "1"}
            with self.assertRaises(Refused):
                launch.account_line(ws.ctx, "snapchat")
            with self.assertRaises(Refused):
                list(launch._units(ws.ctx, "snapchat", [item], True, False, False))
            with self.assertRaises(Refused):
                launch._switchable("snapchat", [item])
            with self.assertRaises(Refused):
                launch._leftovers(ws.ctx, "snapchat", [item], False)
            with self.assertRaises(Refused):
                launch._local_guard(ws.ctx, {"do": "snapchat.post", "with": {}, "id": "x"})
            with self.assertRaises(Refused):
                launch.describe({"do": "snapchat.post", "with": {}, "id": "x"})
            with self.assertRaises(Refused):
                launch.run_step(ws.ctx, {"do": "snapchat.post", "id": "x", "with": {}}, {}, False)

    def test_the_status_of_an_object_of_an_unknown_platform_is_refused(self):
        with helpers.Workspace() as ws:
            plan = li_plan(ws)
            path = ws.write_plan(plan)
            append_jsonl(launch.ledger_file(ws.ctx), {"ts": ago(1), "event": "step", "plan": "li-b2b", "platform": "linkedin",
                                                      "step": "group", "do": "linkedin.post", "ok": True, "result": {},
                                                      "entities": [{"platform": "snapchat", "type": "campaign", "id": "1"}]})
            with self.assertRaises(Refused):
                launch.status(ws.ctx, path)

    def test_the_other_platforms_still_split_as_before(self):
        with helpers.Workspace() as ws:
            tiktok_items = [{"platform": "tiktok", "type": "campaign", "id": "9"}]
            self.assertEqual([word for _, word, _ in launch._units(ws.ctx, "tiktok", tiktok_items, True, False, False)], ["ENABLE"])
            self.assertEqual([word for _, word, _ in launch._units(ws.ctx, "tiktok", tiktok_items, False, True, False)], ["DELETE"])
            self.assertEqual(launch._leftovers(ws.ctx, "tiktok", tiktok_items, False), ([], []))
            self.assertEqual(launch._leftovers(ws.ctx, "linkedin", [], False), ([], []))
            self.assertEqual(launch.describe({"do": "tiktok.upload_image", "with": {"file": "a.png"}, "id": "x"}), "upload a.png")
            self.assertIn("POST adAccounts/{account}/adCampaigns", launch.describe(
                {"do": "linkedin.post", "id": "x", "with": {"path": "adAccounts/{account}/adCampaigns", "body": {"name": "N"}}}))


# ── audit ────────────────────────────────────────────────────────────────

AUDIT_ENTITIES = [{"platform": "linkedin", "type": "campaignGroup", "id": GROUP},
                  {"platform": "linkedin", "type": "campaign", "id": CAMPAIGN},
                  {"platform": "linkedin", "type": "post", "id": POST},
                  {"platform": "linkedin", "type": "creative", "id": CREATIVE}]
AUDIT_PLAN = {"name": "li-diagnose", "platform": "linkedin", "budget": {"daily": 20, "currency": "USD"}, "steps": [
    {"id": "campaign", "do": "linkedin.post", "with": {"path": "adAccounts/{account}/adCampaigns", "body": campaign_body()}}]}


def audited(activated=8, paused=None, **world):
    fake = Fake(**world)
    with helpers.Workspace() as ws:
        path = ws.write_plan(AUDIT_PLAN)
        record(ws, AUDIT_PLAN, AUDIT_ENTITIES, activated=activated, paused=paused)
        with mock.patch.object(linkedin, "request", fake.http):
            findings = diagnose.diagnose(ws.ctx, path)
    return findings, fake


def switched_on(**over):
    world = {"status": {GROUP: "ACTIVE", CAMPAIGN: "ACTIVE", "701": "ACTIVE"},
             "review": {"701": {"review": {"status": "APPROVED"}}}}
    world.update(over)
    return world


class Audit(unittest.TestCase):
    def test_a_healthy_plan_has_nothing_to_fix(self):
        rows = [{"pivotValues": ["urn:li:sponsoredCampaign:" + CAMPAIGN], "impressions": 900, "costInLocalCurrency": "7.50"}]
        findings, fake = audited(**switched_on(analytics=rows))
        self.assertEqual([f for f in findings if f["state"] == "fail"], [])
        self.assertEqual(one(findings, "status", "account")["state"], "ok")
        self.assertEqual(one(findings, "delivery")["state"], "ok")
        self.assertIn("900 impressions", one(findings, "impressions")["detail"])
        self.assertIn("7.50", one(findings, "impressions")["detail"])
        read_only(self, fake.http.calls)
        self.assertIn("OK", diagnose.verdict(findings))

    def test_every_request_of_the_audit_is_a_read_of_the_ad_account(self):
        findings, fake = audited(**switched_on(analytics=[]))
        read_only(self, fake.http.calls)
        for _, url, _ in fake.http.calls:
            self.assertTrue(url.startswith(BASE), url)

    def test_a_draft_that_should_be_on_fails(self):
        findings, _ = audited(status={GROUP: "ACTIVE", CAMPAIGN: "DRAFT", "701": "ACTIVE"})
        status = one(findings, "status", "campaign")
        self.assertEqual(status["state"], "fail")
        self.assertIn("DRAFT", status["detail"])
        self.assertIn("launch activate", status["next"])

    def test_a_campaign_that_is_on_but_held_names_the_hold(self):
        findings, _ = audited(**switched_on(serving={CAMPAIGN: ["BILLING_HOLD", "CAMPAIGN_START_DATE_HOLD"]}))
        serving = one(findings, "serving", "campaign")
        self.assertEqual(serving["state"], "fail")
        self.assertIn("BILLING_HOLD", serving["detail"])
        self.assertIn("billing", serving["next"].lower())

    def test_the_account_is_checked(self):
        findings, _ = audited(**switched_on(account=ok_account(status="CANCELED", servingStatuses=["BILLING_HOLD"])))
        self.assertEqual(one(findings, "status", "account")["state"], "fail")
        self.assertEqual(one(findings, "serving", "account")["state"], "fail")

    def test_a_rejected_creative_shows_the_reasons(self):
        review = {"701": {"review": {"status": "REJECTED", "rejectionReasons": ["MISLEADING_CLAIM"]}}}
        findings, _ = audited(**switched_on(review=review))
        row = one(findings, "review", "creative")
        self.assertEqual(row["state"], "fail")
        self.assertIn("MISLEADING_CLAIM", row["detail"])
        self.assertTrue(row["next"])

    def test_a_creative_in_review_is_a_warning_and_a_creative_that_does_not_serve_is_named(self):
        review = {"701": {"review": {"status": "PENDING"}, "isServing": False}}
        findings, _ = audited(**switched_on(review=review))
        self.assertEqual(one(findings, "review", "creative")["state"], "warn")
        self.assertIn("review", one(findings, "review", "creative")["detail"])

    def test_a_schedule_that_has_not_started_fails(self):
        class Late(Fake):
            def read(self, parts, query):
                row = super().read(parts, query)
                if parts[-2:] == ["adCampaigns", CAMPAIGN]:
                    row["runSchedule"] = {"start": int((time.time() + 40 * 3600) * 1000)}
                return row

        fake = Late(**switched_on())
        with helpers.Workspace() as ws:
            path = ws.write_plan(AUDIT_PLAN)
            record(ws, AUDIT_PLAN, AUDIT_ENTITIES, activated=8)
            with mock.patch.object(linkedin, "request", fake.http):
                findings = diagnose.diagnose(ws.ctx, path)
        self.assertEqual(one(findings, "schedule", "campaign")["state"], "fail")
        self.assertIn("starts", one(findings, "schedule", "campaign")["detail"])

    def test_the_alarm_approved_on_and_no_impressions_after_six_hours(self):
        findings, _ = audited(activated=8, **switched_on())
        alarm = one(findings, "delivery")
        self.assertEqual(alarm["state"], "fail")
        self.assertIn("0 impressions", alarm["detail"])
        self.assertTrue(alarm["next"])
        self.assertEqual(one(findings, "impressions")["state"], "ok")

    def test_sooner_it_is_only_early(self):
        findings, _ = audited(activated=2, **switched_on())
        self.assertEqual(one(findings, "delivery")["state"], "warn")
        self.assertIn("too early", one(findings, "delivery")["detail"])

    def test_the_report_spans_the_stretch_the_plan_was_on(self):
        findings, fake = audited(activated=8, **switched_on())
        url = urllib.parse.unquote(call_of(fake.http, "adAnalytics")[1])
        start, end = day(8), day(0)
        self.assertIn("start:(year:%d,month:%d,day:%d)" % tuple(int(p) for p in start.split("-")), url)
        self.assertIn("end:(year:%d,month:%d,day:%d)" % tuple(int(p) for p in end.split("-")), url)
        self.assertIn("pivot=CAMPAIGN", url)

    def test_a_plan_that_was_never_switched_on_is_expected_to_be_a_draft(self):
        findings, fake = audited(activated=None, status={GROUP: "DRAFT", CAMPAIGN: "DRAFT", "701": "DRAFT"})
        self.assertEqual([f for f in findings if f["state"] == "fail"], [])
        self.assertEqual(one(findings, "status", "campaign")["state"], "ok")
        self.assertEqual([c for c in fake.http.calls if "adAnalytics" in c[1]], [])

    def test_a_plan_paused_on_purpose_is_judged_on_the_hours_it_was_on(self):
        paused = {GROUP: "PAUSED", CAMPAIGN: "PAUSED", "701": "PAUSED"}
        rows = [{"pivotValues": ["urn:li:sponsoredCampaign:" + CAMPAIGN], "impressions": 800, "costInLocalCurrency": "3.20"}]
        findings, fake = audited(activated=40, paused=2, status=paused, analytics=rows)
        for level in ("campaign", "creative"):
            self.assertEqual(one(findings, "status", level)["state"], "ok")
        self.assertEqual([f for f in findings if f["state"] == "fail"], [])
        self.assertNotIn("FAIL", diagnose.verdict(findings))
        url = urllib.parse.unquote(call_of(fake.http, "adAnalytics")[1])
        self.assertIn("day:%d)" % int(day(2).split("-")[2]), url)
        silent, _ = audited(activated=40, paused=2, status=paused)
        alarm = one(silent, "delivery")
        self.assertEqual(alarm["state"], "fail")
        self.assertRegex(alarm["detail"], r"was on 2[78]\.\d h inside its schedule, 0 impressions")

    def test_a_read_that_fails_is_a_warning(self):
        findings, _ = audited(**switched_on(fail={"GET adAccounts/%s/adCampaigns" % ACCOUNT: helpers.http_error(
            403, {"status": 403, "code": "ACCESS_DENIED", "message": "Not enough permissions"})}))
        row = one(findings, "status", "campaign")
        self.assertEqual(row["state"], "warn")
        self.assertIn("Not enough permissions", row["detail"])


# ── keys, hook, command line ─────────────────────────────────────────────

class Keys(unittest.TestCase):
    def test_the_service_lists_its_variables(self):
        service = keys.BY_NAME["linkedin"]
        self.assertEqual(service["keys"], ["LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_ACCESS_TOKEN", "LINKEDIN_AD_ACCOUNT_ID"])
        self.assertEqual(service["optional"], ["LINKEDIN_REFRESH_TOKEN", "LINKEDIN_TOKEN_EXPIRES", "LINKEDIN_ORGANIZATION_ID",
                                              "LINKEDIN_REDIRECT_URI"])
        for name in service["keys"] + service["optional"]:
            self.assertIn(name, keys.all_keys())

    def test_doctor_checks_the_service_live_with_one_read(self):
        fake = Fake()
        with helpers.Workspace() as ws, mock.patch.object(linkedin, "request", fake.http):
            row = keys.doctor(ws.ctx, live=True, only="linkedin")[0]
        self.assertEqual((row["state"], len(fake.http.calls)), ("working", 1))
        self.assertIn("Example Ad Account", row["detail"])

    def test_a_missing_variable_points_at_the_guide(self):
        with helpers.Workspace() as ws:
            del ws.ctx.env["LINKEDIN_ACCESS_TOKEN"]
            row = keys.doctor(ws.ctx, only="linkedin")[0]
        self.assertEqual((row["state"], row["missing"]), ("incomplete", ["LINKEDIN_ACCESS_TOKEN"]))
        self.assertIn("keys-linkedin.md", row["guide"])


class Command(unittest.TestCase):
    def run_main(self, ws, *args, fake=None):
        out, err = io.StringIO(), io.StringIO()
        fake = fake or Fake()
        with mock.patch.object(linkedin, "request", fake.http), mock.patch.object(linkedin, "today", lambda: TODAY), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ads.main(["--dir", str(ws.project / "ads"), *args])
        return code, out.getvalue(), err.getvalue(), fake

    def test_every_subcommand_parses(self):
        parser = ads.build_parser()
        for tokens in (["login"], ["login", "--redirect-url", "https://example.com/?code=x"], ["get", "adAccounts", "-p", "q=search"],
                       ["post", "posts", "--data", "@b.json", "--yes", "--activate"], ["patch", "adAccounts/{account}/adCampaigns/1",
                                                                                         "--data", "@p.json", "--yes", "--activate"],
                       ["delete", "adAccounts/{account}/adCampaigns/1", "--yes"], ["upload-image", "--file", "a.png", "--yes"],
                       ["report", "--start", "2026-11-01", "--end", "2026-11-28", "--pivot", "CREATIVE", "--fields", "impressions"],
                       ["create-test-account", "--name", "N", "--currency", "EUR", "--yes"]):
            parser.parse_args(["linkedin"] + tokens)
        for tokens in (["post", "posts"], ["patch", "x"], ["report"], ["upload-image"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["linkedin"] + tokens)

    def test_login_prints_the_link_and_then_stores_the_token(self):
        with helpers.Workspace() as ws:
            code, out, _, _ = self.run_main(ws, "linkedin", "login")
            self.assertEqual(code, 0)
            self.assertIn("https://www.linkedin.com/oauth/v2/authorization?", out)
            self.assertIn("linkedin login --redirect-url", out)
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(linkedin.login_url(ws.ctx)).query)["state"][0]
            code, out, _, _ = self.run_main(ws, "linkedin", "login", "--redirect-url", "https://example.com/?code=AQ&state=" + state)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["expires"], "2027-01-28")

    def test_get_report_and_the_write_commands(self):
        with helpers.Workspace() as ws:
            code, out, _, _ = self.run_main(ws, "linkedin", "get", "adAccounts/{account}")
            self.assertEqual(json.loads(out)["name"], "Example Ad Account")
            body = ws.project / "body.json"
            body.write_text(json.dumps(campaign_body()), encoding="utf-8")
            code, out, _, fake = self.run_main(ws, "linkedin", "post", "adAccounts/{account}/adCampaigns", "--data", "@" + str(body))
            self.assertTrue(json.loads(out)["dry_run"])
            self.assertEqual(fake.http.calls, [])
            code, out, _, fake = self.run_main(ws, "linkedin", "post", "adAccounts/{account}/adCampaigns", "--data", "@" + str(body), "--yes")
            self.assertEqual(json.loads(out)["id"], CAMPAIGN)
            patch = ws.project / "patch.json"
            patch.write_text(json.dumps({"patch": {"$set": {"status": "ACTIVE"}}}), encoding="utf-8")
            code, out, err, fake = self.run_main(ws, "linkedin", "patch", "adAccounts/{account}/adCampaigns/601", "--data", "@" + str(patch), "--yes")
            self.assertEqual((code, fake.http.calls), (2, []))
            self.assertIn("--activate", err)
            code, out, _, fake = self.run_main(ws, "linkedin", "report", "--start", "2026-11-01", "--end", "2026-11-28")
            self.assertEqual((code, json.loads(out)), (0, []))

    def test_a_refused_command_exits_with_the_usage_code(self):
        with helpers.Workspace() as ws:
            code, _, err, fake = self.run_main(ws, "linkedin", "delete", "adAccounts/{account}", "--yes")
        self.assertEqual((code, fake.http.calls), (2, []))
        self.assertIn("error:", err)


if __name__ == "__main__":
    unittest.main()
