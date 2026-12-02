#!/usr/bin/env node
/**
 * yanger Takeout sync routine (the `yanger sync` command's browser worker).
 *
 * Attaches to an ALREADY-RUNNING, ALREADY-LOGGED-IN Chrome (via its
 * remote-debugging port) and drives Google Takeout to create a fresh
 * YouTube-only export, then watches the download directory for the resulting
 * zip and prints its path so the Python wrapper can import it.
 *
 * Design constraints (why it looks the way it does):
 *   - We NEVER type a password or touch credentials. We attach to the user's
 *     own authenticated session, so this is "the user driving their own
 *     browser", not a bot impersonating them. This keeps us inside Google's
 *     data-portability lane (Takeout) and away from login bot-detection.
 *   - Takeout is asynchronous: you submit an export, Google generates it in the
 *     background. So the script is two phases: (1) configure + let the human
 *     submit, (2) watch for the download.
 *   - The Takeout DOM is a Polymer app with obfuscated class names, so all
 *     automation here is best-effort and text-anchored. A human always verifies
 *     and clicks the final "Create export" — that confirmation is the safety net
 *     if a selector drifts.
 *
 * With --download-only (`yanger sync --resume`) phase 1 is skipped: no new
 * export is submitted; the routine opens the export list and only watches
 * for the download of an export that was already requested.
 *
 * IO contract with the Python wrapper:
 *   - Flags: --browser-url, --download-dir, --wait-minutes, --configure-only,
 *     --download-only.
 *   - All human-facing progress / prompts go to STDERR.
 *   - Exactly one machine-readable JSON line goes to STDOUT at the end, e.g.
 *       {"status":"downloaded","zipPath":"/.../takeout-....zip"}
 *       {"status":"configured"}
 *       {"status":"timeout"}
 *       {"status":"error","message":"..."}
 */

import puppeteer from "puppeteer-core";
import readline from "node:readline";
import { promises as fs } from "node:fs";
import path from "node:path";
import process from "node:process";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (msg) => process.stderr.write(`${msg}\n`);
const emit = (obj) => process.stdout.write(`${JSON.stringify(obj)}\n`);

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith("--")) continue;
    const key = a.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith("--")) {
      args[key] = true;
    } else {
      args[key] = next;
      i++;
    }
  }
  return args;
}

function prompt(question) {
  const rl = readline.createInterface({
    input: process.stdin,
    output: process.stderr,
  });
  return new Promise((resolve) => {
    // The prompt puts the terminal in raw mode, so Ctrl+C arrives here as a
    // key, not a signal; treat it as the 'q' abort.
    rl.on("SIGINT", () => {
      rl.close();
      resolve("q");
    });
    rl.question(question, (ans) => {
      rl.close();
      resolve(ans.trim());
    });
  });
}

/**
 * Click the first element whose visible text matches `text`. Runs inside the
 * page so Polymer's own click handlers fire. Returns true if something matched.
 */
function clickByText(page, text, { exact = true } = {}) {
  return page.evaluate(
    (text, exact) => {
      const want = text.trim().toLowerCase();
      const tags = ["button", "span", "div", "a", "[role='button']"];
      for (const tag of tags) {
        for (const el of document.querySelectorAll(tag)) {
          const t = (el.textContent || "").trim().toLowerCase();
          const hit = exact ? t === want : t.includes(want);
          if (hit) {
            (el.closest("button,[role='button'],a") || el).click();
            return true;
          }
        }
      }
      return false;
    },
    text,
    exact,
  );
}

/**
 * Find the "YouTube and YouTube Music" product row and ensure its checkbox is
 * ticked. Climbs from the label to the nearest ancestor that owns a checkbox.
 */
function ensureYouTubeSelected(page) {
  return page.evaluate(() => {
    const leaves = [...document.querySelectorAll("*")].filter(
      (el) =>
        el.children.length === 0 &&
        /youtube and youtube music/i.test(el.textContent || ""),
    );
    if (!leaves.length) return "not-found";
    let node = leaves[0];
    for (let i = 0; i < 8 && node; i++) {
      const cb = node.querySelector(
        "[role='checkbox'], input[type='checkbox']",
      );
      if (cb) {
        const checked =
          cb.getAttribute("aria-checked") === "true" || cb.checked === true;
        if (!checked) cb.click();
        return checked ? "already-selected" : "selected";
      }
      node = node.parentElement;
    }
    return "no-checkbox";
  });
}

/**
 * Untick the "videos" content type — the account's own uploads as actual video
 * files (often GBs; yanger never reads them) — in YouTube's "All YouTube data
 * included" dialog, then close it. "video metadata" (videos.csv, which yanger
 * does use) is a separate, small type and stays ticked. Best-effort like the
 * rest: returns a state string and the human verifies before submitting.
 */
