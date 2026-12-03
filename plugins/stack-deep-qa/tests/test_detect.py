from __future__ import annotations

import contextlib
import io
import json
import os
import time

from helpers import *  # noqa: F401,F403  (puts the guard and deep-qa scripts on sys.path)
import detect as detect_mod
from detect import MAX_FILES, SKIP_DIRS, detect

DETECT_PY = DEEPQA / "detect.py"


def triples(result):
    return {(s["surface"], s["framework"], s["path"]) for s in result["surfaces"]}


def entry(result, surface, framework=None, path=None):
    for s in result["surfaces"]:
        if (s["surface"] == surface and (framework is None or s["framework"] == framework)
                and (path is None or s["path"] == path)):
            return s
    raise AssertionError("no %s/%s entry in %s" % (surface, framework, sorted(triples(result))))


class Frameworks(unittest.TestCase):
    def test_nextjs_payload_expo_monorepo(self):
        r = detect(make_project(self, {
            "apps/web/package.json": '{"dependencies": {"next": "15", "payload": "3"}}',
            "apps/mobile/package.json": '{"dependencies": {"expo": "52", "react-native": "0.76"}}',
            "apps/mobile/app.json": '{"expo": {"android": {"package": "com.example.shop"}, '
                                    '"ios": {"bundleIdentifier": "com.example.shop"}}}',
            "docker-compose.yml": "services: {}\n"}))
        got = triples(r)
        self.assertTrue({("web", "nextjs", "apps/web"), ("api", "payload", "apps/web"), ("web", "payload", "apps/web"),
                         ("android", "expo", "apps/mobile"), ("ios", "expo", "apps/mobile")} <= got)
        self.assertNotIn("react-native", {s["framework"] for s in r["surfaces"]})
        self.assertEqual(entry(r, "android")["ids"], {"android": "com.example.shop"})
        self.assertEqual(entry(r, "ios")["ids"], {"ios": "com.example.shop"})
        self.assertEqual(r["compose"], ["docker-compose.yml"])
        self.assertEqual(r["schema"], "deep-qa/surfaces@1")
        self.assertEqual(r["root"], ".")
        self.assertFalse(r["truncated"])

    def test_python_bot_api_and_mcp(self):
        r = detect(make_project(self, {
            "bot/pyproject.toml": '[project]\nname = "bot"\ndependencies = ["aiogram>=3"]\n',
            "server/requirements.txt": "fastapi==0.115\nmcp[cli]>=1.2\n"}))
        got = triples(r)
        self.assertTrue({("telegram", "aiogram", "bot"), ("api", "fastapi", "server"),
                         ("mcp", "mcp-python", "server")} <= got)
        self.assertEqual(entry(r, "mcp")["evidence"], [{"file": "server/requirements.txt", "signal": "py:mcp"}])

    def test_grammy_ts_mcp_and_node_bin(self):
        r = detect(make_project(self, {"package.json": json.dumps({
            "name": "acme-bot", "dependencies": {"grammy": "1", "@modelcontextprotocol/sdk": "1"},
            "bin": {"acme": "dist/cli.js", "other": "dist/o.js"}})}))
        got = triples(r)
        self.assertTrue({("telegram", "grammy", "."), ("mcp", "mcp-ts", "."), ("cli", "node-bin", ".")} <= got)
        self.assertEqual(entry(r, "cli")["ids"], {"cli": "acme"})  # R14: first key of bin

    def test_string_bin_uses_the_unscoped_package_name(self):
        r = detect(make_project(self, {"package.json": '{"name": "@acme/tool", "bin": "dist/cli.js"}'}))
        self.assertEqual(entry(r, "cli", "node-bin")["ids"], {"cli": "tool"})

    def test_cli_without_a_known_name_has_empty_ids(self):
        r = detect(make_project(self, {"package.json": '{"bin": "dist/cli.js"}'}))
        self.assertEqual(entry(r, "cli", "node-bin")["ids"], {})

    def test_python_scripts_name_goes_to_ids(self):
        r = detect(make_project(self, {
            "pyproject.toml": '[project]\nname = "acme"\ndependencies = ["click>=8"]\n'
                              '[project.scripts]\nacme-cli = "acme.main:run"\nsecond = "acme.main:two"\n'}))
        self.assertEqual(entry(r, "cli", "python-scripts")["ids"], {"cli": "acme-cli"})
        self.assertEqual(entry(r, "cli", "click")["ids"], {"cli": "acme-cli"})
        r = detect(make_project(self, {
            "setup.cfg": "[options.entry_points]\nconsole_scripts =\n    shop = shop.cli:main\n"}))
        self.assertEqual(entry(r, "cli", "python-scripts")["ids"], {"cli": "shop"})

    def test_openapi_graphql_and_proto_files(self):
        r = detect(make_project(self, {"api/openapi.yaml": "openapi: 3.1.0\n", "schema.graphql": "type Query { a: Int }\n",
                                       "proto/shop.proto": 'syntax = "proto3";\n'}))
        self.assertEqual(entry(r, "api", "openapi")["evidence"], [{"file": "api/openapi.yaml", "signal": "file:openapi"}])
        self.assertEqual(entry(r, "api", "graphql")["path"], ".")
        self.assertEqual(entry(r, "api", "graphql")["evidence"][0]["file"], "schema.graphql")
        self.assertEqual(entry(r, "api", "grpc")["path"], "proto")
        self.assertEqual(entry(r, "api", "grpc")["evidence"][0]["file"], "proto/shop.proto")

    def test_openapi_found_by_content_and_not_by_a_big_or_unrelated_file(self):
        r = detect(make_project(self, {
            "docs/spec.json": '{"openapi": "3.0.0", "paths": {}}', "docs/api.yml": "# c\nswagger: '2.0'\n",
            "docs/other.json": '{"title": "x"}', "docs/notes.yaml": "key: openapi: nope inside\n"}))
        files = {e["file"] for e in entry(r, "api", "openapi")["evidence"]}
        self.assertEqual(files, {"docs/spec.json", "docs/api.yml"})
        big = detect(make_project(self, {"x/spec.json": '{"openapi": "3.0.0", "pad": "' + "a" * (2 * 1024 * 1024) + '"}'}))
        self.assertEqual(big["surfaces"], [])

    def test_graphql_and_grpc_dependencies(self):
        r = detect(make_project(self, {"a/package.json": '{"dependencies": {"@apollo/server": "4", "@grpc/grpc-js": "1"}}',
                                       "b/requirements.txt": "strawberry-graphql\ngrpcio==1.6\n"}))
        self.assertTrue({("api", "graphql", "a"), ("api", "grpc", "a"), ("api", "graphql", "b"),
                         ("api", "grpc", "b")} <= triples(r))

    def test_go_and_rust(self):
        r = detect(make_project(self, {
            "go.mod": "module example.com/app\n\ngo 1.22\n\nrequire (\n\tgithub.com/spf13/cobra v1.8.0\n"
                      "\tgithub.com/mark3labs/mcp-go v0.8.0\n\tgithub.com/labstack/echo/v4 v4.11.0\n)\n",
            "tool/Cargo.toml": '[package]\nname = "tool"\n\n[dependencies]\nclap = "4"\nrmcp.workspace = true\n'
                               '\n[dev-dependencies]\naiogram = "1"\n'}))
        got = triples(r)
        self.assertTrue({("cli", "cobra", "."), ("mcp", "mcp-go", "."), ("api", "go-http", "."),
                         ("cli", "clap", "tool"), ("mcp", "mcp-rust", "tool")} <= got)
        self.assertNotIn("telegram", {s["surface"] for s in r["surfaces"]})

    def test_native_android_with_its_own_id(self):
        r = detect(make_project(self, {
            "android/app/build.gradle.kts": 'plugins { id("com.android.application") }\n'
                                            'android { defaultConfig { applicationId = "com.example.native" } }\n'}))
        self.assertEqual(triples(r), {("android", "native-android", "android/app")})
        self.assertEqual(entry(r, "android")["ids"], {"android": "com.example.native"})

    def test_flutter_folds_its_native_folders(self):  # R45
        r = detect(make_project(self, {
            "pubspec.yaml": "name: demo\nflutter:\n  sdk: flutter\n",
            "android/app/build.gradle": "apply plugin: 'com.android.application'\n"
                                        "defaultConfig {\n applicationId \"com.example.flutter\"\n}\n",
            "ios/Runner.xcodeproj/project.pbxproj": "X = {\n PRODUCT_BUNDLE_IDENTIFIER = com.example.flutter;\n};\n"}))
        self.assertEqual(triples(r), {("android", "flutter", "."), ("ios", "flutter", ".")})
        self.assertEqual(entry(r, "android")["ids"], {"android": "com.example.flutter"})
        self.assertEqual(entry(r, "ios")["ids"], {"ios": "com.example.flutter"})
        self.assertIn("android/app/build.gradle", {e["file"] for e in entry(r, "android")["evidence"]})
        self.assertIn("ios/Runner.xcodeproj", {e["file"] for e in entry(r, "ios")["evidence"]})

    def test_react_native_folds_its_native_folder(self):  # R45
        r = detect(make_project(self, {
            "apps/mobile/package.json": '{"dependencies": {"react-native": "0.76"}}',
            "apps/mobile/android/app/build.gradle": "apply plugin: 'com.android.application'\n"}))
        self.assertEqual([(s["framework"], s["path"]) for s in r["surfaces"] if s["surface"] == "android"],
                         [("react-native", "apps/mobile")])

    def test_a_native_app_outside_the_cross_platform_app_stays_separate(self):  # R45
        r = detect(make_project(self, {
            "apps/mobile/package.json": '{"dependencies": {"react-native": "0.76"}}',
            "native/app/build.gradle": "apply plugin: 'com.android.application'\n"}))
        self.assertEqual({(s["framework"], s["path"]) for s in r["surfaces"] if s["surface"] == "android"},
                         {("react-native", "apps/mobile"), ("native-android", "native/app")})

    def test_the_draft_has_one_target_per_platform_for_a_flutter_project(self):  # R45
        root = make_project(self, {
            "pubspec.yaml": "name: demo\nflutter:\n  sdk: flutter\n",
            "android/app/build.gradle": "apply plugin: 'com.android.application'\n"
                                        "defaultConfig {\n applicationId \"com.example.flutter\"\n}\n",
            "ios/Runner.xcodeproj/project.pbxproj": "X = {\n PRODUCT_BUNDLE_IDENTIFIER = com.example.flutter;\n};\n"})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        draft = (root / ".deep-qa/scope.draft.yml").read_text()
        self.assertIn("android-app", draft)
        self.assertNotIn("android-app-2", draft)
        self.assertNotIn("ios-app-2", draft)

    def test_groovy_gradle_and_native_ios(self):
        r = detect(make_project(self, {
            "app/build.gradle": "apply plugin: 'com.android.application'\ndefaultConfig {\n applicationId \"com.example.groovy\"\n}\n",
            "ios/Demo.xcodeproj/project.pbxproj": "A = {\n PRODUCT_BUNDLE_IDENTIFIER = \"$(OTHER)\";\n"
                                                  " PRODUCT_BUNDLE_IDENTIFIER = com.example.demo;\n};\n",
            "legacy/Podfile": "platform :ios, '15.0'\n"}))
        self.assertEqual(entry(r, "android", "native-android")["ids"], {"android": "com.example.groovy"})
        self.assertEqual(entry(r, "ios", "native-ios", "ios")["ids"], {"ios": "com.example.demo"})
        self.assertEqual(entry(r, "ios", "native-ios", "ios")["evidence"][0]["file"], "ios/Demo.xcodeproj")
        self.assertEqual(entry(r, "ios", "native-ios", "legacy")["ids"], {})

    def test_gradle_without_an_application_plugin_is_not_an_app(self):
        r = detect(make_project(self, {"lib/build.gradle": "apply plugin: 'com.android.library'\n"}))
        self.assertEqual(r["surfaces"], [])

    def test_react_native_and_capacitor(self):
        r = detect(make_project(self, {
            "rn/package.json": '{"dependencies": {"react-native": "0.76", "react": "18"}}',
            "cap/package.json": '{"dependencies": {"@capacitor/core": "6", "@capacitor/android": "6", "react-dom": "18"}}',
            "capnone/package.json": '{"dependencies": {"@capacitor/core": "6", "vue": "3"}}'}))
        got = triples(r)
        self.assertTrue({("android", "react-native", "rn"), ("ios", "react-native", "rn"),
                         ("android", "capacitor", "cap")} <= got)
        self.assertNotIn(("ios", "capacitor", "cap"), got)  # R37: only the platforms that are present
        self.assertFalse([s for s in r["surfaces"] if s["path"] == "capnone" and s["surface"] in ("android", "ios")])
        # a mobile package is not also reported as a plain react or vue web app (mobile only when platforms exist)
        self.assertFalse([s for s in r["surfaces"] if s["path"] == "cap" and s["surface"] == "web"])
        self.assertIn(("web", "vue", "capnone"), got)

    def test_vue_and_react_only_without_a_meta_framework(self):
        r = detect(make_project(self, {"a/package.json": '{"dependencies": {"vue": "3"}}',
                                       "b/package.json": '{"dependencies": {"react-dom": "18", "next": "15"}}',
                                       "c/package.json": '{"devDependencies": {"react-dom": "18"}}'}))
        got = triples(r)
        self.assertIn(("web", "vue", "a"), got)
        self.assertIn(("web", "react", "c"), got)
        self.assertNotIn(("web", "react", "b"), got)
        self.assertIn(("web", "nextjs", "b"), got)

    def test_django_rails_laravel_and_server_frameworks(self):
        r = detect(make_project(self, {
            "d/requirements.txt": "Django>=4\ndjangorestframework\n", "rb/Gemfile": "source 'x'\ngem \"rails\", '~> 7'\n",
            "php/composer.json": '{"require": {"laravel/framework": "^11"}}',
            "n/package.json": '{"dependencies": {"express": "4", "@nestjs/core": "10", "fastify": "4", "hono": "4", '
                              '"directus": "11", "@sveltejs/kit": "2"}}'}))
        got = triples(r)
        self.assertTrue({("web", "django", "d"), ("api", "drf", "d"), ("web", "rails", "rb"), ("web", "laravel", "php"),
                         ("api", "express", "n"), ("api", "nestjs", "n"), ("api", "fastify", "n"), ("api", "hono", "n"),
                         ("web", "directus", "n"), ("api", "directus", "n"), ("web", "sveltekit", "n")} <= got)

    def test_telegram_libraries(self):
        r = detect(make_project(self, {
            "a/package.json": '{"dependencies": {"@twa-dev/sdk": "1", "telegraf": "4"}}',
            "b/requirements.txt": "python-telegram-bot==21\npyTelegramBotAPI\n"}))
        got = triples(r)
        self.assertTrue({("telegram", "mini-app", "a"), ("telegram", "telegraf", "a"),
                         ("telegram", "python-telegram-bot", "b"), ("telegram", "pytelegrambotapi", "b")} <= got)

    def test_one_entry_per_surface_framework_path_with_all_evidence(self):
        r = detect(make_project(self, {"requirements.txt": "fastapi\n", "requirements-dev.txt": "fastapi\n",
                                       "pyproject.toml": 'dependencies = ["fastapi"]\n'}))
        fast = [s for s in r["surfaces"] if s["framework"] == "fastapi"]
        self.assertEqual(len(fast), 1)
        self.assertEqual([e["file"] for e in fast[0]["evidence"]],
                         ["pyproject.toml", "requirements-dev.txt", "requirements.txt"])


