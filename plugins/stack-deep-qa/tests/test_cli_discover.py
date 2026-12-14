"""Plan 5, task 10: `cli_discover.py`, the command tree of the CLI under test.

No test starts Docker or a target: the `RUNNER` seam answers what the guard command would have run (the recorded argument lists are read), and the parsers are fed the fixtures under
`tests/fixtures/cli/`. A probe's command is built by the real `target_run.argv`, and read by the real guard reader (`tools.required_class`) and gate (`qa_guard._gate`), never by a fake judge.
The ast-grep rules are not run here (no ast-grep binary and no Docker in the default suite): their output is read from fixtures written to the documented shape, and the live match is Task 19's."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import *  # noqa: F401,F403
import cli_discover
import cmdkit
import detect
import provision
import qa_guard
import scope_yaml
import target_run
import tools
from scope import _DRAFT_HEADER
from test_target_run import fixture_lock

RUN = "20261204-101500-abcd"
FIX = FIXTURES / "cli"
AST = FIXTURES / "astgrep" / "cli"
IMAGE_ID = "sha256:" + "ab" * 32
CLASSES = ["observe", "mutate", "active-scan"]


def fixture(name):
    return (FIX / name).read_text(encoding="utf-8")


def scope_text(binary=True):
    target = {"id": "cli-shopctl", "kind": "cli", "match": "shopctl", "env": "local", "classes": CLASSES, "run": ["shopctl"]}
    target.update({"binary": "dist/shopctl"} if binary else {"service": "shop"})
    doc = {"version": 1, "project": "acme-shop", "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": [target]}
    return _DRAFT_HEADER + "\n" + scope_yaml.dumps(doc)


COBRA_TREE = {
    (): ("root", ["completion", "config", "help", "serve"]),
    ("config",): ("config", ["get"]),
}


class Fake:
    """The runner seam: answers by the target's own words (what follows the image in the `docker run`), remembers every call."""

    def __init__(self):
        self.calls = []
        self.by_words = {}
        self.default = (0, "", "")
        self.rm = []

    def reply(self, words, code=0, out="", err=""):
        self.by_words[tuple(words)] = (code, out, err)

    def target_calls(self):
        return [c for c in self.calls if c["words"] is not None]

    def __call__(self, argv, **kw):
        argv = [str(a) for a in argv]
        record = {"argv": argv, "kw": kw, "words": None, "env": {}, "docker": None}
        self.calls.append(record)
        if "--" in argv and "qa_guard.py" in " ".join(argv[:3]):
            inner = argv[argv.index("--") + 1:]
            record["docker"] = inner
            index = next(i for i, a in enumerate(inner) if a.startswith("--entrypoint="))
            record["words"] = [inner[index].split("=", 1)[1]] + inner[index + 2:]
            record["env"] = {inner[i + 1].split("=", 1)[0]: inner[i + 1].split("=", 1)[1] for i, a in enumerate(inner) if a == "-e" and "=" in inner[i + 1]}
            program_args = tuple(inner[index + 2:])
            return self.by_words.get(program_args, self.default)
        if argv[:3] == ["docker", "rm", "-f"]:
            self.rm.append(argv[3])
            return 0, "", ""
        if argv[:2] == ["docker", "ps"]:
            return 0, "abcdef123456\n", ""
        if argv[:2] == ["docker", "inspect"]:
            return 0, IMAGE_ID + "\n", ""
        return 0, "", ""


class Base(unittest.TestCase):
    def setUp(self):
        self.lock = fixture_lock()
        self.root = make_project(self, {".deep-qa/scope.yml": scope_text(), "dist/shopctl": "#!/bin/sh\n", "src/app.py": "print(1)\n"})
        os.chmod(self.root / "dist/shopctl", 0o755)
        self.run_dir = self.root / ".deep-qa/runs" / RUN
        (self.run_dir / "cli").mkdir(parents=True)
        confirm_scope(self.root, RUN)
        self.fake = Fake()
        self.notes = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(cli_discover, "RUNNER", self.fake).start()
        mock.patch.object(cmdkit, "ledger_note", lambda root, run, detail, surface: self.notes.append((surface, dict(detail)))).start()
        mock.patch.object(provision.os, "fchown", lambda fd, uid, gid: None).start()
        self.out, self.err = io.StringIO(), io.StringIO()

    def ctx(self, framework=None, **kw):
        launch = target_run.Launch(name="shopctl", run=("shopctl",), binary="dist/shopctl")
        return cli_discover.Ctx(self.root, RUN, self.run_dir, launch, self.lock, os.environ, None, framework, **kw)

    def main(self, *args):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli_discover.main(["--root", str(self.root), *args])

    def tree_doc(self):
        return json.loads((self.run_dir / "cli/tree.json").read_text())

    def nodes(self, doc=None):
        return {tuple(n["path"]): n for n in (doc or self.tree_doc())["nodes"]}

    def cobra(self):
        """A Cobra CLI answering `__complete` and `--help` for the root, `config`, `config get` and `serve`."""
        f = self.fake
        f.reply(["__complete", ""], out=fixture("cobra-complete.txt"))
        f.reply(["__complete", "-"], out=fixture("cobra-complete-flags.txt"))
        f.reply(["--help"], out=fixture("help-root.txt"))
        for leaf in (("completion",), ("help",), ("config", "get")):
            f.reply(["__complete", *leaf, ""], out=":4\n")
            f.reply(["__complete", *leaf, "-"], out="--help\thelp\n:4\n")
            f.reply([*leaf, "--help"], out="Usage:\n  shopctl %s\n\nFlags:\n  -h, --help   help\n" % " ".join(leaf))
        f.reply(["__complete", "config", ""], out="get\tRead a key\n:4\n")
        f.reply(["__complete", "config", "-"], out="--help\thelp\n:4\n")
        f.reply(["config", "--help"], out="Usage:\n  shopctl config [command]\n\nAvailable Commands:\n  get   Read a key\n\nFlags:\n  -h, --help   help\n")
        f.reply(["__complete", "serve", ""], out="my-dir\n:4\n")                                  # an argument value, not a command
        f.reply(["__complete", "serve", "-"], out=fixture("cobra-complete-flags.txt"))
        f.reply(["serve", "--help"], out=fixture("help-sub.txt"))


