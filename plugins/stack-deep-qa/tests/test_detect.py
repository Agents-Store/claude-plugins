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

    def python_cases(self, n):
        """The plan 5 shapes: a Python file's import line and the name lines of the manifests (task 3)."""
        return {
            "python file spaces then import": ("app.py", " " * n + "import argparse"),
            "python file many imports": ("app.py", "import argparse\n" * (n // 16)),
            "python file import without end": ("app.py", "from argparse" + " " * n + "import"),
            "pyproject name": ("pyproject.toml", '[project]\nname = "' + "a" * n),
            "setup.cfg name": ("setup.cfg", "[metadata]\nname =" + " " * n + "x"),
            "go.mod module": ("go.mod", "module " + "a" * n),
            "package.json name": ("package.json", '{"name": "' + "a" * n + '"}'),
        }

    def check_python_cases(self, n, bound):
        for name, (rel, body) in self.python_cases(n).items():
            with self.subTest(name):
                root = make_project(self, {rel: body})
                t0 = time.monotonic()
                result = detect(root)
                self.assertLess(time.monotonic() - t0, bound, name)
                self.assertFalse([s for s in result["surfaces"] if s["ids"]], name)

    def test_a_long_python_or_name_line_is_skipped_quickly(self):          # the small twin of the full-size proof below
        self.check_python_cases(256 * 1024, 5)

    @slow_only
    def test_a_full_size_python_or_name_line_is_skipped_quickly(self):
        self.check_python_cases(self.N, 5)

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


class Plan5Surfaces(unittest.TestCase):                                           # plan 5, task 3: MCP servers, CLIs and TUIs, Telegram Mini Apps
    def ecosystem_cases(self):
        """Every entry of the four ecosystem tables as a one-dependency project: (folder, files, surface, framework)."""
        cases = []
        for table, make in ((detect_mod.NPM_SIGNALS, lambda name: {"package.json": json.dumps({"dependencies": {name: "1.0.0"}})}),
                            (detect_mod.PY_SIGNALS, lambda name: {"requirements.txt": name + "==1.0\n"}),
                            (detect_mod.GO_SIGNALS, lambda name: {"go.mod": "module example.com/app\n\nrequire %s v1.0.0\n" % name}),
                            (detect_mod.CARGO_SIGNALS, lambda name: {"Cargo.toml": '[package]\nname = "x"\n\n[dependencies]\n%s = "1"\n' % name})):
            for name, wanted in table.items():
                folder = "case-%d" % len(cases)
                cases.append((folder, {folder + "/" + rel: text for rel, text in make(name).items()}, name, wanted))
        return cases

    def test_detect_gives_ids_mcp_and_the_new_frameworks(self):
        cases = self.ecosystem_cases()
        root = make_project(self, {rel: text for _, files, _, _ in cases for rel, text in files.items()})
        got = triples(detect(root))
        for folder, _, name, wanted in cases:
            for surface, framework in wanted:
                self.assertIn((surface, framework, folder), got, "%s should give %s/%s" % (name, surface, framework))
        new = {"fastmcp": ("mcp", "mcp-ts"), "mcp-framework": ("mcp", "mcp-ts"), "commander": ("cli", "commander"), "yargs": ("cli", "yargs"),
               "ink": ("cli", "ink"), "@tma.js/bridge": ("telegram", "mini-app"), "@telegram-apps/sdk-react": ("telegram", "mini-app")}
        for name, row in new.items():
            self.assertIn(row, detect_mod.NPM_SIGNALS[name], name)
        for name, row in {"argcomplete": ("cli", "argcomplete"), "textual": ("cli", "textual")}.items():
            self.assertIn(row, detect_mod.PY_SIGNALS[name], name)
        self.assertIn(("cli", "urfave-cli"), detect_mod.GO_SIGNALS["github.com/urfave/cli/v3"])
        self.assertIn(("cli", "bubbletea"), detect_mod.GO_SIGNALS["github.com/charmbracelet/bubbletea"])
        self.assertIn(("cli", "ratatui"), detect_mod.CARGO_SIGNALS["ratatui"])
        self.assertNotIn("github.com/urfave/cli/v2", detect_mod.GO_SIGNALS)       # only v3 has a completion probe (ruling PF-30)

    def test_the_server_name_comes_from_the_package_the_project_declares(self):
        r = detect(make_project(self, {
            "ts/package.json": json.dumps({"name": "@acme/shop-mcp", "dependencies": {"@modelcontextprotocol/sdk": "1", "commander": "12"}, "bin": {"shop": "dist/cli.js"}}),
            "py/pyproject.toml": '[project]\nname = "acme.shop_mcp"\ndependencies = ["mcp>=1.2", "argcomplete"]\n',
            "cfg/setup.cfg": "[metadata]\nname = shop-mcp\n",
            "cfg/requirements.txt": "fastmcp\n",
            "poetry/pyproject.toml": '[tool.poetry]\nname = "poetry-mcp"\n[tool.poetry.dependencies]\nmcp = "1"\n',
            "go/go.mod": "module github.com/acme/shop-server/v2\n\ngo 1.22\n\nrequire github.com/mark3labs/mcp-go v0.8.0\n",
            "go2/go.mod": 'module "example.com/plain"\nrequire github.com/modelcontextprotocol/go-sdk v1.0.0\n',
            "anon/package.json": json.dumps({"dependencies": {"fastmcp": "1"}}),
            "long/package.json": json.dumps({"name": "x" * 65, "dependencies": {"fastmcp": "1"}}),
            "rust/Cargo.toml": '[package]\nname = "shop"\n[dependencies]\nrmcp = "1"\n'}))
        self.assertEqual(entry(r, "mcp", "mcp-ts", "ts")["ids"], {"mcp": "shop-mcp"})       # the unscoped part of an npm name
        self.assertEqual(entry(r, "cli", "node-bin", "ts")["ids"], {"cli": "shop"})
        self.assertEqual(entry(r, "cli", "commander", "ts")["ids"], {"cli": "shop"})
        self.assertEqual(entry(r, "mcp", "mcp-python", "py")["ids"], {"mcp": "acme.shop_mcp"})
        self.assertEqual(entry(r, "mcp", "mcp-python", "cfg")["ids"], {"mcp": "shop-mcp"})   # `[metadata] name` of setup.cfg, beside a requirements.txt that names the SDK
        self.assertEqual(entry(r, "mcp", "mcp-python", "poetry")["ids"], {"mcp": "poetry-mcp"})
        self.assertEqual(entry(r, "mcp", "mcp-go", "go")["ids"], {"mcp": "shop-server"})     # the last element, without the major-version suffix
        self.assertEqual(entry(r, "mcp", "mcp-go", "go2")["ids"], {"mcp": "plain"})
        self.assertEqual(entry(r, "mcp", "mcp-ts", "anon")["ids"], {})
        self.assertEqual(entry(r, "mcp", "mcp-ts", "long")["ids"], {})                       # a name a scope target would refuse is not offered
        self.assertEqual(entry(r, "mcp", "mcp-rust", "rust")["ids"], {})

    def test_setup_cfg_alone_names_the_project_it_declares(self):
        r = detect(make_project(self, {"setup.cfg": "[metadata]\nname = shop-mcp\n[options]\ninstall_requires =\n    fastmcp\n"}))
        self.assertEqual(entry(r, "mcp", "mcp-python")["ids"], {"mcp": "shop-mcp"})

    def argparse_paths(self, files):
        r = detect(make_project(self, files))
        return sorted((s["path"], [e["file"] for e in s["evidence"]]) for s in r["surfaces"] if s["framework"] == "argparse")

    def test_argcomplete_and_argparse_are_found_and_attributed_to_their_project(self):       # ruling PF-30
        files = {
            "pyproject.toml": '[project]\nname = "acme"\ndependencies = ["argcomplete"]\n[project.scripts]\nacme-cli = "acme.main:run"\n',
            "src/acme/main.py": '"""The CLI."""\nimport os\nimport argparse\n',
            "src/acme/other.py": "from argparse import ArgumentParser\n",
            "src/acme/third.py": "import sys, argparse\n",                                    # a list of imports is not read
            "src/acme/plain.py": "import os\n# import argparse\nx = 'import argparse'\n",
            "src/acme/lookalike.py": "import argparse_ext\nimport argparse2\n",
            "tests/test_main.py": "import argparse\n",
            "docs/conf.py": "import argparse\n",
            "scripts/run.py": "import argparse\n",
            "api/pyproject.toml": '[project]\nname = "api"\ndependencies = ["fastapi"]\n',
            "api/tool.py": "import argparse as ap\n"}
        r = detect(make_project(self, files))
        self.assertEqual(self.argparse_paths(files), [(".", ["src/acme/main.py", "src/acme/other.py"])])      # `api` declares nothing: no surface
        self.assertTrue(all(e["signal"] == "py:import-argparse" for s in r["surfaces"] if s["framework"] == "argparse" for e in s["evidence"]))
        self.assertEqual(entry(r, "cli", "argparse", ".")["ids"], {"cli": "acme-cli"})         # the project's own script names it
        self.assertEqual(entry(r, "cli", "argcomplete", ".")["evidence"], [{"file": "pyproject.toml", "signal": "py:argcomplete"}])
        self.assertEqual(entry(r, "cli", "argcomplete", ".")["ids"], {"cli": "acme-cli"})
        self.assertNotIn("cli", {s["surface"] for s in detect(make_project(self, {"x.py": "print(1)\n", "a/b.py": "import os\n"}))["surfaces"]})

    def test_an_argparse_import_without_a_declared_program_makes_no_surface(self):
        """The shape of a Flask project: helper scripts import argparse, nothing declares a CLI."""
        flask = {"requirements.txt": "flask\n", "app/__init__.py": "", "app/views.py": "import argparse\n", "app/main_helpers.py": "import argparse\n",
                 "scripts/seed.py": "import argparse\n", "script/s.py": "import argparse\n", "tools/gen.py": "import argparse\n",
                 "migrations/m.py": "import argparse\n", "setup.py": "import argparse\n", "manage.py": "import argparse\n",
                 "conftest.py": "import argparse\n", "noxfile.py": "import argparse\n", "bench/b.py": "import argparse\n",
                 "benchmarks/b.py": "import argparse\n", "third_party/x.py": "import argparse\n", "docs/conf.py": "import argparse\n",
                 "main.py": "import os\n", "utils/gen.py": "import argparse\n"}      # main.py is at the root, the import is in another folder
        self.assertEqual(triples(detect(make_project(self, flask))), {("api", "flask", ".")})
        self.assertEqual(self.argparse_paths({"tool.py": "import argparse\n"}), [])
        self.assertEqual(detect(make_project(self, {"tool.py": "import argparse\n"}))["surfaces"], [])

    def test_each_corroboration_gives_an_argparse_surface(self):
        imports = "import argparse\n"
        cases = {
            "project.scripts": {"pyproject.toml": '[project]\nname = "a"\n[project.scripts]\na = "a.m:main"\n', "a/x.py": imports},
            "poetry scripts": {"pyproject.toml": '[tool.poetry]\nname = "a"\n[tool.poetry.scripts]\na = "a.m:main"\n', "a/x.py": imports},
            "setup.cfg console_scripts": {"setup.cfg": "[options.entry_points]\nconsole_scripts =\n    a = a.m:main\n", "a/x.py": imports},
            "package __main__.py": {"a/__init__.py": "", "a/__main__.py": "from .x import main\n", "a/x.py": imports},
            "package cli.py": {"a/__init__.py": "", "a/cli.py": imports},
            "package main.py under src": {"src/a/__init__.py": "", "src/a/main.py": imports},
            "root main.py": {"main.py": imports},
            "root cli.py": {"cli.py": imports},
            "root __main__.py": {"__main__.py": imports},
        }
        for name, files in cases.items():
            with self.subTest(name):
                got = self.argparse_paths(files)
                self.assertEqual(len(got), 1, got)
                self.assertEqual(got[0][0], ".")
        poetry = detect(make_project(self, cases["poetry scripts"]))
        self.assertEqual(entry(poetry, "cli", "python-scripts")["ids"], {"cli": "a"})            # the poetry script names the CLI
        for name, files in {
            "no __init__ in the package folder": {"a/main.py": imports},
            "a nested package": {"a/__init__.py": "", "a/sub/__init__.py": "", "a/sub/main.py": imports},
            "marker in another folder": {"a/__init__.py": "", "a/main.py": "import os\n", "a/sub/x.py": imports},
            "a marker without the import": {"main.py": "import os\n", "other.py": "import sys\n"},
            "a marker name that is not one": {"a/__init__.py": "", "a/mainx.py": imports, "a/app.py": imports}}.items():
            with self.subTest(name):
                self.assertEqual(self.argparse_paths(files), [], name)

    def test_an_excluded_folder_or_file_gives_no_argparse_surface_even_when_the_project_declares_a_program(self):
        declared = {"pyproject.toml": '[project]\nname = "a"\n[project.scripts]\na = "a.m:main"\n'}
        for path in ("scripts/run.py", "script/run.py", "tools/gen.py", "bench/b.py", "benchmarks/b.py", "bench_x/b.py", "migrations/m.py", "third_party/x.py",
                     "site-packages/x.py", ".tox/x.py", ".nox/x.py", "a/tests/t.py", "tests/t.py", "docs/conf.py", "examples/e.py", "setup.py", "conftest.py",
                     "noxfile.py", "manage.py", "a/manage.py", "a/scripts/x.py"):
            with self.subTest(path):
                self.assertEqual(self.argparse_paths({**declared, path: "import argparse\n"}), [], path)
        self.assertEqual(self.argparse_paths({**declared, "a/real.py": "import argparse\n"}), [(".", ["a/real.py"])])       # the same project, a product folder: found
        self.assertEqual(self.argparse_paths({"scripts/main.py": "import argparse\n", "main.py": "import os\n"}), [])         # a marker inside an excluded folder marks nothing

    def test_an_import_after_the_first_16_kib_is_not_looked_for(self):
        late = "x = 1\n" * 4000 + "import argparse\n"
        self.assertGreater(len(late), detect_mod.IMPORT_BYTES)
        self.assertEqual(detect(make_project(self, {"main.py": late}))["surfaces"], [])
        self.assertEqual(len(detect(make_project(self, {"main.py": "# " + "x" * 8000 + "\nimport argparse\n"}))["surfaces"]), 1)

    def test_every_cli_framework_detect_can_name_has_a_discovery_mode(self):                  # ruling PF-30: click and typer are help-only
        frameworks = {framework for table in (detect_mod.NPM_SIGNALS, detect_mod.PY_SIGNALS, detect_mod.GO_SIGNALS, detect_mod.CARGO_SIGNALS)
                      for rows in table.values() for surface, framework in rows if surface == "cli"}
        frameworks |= {"argparse", "python-scripts", "node-bin"}                                # the cli entries detect.py makes in code
        self.assertEqual(frameworks - set(detect_mod.CLI_DISCOVERY), set())
        self.assertEqual(set(detect_mod.CLI_DISCOVERY) - frameworks, set())                     # no mode for a framework nobody can name
        self.assertEqual({detect_mod.CLI_DISCOVERY[n] for n in ("click", "typer")}, {"help-only"})
        self.assertEqual({n: detect_mod.CLI_DISCOVERY[n] for n in ("cobra", "argcomplete", "urfave-cli", "clap")},
                         {"cobra": "cobra-complete", "argcomplete": "argcomplete", "urfave-cli": "urfave-completion", "clap": "clap-registration"})
        self.assertEqual({detect_mod.CLI_DISCOVERY[n] for n in ("ink", "bubbletea", "ratatui", "textual")}, {"tui"})
        self.assertLessEqual(set(detect_mod.CLI_DISCOVERY.values()), {"cobra-complete", "argcomplete", "urfave-completion", "clap-registration", "help-only", "tui"})

    def test_the_draft_of_a_detected_server_and_cli_names_them_and_waits_for_the_human(self):
        root = make_project(self, {"package.json": json.dumps({"name": "@acme/shop-mcp", "dependencies": {"fastmcp": "1"}, "bin": {"shop": "dist/cli.js"}})})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        draft = (root / ".deep-qa/scope.draft.yml").read_text()
        self.assertIn("    kind: mcp\n    match: shop-mcp\n", draft)
        self.assertIn("    kind: cli\n    match: shop\n", draft)
        self.assertEqual(draft.count("run: [CHANGE-ME]"), 2)
        self.assertEqual(draft.count("service: CHANGE-ME"), 2)
        self.assertFalse((root / ".deep-qa/scope.yml").exists())


SDK_IMPORT = 'import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";\n'
SHOP_PACKAGE = json.dumps({"name": "acme-shop", "dependencies": {"next": "15", "@modelcontextprotocol/sdk": "1"}})


def mcp_routes(result):
    return [s for s in result["surfaces"] if s["framework"] == "mcp-route"]


class RouteServedMcp(unittest.TestCase):
    """A web app may serve an MCP endpoint from a route handler that imports the MCP SDK (the `mcp-route` entry)."""

    def one(self, files):
        found = mcp_routes(detect(make_project(self, files)))
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_next_app_router_route_file_is_an_http_endpoint_at_its_folder(self):
        for file, url in (("app/mcp/route.ts", "/mcp"), ("src/app/mcp/route.ts", "/mcp"), ("app/route.js", "/"),
                          ("src/app/(rpc)/mcp/route.tsx", "/mcp"), ("app/api/[transport]/route.ts", "/api/CHANGE-ME")):
            with self.subTest(file):
                e = self.one({"package.json": SHOP_PACKAGE, file: SDK_IMPORT + "export async function POST() {}\n"})
                self.assertEqual((e["surface"], e["path"], e["ids"]), ("mcp", ".", {"mcp_path": url, "mcp": "acme-shop"}))
                self.assertEqual(e["evidence"], [{"file": file, "signal": "route:next-app"}])

    def test_the_route_of_a_package_in_a_monorepo_belongs_to_that_package(self):
        e = self.one({"apps/web/package.json": json.dumps({"name": "web", "dependencies": {"next": "15"}}),
                      "apps/web/app/mcp/route.ts": SDK_IMPORT, "package.json": '{"name": "root"}'})
        self.assertEqual((e["path"], e["ids"]), ("apps/web", {"mcp_path": "/mcp", "mcp": "web"}))

    def test_a_route_file_outside_an_app_folder_or_in_a_private_one_is_no_next_route(self):
        for file in ("server/mcp/route.ts", "app/_internal/route.ts", "app/@slot/route.ts"):
            with self.subTest(file):
                self.assertEqual(mcp_routes(detect(make_project(self, {"package.json": SHOP_PACKAGE, file: SDK_IMPORT}))), [])

    def test_pages_router_api_file(self):
        for file, url in (("pages/api/mcp.ts", "/api/mcp"), ("src/pages/api/mcp/index.js", "/api/mcp"), ("pages/api/rpc/[name].ts", "/api/rpc/CHANGE-ME")):
            with self.subTest(file):
                e = self.one({"package.json": SHOP_PACKAGE, file: 'const { Server } = require("@modelcontextprotocol/sdk/server/index.js");\n'})
                self.assertEqual((e["ids"]["mcp_path"], e["evidence"][0]), (url, {"file": file, "signal": "route:next-pages"}))
        self.assertEqual(mcp_routes(detect(make_project(self, {"package.json": SHOP_PACKAGE, "pages/mcp.ts": SDK_IMPORT}))), [])   # not under pages/api

    def test_express_hono_and_fastify_files_that_mount_a_path(self):
        cases = {
            "express": ('import express from "express";\nconst app = express();\napp.get("/health", (_q, r) => r.send("ok"));\napp.post("/mcp", handler);\n', "/mcp"),
            "hono": ('import { Hono } from "hono";\nconst app = new Hono();\napp.all("/rpc/mcp", (c) => handler(c));\n', "/rpc/mcp"),
            "fastify": ('const fastify = require("fastify")();\nfastify.route({ method: "POST", url: "/tools/mcp", handler });\n', "/tools/mcp"),
        }
        for framework, (body, url) in cases.items():
            with self.subTest(framework):
                e = self.one({"package.json": '{"name": "acme-shop"}', "server/index.ts": SDK_IMPORT + body})
                self.assertEqual((e["ids"]["mcp_path"], e["evidence"]), (url, [{"file": "server/index.ts", "signal": "route:%s" % framework}]))
        e = self.one({"package.json": '{"name": "acme-shop"}', "src/main.ts": SDK_IMPORT + 'import { serve } from "@hono/node-server";\nconst app = new Hono();\napp.use("/mcp", h);\n'})
        self.assertEqual(e["evidence"][0]["signal"], "route:hono")

    def test_a_file_that_mounts_several_paths_none_named_mcp_leaves_the_path_to_the_human(self):
        e = self.one({"package.json": '{"name": "acme-shop"}', "api.ts": SDK_IMPORT + 'import express from "express";\napp.get("/a", h);\napp.post("/b", h);\n'})
        self.assertEqual(e["ids"]["mcp_path"], "/CHANGE-ME")
        e = self.one({"package.json": '{"name": "acme-shop"}', "api.ts": SDK_IMPORT + 'import express from "express";\napp.get("/only", h);\n'})
        self.assertEqual(e["ids"]["mcp_path"], "/only")

    def test_a_mention_of_the_sdk_is_no_endpoint(self):
        comment = '// import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";\nexport async function POST() {}\n'
        block = '/*\nimport { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";\n*/\nexport async function POST() {}\n'
        quoted = 'const doc = "see @modelcontextprotocol/sdk for the server";\nexport async function POST() {}\n'
        no_import = 'export async function POST() { return new Response("mcp") }\n'
        for name, body in (("line comment", comment), ("block comment", block), ("a string", quoted), ("no import", no_import)):
            with self.subTest(name):
                files = {"package.json": SHOP_PACKAGE, "app/mcp/route.ts": body, "server.ts": body + 'import express from "express";\napp.post("/mcp", h);\n'}
                self.assertEqual(mcp_routes(detect(make_project(self, files))), [])
        no_mount = {"package.json": SHOP_PACKAGE, "server.ts": SDK_IMPORT + 'import express from "express";\nconst app = express();\n'}
        self.assertEqual(mcp_routes(detect(make_project(self, no_mount))), [])                      # a stdio server that happens to use express: no path, no endpoint
        self.assertEqual(mcp_routes(detect(make_project(self, {"package.json": SHOP_PACKAGE, "server.ts": 'import express from "express";\napp.post("/mcp", h);\n'}))), [])

    def test_test_files_and_example_folders_are_not_endpoints(self):
        for file in ("tests/app/mcp/route.ts", "app/mcp/route.test.ts", "examples/app/mcp/route.ts", "src/server.spec.ts"):
            with self.subTest(file):
                files = {"package.json": SHOP_PACKAGE, file: SDK_IMPORT + 'import express from "express";\napp.post("/mcp", h);\n'}
                self.assertEqual(mcp_routes(detect(make_project(self, files))), [])

    def test_the_import_must_be_inside_the_first_16_kib(self):
        late = "const x = 1;\n" * 2000 + SDK_IMPORT
        self.assertGreater(len(late), detect_mod.IMPORT_BYTES)
        self.assertEqual(mcp_routes(detect(make_project(self, {"package.json": SHOP_PACKAGE, "app/mcp/route.ts": late}))), [])

    def test_at_most_max_route_reads_source_files_are_read(self):
        files = {"package.json": SHOP_PACKAGE, "app/mcp/route.ts": SDK_IMPORT}
        for n in range(6):
            files["a%d/x.ts" % n] = "export {}\n"
        original = detect_mod.MAX_ROUTE_READS
        detect_mod.MAX_ROUTE_READS = 3
        self.addCleanup(setattr, detect_mod, "MAX_ROUTE_READS", original)
        self.assertEqual(mcp_routes(detect(make_project(self, files))), [])                          # the folders are walked breadth first: the route is the fifth read

    def test_the_draft_is_an_http_target_that_waits_for_the_service_and_the_port(self):
        root = make_project(self, {"package.json": SHOP_PACKAGE, "src/app/mcp/route.ts": SDK_IMPORT})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        draft = (root / ".deep-qa/scope.draft.yml").read_text()
        self.assertIn("    kind: mcp\n    match: acme-shop\n    env: local\n    classes: [observe, mutate, active-scan]\n"
                      "    transport: http\n    service: CHANGE-ME\n    port: CHANGE-ME\n    path: /mcp\n", draft)
        self.assertEqual(draft.count("kind: mcp"), 1)                                             # the SDK in package.json names the same server: one target
        self.assertNotIn("run: [CHANGE-ME]", draft)
        import scope as scope_mod
        s = scope_mod.parse_scope(draft, {})
        named = [e for e in s.errors if "(mcp)" in e]
        self.assertEqual(sorted(e.split(": ", 1)[1].split(" still")[0] for e in named), ["port", "service"])
        self.assertTrue(all("CHANGE-ME" in e for e in named), named)
        done = scope_mod.parse_scope(draft.replace("service: CHANGE-ME", "service: web").replace("port: CHANGE-ME", "port: 3000"), {})
        self.assertEqual(done.errors, ())
        mcp = [t for t in done.targets if t.kind == "mcp"][0]
        self.assertEqual((mcp.transport, mcp.service, mcp.port, mcp.path, mcp.run), ("http", "web", 3000, "/mcp", ()))

    def test_a_dynamic_segment_keeps_the_path_unconfirmed(self):
        root = make_project(self, {"package.json": SHOP_PACKAGE, "app/api/[transport]/route.ts": SDK_IMPORT})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        draft = (root / ".deep-qa/scope.draft.yml").read_text()
        self.assertIn("    path: /api/CHANGE-ME\n", draft)
        import scope as scope_mod
        errors = scope_mod.parse_scope(draft.replace("service: CHANGE-ME", "service: web").replace("port: CHANGE-ME", "port: 3000"), {}).errors
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("path still holds CHANGE-ME", errors[0])

    def test_without_a_route_the_draft_is_unchanged(self):
        import scope as scope_mod
        text = scope_mod.draft_text({"project": "acme-shop", "surfaces": [{"surface": "mcp", "framework": "mcp-ts", "path": ".", "ids": {"mcp": "acme-mcp"}}]})
        self.assertIn("    run: [CHANGE-ME]\n    service: CHANGE-ME\n", text)
        self.assertNotIn("transport", text.split("targets:")[1])

    def test_a_hostile_path_in_the_surfaces_file_is_not_written(self):
        import scope as scope_mod
        for bad in ("/a b", "/../x", "x", "/a\nkind: host", "//x", "/" + "a" * 200, 5):
            text = scope_mod.draft_text({"surfaces": [{"surface": "mcp", "path": ".", "ids": {"mcp": "acme-mcp", "mcp_path": bad}}]})
            self.assertNotIn("transport", text.split("targets:")[1], bad)


SPEC_NEXT = "export async function GET() { return Response.json({ openapi: '3.0.0' }); }\n"


def spec_routes(result):
    return [s for s in result["surfaces"] if s["surface"] == "api" and any(ev["signal"] == "route:openapi" for ev in s["evidence"])]


class RouteServedOpenapi(unittest.TestCase):
    """A route folder or a handler that serves the OpenAPI document is an `api` surface with the evidence `route:openapi`."""

    def one(self, files):
        found = spec_routes(detect(make_project(self, files)))
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_a_route_folder_named_like_the_document(self):
        for file, url in (("app/openapi.json/route.ts", "/openapi.json"), ("src/app/api/swagger.json/route.js", "/api/swagger.json"),
                          ("app/(docs)/openapi.yaml/route.ts", "/openapi.yaml")):
            with self.subTest(file):
                e = self.one({"package.json": '{"name": "acme-shop"}', file: SPEC_NEXT})
                self.assertEqual((e["framework"], e["ids"], e["evidence"]), ("openapi", {"openapi_path": url}, [{"file": file, "signal": "route:openapi"}]))

    def test_a_pages_router_file_named_like_the_document(self):
        e = self.one({"package.json": '{"name": "acme-shop"}', "pages/api/openapi.json.ts": SPEC_NEXT})
        self.assertEqual((e["ids"], e["evidence"][0]["signal"]), ({"openapi_path": "/api/openapi.json"}, "route:openapi"))
        self.assertEqual(spec_routes(detect(make_project(self, {"package.json": "{}", "lib/openapi.json.ts": SPEC_NEXT}))), [])    # not a route

    def test_a_handler_for_the_path(self):
        cases = {"server.ts": ('app.get("/openapi.json", (_q, r) => r.json(spec));\n', "/openapi.json"),
                 "api/docs.js": ("router.get('/v1/swagger.json', serve);\n", "/v1/swagger.json"),
                 "app.py": ('@app.route("/openapi.json")\ndef spec():\n    return {}\n', "/openapi.json"),
                 "hono.ts": ('const app = new Hono();\napp.all(`/swagger.yaml`, (c) => c.text(y));\n', "/swagger.yaml")}
        for file, (body, url) in cases.items():
            with self.subTest(file):
                e = self.one({"package.json": '{"name": "acme-shop"}', file: body})
                self.assertEqual((e["ids"], e["evidence"]), ({"openapi_path": url}, [{"file": file, "signal": "route:openapi"}]))

    def test_a_client_a_comment_or_a_mention_is_no_handler(self):
        py_only = {"python comment": '# @app.route("/openapi.json")\n'}
        ts_only = {"line comment": '// app.get("/openapi.json", h);\n', "block comment": '/*\napp.get("/openapi.json", h);\n*/\n'}
        both = {"axios": 'const spec = await axios.get("/openapi.json");\n', "fetch client": 'client.get("/openapi.json");\nrequests.get("/swagger.json")\n',
                "another path": 'app.get("/docs", h);\napp.get("/openapi", h);\n', "no call": 'const url = "/openapi.json";\n',
                "a longer name": 'widget("/openapi.json");\n'}
        cases = [(n, "server.py", b) for n, b in {**py_only, **both}.items()] + [(n, "server.ts", b) for n, b in {**ts_only, **both}.items()]
        for name, file, body in cases:
            with self.subTest("%s %s" % (name, file)):
                self.assertEqual(spec_routes(detect(make_project(self, {"package.json": "{}", file: body}))), [])

    def test_tests_and_examples_are_not_routes(self):
        for file in ("tests/server.ts", "examples/app/openapi.json/route.ts", "server.test.ts"):
            with self.subTest(file):
                self.assertEqual(spec_routes(detect(make_project(self, {"package.json": "{}", file: 'app.get("/openapi.json", h);\n'}))), [])

    def test_the_draft_says_the_document_is_fetched_from_the_running_stack(self):
        root = make_project(self, {"package.json": '{"name": "acme-shop", "dependencies": {"next": "15"}}', "app/openapi.json/route.ts": SPEC_NEXT})
        r = run_py(DETECT_PY, "--root", str(root), "--draft", cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        draft = (root / ".deep-qa/scope.draft.yml").read_text()
        self.assertIn("# api: a route of the project serves its OpenAPI document at /openapi.json. Fetch it from the running stack at that path; never read it from a file.\n", draft)
        import scope as scope_mod
        self.assertEqual(scope_mod.parse_scope(draft, {}).errors, ())                               # a hint is a comment: the scope is still valid
        plain = make_project(self, {"package.json": '{"dependencies": {"next": "15"}}'})
        run_py(DETECT_PY, "--root", str(plain), "--draft", cwd=plain)
        self.assertNotIn("# api:", (plain / ".deep-qa/scope.draft.yml").read_text())

    def test_a_hostile_path_in_the_surfaces_file_is_not_written(self):
        import scope as scope_mod
        for bad in ("/a\nkind: host", "x", "/../x", 5, "/a b"):
            text = scope_mod.draft_text({"surfaces": [{"surface": "api", "path": ".", "ids": {"openapi_path": bad}}]})
            self.assertNotIn("# api:", text, bad)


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