async function excludeUploadedVideos(page) {
  const opened = await clickByText(page, "All YouTube data included", {
    exact: false,
  });
  if (!opened) return "no-button";
  await sleep(1_200);
  return page.evaluate(() => {
    const dialog = [...document.querySelectorAll("[role='dialog']")].pop();
    if (!dialog) return "no-dialog";
    const label = [...dialog.querySelectorAll("*")].find(
      (el) =>
        el.children.length === 0 &&
        (el.textContent || "").trim().toLowerCase() === "videos",
    );
    const isChecked = (cb) =>
      cb.getAttribute("aria-checked") === "true" || cb.checked === true;
    let state = "not-found";
    for (let node = label, i = 0; node && i < 6; i++) {
      const cb = node.querySelector("[role='checkbox'], input[type='checkbox']");
      if (cb) {
        if (!isChecked(cb)) {
          state = "already-unticked";
        } else {
          cb.click();
          // Verify the click took; a drifted DOM must not report success.
          state = isChecked(cb) ? "click-had-no-effect" : "unticked";
        }
        break;
      }
      node = node.parentElement;
    }
    const ok = [...dialog.querySelectorAll("button,[role='button']")].find(
      (b) => (b.textContent || "").trim().toLowerCase() === "ok",
    );
    if (!ok) return `${state}, no-ok-button (dialog left open)`;
    ok.click();
    return state;
  });
}

/**
 * Phase 1: best-effort pre-selection of a YouTube-only export without the
 * uploaded-videos type. Safe to re-run: every step checks state first.
 */
async function preselect(page) {
  log("Pre-selecting a YouTube-only export …");
  const deselected = await clickByText(page, "Deselect all").catch(
    () => false,
  );
  log(
    deselected
      ? "  ✓ Deselected all products"
      : "  ! Could not find 'Deselect all' — do it manually in Chrome",
  );
  await sleep(800);

  const ytState = await ensureYouTubeSelected(page).catch(() => "error");
  log(
    ytState === "selected" || ytState === "already-selected"
      ? "  ✓ YouTube and YouTube Music selected"
      : `  ! Could not auto-select YouTube (${ytState}) — tick it manually`,
  );
  await sleep(800);

  const vidState = await excludeUploadedVideos(page).catch(() => "error");
  log(
    vidState === "unticked" || vidState === "already-unticked"
      ? "  ✓ Excluded 'videos' (your uploaded video files)"
      : `  ! Could not untick 'videos' (${vidState}) — do it manually (step 1)`,
  );
}

/**
 * If Takeout bounced us to Google sign-in, wait for the human to finish it,
 * then reload Takeout. Without the reload, the pre-selection clicks run against
 * the sign-in page (or a half-redirected one) and all no-op.
 */
async function waitForSignIn(page, startUrl) {
  const onSignIn = () =>
    new URL(page.url()).hostname.startsWith("accounts.google.");
  if (!onSignIn()) return;
  log("Google wants you to sign in — do that in the Chrome window.");
  log("  (waiting; I'll continue automatically once you're signed in)");
  while (onSignIn()) await sleep(2_000);
  log("Signed in — reloading Takeout …");
  await page.goto(startUrl, { waitUntil: "domcontentloaded", timeout: 60_000 });
  await sleep(2_500);
}

/**
 * Poll the download directory until a completed .zip appears (Chrome writes a
 * .crdownload partial first). Returns the newest matching zip path, or null on
 * timeout. Agnostic to HOW the download started — auto-click or the user
 * clicking the email link both land here.
 *
 * Takeout does not update an export's status live, so every 2 minutes the tab
 * is reloaded to make its "Download" button appear — but never mid-download,
 * nor while the user is on a Google sign-in page (it would wipe their typing).
 */