class PythonNames(unittest.TestCase):
    """R36: PEP 503 normalisation and word boundaries."""

    def test_names_compare_case_insensitively_with_separators_equal(self):
        r = detect(make_project(self, {
            "a/requirements.txt": "FastAPI[all]>=0.1 ; python_version>'3'  # web\nPython_Telegram.Bot==1\n",
            "b/pyproject.toml": 'dependencies = ["Python.Telegram_Bot>=1"]\n'}))
        got = triples(r)
        self.assertTrue({("api", "fastapi", "a"), ("telegram", "python-telegram-bot", "a"),
                         ("telegram", "python-telegram-bot", "b")} <= got)

    def test_a_word_match_does_not_touch_other_names(self):
        r = detect(make_project(self, {
            "a/pyproject.toml": 'dependencies = ["fastmcp>=2", "acme-mcp", "flask-cors", "my_flask"]\n',
            "b/requirements.txt": "fastmcp\nacme-mcp\nflask-cors\n"}))
        got = triples(r)
        self.assertIn(("mcp", "mcp-python", "a"), got)  # fastmcp is itself a signal ...
        self.assertEqual([e["signal"] for e in entry(r, "mcp", "mcp-python", "a")["evidence"]], ["py:fastmcp"])
        self.assertEqual([e["signal"] for e in entry(r, "mcp", "mcp-python", "b")["evidence"]], ["py:fastmcp"])
        self.assertFalse([s for s in r["surfaces"] if s["framework"] == "flask"])

    def test_requirements_includes_comments_and_urls_are_not_names(self):
        r = detect(make_project(self, {"requirements.txt": "# flask\n-r other.txt\n-e .\ngit+https://example.com/x/flask.git\n"
                                                           "./local/flask\nclick  # cli\n"}))
        self.assertEqual({s["framework"] for s in r["surfaces"]}, {"click"})


