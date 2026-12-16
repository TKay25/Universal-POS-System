/* Receipt printing: print in place without pop-ups, and help tills run in
   direct-print mode so receipts go straight to the default printer. */

import { h } from "./dom.js";
import { button, modal, toast } from "./ui.js";

const DIALOG_THRESHOLD_MS = 1200;
const THROTTLE_MS = 800;
const DISMISS_KEY = "pos.printHelpDismissed";
const MODE_KEY = "pos.printMode";
const LAUNCHER_FILENAME = "Universal-POS-Direct-Print.cmd";

let lastPrintAt = -Infinity;

function readFlag(key) {
  try { return window.localStorage.getItem(key); } catch { return null; }
}

function writeFlag(key, value) {
  try { window.localStorage.setItem(key, value); } catch { /* storage unavailable */ }
}

/** Whether the last receipt printed silently ("direct") or opened a preview ("preview"). */
export function lastPrintMode() {
  return readFlag(MODE_KEY);
}

function printWindow(win) {
  const started = performance.now();
  win.print();
  const silent = performance.now() - started < DIALOG_THRESHOLD_MS;
  writeFlag(MODE_KEY, silent ? "direct" : "preview");
  return silent;
}

function readyReceipt(frame) {
  try {
    const doc = frame.contentDocument;
    const win = frame.contentWindow;
    if (!doc || !win) return null;
    if (win.location.href === "about:blank") return null;
    return doc;
  } catch {
    return null;
  }
}

function printLoadedFrame(frame) {
  const doc = readyReceipt(frame);
  if (!doc || doc.readyState !== "complete" || !doc.querySelector(".sheet")) return null;
  try {
    return { ok: true, silent: printWindow(frame.contentWindow) };
  } catch {
    return null;
  }
}

function printHiddenFrame(url) {
  return new Promise((resolve) => {
    let settled = false;
    let poll = null;
    let timeout = null;
    const frame = h("iframe", {
      class: "print-frame",
      src: url,
      style: {
        position: "fixed", left: "-10000px", top: "0", width: "420px", height: "640px", border: "0",
      },
      attrs: { title: "Receipt printer", tabindex: "-1", "aria-hidden": "true" },
    });
    const finish = (result) => {
      if (settled) return;
      settled = true;
      clearInterval(poll);
      clearTimeout(timeout);
      resolve(result);
      setTimeout(() => frame.remove(), 500);
    };
    /* A new frame can fire load for its empty starting document while the
       receipt is still on its way, so keep checking until the receipt markup
       has actually arrived instead of failing on that first event. */
    const tryPrint = () => {
      if (settled) return;
      const doc = readyReceipt(frame);
      if (!doc) return;
      if (doc.readyState !== "complete" || !doc.querySelector(".sheet")) {
        if (doc.readyState === "complete" && doc.contentType && doc.contentType !== "text/html") {
          finish({ ok: false, silent: false });
        }
        return;
      }
      try {
        finish({ ok: true, silent: printWindow(frame.contentWindow) });
      } catch {
        finish({ ok: false, silent: false });
      }
    };
    frame.addEventListener("load", tryPrint);
    frame.addEventListener("error", () => finish({ ok: false, silent: false }));
    document.body.appendChild(frame);
    poll = setInterval(tryPrint, 120);
    timeout = setTimeout(() => finish({ ok: false, silent: false }), 12000);
  });
}

/**
 * Print a receipt without opening a pop-up window.
 * Uses an already-loaded receipt frame when available, otherwise loads `url`
 * into an off-screen frame.
 */
export function printDocument({ url, frame = null, onDone = null } = {}) {
  const now = performance.now();
  if (now - lastPrintAt < THROTTLE_MS) return false;
  lastPrintAt = now;

  if (frame) {
    const result = printLoadedFrame(frame);
    if (result) {
      onDone?.(result);
      return true;
    }
  }
  if (!url) {
    onDone?.({ ok: false, silent: false });
    return false;
  }
  printHiddenFrame(url).then((result) => onDone?.(result));
  return true;
}

