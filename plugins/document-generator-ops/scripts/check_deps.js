#!/usr/bin/env node

/**
 * Dependency Checker & Auto-Installer for Document Generator Plugin
 *
 * Checks all required dependencies (Node modules + system tools)
 * and optionally auto-installs missing ones.
 *
 * npm packages: for a plugin installed from a marketplace Claude Code installs
 * them itself from package-lock.json. They are missing only when the plugin is
 * loaded in place (--plugin-dir, local-directory marketplace) — then `npm ci`
 * in the plugin directory fixes it. The Playwright browser is never installed
 * by npm; it lives in the global Playwright cache and survives plugin updates.
 *
 * Usage:
 *   node check_deps.js              # Check only, report missing
 *   node check_deps.js --install    # Check and auto-install missing deps
 *
 * Output: JSON { ready, missing[], installed{}, installCommands[] }
 * `ready` is true when Node is supported (20.19+ but not 21, or 22.12+), the npm modules and the Playwright browser are
 * all in place. pandoc and the pandoc PDF engines are optional extras: they are
 * listed in `missing` but do not change `ready`.
 */

const { execSync } = require("child_process");
const path = require("path");
const fs = require("fs");

const pluginDir = path.resolve(__dirname, "..");
const autoInstall = process.argv.includes("--install");

function checkNodeModule(name) {
  try {
    require.resolve(name, { paths: [path.join(pluginDir, "node_modules")] });
    return true;
  } catch (_) {
    return false;
  }
}

/**
 * True when Playwright can start its headless Chromium — the same call the
 * generators make. A launch probe, not a file check: headless mode runs on the
 * separate headless shell, so a full Chromium alone (`--no-shell`) would pass an
 * executablePath() check and still fail to generate. Honours PLAYWRIGHT_BROWSERS_PATH.
 */
async function checkPlaywrightChromium() {
  let chromium;
  try {
    ({ chromium } = require(require.resolve("playwright", { paths: [path.join(pluginDir, "node_modules")] })));
  } catch (_) {
    return false;
  }
  try {
    const browser = await chromium.launch({ args: ["--no-sandbox", "--disable-setuid-sandbox"], timeout: 20000 });
    await browser.close();
    return true;
  } catch (_) {
    return false;
  }
}

function checkSystemTool(name) {
  try {
    execSync(`which ${name} 2>/dev/null`, { encoding: "utf-8" });
    return true;
  } catch (_) {
    return false;
  }
}

function getPlatform() {
  const p = process.platform;
  if (p === "darwin") return "macos";
  if (p === "linux") return "linux";
  if (p === "win32") return "windows";
  return p;
}

function runInstall(cmd, description) {
  try {
    console.error(`[check_deps] Installing: ${description}...`);
    execSync(cmd, { encoding: "utf-8", stdio: ["pipe", "pipe", "pipe"], timeout: 300000 });
    console.error(`[check_deps] Installed: ${description}`);
    return true;
  } catch (err) {
    console.error(`[check_deps] Failed to install ${description}: ${err.message}`);
    return false;
  }
}