class Walk(unittest.TestCase):
    def test_skips_dependency_and_build_dirs(self):
        files = {"%s/package.json" % d: '{"dependencies": {"next": "15"}}' for d in sorted(SKIP_DIRS)}
        files.update({".venv/lib/x/requirements.txt": "fastapi\n", "dist/package.json": '{"dependencies": {"next": "1"}}',
                      "node_modules/next/package.json": '{"dependencies": {"next": "1"}}'})
        self.assertEqual(detect(make_project(self, files))["surfaces"], [])
        self.assertIn(".deep-qa", SKIP_DIRS)
        self.assertEqual(MAX_FILES, 5000)

    def test_depth_limit(self):
        root = make_project(self, {"a/b/c/d/package.json": '{"dependencies": {"next": "1"}}',
                                   "a/b/c/d/e/package.json": '{"dependencies": {"hono": "1"}}'})
        self.assertEqual(triples(detect(root)), {("web", "nextjs", "a/b/c/d")})
        self.assertEqual(triples(detect(root, max_depth=5)), {("web", "nextjs", "a/b/c/d"), ("api", "hono", "a/b/c/d/e")})
        self.assertEqual(detect(root, max_depth=0)["surfaces"], [])

    def test_symlink_loops_and_big_trees_finish(self):
        root = make_project(self, {"real/package.json": '{"dependencies": {"next": "1"}}'})
        try:
            os.symlink(".", str(root / "loop"))
            os.symlink("real", str(root / "alias"))
            os.symlink(str(root / "real" / "package.json"), str(root / "package.json"))
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks are not available")
        t0 = time.monotonic()
        r = detect(root)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(triples(r), {("web", "nextjs", "real")})  # symlinks are never followed
        big = make_project(self, {})
        for d in range(6):
            (big / ("d%d" % d)).mkdir()
            for i in range(1000):
                (big / ("d%d" % d) / ("f%d.txt" % i)).write_text("x", encoding="utf-8")
        t0 = time.monotonic()
        r = detect(big)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertTrue(r["truncated"])
        self.assertTrue(detect(root)["truncated"] is False)

    def test_exactly_the_limit_is_not_truncated(self):
        root = make_project(self, {})
        for i in range(MAX_FILES):
            (root / ("f%d.txt" % i)).write_text("x", encoding="utf-8")
        self.assertFalse(detect(root)["truncated"])
        (root / "one-more.txt").write_text("x", encoding="utf-8")
        self.assertTrue(detect(root)["truncated"])

    def test_compose_files_are_found_anywhere_the_walk_reaches(self):
        r = detect(make_project(self, {"compose.yaml": "", "deploy/docker-compose.yaml": "", "x/compose.yml": "",
                                       "docker-compose.yml": "", "docker-compose.override.yml": "",
                                       "node_modules/compose.yml": ""}))
        self.assertEqual(r["compose"], ["compose.yaml", "deploy/docker-compose.yaml", "docker-compose.yml",
                                        "x/compose.yml"])

    def test_output_is_sorted_and_deterministic(self):
        root = make_project(self, {"z/package.json": '{"dependencies": {"hono": "1", "express": "4"}}',
                                   "a/requirements.txt": "fastapi\nflask\n", "package.json": '{"dependencies": {"next": "1"}}'})
        r = detect(root)
        keys = [(s["path"], s["surface"], s["framework"]) for s in r["surfaces"]]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(json.dumps(r), json.dumps(detect(root)))
        self.assertEqual(r["surfaces"][0]["path"], ".")

    def test_output_paths_are_relative(self):
        root = make_project(self, {"apps/x/package.json": '{"dependencies": {"next": "1"}}', "compose.yml": ""})
        self.assertNotIn(str(root), json.dumps(detect(root)))
        self.assertNotIn("\\", json.dumps(detect(root)))