function launcherScript(origin) {
  const url = `${origin}/pos`;
  return [
    "@echo off",
    "setlocal EnableExtensions",
    "title Universal POS - Direct print launcher",
    `set "POS_URL=${url}"`,
    'set "PROFILE=%LOCALAPPDATA%\\UniversalPOS\\DirectPrintProfile"',
    "",
    'set "BROWSER="',
    'if exist "%ProgramFiles(x86)%\\Microsoft\\Edge\\Application\\msedge.exe" set "BROWSER=%ProgramFiles(x86)%\\Microsoft\\Edge\\Application\\msedge.exe"',
    'if not defined BROWSER if exist "%ProgramFiles%\\Microsoft\\Edge\\Application\\msedge.exe" set "BROWSER=%ProgramFiles%\\Microsoft\\Edge\\Application\\msedge.exe"',
    'if not defined BROWSER if exist "%ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe" set "BROWSER=%ProgramFiles%\\Google\\Chrome\\Application\\chrome.exe"',
    'if not defined BROWSER if exist "%ProgramFiles(x86)%\\Google\\Chrome\\Application\\chrome.exe" set "BROWSER=%ProgramFiles(x86)%\\Google\\Chrome\\Application\\chrome.exe"',
    'if not defined BROWSER if exist "%LOCALAPPDATA%\\Google\\Chrome\\Application\\chrome.exe" set "BROWSER=%LOCALAPPDATA%\\Google\\Chrome\\Application\\chrome.exe"',
    "if not defined BROWSER (",
    "  echo.",
    "  echo Microsoft Edge or Google Chrome was not found on this PC.",
    "  echo Install Edge or Chrome and then run this launcher again.",
    "  echo.",
    "  pause",
    "  exit /b 1",
    ")",
    "",
    'if not exist "%PROFILE%" mkdir "%PROFILE%"',
    "",
    "echo Setting up the Universal POS shortcut on your desktop...",
    'powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $lnk = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath(\'Desktop\')) \'Universal POS.lnk\')); $q = [char]34; $lnk.TargetPath = $env:BROWSER; $lnk.Arguments = \'--kiosk-printing --user-data-dir=\' + $q + $env:PROFILE + $q + \' --app=\' + $env:POS_URL + \' --no-first-run --no-default-browser-check\'; $lnk.WorkingDirectory = Split-Path $env:BROWSER; $lnk.IconLocation = $env:BROWSER + \',0\'; $lnk.Description = \'Universal POS till - direct receipt printing\'; $lnk.Save()"',
    "if errorlevel 1 echo Could not create the desktop shortcut, but the till will still open.",
    "",
    'if /i "%~1"=="/install" (',
    '  echo Done. Open the "Universal POS" shortcut on your desktop to start the till.',
    "  exit /b 0",
    ")",
    "",
    "echo Opening Universal POS in direct-print mode...",
    'start "" "%BROWSER%" --kiosk-printing --user-data-dir="%PROFILE%" --app=%POS_URL% --no-first-run --no-default-browser-check',
    "exit /b 0",
    "",
  ].join("\r\n");
}

/** Download a Windows launcher that opens the till with silent (direct) printing. */
export function downloadLauncher() {
  const origin = window.location.origin;
  if (!/^https?:\/\/[^\s"&|<>^%]+$/.test(origin)) {
    toast("The direct-print launcher cannot be built from this address.", "error");
    return;
  }
  const blob = new Blob([launcherScript(origin)], { type: "application/octet-stream" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = LAUNCHER_FILENAME;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
  toast("Launcher downloaded. Run it on this PC to finish setup.", "success");
}

/** Steps for switching a till to direct receipt printing. */
export function openDirectPrintHelp({ firstTime = false } = {}) {
  let instance;
  instance = modal({
    title: "Print receipts without the preview",
    subtitle: firstTime ? "A print preview opened - here is how to skip it" : "One-time setup on each till",
    size: "sm",
    icon: "printer",
    onClose: () => { if (firstTime) writeFlag(DISMISS_KEY, "1"); },
    body: h("div", { class: "col gap-3" },
      h("div", { class: "small" },
        "Browsers always show a print preview in a normal window. Open the till with the direct-print launcher and Print receipt sends the receipt straight to the default printer."),
      h("ol", { class: "print-steps" },
        h("li", {}, h("strong", {}, "Download the launcher"), " and open the file on this till PC (Windows). If Windows shows a security prompt, choose More info, then Run anyway."),
        h("li", {}, "It creates a ", h("strong", {}, "Universal POS"), " shortcut on the desktop and opens the till in direct-print mode. Start the till from that shortcut from now on — sign in once there."),
        h("li", {}, "Make the receipt printer the Windows default printer with the right paper size (58mm or 80mm).")),
      h("div", { class: "tiny dim" },
        "Already running the Universal POS desktop shortcut? If the preview still opens, the printer may need to be set as the Windows default printer.")),
    footer: [
      button(firstTime ? "Don't show again" : "Close", { onClick: () => instance.close() }),
      button("Download launcher", { variant: "primary", icon: "download", onClick: () => downloadLauncher() }),
    ],
  });
  return instance;
}

/** Shown once per browser after a print that opened the preview. */
export function maybeShowDirectPrintTip() {
  if (readFlag(DISMISS_KEY) === "1") return;
  openDirectPrintHelp({ firstTime: true });
}
