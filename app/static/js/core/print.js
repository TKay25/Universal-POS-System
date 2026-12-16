/* Direct receipt printing: a Windows launcher that opens the till in
   Edge/Chrome direct-print mode so Print receipt goes straight to the
   default printer with no print preview dialog. */

import { h } from "./dom.js";
import { button, modal, toast } from "./ui.js";

const LAUNCHER_FILENAME = "Universal-POS-Direct-Print.cmd";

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
export function openDirectPrintHelp() {
  let instance;
  instance = modal({
    title: "Print receipts without the preview",
    subtitle: "One-time setup on each till",
    size: "sm",
    icon: "printer",
    body: h("div", { class: "col gap-3" },
      h("div", { class: "small" },
        "Browsers always show a print preview in a normal window. Open the till with the direct-print launcher and Print receipt sends the receipt straight to the default printer."),
      h("ol", { class: "print-steps" },
        h("li", {}, h("strong", {}, "Download the launcher"), " and open the file on this till PC (Windows). If Windows shows a security prompt, choose More info, then Run anyway."),
        h("li", {}, "It creates a ", h("strong", {}, "Universal POS"), " shortcut on the desktop and opens the till in direct-print mode. Start the till from that shortcut from now on — sign in once there."),
        h("li", {}, "Make the receipt printer the Windows default printer with the right paper size (58mm or 80mm).")),
      h("div", { class: "tiny dim" },
        "Already starting the till from the Universal POS shortcut? If the preview still opens, the receipt printer may not be set as the Windows default printer.")),
    footer: [
      button("Close", { onClick: () => instance.close() }),
      button("Download launcher", { variant: "primary", icon: "download", onClick: () => {
        downloadLauncher();
        instance.close();
      } }),
    ],
  });
  return instance;
}