async function waitForZip(dir, sinceMs, waitMinutes, page) {
  const deadline = Date.now() + waitMinutes * 60_000;
  let lastNote = 0;
  let lastReload = Date.now();
  while (Date.now() < deadline) {
    const entries = await fs.readdir(dir).catch(() => []);
    const downloading = entries.some(
      (e) => e.endsWith(".crdownload") || e.endsWith(".tmp"),
    );
    if (!downloading && Date.now() - lastReload > 120_000) {
      lastReload = Date.now();
      if (!new URL(page.url()).hostname.startsWith("accounts.google.")) {
        await page
          .reload({ waitUntil: "domcontentloaded", timeout: 60_000 })
          .catch((e) => log(`  ! Could not refresh the Takeout tab: ${e.message}`));
      }
    }
    if (!downloading) {
      const zips = [];
      for (const e of entries) {
        if (!e.toLowerCase().endsWith(".zip")) continue;
        const st = await fs.stat(path.join(dir, e)).catch(() => null);
        if (st && st.size > 0 && st.mtimeMs >= sinceMs - 1000) {
          zips.push({ name: e, m: st.mtimeMs });
        }
      }
      if (zips.length) {
        zips.sort((a, b) => b.m - a.m);
        return path.join(dir, zips[0].name);
      }
    }
    if (Date.now() - lastNote > 300_000) {
      const left = Math.ceil((deadline - Date.now()) / 60_000);
      log(
        downloading
          ? "  …download in progress"
          : `  …waiting for the export to finish (≈${left} min left)`,
      );
      lastNote = Date.now();
    }
    await sleep(5_000);
  }
  return null;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const browserURL = args["browser-url"] || "http://127.0.0.1:9222";
  const downloadDir = path.resolve(
    args["download-dir"] || "./takeout-downloads",
  );
  const waitMinutes = Number(args["wait-minutes"] ?? 120);
  const configureOnly = Boolean(args["configure-only"]) || waitMinutes <= 0;
  const downloadOnly = Boolean(args["download-only"]);

  await fs.mkdir(downloadDir, { recursive: true });

  log(`Connecting to Chrome at ${browserURL} …`);
  const browser = await puppeteer.connect({
    browserURL,
    defaultViewport: null,
  });

  try {
    const page = await browser.newPage();

    // Route downloads from this tab into our watched directory.
    const client = await page.createCDPSession();
    try {
      await client.send("Browser.setDownloadBehavior", {
        behavior: "allow",
        downloadPath: downloadDir,
        eventsEnabled: true,
      });
    } catch {
      await client.send("Page.setDownloadBehavior", {
        behavior: "allow",
        downloadPath: downloadDir,
      });
    }

    // ASSUMED URL: takeout.google.com/manage lists past exports with a Download
    // button. It is a guess at a stable path; if it moves, the email link still
    // works, and waitForZip does not care how the download started.
    const startUrl = downloadOnly
      ? "https://takeout.google.com/manage"
      : "https://takeout.google.com/";
    log(`Opening ${startUrl} …`);
    await page.goto(startUrl, {
      waitUntil: "domcontentloaded",
      timeout: 60_000,
    });
    await sleep(2_500);
    await waitForSignIn(page, startUrl);

    if (downloadOnly) {
      log("Download-only mode: no new export is submitted.");
      log("In the Chrome window, click 'Download' on the finished export, or");
      log("click the 'Your Google data is ready' email link in THIS window.");
    } else {
      // --- Phase 1: best-effort configuration -------------------------------
      await preselect(page);

      // Takeout can make you sign in again mid-flow (e.g. re-auth before the
      // export). That reload resets every selection, so when the tab comes
      // back from accounts.google.* to Takeout, run the pre-selection again.
      let leftForSignIn = false;
      const onNav = (frame) => {
        if (frame !== page.mainFrame()) return;
        const host = new URL(frame.url()).hostname;
        if (host.startsWith("accounts.google.")) {
          leftForSignIn = true;
        } else if (leftForSignIn && host === "takeout.google.com") {
          leftForSignIn = false;
          log("\nSign-in reloaded Takeout — re-applying the selections …");
          sleep(2_500)
            .then(() => preselect(page))
            .then(() => log("Re-check the export in Chrome before 'Create export'."))
            .catch((e) => log(`  ! Re-applying failed: ${e.message} — do it manually`));
        }
      };
      page.on("framenavigated", onNav);

      // The history format (JSON keeps watched-at timestamps) lives in a nested
      // Polymer dialog that is too brittle to click blind. Guide the human.
      log("");
      log("In the Chrome window, finish configuring the export:");
      log("  1. CHECK 'All YouTube data included' → 'videos' is UNticked, or the");
      log("     export carries every video you uploaded (often GBs).");
      log("  2. (recommended) 'Multiple formats' → set History to JSON so");
      log("     watched-at timestamps survive (default HTML drops them).");
      log("  3. Click 'Next step', then 'Create export'.");
      log("");

      await prompt(
        "When you have clicked 'Create export' (or to abort, type 'q'), press Enter… ",
      ).then((ans) => {
        page.off("framenavigated", onNav);
        if (ans.toLowerCase() === "q") {
          emit({ status: "aborted" });
          process.exit(0);
        }
      });

      if (configureOnly) {
        log(
          "Configure-only mode: not waiting for the download. Google will email a",
        );
        log("link when ready; import it later with `yanger takeout <zip>`.");
        emit({ status: "configured" });
        return;
      }
    }

    // --- Phase 2: wait for the export to materialize ----------------------
    const since = Date.now();
    log(`Watching ${downloadDir} for the export zip …`);
    log(
      "Tip: when Google emails the link, click it in THIS Chrome window — the",
    );
    log("download will land in the watched folder and import automatically.");
    log("(The Takeout tab refreshes every 2 min; Ctrl+C stops waiting.)");

    // The export exists by now, so Ctrl+C means "finish later", not "abort".
    process.on("SIGINT", () => {
      log("\nStopped waiting (Ctrl+C).");
      emit({ status: "interrupted" });
      browser.disconnect();
      process.exit(0);
    });

    const zipPath = await waitForZip(downloadDir, since, waitMinutes, page);
    if (zipPath) {
      log(`✓ Got export: ${zipPath}`);
      emit({ status: "downloaded", zipPath });
    } else {
      log("Stopped waiting — the export isn't ready yet. Large exports often");
      log("take longer than this; Google will email a link when it's done.");
      emit({ status: "timeout" });
    }
  } finally {
    // Detach, never close — it's the user's browser.
    browser.disconnect();
  }
}

main().catch((err) => {
  log(`Error: ${err && err.stack ? err.stack : err}`);
  emit({ status: "error", message: String((err && err.message) || err) });
  process.exit(1);
});