class HostileManifests(unittest.TestCase):
    """R38: bad input is skipped, never a crash."""

    def test_bad_manifests_are_skipped(self):
        files = {
            "a/package.json": "{not json", "b/package.json": '{"dependencies": []}',
            "c/package.json": "[" * 200000, "d/package.json": '["next"]', "e/package.json": '{"dependencies": {"next": "1"}, "bin": 5}',
            "f/composer.json": '{"require": "laravel/framework"}', "g/pubspec.yaml": "ÿ",
            "h/go.mod": "\x00\x00 garbage", "i/Cargo.toml": "[dependencies\nclap",
            "j/app.json": "[1]", "j/package.json": '{"dependencies": {"expo": "1"}}',
            "k/package.json": '{"dependencies": null, "devDependencies": {"hono": "1"}}',
        }
        r = detect(make_project(self, files))
        got = triples(r)
        self.assertIn(("web", "nextjs", "e"), got)
        self.assertIn(("android", "expo", "j"), got)
        self.assertIn(("api", "hono", "k"), got)
        self.assertEqual(entry(r, "android", "expo", "j")["ids"], {})
        self.assertFalse([s for s in r["surfaces"] if s["path"] in ("a", "b", "c", "d", "f", "g", "h", "i")])

    def test_non_utf8_and_oversize_manifests_are_skipped(self):
        root = make_project(self, {"big/package.json": '{"dependencies": {"next": "1"}, "pad": "' + "a" * (2 * 1024 * 1024) + '"}'})
        (root / "bin").mkdir()
        (root / "bin" / "package.json").write_bytes(b'{"dependencies": {"next": "1"}, "x": "\xff\xfe"}')
        (root / "dir").mkdir()
        (root / "dir" / "package.json").mkdir()
        self.assertEqual(detect(root)["surfaces"], [])

    def test_hostile_ids_are_dropped(self):
        r = detect(make_project(self, {
            "m/package.json": '{"dependencies": {"expo": "1"}}',
            "m/app.json": json.dumps({"expo": {"android": {"package": "a b;rm"}, "ios": {"bundleIdentifier": "x\ny"}}}),
            "n/package.json": '{"bin": {"bad name": "x.js"}}'}))
        self.assertEqual(entry(r, "android", "expo")["ids"], {})
        self.assertEqual(entry(r, "ios", "expo")["ids"], {})
        self.assertEqual(entry(r, "cli", "node-bin")["ids"], {})