class Parsers(Base):
    def test_cobra_output_is_parsed_with_the_directive_bits(self):                      # `:4` is NoFileComp; the stderr line is ignored
        done = cli_discover.parse_cobra_complete(fixture("cobra-complete.txt"), "Completion ended with directive: ShellCompDirectiveNoFileComp\n")
        self.assertEqual(done.directive, 4)
        self.assertEqual(cli_discover.directive_names(done.directive), ["NoFileComp"])
        self.assertEqual(done.items[0], ("completion", "Generate the autocompletion script for the specified shell"))
        self.assertEqual([v for v, _d in done.items], ["completion", "config", "help", "serve"])
        again = cli_discover.parse_cobra_complete("a\tb\n:%d\n" % (1 | 2 | 8 | 16 | 32), "garbage that would not parse")
        self.assertEqual(cli_discover.directive_names(again.directive), ["Error", "NoSpace", "FilterFileExt", "FilterDirs", "KeepOrder"])
        self.assertEqual(cli_discover.parse_cobra_complete("x\n:0").directive, 0)
        self.assertEqual(cli_discover.parse_cobra_complete(":4\n").items, [])
        for bad in ("", "x\ty", "x\n:64", "x\n:abc", "x\n:4\ntrailing", "\n\n"):
            with self.assertRaises(cli_discover.ParseError, msg=bad):
                cli_discover.parse_cobra_complete(bad)
        with self.assertRaises(cli_discover.ParseError):
            cli_discover.parse_cobra_complete("v\n" * (cli_discover.MAX_ITEMS + 1) + ":4")

    def test_argcomplete_candidates_split_on_the_vertical_tab(self):
        self.assertEqual(cli_discover.parse_argcomplete("serve\x0bconfig\x0b--verbose"), ["serve", "config", "--verbose"])
        self.assertEqual(cli_discover.parse_argcomplete(fixture("argcomplete-out.txt"), "%"), ["serve", "config", "--help", "--verbose", "-v"])
        self.assertEqual(cli_discover.parse_argcomplete(""), [])
        self.assertEqual(cli_discover.parse_argcomplete("a\x0b\x0bb\n"), ["a", "b"])
        for bad in ("", "ab", "\x0b\x0b"):
            with self.assertRaises(cli_discover.ParseError, msg=repr(bad)):
                cli_discover.parse_argcomplete("x", bad)

    def test_urfave_v3_appends_the_hidden_flag(self):
        self.assertEqual(cli_discover.probe_argv("urfave-cli", ["config"]), (["config", "--generate-shell-completion"], {}))
        self.assertEqual(cli_discover.probe_argv("urfave-cli", [], last="-"), (["-", "--generate-shell-completion"], {}))
        self.assertEqual(cli_discover.probe_argv("urfave-cli", ["a", "b"], last="-")[0], ["a", "b", "-", "--generate-shell-completion"])
        items = cli_discover.parse_urfave_completion(fixture("urfave-completion.txt"))
        self.assertEqual([n for n, _d in items], ["serve", "config", "help", "h"])
        self.assertEqual(items[0], ("serve", "Run the shop server"))
        self.assertEqual(cli_discover.parse_urfave_completion("plain\nname:with desc\n"), [("plain", ""), ("name", "with desc")])

    def test_the_empty_last_word_is_passed_as_an_argument(self):
        words, env = cli_discover.probe_argv("cobra", ["config", "get"])
        self.assertEqual((words, env), (["__complete", "config", "get", ""], {}))
        self.assertEqual(words[-1], "")
        self.assertEqual(cli_discover.probe_argv("cobra", [], last="-")[0], ["__complete", "-"])
        # and through the real runner command: the empty word is the last word of the `docker run`, after the image, unchanged
        ctx = self.ctx("cobra")
        command = cli_discover.call_command(ctx, words)
        self.assertEqual(command[-4:], ["__complete", "config", "get", ""])
        self.assertEqual(command[command.index(next(a for a in command if a.startswith("--entrypoint="))) + 1:][1:], ["__complete", "config", "get", ""])

    def test_a_probe_asks_only_plain_words_for_a_framework_that_has_one(self):
        for bad in (["-x"], ["a b"], ["a;b"], ["$(x)"], [""], "serve", ["x"] * 7):
            with self.assertRaises(ValueError, msg=bad):
                cli_discover.probe_argv("cobra", bad)
        with self.assertRaises(ValueError):
            cli_discover.probe_argv("cobra", [], last="--")
        for framework in ("click", "typer", "argparse", "commander", "yargs", "textual", "nothing"):
            with self.assertRaises(ValueError, msg=framework):
                cli_discover.probe_argv(framework, [])
        with self.assertRaises(ValueError):
            cli_discover.probe_argv("clap", ["serve"])
        for framework in ("click", "typer", "argparse", "commander", "yargs"):
            self.assertEqual(detect.CLI_DISCOVERY[framework], "help-only")           # Click and typer are help-only (PF-30), as are the three others

    def test_the_argcomplete_probe_is_what_argcompletes_documents(self):
        words, env = cli_discover.probe_argv("argcomplete", ["config"], prog="shopctl")
        self.assertEqual(words, [])
        self.assertEqual(env["_ARGCOMPLETE"], "1")
        self.assertEqual(env["COMP_LINE"], "shopctl config ")
        self.assertEqual(env["COMP_POINT"], str(len("shopctl config ")))
        self.assertEqual(env["_ARGCOMPLETE_STDOUT_FILENAME"], "/scratch/argcomplete.out")
        self.assertEqual(len(env["_ARGCOMPLETE_IFS"]), 1)                              # argcomplete refuses an IFS of any other length
        self.assertEqual(cli_discover.probe_argv("argcomplete", [], last="-", prog="p")[1]["COMP_LINE"], "p -")

    def test_clap_without_the_hook_is_reported_as_not_opted_in(self):
        self.assertTrue(cli_discover.clap_opted_in(fixture("clap-registration.sh")))
        self.assertTrue(cli_discover.clap_opted_in("# a comment\n\n_clap_complete_x() {\n}\n"))
        self.assertTrue(cli_discover.clap_opted_in("complete -F _x x\n"))
        for ordinary in ("", "shopctl 1.0\n", "Usage: shopctl [OPTIONS]\n", "error: unexpected argument\n", "hello world\n"):
            self.assertFalse(cli_discover.clap_opted_in(ordinary), ordinary)
        self.assertEqual(cli_discover.probe_argv("clap", []), ([], {"COMPLETE": "bash"}))
        f = self.fake
        f.reply(["--help"], out=fixture("help-root.txt"))
        f.reply([], out="Usage: shopctl [OPTIONS] <COMMAND>\n")
        f.default = (0, "Usage:\n  shopctl leaf\n\nFlags:\n  -h, --help   help\n", "")
        tree = cli_discover.explore(self.ctx("clap"))
        root = tree.nodes[()]
        self.assertTrue([n for n in root.notes if "not_opted_in" in n], root.notes)
        self.assertNotIn("probe", root.sources)
        self.assertTrue(tree.complete)                                                   # not opting in is an answer, not a failure
        f.reply([], out=fixture("clap-registration.sh"))
        again = cli_discover.explore(self.ctx("clap"))
        self.assertFalse([n for n in again.nodes[()].notes if "not_opted_in" in n])

    def test_help_parsing_covers_the_five_section_headers_and_flag_shapes(self):
        text = ("Usage: tool [options] <input> [extra...]\n\n"
                "Commands:\n  alpha         First\n  beta|b [opts] Second\n  gamma, g      Third\n\n"
                "Available Commands:\n  delta  Fourth\n\n"
                "Subcommands:\n  epsilon  Fifth\n    wrapped description line\n\n"
                "Options:\n  -p, --port <n>       Port\n  -o PATH, --out PATH  Output\n      --[no-]color     Colour\n  -q                   Quiet\n\n"
                "Flags:\n      --level=LEVEL   Level\n  -v, --verbose   Verbose\n\n"
                "Arguments:\n  <input>   The input\n  [extra]   More\n")
        node = cli_discover.parse_help(text)
        self.assertEqual(node.usage, "tool [options] <input> [extra...]")
        self.assertEqual([c for c, _d in node.commands], ["alpha", "beta", "gamma", "delta", "epsilon"])
        self.assertEqual(dict(node.commands)["alpha"], "First")
        names = {f.names: f.value for f in node.flags}
        self.assertEqual(names[("-p", "--port")], "<n>")
        self.assertEqual(names[("-o", "--out")], "PATH")
        self.assertEqual(names[("--color", "--no-color")], None)
        self.assertEqual(names[("-q",)], None)
        self.assertEqual(names[("--level",)], "LEVEL")
        self.assertEqual(names[("-v", "--verbose")], None)
        self.assertEqual([(p.name, p.required) for p in node.positionals], [("input", True), ("extra", False)])
        self.assertFalse(node.empty)
        self.assertTrue(cli_discover.parse_help("").empty)
        self.assertTrue(cli_discover.parse_help("hello there\nthis is not help\n").empty)
        self.assertTrue(cli_discover.parse_help("\x1b[31mnope\x1b[0m").empty)
        root = cli_discover.parse_help(fixture("help-root.txt"))
        self.assertEqual([c for c, _d in root.commands], ["completion", "config", "help", "serve"])
        self.assertEqual({f.names for f in root.flags}, {("--config",), ("-h", "--help"), ("-v", "--verbose")})
        sub = cli_discover.parse_help(fixture("help-sub.txt"))
        by = {f.names: f for f in sub.flags}
        self.assertEqual(by[("-p", "--port")].value, "int")
        self.assertEqual(by[("--timeout",)].value, "SECONDS")
        self.assertEqual(by[("-help",)].names, ("-help",))
        self.assertEqual([(p.name, p.required) for p in sub.positionals], [("dir", True), ("name", False)])
        argparse_text = "usage: tool [-h]\n\npositional arguments:\n  {serve,config}\n    serve   Run it\n    config  Config\n\noptions:\n  -h, --help  show this\n"
        self.assertEqual([c for c, _d in cli_discover.parse_help(argparse_text).commands], ["serve", "config"])
        long = "Options:\n" + "".join("  --flag%d  x\n" % i for i in range(cli_discover.MAX_FLAGS + 50))
        self.assertEqual(len(cli_discover.parse_help(long).flags), cli_discover.MAX_FLAGS)

    def test_dash_h_is_never_used_alone(self):                                            # fixture where -h means host
        host = cli_discover.parse_help(fixture("help-dash-h-host.txt"))
        self.assertEqual({f.names: f.value for f in host.flags}[("-h", "--host")], "<host>")
        f = self.fake
        f.reply(["--help"], out=fixture("help-dash-h-host.txt"))
        tree = cli_discover.explore(self.ctx("click"), depth=2)
        self.assertEqual(tree.nodes[()].flags[0].names, ("-h", "--host"))
        self.assertTrue(f.target_calls())
        for call in f.target_calls():
            self.assertNotIn("-h", call["words"])
            self.assertEqual(call["words"][1:], ["--help"])                               # the one help invocation is `--help`

    def test_a_man_page_is_read_as_roff_and_a_script_is_read_as_text(self):
        man = cli_discover.parse_man(fixture("man-sample.1"))
        self.assertEqual(man.usage, "shopctl [OPTIONS] COMMAND [ARGS]")
        self.assertEqual([c for c, _d in man.commands], ["serve", "config"])               # the SEE ALSO of another tool is not a command
        flags = {f.names: f.value for f in man.flags}
        self.assertEqual(flags[("-v", "--verbose")], None)
        self.assertEqual(flags[("-p", "--port")], "PORT")
        self.assertEqual(flags[("--config",)], "FILE")
        self.assertTrue(cli_discover.parse_man(".Dd December 1, 2026\n.Nm tool\n.Sh NAME\n").empty)                  # mdoc is not read, and says so by being empty
        found = cli_discover.parse_completion(fixture("completion.bash"))
        self.assertEqual(sorted(found), [(), ("config",), ("config", "get"), ("help",), ("serve",)])
        self.assertEqual([c for c, _d in found[()].commands], ["config", "serve", "help"])
        self.assertEqual({n for f in found[("serve",)].flags for n in f.names}, {"--port", "-p", "--tls-cert"})
        self.assertEqual([c for c, _d in found[("config",)].commands], ["get"])
        clap = ('case "${cmd}" in\n    shopctl)\n        opts="-h -V --help --version add remove help"\n        ;;\n    shopctl__add)\n        opts="-f --force -h --help <PATH>"\n        ;;\nesac\n')
        parsed = cli_discover.parse_completion(clap)
        self.assertEqual(sorted(parsed), [(), ("add",), ("help",), ("remove",)])
        self.assertEqual({n for f in parsed[("add",)].flags for n in f.names}, {"-f", "--force", "-h", "--help"})
        fish = ("complete -c shopctl -n '__fish_use_subcommand' -f -a serve -d 'Run it'\n"
                "complete -c shopctl -n '__fish_seen_subcommand_from serve' -l port -s p -d 'Port'\n")
        parsed = cli_discover.parse_completion(fish, "fish")
        self.assertEqual([c for c, _d in parsed[()].commands], ["serve"])
        self.assertEqual({n for f in parsed[("serve",)].flags for n in f.names}, {"--port", "-p"})
        self.assertEqual(cli_discover.parse_completion("whatever\n", "zsh"), {})
        self.assertEqual(cli_discover.parse_completion("not a script", "bash"), {})


