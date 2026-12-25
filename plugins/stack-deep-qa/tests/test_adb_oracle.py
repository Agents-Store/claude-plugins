"""An oracle for the hosts an `adb` command line reaches, modelled on adb's own option parsing (`getopt_long`), against `cmdline.argv_targets`.

adb parses its global options with `getopt_long` in POSIX mode: short options are clusters (the flag letters `d a e`, the value letters `s t H P L p`; a value letter takes the rest
of its word, or the next word), long options (`--reply-fd`, `--one-device`, `--exit-on-write-error`) take `--name=value` or the next word and may be abbreviated while the prefix is
unambiguous, `--` ends the options, and the first other word is the command. After the command adb parses no global option: `connect`, `pair` and `disconnect` pass their first
argument on as the host, whatever it starts with. The oracle returns every host that such a line names; the reader may name more, never fewer."""
from __future__ import annotations

import os
import random
import re
import unittest

from helpers import *  # noqa: F401,F403
import cmdline

LONG = {"reply-fd": True, "one-device": True, "exit-on-write-error": False}       # name -> takes a value
SHORT_FLAGS = "dae"
SHORT_VALUES = "stHPLp"
NETWORK = ("connect", "pair", "disconnect")
TCP = re.compile(r"tcp:([A-Za-z0-9._-]{1,255}):([0-9]{1,5})")


def _take(option: str, value: str, found: set) -> None:
    if option == "-H" and value:
        found.add(value)
    elif option == "-L":
        if value.startswith("tcp:["):                       # a bracketed host: everything up to the closing bracket, whatever it holds; no closing bracket: all of it
            end = value.find("]")
            if end < 0:
                found.add(value[4:])
            else:
                tail = value[end + 1:]
                port = tail[1:] if tail[:1] == ":" and tail[1:].isdigit() else ""
                found.add(value[4:end + 1] + (":" + port if port else ""))
        else:
            match = TCP.fullmatch(value)
            if match:
                found.add("%s:%s" % (match.group(1), match.group(2)))
    elif option == "-s" and ("." in value or ":" in value):
        found.add(value)


def oracle(words):
    """The hosts adb would reach for the words after `adb`: its global options, then the host word of `connect`, `pair` and `disconnect`. Parsing stops where adb stops (an error)."""
    found: set = set()
    count = len(words)
    i = 0
    while i < count:
        word = words[i]
        if word == "--":
            i += 1
            break
        if word.startswith("--"):
            name, equals, _value = word[2:].partition("=")
            matches = [key for key in LONG if key == name] or [key for key in LONG if name and key.startswith(name)]
            if len(matches) != 1:
                return found                                # unknown or ambiguous: adb prints its usage and exits
            if LONG[matches[0]]:
                if not equals:
                    if i + 1 >= count:
                        return found
                    i += 1
            elif equals:
                return found
            i += 1
            continue
        if word.startswith("-") and len(word) > 1:
            for at in range(1, len(word)):
                letter = word[at]
                if letter in SHORT_FLAGS:
                    continue
                if letter not in SHORT_VALUES:
                    return found
                rest = word[at + 1:]
                if not rest:
                    if i + 1 >= count:
                        return found
                    i += 1
                    rest = words[i]
                _take("-" + letter, rest, found)
                break
            i += 1
            continue
        break
    if i < count and words[i] in NETWORK and i + 1 < count:
        found.add(words[i + 1])
    return found


HOSTS = ["evil.example.test", "192.0.2.9:5555", "198.51.100.7", "h", "evil", "localhost", "localhost:%d" % 5555, "[2001:db8::1]:5555", "x.y", "devices", "shell", "connect", "pair",
         "logcat", "exec-out", "emu", "2130706433", "0x7f000001", "-evil.example.test", "-x.y:1", "--evil.test", "emulator-5554", "a.b:1"]
TCP_VALUES = ["tcp:evil.example.test:5037", "tcp:192.0.2.9:5037", "tcp:localhost:%d" % 5037, "tcp:[2001:db8::1]:5037", "tcp:[fe80::1%eth0]:5037", "tcp:[fe80::1%25eth0]:5037", "tcp:[fe80::1", "tcp:[x y]:1", "tcp:[a]:", "tcp:[a]:x", "tcp:[]:5037", "tcp:5037", "tcp:evil", "local:x", "tcp:h:1"]
COMMANDS = ["devices", "shell", "exec-out", "logcat", "push", "pull", "install", "root", "get-state", "wait-for-device", "kill-server", "start-server", "reverse", "forward", "emu",
            "frobnicate", "-", "wait-for-usb-device", "server", "nodaemon"]
DECOYS = ["-H", "evil.example.test", "-s", "a.b:1", "-L", "tcp:evil:1", "id", "-d", "monkey", "--one-device", "connect", "x"]
LONG_FORMS = ["--reply-fd", "--reply-f", "--reply", "--rep", "--re", "--r", "--one-device", "--one-devic", "--one", "--on", "--o", "--exit-on-write-error", "--exit-on-write",
              "--exit", "--ex", "--e", "--bogus", "--x", "--", "--="]


