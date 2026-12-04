from __future__ import annotations

import time

from helpers import *  # noqa: F401,F403
import heal_check

BASE = """import { test, expect } from './deep-qa-fixture';
test('pay', async ({ page }) => {
  await page.goto('/checkout');
  await page.getByRole('button', { name: 'Pay' }).click();
  await expect(page.getByText('Paid')).toBeVisible();
  // ok
});
"""
PAY = "getByRole('button', { name: 'Pay' })"


class HealCheck(unittest.TestCase):                                             # Review Focus 3
    def ok(self, after, before=BASE):
        return heal_check.check(before, after)[0]

    def test_locator_only_change_passes(self):
        self.assertTrue(self.ok(BASE.replace(PAY, "locator('#pay')")))
        self.assertTrue(self.ok(BASE.replace(PAY, "getByTestId('pay').first()")))
        self.assertTrue(self.ok(BASE.replace(PAY, "frameLocator('#f').getByText(`Pay ${label}`).nth(1)")))

    def test_identical_text_passes(self):
        self.assertEqual(heal_check.check(BASE, BASE)[0], True)

    def test_added_wait_and_timeout_pass(self):
        self.assertTrue(self.ok(BASE.replace("  await page.getByRole", "  await page.waitForTimeout(500);\n  await page.getByRole")))
        self.assertTrue(self.ok(BASE.replace(".click()", ".click({ timeout: 10000 })")))

    def test_the_other_waits_pass(self):
        for wait in ("await page.waitForLoadState('networkidle');", "await page.waitForSelector('#pay', { state: 'visible' });",
                     "await page.locator('#pay').waitFor();", "await page.getByText('x').first().waitFor({ state: 'visible' });",
                     "page.waitForTimeout(100);"):
            self.assertTrue(self.ok(BASE.replace("  await page.getByRole", "  %s\n  await page.getByRole" % wait)), wait)

    def test_waits_without_semicolons_pass(self):
        before = BASE.replace(";\n", "\n")
        after = before.replace("  await page.getByRole", "  await page.waitForTimeout(500)\n  await page.getByRole")
        self.assertTrue(self.ok(after, before))

    def test_a_removed_wait_passes(self):
        with_wait = BASE.replace("  await page.getByRole", "  await page.waitForTimeout(500);\n  await page.getByRole")
        self.assertTrue(self.ok(BASE, with_wait))

    def test_a_timeout_edit_passes(self):
        slow = BASE.replace(".click()", ".click({ timeout: 10000 })")
        self.assertTrue(self.ok(slow.replace("10000", "20000"), slow))
        self.assertTrue(self.ok(BASE.replace("{ name: 'Pay' }", "{ name: 'Pay', timeout: 5000 }")))
        self.assertTrue(self.ok(BASE.replace("page.goto('/checkout')", "page.goto('/checkout', { timeout: 9000 })")))

    def test_comment_only_change_passes(self):
        self.assertTrue(self.ok(BASE.replace("// ok", "// healed: the button moved")))
        self.assertTrue(self.ok(BASE.replace("// ok", "/* healed */")))

    def test_removing_an_expect_fails(self):
        self.assertFalse(self.ok(BASE.replace("  await expect(page.getByText('Paid')).toBeVisible();\n", "")))

    def test_changing_an_expected_value_fails(self):
        self.assertFalse(self.ok(BASE.replace("getByText('Paid')", "getByText('Pending')")))
        self.assertFalse(self.ok(BASE.replace(".toBeVisible()", ".toBeHidden()")))
        self.assertFalse(self.ok(BASE.replace("await expect(page.getByText('Paid')).toBeVisible();",
                                              "await expect(page.getByText('Paid')).toBeVisible();\n  await expect(1).toBe(1);")))

    def test_skip_soft_and_not_fail(self):
        self.assertFalse(self.ok(BASE.replace("test('pay'", "test.skip('pay'")))
        self.assertFalse(self.ok(BASE.replace("await expect(", "await expect.soft(")))
        self.assertFalse(self.ok(BASE.replace(".toBeVisible()", ".not.toBeVisible()")))
        self.assertFalse(self.ok(BASE.replace("test('pay'", "test.fixme('pay'")))

    def test_a_locator_inside_expect_cannot_change(self):
        self.assertFalse(self.ok(BASE.replace("expect(page.getByText('Paid'))", "expect(page.locator('#status'))")))
        self.assertFalse(self.ok(BASE.replace(".toBeVisible()", ".toBeVisible({ timeout: 1 }).catch(() => {})")))

    def test_logic_smuggled_into_a_locator_argument_fails(self):
        for arg in ("(() => '#pay')()", "eval('x')", "new String('#pay')", "require('x')", "test.info().title",
                    "await page.goto('/admin')", "page.goto('/admin')", "x = '#pay'", "expect(1).toBe(2)",
                    "function () { return '#pay'; }()"):
            self.assertFalse(self.ok(BASE.replace(PAY, "locator(%s)" % arg)), arg)

    def test_logic_smuggled_into_a_template_or_filter_fails(self):
        self.assertFalse(self.ok(BASE.replace(PAY, "locator(`#${eval('x')}`)")))
        self.assertFalse(self.ok(BASE.replace(PAY, "locator('#pay').filter({ has: eval('x') })")))

    def test_logic_smuggled_into_a_wait_fails(self):
        for wait in ("await page.waitForTimeout(eval('1'));", "await page.waitForTimeout((() => 1)());",
                     "await page.waitForSelector(await page.goto('/x'));"):
            self.assertFalse(self.ok(BASE.replace("  await page.getByRole", "  %s\n  await page.getByRole" % wait)), wait)

    def test_a_wait_that_cannot_be_dropped_fails(self):
        for wait in ("await page.waitForTimeout(500).then(() => 1);", "const h = await page.waitForSelector('#a');",
                     "if (x) await page.waitForTimeout(1);"):
            self.assertFalse(self.ok(BASE.replace("  await page.getByRole", "  %s\n  await page.getByRole" % wait)), wait)

    def test_a_wait_after_a_condition_cannot_hide_a_weakened_assertion(self):
        before = BASE.replace("  await page.getByRole", "  if (x) await page.waitForTimeout(1);\n  await page.getByRole")
        after = BASE.replace("  await page.getByRole", "  if (x) await page.getByRole")
        self.assertFalse(self.ok(after, before))

    def test_other_statements_fail(self):
        self.assertFalse(self.ok(BASE.replace("  // ok", "  await page.goto('/admin');")))
        self.assertFalse(self.ok(BASE.replace("page.goto('/checkout')", "page.goto('/other')")))
        self.assertFalse(self.ok(BASE.replace(".click()", ".dblclick()")))
        self.assertFalse(self.ok(BASE.replace(".click()", ".click(1)")))

    def test_a_locator_kept_in_a_variable_cannot_change(self):                 # Important 1, variable indirection
        before = BASE.replace("  await expect(page.getByText('Paid')).toBeVisible();",
                              "  const status = page.getByText('Paid');\n  await expect(status).toBeVisible();")
        self.assertTrue(self.ok(before, before))
        self.assertFalse(self.ok(before.replace("getByText('Paid')", "getByText('Nothing')"), before))
        self.assertFalse(self.ok(before.replace("getByText('Paid')", "locator('#other')"), before))

    def test_a_helper_that_asserts_on_its_parameter_cannot_get_another_locator(self):
        before = BASE.replace("test('pay'", "async function seen(l) { await expect(l).toBeVisible(); }\ntest('pay'").replace(
            "  await expect(page.getByText('Paid')).toBeVisible();", "  await seen(page.getByText('Paid'));")
        self.assertFalse(self.ok(before.replace("getByText('Paid')", "getByText('Nothing')"), before))

    def test_a_read_that_is_asserted_cannot_change_its_locator(self):
        before = BASE.replace("  await expect(page.getByText('Paid')).toBeVisible();",
                              "  const t = await page.getByText('Paid').textContent();\n  expect(t).toBe('Paid');")
        self.assertTrue(self.ok(before, before))
        self.assertFalse(self.ok(before.replace("getByText('Paid')", "getByText('Nothing')"), before))
        count = BASE.replace("  await expect(page.getByText('Paid')).toBeVisible();",
                             "  expect(await page.getByRole('row').count()).toBe(3);")
        self.assertFalse(self.ok(count.replace("getByRole('row')", "getByRole('cell')"), count))

    def test_only_an_interaction_on_the_chain_lets_it_change(self):
        for action in ("fill('x')", "press('Enter')", "check()", "hover()", "selectOption('a')", "waitFor({ state: 'visible' })"):
            before = BASE.replace(".click()", "." + action)
            self.assertTrue(self.ok(before.replace(PAY, "locator('#pay')"), before), action)

    def test_an_aliased_expect_is_refused(self):
        aliased = BASE.replace("{ test, expect }", "{ test, expect as e }").replace(
            "await expect(page.getByText('Paid'))", "await e(page.getByText('Paid'))")
        ok, reason = heal_check.check(aliased, aliased)
        self.assertFalse(ok)
        self.assertIn("expect", reason)
        self.assertFalse(self.ok(aliased.replace("getByText('Paid')", "getByText('Nothing')"), aliased))

    def test_expect_bound_to_a_name_is_refused(self):
        for binding in ("const e = expect.configure({ timeout: 1000 });", "const e = test.expect;", "const { expect: e } = test;",
                        "const e = expect;", "let e; e = expect;", "helper(expect);", "const { expect } = test;"):
            text = BASE.replace("  await page.goto", "  %s\n  await page.goto" % binding)
            self.assertFalse(heal_check.check(text, text)[0], binding)

    def test_calling_expect_in_its_forms_is_not_a_binding(self):
        text = BASE.replace("  // ok", "  expect.soft(1).toBe(1);\n  test.expect(1).toBe(1);\n  expect.extend({});\n  const m = expect.poll(() => 1);")
        self.assertTrue(heal_check.check(text, text)[0])

    def test_tokenizer_error_fails(self):
        self.assertFalse(self.ok(BASE.replace("'Paid')", "'Paid)")))
        self.assertFalse(self.ok(BASE.replace("// ok", "/* ok")))
        self.assertFalse(self.ok(BASE.replace("toBeVisible()", "toBeVisible(")))
        self.assertFalse(self.ok(BASE.replace("{ page }", "{ page")), "unbalanced")
        r = run_py(WEBQA / "heal_check.py", "--before", str(PLUGIN / "tests/fixtures/heal/base.spec.ts"),
                   "--after", str(PLUGIN / "tests/fixtures/heal/unterminated.spec.ts"), cwd=PLUGIN)
        self.assertEqual(r.returncode, 4)

    def test_the_reason_names_the_first_difference_and_is_masked(self):
        ok, reason = heal_check.check(BASE, BASE.replace("'Paid'", "'Paid token=abc123secret'"))
        self.assertFalse(ok)
        self.assertIn("token=***", reason.replace("\\", ""))
        self.assertNotIn("abc123secret", reason)

    def test_tokens_cover_regexes_templates_and_comments(self):
        toks = heal_check.tokens("a = /x\\/y[/]/i; b = a / 2; c = `x${ `n${1}` }y`; // gone\n/* gone */ d")
        values = [v for _, v in toks]
        self.assertIn("/x\\/y[/]/i", values)
        self.assertEqual(values.count("/"), 1)
        self.assertEqual(values[-1], "d")
        self.assertNotIn("gone", " ".join(values))

    def test_the_command_line(self):
        fixtures = PLUGIN / "tests/fixtures/heal"
        ok = run_py(WEBQA / "heal_check.py", "--before", str(fixtures / "base.spec.ts"),
                    "--after", str(fixtures / "healed.spec.ts"), cwd=PLUGIN)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        bad = run_py(WEBQA / "heal_check.py", "--before", str(fixtures / "base.spec.ts"),
                     "--after", str(fixtures / "weakened.spec.ts"), cwd=PLUGIN)
        self.assertEqual(bad.returncode, 4)
        self.assertIn("differ", bad.stderr + bad.stdout)
        missing = run_py(WEBQA / "heal_check.py", "--before", str(fixtures / "nope.ts"),
                         "--after", str(fixtures / "healed.spec.ts"), cwd=PLUGIN)
        self.assertEqual(missing.returncode, 5)

    def test_check_is_linear(self):
        big = BASE * 4000
        edited = big.replace(PAY, "locator('#pay')")
        self.assertNotEqual(big, edited)
        start = time.process_time()
        self.assertTrue(heal_check.check(big, edited)[0])
        self.assertLess(time.process_time() - start, 5.0)

    def test_hostile_nesting_is_linear(self):
        hostile = "a" + ".locator(a" * 20000 + ")" * 20000 + ";"
        start = time.process_time()
        heal_check.check(hostile, hostile + " ")
        self.assertLess(time.process_time() - start, 5.0)


if __name__ == "__main__":
    unittest.main()