class Static(Base):
    def add_files(self):
        files = {"completions/shopctl.bash": fixture("completion.bash"), "man/shopctl.1": fixture("man-sample.1"), "man/shopctl-serve.1": fixture("man-sample.1").replace("SHOPCTL", "SHOPCTL-SERVE"),
                 "data/notes.1": "a data file that is not a man page\n", "completions/_shopctl": "#compdef shopctl\n", "node_modules/x/y.bash": "skipped\n",
                 "docs/cli.md": "# CLI\n\n```\nUsage: shopctl [options] <thing>\n\nOptions:\n  --docflag  from the docs\n```\n"}
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text, encoding="utf-8")
        return self.root

    def test_static_artifacts_are_read_before_anything_is_run(self):                       # a shipped completion script and a man page, zero runner calls
        project = self.add_files()
        marker = project / "completions" / "ran"
        (project / "completions" / "evil.bash").write_text("touch %s\n_x() { last_command=\"x\"; }\n" % marker)
        runner = mock.Mock(side_effect=AssertionError("a runner call"))
        spawn = mock.Mock(side_effect=AssertionError("a process"))
        with mock.patch.object(cli_discover, "RUNNER", runner), mock.patch.object(subprocess, "Popen", spawn), mock.patch.object(subprocess, "run", spawn), mock.patch.object(os, "system", spawn):
            found = cli_discover.static_artifacts(project)
            nodes, notes = cli_discover.artifact_nodes(found, "shopctl")
        runner.assert_not_called()
        self.assertFalse(marker.exists())                                                  # a script is text: nothing in it ran
        self.assertEqual(sorted((a.kind, a.path) for a in found), [("completion", "completions/_shopctl"), ("completion", "completions/evil.bash"), ("completion", "completions/shopctl.bash"),
                                                                    ("doc", "docs/cli.md"), ("man", "man/shopctl-serve.1"), ("man", "man/shopctl.1")])
        self.assertEqual([c for c, _d in nodes[()].commands][:3], ["config", "serve", "help"])
        self.assertIn(("config", "get"), nodes)
        self.assertIn(("serve",), nodes)
        self.assertEqual(nodes[("serve",)].usage, "shopctl [OPTIONS] COMMAND [ARGS]")      # shopctl-serve.1 is the command `serve`
        self.assertTrue([n for n in notes if "_shopctl" in n and "not read" in n], notes)  # a zsh script is said not to be read
        self.assertTrue(any("--docflag" in f.names for f in nodes[()].flags))

    def test_artifacts_are_bounded_clean_and_never_followed_through_links(self):
        project = self.add_files()
        os.symlink("../man/shopctl.1", project / "completions" / "link.bash")
        os.symlink(project / "man", project / "docs" / "manlink")
        (project / "completions" / "big.bash").write_text("# " + "x" * (cli_discover.MAX_ARTIFACT_BYTES + 10))
        (project / "completions" / "ansi.fish").write_text("complete -c shopctl -n '__fish_use_subcommand' -a '\x1b]0;x\x07serve'\n")
        found = {a.path: a for a in cli_discover.static_artifacts(project)}
        self.assertNotIn("completions/link.bash", found)
        self.assertFalse([p for p in found if p.startswith("docs/manlink")])
        self.assertTrue(found["completions/big.bash"].truncated)
        self.assertLessEqual(len(found["completions/big.bash"].text), cli_discover.MAX_ARTIFACT_BYTES)
        self.assertNotIn("\x1b", found["completions/ansi.fish"].text)
        nodes, _notes = cli_discover.artifact_nodes([found["completions/ansi.fish"]], "shopctl")
        self.assertEqual([c for c, _d in nodes[()].commands], ["serve"])
        self.assertFalse([p for p in found if "node_modules" in p])                          # dependency folders are skipped

    def test_the_tree_starts_from_the_artifacts_and_marks_what_only_they_know(self):
        self.add_files()
        self.fake.reply(["--help"], out=fixture("help-root.txt"))
        self.fake.default = (0, "Usage:\n  shopctl leaf\n", "")
        tree = cli_discover.explore(self.ctx(None), depth=1)
        root = tree.nodes[()]
        self.assertEqual(root.how, "static")                                                 # the man page said it first
        self.assertIn("help", root.sources)
        self.assertEqual(tree.nodes[("serve",)].how, "static")
        self.assertEqual(sorted(tree.nodes[("serve",)].sources), ["help", "static"])
        self.assertNotIn(("config", "get"), tree.nodes)                                      # depth 1: the children of `config` are not read
        self.assertIn(("completion",), tree.nodes)                                           # only the help lists it
        self.assertEqual(tree.nodes[("completion",)].how, "help")


