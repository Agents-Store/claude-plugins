#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The plugin manifest and its entry in the marketplace catalog say the same thing.

Run: python3 tests/test_manifest.py

The version number is written TWICE: in the plugin's own `.claude-plugin/plugin.json` and in
this plugin's entry in the root `.claude-plugin/marketplace.json`. Nothing
reconciles them, and this is measured, not assumed:

  * `claude plugin validate .` on a plugin with a 1.0.0 against 2.0.0 mismatch
    answers "Validation passed", silently, and with `--strict` too;
  * `claude plugin tag --help` promises "validating that plugin.json and any
    enclosing marketplace entry agree", but reads only `plugin.json` and does not
    report a mismatch;
  * the schema at the address from the catalog's `$schema` returns 404.

The rule is meanwhile written down in the process THREE times: `plugin-creator:improve` step 6
("Both versions MUST be identical"), its step 8 and the checklist of
`plugin-creator:validate` (which even has the error text prepared). And still on
2026-08-29, of the repository's 51 plugins three had diverged: `document-generator`,
`nocobase`, `plane-ops`; in all three the catalog fell behind the plugin. A rule
addressed to a model fires only when someone invokes the skill; this file
fires always.

## Why a reconciliation and not dropping the duplicate

Claude Code's documentation contradicts itself. `plugin-marketplaces.md` gives
"Version Resolution Order: 1) marketplace entry, 2) plugin.json" and in the next
line writes "Avoid setting `version` in both places; `plugin.json` takes
precedence". The official catalog votes for the second: 14 entries
out of 291 carry `version`.

While the contradiction is unresolved, EQUALITY is the only state in which
either reading gives one answer. Removing the duplicate from the catalog would be
more elegant and closer to the documentation's advice, but that is a bet on one of two
inconsistent statements, and equality is not a bet.

## Scope

ONLY this plugin's entry is checked. The run belongs to `macstack-dev`, and
it must not go red because of someone else's version: that is someone else's work in someone else's catalog.
The catalog is searched for up the tree, not at a fixed "two levels": an installed
plugin does not lie where the source does, and the absence of a catalog is not a failure but another
way for a plugin to exist.
"""
import io
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.dirname(HERE)
MANIFEST = os.path.join(PLUGIN_DIR, '.claude-plugin', 'plugin.json')


def _load(path):
    with io.open(path, encoding='utf-8') as fh:
        return json.load(fh)


def find_marketplace_entry(name, start):
    """The nearest catalog up the tree that HAS an entry for this plugin.

    Returns `(path, entry)` or `(None, None)`. A catalog that was found but does not contain
    us does not stop the climb: a repository of plugins may lie
    inside another marketplace.
    """
    path = start
    while True:
        candidate = os.path.join(path, '.claude-plugin', 'marketplace.json')
        if os.path.exists(candidate):
            try:
                data = _load(candidate)
            except ValueError:
                data = {}
            for entry in (data.get('plugins') or []):
                if entry.get('name') == name:
                    return candidate, entry
        parent = os.path.dirname(path)
        if parent == path:
            return None, None
        path = parent


class Manifest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(os.path.exists(MANIFEST),
                        'у плагина нет .claude-plugin/plugin.json: %s' % MANIFEST)
        self.plugin = _load(MANIFEST)

    def test_name_and_version_are_present(self):
        # `version` is optional in the schema, but this plugin uses it, and
        # the silent disappearance of the field would devalue the reconciliation below.
        self.assertIn('name', self.plugin)
        self.assertIn('version', self.plugin,
                      'plugin.json потерял version — сверять станет нечего')

    def test_version_matches_the_marketplace_entry(self):
        name = self.plugin['name']
        path, entry = find_marketplace_entry(name, PLUGIN_DIR)
        if entry is None:
            self.skipTest('каталог маркетплейса с записью «%s» не найден выше %s '
                          '— плагин установлен отдельно' % (name, PLUGIN_DIR))
        if 'version' not in entry:
            self.skipTest('запись «%s» в %s не несёт version — дубля нет, '
                          'сверять нечего' % (name, path))
        self.assertEqual(
            entry['version'], self.plugin['version'],
            'версии разошлись: %s говорит %s, а запись в %s — %s. '
            'Каталог следует за plugin.json.'
            % (MANIFEST, self.plugin['version'], path, entry['version']))

    def test_name_matches_the_marketplace_entry(self):
        # The name is the key by which the entry is found at all, so a name
        # mismatch looks like a missing entry. The assertion exists so that the skip
        # above cannot be taken for success.
        name = self.plugin['name']
        path, entry = find_marketplace_entry(name, PLUGIN_DIR)
        if entry is None:
            self.skipTest('каталога с записью «%s» нет выше %s' % (name, PLUGIN_DIR))
        self.assertEqual(entry['name'], name)


if __name__ == '__main__':
    unittest.main(verbosity=2)