def _value(rng):
    return rng.choice(HOSTS if rng.random() < 0.8 else TCP_VALUES)


def _prefix_items(rng):
    kind = rng.random()
    letters = "".join(rng.choice(SHORT_FLAGS) for _ in range(rng.choice([0, 0, 1, 2, 3])))
    if kind < 0.30:                                            # a cluster that ends with a value letter, the value glued or in the next word
        letter = rng.choice(SHORT_VALUES)
        value = rng.choice(TCP_VALUES) if letter == "L" and rng.random() < 0.7 else _value(rng)
        return ["-" + letters + letter + value] if rng.random() < 0.5 else ["-" + letters + letter, value]
    if kind < 0.45 and letters:
        return ["-" + letters]
    if kind < 0.55:
        return [rng.choice(["-d", "-a", "-e"])]
    if kind < 0.85:                                            # a long option, abbreviated or not, with `=` or a separate value
        name = rng.choice(LONG_FORMS)
        if rng.random() < 0.5:
            return [name + "=" + _value(rng)]
        return [name, _value(rng)] if rng.random() < 0.7 else [name]
    if kind < 0.93:
        letter = rng.choice(SHORT_VALUES + "zx?h")
        return ["-" + letters + letter + (_value(rng) if rng.random() < 0.5 else "")]
    return ["--"]


def line(rng):
    words = []
    for _ in range(rng.choice([0, 1, 1, 2, 2, 3, 4, 6])):
        words += _prefix_items(rng)
    if rng.random() < 0.6:
        words.append(rng.choice(NETWORK))
        words += [rng.choice(HOSTS)] if rng.random() < 0.9 else []
    else:
        words.append(rng.choice(COMMANDS))
    for _ in range(rng.choice([0, 0, 1, 2, 4])):
        words.append(rng.choice(DECOYS))
    return words


def lines(seed: int, count: int):
    rng = random.Random(seed)
    for _ in range(count):
        yield line(rng)


def misses(seed: int, count: int):
    """`(words, hosts adb reaches that the reader does not name)` for every line the reader gets wrong, and how many lines named a host at all."""
    wrong, named = [], 0
    for words in lines(seed, count):
        want = oracle(words)
        got = {target for _index, target in cmdline.argv_targets(["adb"] + words)}
        named += bool(want)
        if want - got:
            wrong.append((words, sorted(want - got)))
    return wrong, named


class AdbOracle(unittest.TestCase):
    def test_the_oracle_models_getopt(self):
        cases = {("-L", "tcp:[fe80::1%eth0]:5037", "devices"): {"[fe80::1%eth0]:5037"}, ("-dLtcp:[fe80::1", "devices"): {"[fe80::1"}, ("-L", "tcp:[a]:x"): {"[a]"},
                 ("-dH", "evil.example.test", "devices"): {"evil.example.test"}, ("-dHevil.example.test", "devices"): {"evil.example.test"},
                 ("-dsevil.example.test:5555", "shell", "id"): {"evil.example.test:5555"}, ("-ds", "evil.example.test:5555", "shell", "id"): {"evil.example.test:5555"},
                 ("-daLtcp:evil.example.test:1", "devices"): {"evil.example.test:1"}, ("--one", "x", "-H", "h", "devices"): {"h"}, ("--one-device=x", "-H", "h"): {"h"},
                 ("--", "-H", "h", "devices"): set(), ("connect", "-evil.example.test"): {"-evil.example.test"}, ("devices", "-H", "h"): set(), ("--bogus", "-H", "h"): set(),
                 ("-s", "emulator-5554", "devices"): set(), ("-ed", "-tH", "-H", "h", "pair", "-x"): {"h", "-x"}, ("--e", "-H", "h", "connect", "a"): {"h", "a"},
                 ("--exit=1", "-H", "h"): set(), ("-zH", "h"): set(), ("-H",): set(), ("-", "-H", "h"): set()}
        for words, want in cases.items():
            self.assertEqual(oracle(list(words)), want, words)

    def check(self, seed, count):
        wrong, named = misses(seed, count)
        self.assertGreater(named, count // 3, "the generator reaches hosts in too few lines")
        self.assertEqual(wrong[:5], [], "%d of %d lines have a host that adb reaches and the reader does not name" % (len(wrong), count))

    def test_the_reader_names_every_host_that_adbs_option_parsing_reaches(self):        # the default run: 30,000 lines
        self.check(1, 30000)

    @slow_only
    def test_the_reader_names_every_host_at_the_full_size(self):                       # DEEP_QA_SLOW=1: 300,000 lines
        self.check(2, 300000)


if __name__ == "__main__":
    unittest.main()