class HostileLines(unittest.TestCase):
    """R38: a manifest just under the size cap with one hostile line must finish quickly (no regex backtracking)."""

    N = 2 * 1024 * 1024 - 64

    def hostile_cases(self):
        n = self.N
        return {
            "pyproject.toml header": ("pyproject.toml", "[" + " " * n + "x"),
            "pyproject.toml many headers": ("pyproject.toml", "[ [ [ x\n" * (n // 8)),
            "Cargo.toml header": ("Cargo.toml", "[" + " " * n + "x"),
            "setup.py console_scripts": ("setup.py", "console_scripts" + "a" * n),
            "setup.cfg console_scripts": ("setup.cfg", "console_scripts" + " " * n),
            "build.gradle applicationId": ("build.gradle", "applicationId" + " " * n + "x"),
            "build.gradle many ids": ("build.gradle", "applicationId '" * (n // 15)),
            "pbxproj spaces": ("x.xcodeproj/project.pbxproj", "PRODUCT_BUNDLE_IDENTIFIER = " + " " * n + "x"),
            "pbxproj repeated": ("x.xcodeproj/project.pbxproj", "PRODUCT_BUNDLE_IDENTIFIER=" * (n // 26)),
            "Gemfile": ("Gemfile", "gem '" + "a" * n),
            "go.mod": ("go.mod", "require" + " " * n + "x"),
            "requirements.txt": ("requirements.txt", "a" + "-" * n),
            "pyproject.toml words": ("pyproject.toml", "python" + "-" * n + "x"),
            "pubspec.yaml": ("pubspec.yaml", " sdk:" + " " * n + "x"),
            "openapi json": ("spec.json", '"openapi"' + " " * n),
        }

    def test_a_long_hostile_line_is_skipped_quickly(self):
        total = time.monotonic()
        for name, (rel, body) in self.hostile_cases().items():
            with self.subTest(name):
                root = make_project(self, {rel: body})
                t0 = time.monotonic()
                result = detect(root)
                self.assertLess(time.monotonic() - t0, 5, name)
                self.assertFalse([s for s in result["surfaces"] if s["ids"]], name)
        self.assertLess(time.monotonic() - total, 30)

    def test_a_long_junk_line_does_not_hide_the_real_entries(self):
        junk = "x" * 10000 + "\n"
        r = detect(make_project(self, {
            "pyproject.toml": junk + '[project.scripts]\n' + junk + 'acme-cli = "acme.main:run"\n',
            "app/build.gradle": junk + "apply plugin: 'com.android.application'\n" + junk
                                + "applicationId \"com.example.junk\"\n",
            "Cargo.toml": "[ " + "x" * 10000 + " ]\n[dependencies]\nclap = \"4\"\n"}))
        self.assertEqual(entry(r, "cli", "python-scripts")["ids"], {"cli": "acme-cli"})
        self.assertEqual(entry(r, "android", "native-android")["ids"], {"android": "com.example.junk"})
        self.assertIn(("cli", "clap", "."), triples(r))


class Cli(unittest.TestCase):
    def test_cli_writes_cache_and_draft_but_never_scope(self):
        root = make_project(self, {"package.json": '{"dependencies": {"next": "15"}}'})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["schema"], "deep-qa/surfaces@1")
        self.assertTrue((root / ".deep-qa/cache/surfaces.json").is_file())
        self.assertTrue((root / ".deep-qa/scope.draft.yml").is_file())
        self.assertFalse((root / ".deep-qa/scope.yml").exists())
        self.assertEqual((root / ".deep-qa/.gitignore").read_text(), "*\n!.gitignore\n!scope.yml\n")
        self.assertIn("local-host", (root / ".deep-qa/scope.draft.yml").read_text())
        self.assertEqual(json.loads((root / ".deep-qa/cache/surfaces.json").read_text()), json.loads(r.stdout))

    def test_plain_run_writes_nothing(self):
        root = make_project(self, {"package.json": '{"dependencies": {"next": "15"}}'})
        r = run_py(DETECT_PY, "--root", str(root), cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((root / ".deep-qa").exists())

    def test_write_without_draft_creates_state_first(self):
        root = make_project(self, {})
        r = run_py(DETECT_PY, "--write", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((root / ".deep-qa/.gitignore").is_file())
        self.assertTrue((root / ".deep-qa/cache/surfaces.json").is_file())
        self.assertFalse((root / ".deep-qa/scope.draft.yml").exists())

    def test_max_depth_flag(self):
        root = make_project(self, {"a/b/package.json": '{"dependencies": {"next": "15"}}'})
        shallow = json.loads(run_py(DETECT_PY, "--root", str(root), "--max-depth", "1", cwd=root).stdout)
        deep = json.loads(run_py(DETECT_PY, "--root", str(root), "--max-depth", "2", cwd=root).stdout)
        self.assertEqual(shallow["surfaces"], [])
        self.assertEqual(len(deep["surfaces"]), 1)

    def test_bad_arguments_exit_2(self):
        root = make_project(self, {})
        for args in (["--root", str(root / "missing")], ["--root", str(root), "--max-depth", "-1"],
                     ["--root", str(root), "--max-depth", "x"], ["--bogus"]):
            r = run_py(DETECT_PY, *args, cwd=root)
            self.assertEqual(r.returncode, 2, args)
        (root / "afile").write_text("x", encoding="utf-8")
        self.assertEqual(run_py(DETECT_PY, "--root", str(root / "afile"), cwd=root).returncode, 2)
        self.assertFalse((root / ".deep-qa").exists())

    def test_a_guard_failure_becomes_the_exit_code(self):
        root = make_project(self, {"package.json": '{"dependencies": {"next": "15"}}'})
        # a scope.draft.yml that is a directory makes the guard refuse to write its draft
        (root / ".deep-qa").mkdir()
        (root / ".deep-qa" / "scope.draft.yml").mkdir()
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["schema"], "deep-qa/surfaces@1")
        self.assertFalse((root / ".deep-qa/scope.yml").exists())

    def test_main_returns_codes(self):
        root = make_project(self, {})
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(detect_mod.main(["--root", str(root / "nope")]), 2)
            self.assertEqual(detect_mod.main(["--max-depth", "-3"]), 2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(detect_mod.main(["--root", str(root)]), 0)
        self.assertEqual(json.loads(out.getvalue())["surfaces"], [])


if __name__ == "__main__":
    unittest.main()