class Explore(Base):
    def test_every_node_records_how_it_was_found(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"))
        paths_found = sorted(tree.nodes)
        self.assertEqual(paths_found, [(), ("completion",), ("config",), ("config", "get"), ("help",), ("serve",)])
        for rec in tree.nodes.values():
            self.assertIn(rec.how, cli_discover.HOWS, rec.path)
        self.assertEqual(tree.nodes[("serve",)].how, "probe")                              # the probe named it before the help did
        self.assertEqual(sorted(tree.nodes[("serve",)].sources), ["help", "probe"])
        self.assertEqual(tree.nodes[("config", "get")].how, "probe")
        self.assertEqual({n for f in tree.nodes[("serve",)].flags for n in f.names} >= {"-p", "--port", "--tls-cert", "--timeout"}, True)
        self.assertEqual(tree.nodes[()].how, "probe")                                       # the root: flags from the probe, then the help
        self.assertTrue(tree.complete, [(r.path, r.notes) for r in tree.nodes.values() if r.notes])
        # without a framework nothing is probed: every command is a `help` node
        self.fake.calls.clear()
        plain = cli_discover.explore(self.ctx(None))
        self.assertEqual({r.how for r in plain.nodes.values()}, {"help"})
        self.assertFalse([c for c in self.fake.target_calls() if c["words"][1:2] == ["__complete"]])

    def test_probed_values_are_not_commands_and_a_hidden_command_is_marked(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertNotIn(("serve", "my-dir"), tree.nodes)                                  # `serve --help` lists no commands: `my-dir` is a value
        self.assertTrue([n for n in tree.nodes[("serve",)].notes if "not commands" in n])
        self.fake.reply(["__complete", ""], out="completion\t.\nconfig\t.\nhelp\t.\nserve\t.\nsecret\tnot in the help\n:4\n")
        self.fake.reply(["secret", "--help"], out="Usage:\n  shopctl secret\n")
        self.fake.reply(["__complete", "secret", ""], out=":4\n")
        self.fake.reply(["__complete", "secret", "-"], out=":4\n")
        again = cli_discover.explore(self.ctx("cobra"))
        self.assertTrue(again.nodes[("secret",)].hidden)
        self.assertEqual(again.nodes[("secret",)].how, "probe")
        self.assertFalse(again.nodes[("serve",)].hidden)

    def test_depth_nodes_time_and_output_caps(self):
        f = self.fake
        f.default = (0, "Usage:\n  x\n\nCommands:\n  deeper  One more\n", "")
        tree = cli_discover.explore(self.ctx(None))                                         # a CLI whose every command lists a child: depth stops at 6
        self.assertEqual(max(len(p) for p in tree.nodes), cli_discover.MAX_DEPTH)
        self.assertFalse(tree.complete)
        self.assertTrue([n for r in tree.nodes.values() for n in r.notes if "depth limit" in n])
        self.assertEqual(len(tree.nodes), cli_discover.MAX_DEPTH + 1)
        shallow = cli_discover.explore(self.ctx(None), depth=2)
        self.assertEqual(max(len(p) for p in shallow.nodes), 2)
        many = "Usage:\n  x\n\nCommands:\n" + "".join("  c%03d  d\n" % i for i in range(cli_discover.MAX_NODES + 40))
        f2 = Fake()
        f2.reply(["--help"], out=many)
        f2.default = (0, "Usage:\n  leaf\n", "")
        with mock.patch.object(cli_discover, "RUNNER", f2):
            capped = cli_discover.explore(self.ctx(None))
        self.assertEqual(len(capped.nodes), cli_discover.MAX_NODES)
        self.assertFalse(capped.complete)
        self.assertTrue([n for n in capped.notes if "node limit" in n])
        f3 = Fake()
        f3.default = (0, "Usage:\n  x\n\nCommands:\n  a  b\n", "")
        with mock.patch.object(cli_discover, "RUNNER", f3):
            timed = cli_discover.explore(self.ctx(None), deadline=-1.0)
        self.assertFalse(timed.complete)
        self.assertEqual(len(f3.target_calls()), 0)                                         # the clock was already out: nothing was called
        self.assertTrue([n for n in timed.notes if "time limit" in n])
        big = Fake()
        big.default = (0, "Usage:\n  " + "x" * (cli_discover.CALL_BYTES + 5) + "\n", "")
        with mock.patch.object(cli_discover, "RUNNER", big):
            huge = cli_discover.explore(self.ctx(None))
        self.assertFalse(huge.complete)
        self.assertTrue([n for n in huge.nodes[()].notes if "more than" in n], huge.nodes[()].notes)
        self.assertEqual(cli_discover.CALL_SECONDS, 10.0)
        self.assertEqual(cli_discover.CALL_BYTES, 256 * 1024)

    def test_the_default_runner_stops_a_process_that_talks_too_long_or_for_too_long(self):
        code, out, err = cli_discover.bounded_runner([sys.executable, "-c", "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()"], timeout=20.0, limit=1000)
        self.assertLessEqual(len(out), 1001)
        self.assertGreater(len(out), 1000)
        started = time.monotonic()
        code, out, err = cli_discover.bounded_runner([sys.executable, "-c", "import time\ntime.sleep(60)"], timeout=0.5)
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(cli_discover.bounded_runner([sys.executable, "-c", "print('ok')"], timeout=20.0)[:2], (0, "ok\n"))
        self.assertEqual(cli_discover.bounded_runner(["/nonexistent/program"], timeout=5.0)[0], 127)

    def test_a_probe_that_hangs_is_a_node_note_not_a_crash(self):                         # 124
        self.cobra()
        self.fake.reply(["__complete", "serve", ""], code=124, err="timed out")
        tree = cli_discover.explore(self.ctx("cobra"))
        serve = tree.nodes[("serve",)]
        self.assertTrue([n for n in serve.notes if "probe cobra" in n and "no answer within 10 seconds" in n], serve.notes)
        self.assertFalse(tree.complete)
        self.assertIn("help", serve.sources)                                                # the help still answered
        self.assertGreater(len(serve.flags), 0)

    def test_an_answer_that_cannot_be_parsed_is_incomplete_never_an_empty_cli(self):
        f = self.fake
        f.reply(["--help"], out="\x1b[1mThis is not a help text\x1b[0m\n")
        tree = cli_discover.explore(self.ctx(None))
        self.assertFalse(tree.complete)
        self.assertTrue(tree.notes and "not an empty CLI" in tree.notes[-1])
        self.assertTrue([n for n in tree.nodes[()].notes if "not a help text" in n])
        self.cobra()
        f.reply(["__complete", ""], out="this is not cobra output\n")
        broken = cli_discover.explore(self.ctx("cobra"))
        self.assertFalse(broken.complete)
        self.assertTrue([n for n in broken.nodes[()].notes if "not in the protocol's shape" in n])
        self.assertIn(("serve",), broken.nodes)                                              # the help still gave the commands

    def test_three_refusals_in_a_row_stop_the_run(self):
        f = self.fake
        f.default = (125, "", json.dumps({"verdict": "deny", "reason": "out-of-scope"}) + "\n")
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertFalse(tree.complete)
        self.assertLessEqual(len(f.target_calls()), 4)
        self.assertTrue([n for n in tree.nodes[()].notes if "the guard refused it (out-of-scope)" in n], tree.nodes[()].notes)
        self.assertTrue(tree.notes and "not an empty CLI" in tree.notes[-1])

    def test_the_run_stops_after_three_refusals_in_a_row_and_says_what_it_did_not_try(self):
        f = self.fake
        refused = (125, "", json.dumps({"verdict": "deny", "reason": "rate-limited"}) + "\n")
        f.default = refused
        f.reply(["__complete", ""], out=fixture("cobra-complete.txt"))                      # the root answers its probes, then everything is refused
        f.reply(["__complete", "-"], out=fixture("cobra-complete-flags.txt"))
        tree = cli_discover.explore(self.ctx("cobra"))
        self.assertLessEqual(len(f.target_calls()), 6)                                        # root: 2 probes and the help; one child; no more
        self.assertFalse(tree.complete)
        self.assertTrue([n for n in tree.notes if "the rest was not tried" in n], tree.notes)
        self.assertEqual(sorted(p for p in tree.nodes if p), [("completion",), ("config",), ("help",), ("serve",)])      # the names the probe gave stay in the tree, marked unread
        self.assertTrue([n for n in tree.nodes[("serve",)].notes if "not read" in n or "probe cobra" in n])

    def test_no_probe_means_no_completion_call(self):
        self.cobra()
        tree = cli_discover.explore(self.ctx("cobra"), probe=False)
        self.assertFalse([c for c in self.fake.target_calls() if "__complete" in c["words"]])
        self.assertEqual({r.how for r in tree.nodes.values()}, {"help"})
        self.fake.calls.clear()
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", "cobra", "--no-probe"), 0, self.err.getvalue())
        self.assertFalse([c for c in self.fake.target_calls() if "__complete" in c["words"]])
        self.assertTrue(self.fake.target_calls())

    def test_no_probe_runs_outside_the_runner(self):                                     # Review Focus 3: RUNNER seam records argv; each starts `docker run` with `--network none`
        self.cobra()
        cli_discover.explore(self.ctx("cobra"))
        calls = self.fake.calls
        self.assertGreater(len(self.fake.target_calls()), 10)
        for call in calls:
            argv = call["argv"]
            if call["words"] is None:
                self.assertEqual(argv[:3], ["docker", "rm", "-f"], argv)                    # the only other thing the seam sees: the removal of its own container
                self.assertEqual(argv[3], "qa-%s-cli" % RUN)
                continue
            inner = call["docker"]
            self.assertEqual(inner[:3], ["docker", "run", "--rm"])
            self.assertEqual(inner[inner.index("--network") + 1], "none")
            self.assertIn("--read-only", inner)
            self.assertEqual(inner[inner.index("--cap-drop") + 1], "ALL")
            self.assertEqual(inner[inner.index("--security-opt") + 1], "no-new-privileges")
            self.assertEqual(argv[argv.index("--target") + 1], "cli:shopctl")
            self.assertEqual(argv[argv.index("--class") + 1], "observe")
            self.assertEqual(argv[argv.index("--surface") + 1], "cli")
            self.assertNotEqual(inner[inner.index("--user") + 1].split(":")[0], "0")
            self.assertEqual(call["kw"]["timeout"], cli_discover.CALL_SECONDS + cli_discover.GUARD_SLACK)
            self.assertEqual(argv[argv.index("--timeout") + 1], str(int(cli_discover.CALL_SECONDS)))
        self.assertEqual(set(self.fake.rm), {"qa-%s-cli" % RUN})

    def test_hostile_help_is_cleaned_and_masked_and_a_hostile_name_is_no_path_part(self):
        secret = "pass" + "word=" + "hunter2" + "hunter2"
        hostile = ("Usage:\n  shopctl [command]\n\nAvailable Commands:\n  serve    Run it %s\n  evil\x1b]52;c;QUJD\x07x   Hostile with a clipboard write\n"
                   "  $(touch-x)  substitution\n  --flaglike  starts with a dash\n  %s  too long\n  ok\u202eed  bidi\n\n"
                   "Flags:\n  -h, --help   help \x1b[31mred\x1b[0m\n") % (secret, "a" * 80)
        self.fake.reply(["--help"], out=hostile)
        self.fake.default = (0, "Usage:\n  leaf\n", "")
        ctx = self.ctx(None)
        tree = cli_discover.explore(ctx)
        names = sorted(p[0] for p in tree.nodes if p)
        self.assertIn("serve", names)
        self.assertNotIn("$(touch-x)", names)
        self.assertNotIn("--flaglike", names)
        self.assertFalse([n for n in names if len(n) > cli_discover.MAX_NAME])
        for path in tree.nodes:
            for word in path:
                self.assertRegex(word, cli_discover.WORD_RE.pattern)
        self.assertTrue([n for n in tree.nodes[()].notes if "not plain words" in n])
        for call in self.fake.target_calls():
            for word in call["words"][1:]:
                self.assertNotRegex(word, r"[\x00-\x1f\x1b$()]")
        document = cli_discover.tree_document(ctx, tree, 1.0)
        text = json.dumps(document)
        self.assertNotIn("hunter2hunter2", text)                                             # masked on the parsed form
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        self.assertNotIn("QUJD", text)
        raw = (self.run_dir / "cli/quarantine/1.raw")
        self.assertTrue(raw.exists())
        self.assertEqual(oct(raw.stat().st_mode & 0o777), "0o600")                           # raw bytes are kept only in a private file
        self.assertIn("hunter2hunter2", raw.read_text())
        self.assertGreater(ctx.stats.get("osc52_write", 0) + ctx.stats.get("other_escape", 0) + ctx.stats.get("hidden_format", 0), 0)       # what was removed is counted


class RealRunnerAndGuard(Base):
    def test_a_probe_the_code_builds_passes_the_real_reader_and_the_real_gate_at_observe(self):
        judge = qa_guard.Judge(self.root, qa_guard.load_state(self.root), None, None)
        ctx = self.ctx("cobra")
        for words, env in (cli_discover.probe_argv("cobra", ["serve"]), cli_discover.probe_argv("cobra", [], last="-"), (["--help"], {}), (["serve", "--help"], {}),
                           cli_discover.probe_argv("urfave-cli", ["serve"]), cli_discover.probe_argv("clap", [])):
            command = cli_discover.call_command(ctx, words, env)
            guard = cli_discover.guard_command(ctx, command)
            self.assertEqual(guard[guard.index("--class") + 1], "observe")
            self.assertEqual(guard[guard.index("--target") + 1], "cli:shopctl")
            inner = guard[guard.index("--") + 1:]
            self.assertEqual(inner, command)
            self.assertIn(tools.required_class(inner), (None, "observe"), words)
            self.assertIsNone(qa_guard._gate(judge, inner, "cli:shopctl", "observe")[0], words)         # the real gate lets what the probe would run through
        scanner = cli_discover.call_command(ctx, ["nmap", "--help"])                          # a command the CLI named after a scanner is refused by the real gate, and the tree says so
        refusal = qa_guard._gate(judge, scanner, "cli:shopctl", "observe")[0]
        self.assertEqual((refusal["reason"], refusal["required_class"]), ("class-too-low", "active-scan"))

    def test_every_probe_environment_is_accepted_or_refused_exactly_as_the_runner_does(self):
        ctx = self.ctx("argcomplete")
        cases = [cli_discover.probe_argv(f, [], prog="shopctl") for f in ("cobra", "argcomplete", "urfave-cli", "clap")]
        cases += [cli_discover.probe_argv("argcomplete", ["serve"], last="-", prog="shopctl")]
        cases += [({}, {"lower": "x"}), ({}, {"HOME": "/x"}), ({}, {"MY_TOKEN": "x"}), ({}, {"X": "a b"}), ({}, {"X": "a;b"}), ({}, {"X": "ok/v1:2"})]
        for words, env in cases:
            problems = cli_discover.env_problems(env)
            try:
                target_run.argv(ctx.launch, words, root=self.root, run_id=RUN, lock=self.lock, name=target_run.name(RUN, "cli"), env=env)
                accepted = True
            except ValueError:
                accepted = False
            self.assertEqual(accepted, not problems, (env, problems))
        _words, argcomplete_env = cli_discover.probe_argv("argcomplete", [], prog="shopctl")
        self.assertTrue(any("COMP_LINE" in p for p in cli_discover.env_problems(argcomplete_env)))      # the value with spaces is the one the runner does not pass
        for name in ("_ARGCOMPLETE", "_ARGCOMPLETE_STDOUT_FILENAME", "COMP_POINT", "_ARGCOMPLETE_IFS", "COMPLETE"):
            self.assertEqual(cli_discover.env_problems({name: argcomplete_env.get(name, "bash")}), [], name)
        self.fake.reply(["--help"], out=fixture("help-root.txt"))
        tree = cli_discover.explore(self.ctx("argcomplete"), depth=0)                          # the argcomplete probe is not run, says why, and the help still answers
        root = tree.nodes[()]
        self.assertTrue([n for n in root.notes if "the runner does not take this probe" in n and "COMP_LINE" in n], root.notes)
        self.assertFalse(tree.complete)
        self.assertEqual(len(self.fake.target_calls()), 1)
        self.assertEqual(self.fake.target_calls()[0]["words"][1:], ["--help"])

    def test_a_scratch_folder_is_the_only_writable_mount_and_it_is_emptied(self):
        ctx = self.ctx("cobra")
        command = cli_discover.call_command(ctx, ["--help"])
        mounts = [command[i + 1] for i, a in enumerate(command) if a == "-v"]
        self.assertEqual(sorted(m.rsplit(":", 1)[1] for m in mounts if m.endswith(":rw")), ["rw"])
        rw = [m for m in mounts if m.endswith(":rw")][0]
        self.assertEqual(rw, "%s:/scratch:rw" % ctx.scratch)
        self.assertEqual(ctx.scratch, self.run_dir / "cli" / "scratch")
        (ctx.scratch / "left").write_text("x")
        (ctx.scratch / "dir").mkdir()
        (ctx.scratch / "dir" / "inner").write_text("y")
        os.symlink("../tree.json", ctx.scratch / "link")
        cli_discover._clear_scratch(ctx.scratch)
        self.assertEqual(list(ctx.scratch.iterdir()), [])

    def test_what_a_target_leaves_in_scratch_is_gone_after_the_call_and_argcompletes_file_is_read_first(self):
        ctx = self.ctx("argcomplete")
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)

        def target(argv, **kw):
            if argv[:2] == ["docker", "rm"]:
                return 0, "", ""
            (ctx.scratch / "argcomplete.out").write_text("serve%config%--verbose")
            (ctx.scratch / "junk").write_text("x")
            os.symlink("../tree.json", ctx.scratch / "link")
            return 0, "", ""

        with mock.patch.object(cli_discover, "RUNNER", target):
            plain = cli_discover.call(ctx, ["--help"])
            self.assertEqual(sorted(p.name for p in ctx.scratch.iterdir()), [])
            self.assertIsNone(plain.file)
            # a runner that accepted the spaces of COMP_LINE (the owner may widen `provision._ENV_VALUE_RE`): the probe works, and its output file is read before the folder is emptied
            with mock.patch.object(provision, "_ENV_VALUE_RE", re.compile(r"[A-Za-z0-9._/:@%+, =-]{0,256}")):
                words, env = cli_discover.probe_argv("argcomplete", [], prog="shopctl")
                reply = cli_discover.call(ctx, words, env)
        self.assertEqual(reply.status, "ok")
        self.assertEqual(reply.file, "serve%config%--verbose")
        self.assertEqual(cli_discover._read_probe(ctx, "argcomplete", reply), [("serve", ""), ("config", ""), ("--verbose", "")])
        self.assertEqual(list(ctx.scratch.iterdir()), [])
        with self.assertRaises(cli_discover.ParseError):
            cli_discover._read_probe(ctx, "argcomplete", cli_discover.Reply("ok"))                # no file is not an empty candidate list


class Drift(Base):
    EXPECTED = {"argparse": {"--config", "--verbose", "-v", "--port", "-p", "--tls-cert"}, "cobra": {"--config", "--verbose", "-v", "--port", "-p", "--tls-cert", "--level"},
                "commander": {"--config", "-c", "--verbose", "-v", "--target", "--port", "-p", "--tls-cert"}}
    SOURCES = {"argparse": "cli.py", "cobra": "root.go", "commander": "index.js"}

    def hits(self, parser):
        return cli_discover.flag_hits((AST / parser / "hits.jsonl").read_text(), parser)

    def test_flag_drift_names_both_directions_and_the_code_rules_match_their_fixtures(self):
        drift = cli_discover.flag_drift({"--port", "--only-code", "--help"}, {"--port", "--only-help", "--help"})
        self.assertEqual((drift.in_code_only, drift.in_help_only), (["--only-code"], ["--only-help"]))
        self.assertEqual(vars(cli_discover.flag_drift([], [])), {"in_code_only": [], "in_help_only": []})
        for parser, expected in self.EXPECTED.items():
            hits = self.hits(parser)
            found = {n for h in hits for n in [h["flag"], *h["aliases"]]}
            self.assertEqual(found, expected, parser)                                      # the rule's output on its fixture, read as the documented shape
            self.assertEqual({h["confidence"] for h in hits}, {"medium"})
            self.assertTrue(all(h["file"] and isinstance(h["line"], int) for h in hits), parser)
            source = (AST / parser / self.SOURCES[parser]).read_text()                     # the fixture holds each of those flags, and the flags it must not give
            for name in expected:
                self.assertIn(name.lstrip("-"), source, (parser, name))
            for hidden in ("from-variable", "through-variable", "dynamic"):
                self.assertNotIn("--" + hidden, found)
            self.assertNotIn("dir", {n.lstrip("-") for n in found})                         # a positional and a name held in a variable are not flags
        # the drift of the fixture CLI against its help: the help of `help-sub.txt` shows --port, --tls-cert and --timeout, the cobra code declares --port, --tls-cert and --level
        help_flags = {n for f in cli_discover.parse_help(fixture("help-sub.txt")).flags for n in f.names}
        drift = cli_discover.flag_drift({n for h in self.hits("cobra") for n in [h["flag"], *h["aliases"]]}, help_flags)
        self.assertIn("--level", drift.in_code_only)
        self.assertIn("--timeout", drift.in_help_only)
        self.assertNotIn("--port", drift.in_code_only + drift.in_help_only)

    def test_the_rules_are_strict_yaml_with_the_fields_ast_grep_needs(self):
        files = sorted((cli_discover.RULES_DIR).glob("*.yml"))
        self.assertEqual([f.stem for f in files], ["argparse-flags", "cobra-flags", "commander-flags"])
        self.assertEqual(set(cli_discover.RULE_OF.values()), {f.stem for f in files})
        for path in files:
            doc = scope_yaml.loads(path.read_text())
            self.assertEqual(doc["id"], path.stem)
            self.assertIn(doc["language"], ("python", "go", "javascript"))
            self.assertIn("rule", doc)
            patterns = re.findall(r"pattern:\s*(.+)", path.read_text())
            self.assertTrue(patterns, path.name)
            metas = {m for p in patterns for m in re.findall(r"\$([A-Z]+)", p)}
            for constrained in (doc.get("constraints") or {}):
                self.assertIn(constrained, metas, "%s constrains a variable its pattern does not capture" % path.name)
            self.assertIn("$$$ARGS", " ".join(patterns), path.name)                         # the reader takes the names from the captured arguments
        cobra = scope_yaml.loads((cli_discover.RULES_DIR / "cobra-flags.yml").read_text())
        for kind in ("StringVarP", "BoolP", "IntVarP", "String", "Count", "DurationVar"):
            self.assertRegex(kind, cobra["constraints"]["KIND"]["regex"])
        for kind in ("Parse", "Changed", "Set", "Lookup", "Args"):
            self.assertNotRegex(kind, cobra["constraints"]["KIND"]["regex"])
        for text in ("Flags", "PersistentFlags", "LocalFlags"):
            self.assertRegex(text, cobra["constraints"]["SET"]["regex"])
        self.assertNotRegex("Flag", cobra["constraints"]["SET"]["regex"])

    def test_hits_are_read_from_the_captured_arguments_and_nothing_else(self):
        chained = {"text": "program.option('-a, --alpha').option('-b, --beta')", "file": "/src/x.js", "range": {"start": {"line": 3}},
                   "metaVariables": {"single": {}, "multi": {"ARGS": [{"text": "'-b, --beta'"}]}}}
        hits = cli_discover.flag_hits(json.dumps(chained), "commander")
        self.assertEqual([(h["flag"], h["aliases"], h["line"]) for h in hits], [("--beta", ["-b"], 4)])      # the text holds the whole chain; only the last call's arguments count
        for bad in ("not json", "{\"a\": 1} trailing", "[1,2", "{" * 5):
            with self.assertRaises(cli_discover.ParseError, msg=bad):
                cli_discover.flag_hits(bad, "argparse")
        hostile = {"text": "x", "file": "/src/x.py", "metaVariables": {"multi": {"ARGS": [{"text": "'--ok'"}, {"text": "'--$(x)'"}, {"text": "'-- '"}, {"text": "\"--\\x1b[1m\""}, {"text": "'--" + "a" * 90 + "'"}]}}}
        self.assertEqual([h["flag"] for h in cli_discover.flag_hits(json.dumps(hostile), "argparse")], ["--ok"])
        with self.assertRaises(ValueError):
            cli_discover.flag_hits("[]", "click")


class Commands(Base):
    def run_tree(self, *extra, framework="cobra"):
        return self.main("tree", "--run", RUN, "--target", "cli:shopctl", "--framework", framework, *extra)

    def test_tree_writes_the_document_the_app_model_reads_and_exits_zero(self):
        self.cobra()
        self.assertEqual(self.run_tree(), 0, self.err.getvalue())
        document = self.tree_doc()
        self.assertEqual(document["schema"], "deep-qa/cli-tree@1")
        self.assertEqual((document["framework"], document["mode"], document["complete"]), ("cobra", "cobra-complete", True))
        nodes = self.nodes(document)
        self.assertEqual(sorted(nodes), [(), ("completion",), ("config",), ("config", "get"), ("help",), ("serve",)])
        for node in nodes.values():
            self.assertEqual(set(node), {"path", "how", "sources", "hidden", "flags", "args", "desc", "usage", "notes"})
        self.assertEqual(nodes[("serve",)]["args"], [{"name": "dir", "required": True}, {"name": "name", "required": False}])
        summary = json.loads(self.out.getvalue().splitlines()[-1])
        self.assertEqual((summary["nodes"], summary["complete"]), (6, True))
        self.assertEqual(self.notes[-1][0], "cli")
        self.assertEqual(self.notes[-1][1]["scanner"], "cli-discover")
        self.assertEqual(self.notes[-1][1]["status"], "ran")
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            self.assertEqual(cli_discover.main(["--root", str(self.root), "show", "--run", RUN]), 0)
        self.assertIn("serve", shown.getvalue())
        self.assertIn("complete: yes", shown.getvalue())
        import app_model
        done = run_main(app_model, "--root", str(self.root), "import-cli-tree", "--file", str(self.run_dir / "cli/tree.json"), cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["added"], 6)
        self.assertEqual(sorted(app_model.load(self.root)["nodes"]), ["cli:ANY:/", "cli:ANY:/completion", "cli:ANY:/config", "cli:ANY:/config/get", "cli:ANY:/help", "cli:ANY:/serve"])

    def test_nothing_answering_is_exit_4_with_an_incomplete_tree_never_an_empty_cli(self):
        self.fake.default = (0, "", "")
        self.assertEqual(self.run_tree(), 4)
        document = self.tree_doc()
        self.assertFalse(document["complete"])
        self.assertTrue(document["nodes"] and document["notes"])
        self.assertEqual(self.notes[-1][1]["status"], "failed")
        import app_model
        done = run_main(app_model, "--root", str(self.root), "import-cli-tree", "--file", str(self.run_dir / "cli/tree.json"), cwd=self.root)
        self.assertEqual(done.returncode, 5)                                                 # the app model refuses it too
        self.assertIn("not an empty CLI", done.stderr)

    def test_dry_run_prints_the_guard_commands_and_runs_nothing(self):
        self.assertEqual(self.run_tree("--dry-run"), 0, self.err.getvalue())
        self.assertEqual(self.fake.calls, [])
        lines = [json.loads(l) for l in self.out.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)                                                       # the root: the two probes and the help
        for line in lines:
            self.assertEqual(line[line.index("--class") + 1], "observe")
        first = lines[0]
        self.assertEqual(first[first.index("--entrypoint=shopctl") + 2:], ["__complete", ""])

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.main("tree", "--run", RUN, "--target", "mcp:x"), 2)
        self.assertEqual(self.main("tree", "--run", RUN, "--framework", "nothing"), 2)
        self.assertEqual(self.main("tree", "--run", RUN, "--depth", "9"), 2)
        self.assertEqual(self.main("flags", "--run", RUN, "--source", "/"), 2)
        self.assertEqual(self.main("show", "--run", RUN), 4)                                  # no tree yet
        (self.run_dir / "cli/tree.json").write_text("{not json")
        self.assertEqual(self.main("show", "--run", RUN), 5)

    def test_flags_runs_the_rule_in_debian_slim_without_network_and_compares_with_the_tree(self):
        self.cobra()
        self.assertEqual(self.run_tree(), 0)
        (self.root / "cmd").mkdir()
        tools_dir = make_project(self, {})
        env = {"DEEP_QA_TOOLS_DIR": str(tools_dir)}
        binary = tools_dir / "ast-grep"
        binary.write_text("x")
        hits = (AST / "cobra" / "hits.jsonl").read_text()
        seen = []

        def runner(argv, **kw):
            seen.append(list(argv))
            if argv[:3] == ["docker", "image", "inspect"]:
                return 0, "", ""
            return 0, hits, ""

        with mock.patch.object(cli_discover, "RUNNER", runner), mock.patch.object(provision, "bin_path", lambda *a, **k: binary), mock.patch.dict(os.environ, env):
            self.assertEqual(self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "cobra"), 0, self.err.getvalue())
        scan = seen[-1]
        self.assertEqual(scan[scan.index("--network") + 1], "none")
        self.assertEqual(scan[scan.index("--entrypoint") + 1], "/tools/ast-grep")
        self.assertIn("--read-only", scan)
        self.assertTrue(any(a.endswith(":/src:ro") for a in scan))
        self.assertTrue(any(a.endswith(":/rules:ro") for a in scan))
        self.assertIn("/rules/cobra-flags.yml", scan)
        document = json.loads((self.run_dir / "cli/flags.json").read_text())
        self.assertEqual(document["schema"], "deep-qa/cli-flags@1")
        self.assertEqual({h["confidence"] for h in document["hits"]}, {"medium"})
        self.assertIn("--level", document["drift"]["in_code_only"])
        self.assertIn("--timeout", document["drift"]["in_help_only"])
        click = self.main("flags", "--run", RUN, "--source", str(self.root / "cmd"), "--framework", "click")
        self.assertEqual(click, 0)
        self.assertEqual(json.loads((self.run_dir / "cli/flags.json").read_text())["unsupported"][0]["framework"], "click")
        self.assertFalse(json.loads((self.run_dir / "cli/flags.json").read_text())["complete"])

    def test_the_table_and_the_order_agree_with_detect_and_the_docs(self):
        text = (PLUGIN / "skills/cli-qa/references/discovery.md").read_text()
        rows = dict(re.findall(r"^\| ([a-z-]+) \| ([a-z-]+) \|", text, re.M))
        rows.pop("Framework", None)
        self.assertEqual(rows, detect.CLI_DISCOVERY)
        self.assertEqual(set(detect.CLI_DISCOVERY.values()), set(detect.CLI_DISCOVERY_ORDER))
        self.assertEqual(len(set(detect.CLI_DISCOVERY_ORDER)), len(detect.CLI_DISCOVERY_ORDER))
        self.assertEqual(set(cli_discover.PROBE_FRAMEWORKS), {"cobra", "argcomplete", "urfave-cli", "clap"})
        for framework, mode in cli_discover.PROBE_FRAMEWORKS.items():
            self.assertEqual(detect.CLI_DISCOVERY[framework], mode)
        self.assertIn(", ".join("`%s`" % m for m in detect.CLI_DISCOVERY_ORDER), text)
        pipeline = (PLUGIN / "skills/deep-qa/references/pipeline.md").read_text()
        self.assertIn("detect.CLI_DISCOVERY_ORDER", pipeline)
        self.assertIn("`%s`" % "`, `".join(detect.CLI_DISCOVERY_ORDER), pipeline)
        # the order is a real one: each framework against every weaker one, and the same answer in any input order
        names = sorted(detect.CLI_DISCOVERY)
        for strong in names:
            for weak in names:
                a, b = detect.CLI_DISCOVERY_ORDER.index(detect.CLI_DISCOVERY[strong]), detect.CLI_DISCOVERY_ORDER.index(detect.CLI_DISCOVERY[weak])
                if a < b:
                    self.assertEqual(detect.strongest_cli_framework([weak, strong]), strong)
                    self.assertEqual(detect.strongest_cli_framework([strong, weak]), strong)
        self.assertEqual(detect.strongest_cli_framework(["cobra", "click", "ink"]), "cobra")
        self.assertEqual(detect.strongest_cli_framework(["click", "argparse", "typer"]), "argparse")      # equal modes: the name that sorts first
        self.assertEqual(detect.strongest_cli_framework(["typer", "argparse", "click"]), "argparse")
        self.assertEqual(detect.strongest_cli_framework(["ink", "yargs"]), "yargs")                       # a TUI adds no command tree: help beats it
        self.assertIsNone(detect.strongest_cli_framework(["nothing", 3]))
        self.assertIsNone(detect.strongest_cli_framework([]))
        for name in names:
            self.assertEqual(detect.strongest_cli_framework([name]), name)


if __name__ == "__main__":
    unittest.main()
