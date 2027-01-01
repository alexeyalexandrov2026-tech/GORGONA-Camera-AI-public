"use strict";

// Only on a disposable test gateway. Never log the invitation, code or subscription.
const { execFileSync } = require("node:child_process");
const { chromium } = require(process.argv[2]);
const origin = "https://gorgona-push.alexey-alexandrov2026.workers.dev";
let phase = "launch Chrome";

async function verify() {
  const browser = await chromium.launchPersistentContext("", {
    channel: "chrome",
    headless: true,
    ignoreDefaultArgs: ["--disable-background-networking", "--disable-component-update"],
    args: ["--no-first-run"],
  });
  try {
    await browser.grantPermissions(["notifications"], { origin });
    const desktop = await browser.newPage();
    desktop.setDefaultTimeout(30000);
    phase = "create QR in the installed dashboard";
    await desktop.goto("http://127.0.0.1:8765/");
    if (await desktop.locator("#welcome-enter").isVisible()) {
      await desktop.locator("#welcome-enter").click();
    }
    await desktop.locator('[data-tab="phone"]').click();
    await desktop.locator("#pair-start").click();
    const data = await desktop.locator("#pair-qr[src]").getAttribute("src");
    phase = "decode QR and compare invitation";
    const decode = [
      "import sys, cv2, numpy as np",
      "image = cv2.imdecode(np.frombuffer(sys.stdin.buffer.read(), np.uint8), 0)",
      "print(cv2.QRCodeDetector().detectAndDecode(image)[0])",
    ].join("\n");
    const url = execFileSync(process.argv[3], ["-I", "-B", "-c", decode], {
      input: Buffer.from(data.split(",")[1], "base64"),
      timeout: 15000,
      encoding: "utf8",
    }).trim();
    if (new URL(url).origin !== origin || url !== await desktop.locator("#pair-url").inputValue()) {
      throw new Error();
    }
    console.log("PASS decoded installed gateway QR and matched HTTPS invitation");
    phase = "open mobile page";
    const phone = await browser.newPage();
    await phone.setViewportSize({ width: 390, height: 844 });
    const response = await phone.goto(url);
    if (!response.ok() || new URL(phone.url()).origin !== origin) throw new Error();
    phase = "register Web Push";
    await phone.locator("#allow").click();
    await phone.waitForFunction(() => /^\d{6}$/.test(document.querySelector("#code").textContent));
    phase = "match owner confirmation";
    await desktop.locator("#pair-confirm").waitFor();
    if (await desktop.locator("#pair-code").textContent() !== await phone.locator("#code").textContent()) {
      throw new Error();
    }
    await desktop.locator("#pair-confirm").click();
    const remove = desktop.getByRole("button", { name: "Remove", exact: true });
    await remove.waitFor();
    console.log("PASS matched six digits and confirmed live view + Push");
    try {
      phase = "receive test notification";
      await phone.waitForFunction(async () => {
        const worker = await navigator.serviceWorker.ready;
        return (await worker.getNotifications()).some(n => n.title === "GORGONA");
      }, null, { timeout: 45000 });
      console.log("PASS real Web Push received by Chrome on the clean VM");
    } finally {
      desktop.once("dialog", dialog => dialog.accept());
      await remove.click();
      await remove.waitFor({ state: "detached" });
      console.log("PASS removed test phone");
    }
  } finally {
    await browser.close();
  }
}

verify().catch(error => {
  console.error("FAIL", phase, error.name);
  process.exitCode = 1;
});