async function main() {
  const platform = getPlatform();
  const missing = [];
  const installCommands = [];
  const autoInstalled = [];

  // --- Node.js version (Playwright needs Node 20+, pdfkit needs 20.19+ or 22.12+; see "engines" in package.json) ---
  const [nodeMajor, nodeMinor] = process.versions.node.split(".").map(Number);
  const nodeTooOld = nodeMajor < 20 || (nodeMajor === 20 && nodeMinor < 19) || nodeMajor === 21 || (nodeMajor === 22 && nodeMinor < 12);
  if (nodeTooOld) {
    missing.push({
      type: "node_version",
      description: `Node.js ${process.versions.node} is not supported: Playwright, pdfkit and pdf-parse need Node.js 20.19+ (not 21) or 22.12+`,
      required: true,
    });
  }

  // --- Node Modules ---
  const nodeModules = ["docx", "playwright", "pptxgenjs", "pdfkit", "pdf-parse"];
  const missingModules = nodeModules.filter((m) => !checkNodeModule(m));

  if (missingModules.length > 0) {
    // Install exactly what package-lock.json pins (what Claude Code does on a marketplace install).
    const hasLock = fs.existsSync(path.join(pluginDir, "package-lock.json"));
    const cmd = `cd "${pluginDir}" && ${hasLock ? "npm ci" : "npm install"}`;
    missing.push({
      type: "node_modules",
      names: missingModules,
      description:
        `Missing npm packages: ${missingModules.join(", ")}. ` +
        "Claude Code installs them on a marketplace install; they are missing when the plugin is loaded in place (--plugin-dir)",
    });
    installCommands.push({ description: "Install npm dependencies", command: cmd });

    if (autoInstall) {
      if (runInstall(cmd, "npm dependencies")) {
        autoInstalled.push("node_modules");
      }
    }
  }

  // --- Playwright browsers ---
  // (not probed on Node < 20: requiring Playwright there prints an error and exits)
  let browserMissing = false;
  if (!nodeTooOld && checkNodeModule("playwright")) {
    const hasBrowsers = await checkPlaywrightChromium();
    browserMissing = !hasBrowsers;

    if (!hasBrowsers) {
      const cmd = `cd "${pluginDir}" && npx playwright install chromium`;
      missing.push({
        type: "playwright_browsers",
        name: "chromium",
        description:
          "Playwright Chromium browser not installed — needed for PDF output (DOCX and PPTX do not need it; a browserless PDF is possible with engine: pdfkit). " +
          "The browser goes to the global Playwright cache and survives plugin updates",
      });
      installCommands.push({ description: "Install Playwright Chromium", command: cmd });

      if (autoInstall) {
        if (runInstall(cmd, "Playwright Chromium browser")) {
          autoInstalled.push("playwright_chromium");
        }
      }
    }
  }

  // --- Pandoc (for format conversion + DOCX pandoc engine) ---
  if (!checkSystemTool("pandoc")) {
    const cmd =
      platform === "macos"
        ? "brew install pandoc"
        : platform === "linux"
          ? "sudo apt install -y pandoc"
          : "choco install pandoc";
    missing.push({
      type: "system_tool",
      name: "pandoc",
      description: "Document format converter (needed for DOCX pandoc engine and format conversion)",
      required: false,
      usedBy: "convert.sh, generate_docx.js (pandoc engine), docx_to_pdf.js",
    });
    installCommands.push({ description: "Install pandoc", command: cmd });

    if (autoInstall && platform === "macos") {
      runInstall(cmd, "pandoc") && autoInstalled.push("pandoc");
    }
  }

  // --- PDF Engines for pandoc (convert.sh) ---
  // wkhtmltopdf is deprecated in the pandoc manual and is no longer used.
  const pdfEngines = [
    { name: "weasyprint", label: "WeasyPrint (recommended — best CSS support)" },
    { name: "typst", label: "Typst (lightweight, no LaTeX needed)" },
    { name: "pdflatex", label: "pdflatex (LaTeX; needs extra setup for Cyrillic)" },
  ];

  const availablePdfEngines = pdfEngines.filter((e) => checkSystemTool(e.name));

  if (availablePdfEngines.length === 0) {
    // pip can refuse on distributions with PEP 668 — prefer the system package manager.
    const cmd =
      platform === "macos"
        ? "brew install weasyprint"
        : platform === "linux"
          ? "sudo apt install -y weasyprint"
          : "pip install weasyprint";
    missing.push({
      type: "pdf_engine",
      name: "weasyprint",
      description:
        "No PDF engine found for pandoc-based conversions (convert.sh). " +
        "WeasyPrint recommended. Playwright handles primary PDF generation and does not need one.",
      required: false,
      alternatives: pdfEngines.map((e) => e.label),
    });
    installCommands.push({
      description: "Install WeasyPrint (PDF engine for pandoc conversions)",
      command: cmd,
    });
  }

  // --- Summary ---
  // Re-check after auto-install
  const nowMissingModules = autoInstall
    ? nodeModules.filter((m) => !checkNodeModule(m))
    : missingModules;

  // The browser counts: a first run after a marketplace install has the npm modules but no browser.
  const browserStillMissing = browserMissing && !autoInstalled.includes("playwright_chromium");
  const ready = nowMissingModules.length === 0 && !nodeTooOld && !browserStillMissing;
  const result = {
    ready,
    platform,
    missing: autoInstall ? missing.filter((m) => !autoInstalled.includes(m.type)) : missing,
    installCommands: autoInstall ? installCommands.filter((c) => !autoInstalled.some((a) => c.description.toLowerCase().includes(a.replace("_", " ")))) : installCommands,
    installed: {
      nodeModules: nodeModules.filter((m) => checkNodeModule(m)),
      pandoc: checkSystemTool("pandoc"),
      pdfEngines: availablePdfEngines.map((e) => e.name),
      playwright: checkNodeModule("playwright"),
      playwrightChromium: !browserStillMissing && checkNodeModule("playwright") && !nodeTooOld,
      puppeteer: checkNodeModule("puppeteer"),
    },
    autoInstalled: autoInstall ? autoInstalled : undefined,
  };

  console.log(JSON.stringify(result, null, 2));
}

main().catch((err) => {
  console.error(`[check_deps] ${err.message}`);
  process.exit(1);
});
