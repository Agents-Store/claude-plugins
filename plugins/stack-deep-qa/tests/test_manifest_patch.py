"""Plan 6, B2: `manifest_patch.py`, the loopback-only network security config of a test build.

The patch is a text edit of the manifest of the scratch copy: its one change is one attribute on the application element, so the `android:` prefix, the comments, the other namespaces and every other attribute stay
as the build tool wrote them. Demo manifests are in `tests/fixtures/android/manifests/`.
"""
from __future__ import annotations

import os
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from helpers import *  # noqa: F401,F403  (puts the guard, the deep-qa and the mobile-qa scripts on sys.path)
import manifest_patch
import xmlsafe

ANDROID = "{http://schemas.android.com/apk/res/android}"
ATTRIBUTE = ' android:networkSecurityConfig="@xml/deepqa_network_security_config"'
CONFIG = "res/xml/deepqa_network_security_config.xml"


def attributes_of(text):
    root = xmlsafe.parse(text, max_depth=64, max_elements=10000)
    return [(element.tag, dict(element.attrib)) for element in root.iter()]


class Base(unittest.TestCase):
    def setUp(self):
        self.main = make_project(self, {}) / "app/src/main"
        self.main.mkdir(parents=True)

    def put(self, text, name="AndroidManifest.xml"):
        (self.main / name).write_text(text, encoding="utf-8")
        return text

    def tree(self):
        return sorted((str(p.relative_to(self.main)), p.read_bytes() if p.is_file() else None) for p in self.main.rglob("*"))

    def refused(self, hosts=("127.0.0.1",), *, text=None):
        before = self.tree()
        with self.assertRaises(manifest_patch.PatchRefused) as caught:
            manifest_patch.apply(self.main, list(hosts))
        self.assertEqual(self.tree(), before)                                                 # nothing was written, nothing was made
        if text is not None:
            self.assertIn(text, str(caught.exception))
        return str(caught.exception)


class Patching(Base):
    def test_manifest_patch_adds_the_config_attribute_and_xml_for_loopback_hosts_only(self):
        original = self.put(manifest_fixture())
        done = manifest_patch.apply(self.main, ["127.0.0.1", "localhost"])
        patched = (self.main / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertEqual(patched.replace(ATTRIBUTE, "", 1), original)                         # the one change: the attribute, in the file's own prefix; comments, `tools:` and the layout are as they were
        self.assertEqual(patched.count("networkSecurityConfig"), 1)
        self.assertIn("<application" + ATTRIBUTE + "\n", patched)
        before, after = attributes_of(original), attributes_of(patched)
        self.assertEqual([tag for tag, _a in before], [tag for tag, _a in after])
        application = [(tag, attrib) for tag, attrib in after if tag == "application"][0][1]
        expected = dict([(tag, attrib) for tag, attrib in before if tag == "application"][0][1], **{ANDROID + "networkSecurityConfig": "@xml/deepqa_network_security_config"})
        self.assertEqual(application, expected)                                              # every other attribute of the application, and of every other element, is unchanged
        self.assertEqual([a for t, a in before if t != "application"], [a for t, a in after if t != "application"])
        self.assertEqual(application["{http://schemas.android.com/tools}replace"], "android:allowBackup")
        config = (self.main / CONFIG).read_text(encoding="utf-8")
        root = ET.fromstring(config.split("?>", 1)[1])
        self.assertEqual(root.tag, "network-security-config")
        self.assertEqual([c.tag for c in root], ["domain-config"])                           # no base-config: every other host stays at the platform default
        entry = root[0]
        self.assertEqual(entry.attrib, {"cleartextTrafficPermitted": "true"})
        self.assertEqual([(d.text, d.attrib) for d in entry], [("127.0.0.1", {"includeSubdomains": "false"}), ("localhost", {"includeSubdomains": "false"})])
        self.assertEqual(len(entry), 2)                                                       # two loopback hosts, two `domain` entries
        self.assertIn("test build", config)                                                   # the file says that it is a test patch
        self.assertEqual(done, {"manifest": "AndroidManifest.xml", "config": CONFIG, "hosts": ["127.0.0.1", "localhost"]})

    def test_an_explicit_cleartext_false_is_left_as_it_is_and_a_single_host_gives_one_entry(self):
        original = self.put(manifest_fixture("AndroidManifest-cleartext-false.xml"))
        manifest_patch.apply(self.main, ["127.0.0.1"])
        patched = (self.main / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertEqual(patched.replace(ATTRIBUTE, "", 1), original)
        self.assertIn('android:usesCleartextTraffic="false"', patched)                       # a network security config overrides it on API 24 and later: the doc says so
        self.assertEqual(len(ET.fromstring((self.main / CONFIG).read_text(encoding="utf-8").split("?>", 1)[1])[0]), 1)

    def test_the_prefix_of_the_manifest_is_used_and_only_the_real_application_element_is_edited(self):
        original = self.put('<?xml version="1.0" encoding="utf-8"?>\n<!-- <application a:x="1"> in a comment -->\n'
                            '<manifest xmlns:a="http://schemas.android.com/apk/res/android" package="com.example.shop">\n'
                            '  <![CDATA[ <application> ]]>\n  <application a:label="a > b" a:name=\'x"y\'/>\n</manifest>\n')
        manifest_patch.apply(self.main, ["::1"])
        patched = (self.main / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertEqual(patched.replace(' a:networkSecurityConfig="@xml/deepqa_network_security_config"', "", 1), original)
        self.assertEqual(patched.count("networkSecurityConfig"), 1)
        self.assertIn('<application a:networkSecurityConfig="@xml/deepqa_network_security_config" a:label="a > b"', patched)
        self.assertEqual(ET.fromstring((self.main / CONFIG).read_text(encoding="utf-8").split("?>", 1)[1])[0][0].text, "::1")

    def test_a_manifest_in_other_bytes_keeps_them(self):
        original = self.put('<?xml version="1.0" encoding="utf-8"?>\r\n<manifest xmlns:android="http://schemas.android.com/apk/res/android">\r\n\t<application android:label="Caf\u00e9"\r\n\t\t'
                            'android:name=".A">\r\n\t' + APPLICATION_END + '\r\n</manifest>')
        (self.main / "AndroidManifest.xml").write_bytes(original.encode("utf-8"))
        manifest_patch.apply(self.main, ["127.0.0.1"])
        self.assertEqual((self.main / "AndroidManifest.xml").read_bytes().replace(ATTRIBUTE.encode(), b"", 1), original.encode("utf-8"))

    def test_the_file_keeps_its_mode_and_the_config_is_a_plain_file(self):
        self.put(manifest_fixture())
        os.chmod(str(self.main / "AndroidManifest.xml"), 0o640)
        manifest_patch.apply(self.main, ["127.0.0.1"])
        self.assertEqual(os.stat(str(self.main / "AndroidManifest.xml")).st_mode & 0o777, 0o640)
        self.assertTrue((self.main / CONFIG).is_file() and not (self.main / CONFIG).is_symlink())
        self.assertEqual(sorted(p.name for p in self.main.iterdir()), ["AndroidManifest.xml", "res"])      # no temporary file is left

    def test_the_host_test_is_loopback_literals_and_localhost_and_nothing_near_them(self):
        for host in ("127.0.0.1", "127.0.0.5", "::1", "localhost"):
            self.assertTrue(manifest_patch.is_loopback_host(host), host)
        for host in ("10.0.2.2", "0.0.0.0", "192.0.2.1", "example.test", "127.0.0.1.example.test", "localhost.example.test", "::ffff:127.0.0.1", "", "127.0.0.1\n", "LOCALHOST ", "1", "::"):
            self.assertFalse(manifest_patch.is_loopback_host(host), host)


class Refusals(Base):
    def test_manifest_patch_refuses_an_existing_network_security_config_a_missing_application_and_a_scope_without_a_loopback_backend(self):
        self.put(manifest_fixture("AndroidManifest-network-config.xml"))
        self.refused(text="@xml/network_security_config")                                      # the existing config is named; there is no merge
        self.put(manifest_fixture("AndroidManifest-no-application.xml"))
        self.refused(text="application")
        self.put(manifest_fixture())
        for hosts in ((), ("api.example.test",), ("10.0.2.2", "192.0.2.1"), ("127.0.0.1", "example.test")):
            self.refused(hosts, text="nothing to allow" if not any(manifest_patch.is_loopback_host(h) for h in hosts) else "only loopback")
        self.refused(("127.0.0.1\n",))                                                         # a host with a newline is no loopback literal

    def test_an_existing_config_file_of_ours_is_never_overwritten(self):
        self.put(manifest_fixture())
        (self.main / "res/xml").mkdir(parents=True)
        (self.main / CONFIG).write_text("<mine/>", encoding="utf-8")
        self.refused(text="deepqa_network_security_config.xml")
        self.assertEqual((self.main / CONFIG).read_text(encoding="utf-8"), "<mine/>")

    def test_a_missing_or_unreadable_or_odd_manifest_is_refused_with_nothing_written(self):
        self.refused(text="AndroidManifest.xml")                                               # none
        for text in ("not xml", "<manifest xmlns:android='http://schemas.android.com/apk/res/android'><application>", "<!DOCTYPE m [<!ENTITY e 'x'>]><manifest><application/></manifest>",
                     "<resources/>", "<manifest xmlns:android='http://schemas.android.com/apk/res/android'><application/><application/></manifest>",
                     "<manifest><application/></manifest>"):                                # no namespace for the android prefix
            self.put(text)
            self.refused()
        (self.main / "AndroidManifest.xml").write_bytes(b"<manifest>\xff\xfe</manifest>")                       # not UTF-8
        self.refused()
        (self.main / "AndroidManifest.xml").write_bytes(b"<manifest>" + b"x" * (manifest_patch.LIMIT + 1) + b"</manifest>")
        self.refused(text="larger")

    def test_a_link_in_the_copy_is_never_followed(self):
        outside = make_project(self, {"AndroidManifest.xml": manifest_fixture()})
        os.symlink(str(outside / "AndroidManifest.xml"), str(self.main / "AndroidManifest.xml"))      # a manifest that is a link out of the copy
        before = (outside / "AndroidManifest.xml").read_bytes()
        self.refused(text="link")
        self.assertEqual((outside / "AndroidManifest.xml").read_bytes(), before)
        os.unlink(str(self.main / "AndroidManifest.xml"))
        self.put(manifest_fixture())
        os.symlink(str(outside), str(self.main / "res"))                                       # res is a link to a folder outside the copy
        self.refused(text="link")
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["AndroidManifest.xml"])


class TheText(unittest.TestCase):
    def test_the_text_edit_is_the_one_the_lease_uses(self):
        text = manifest_fixture()
        patched = manifest_patch.patch_text(text, ["127.0.0.1"])
        self.assertEqual(patched.replace(ATTRIBUTE, "", 1), text)
        self.assertIn("127.0.0.1", manifest_patch.config_xml(["127.0.0.1"]))
        self.assertEqual(manifest_patch.CONFIG_REL, CONFIG)
        with self.assertRaises(manifest_patch.PatchRefused):
            manifest_patch.patch_text(manifest_fixture("AndroidManifest-network-config.xml"), ["127.0.0.1"])
        with self.assertRaises(manifest_patch.PatchRefused):
            manifest_patch.config_xml(["example.test"])


if __name__ == "__main__":
    unittest.main()
