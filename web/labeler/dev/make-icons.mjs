// Renders public/icon.svg to public/icon-192.png and public/icon-512.png with the local Chromium.
//   node dev/make-icons.mjs
import { chromium } from "@playwright/test";
import { existsSync, readFileSync } from "fs";
import { homedir } from "os";
import { join } from "path";

const cached = join(homedir(), "Library/Caches/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-mac-arm64/chrome-headless-shell");
const browser = await chromium.launch(existsSync(cached) ? { executablePath: cached } : { channel: "chrome" });
const svg = readFileSync(new URL("../public/icon.svg", import.meta.url), "utf8");
for (const size of [192, 512]) {
  const page = await browser.newPage({ viewport: { width: size, height: size } });
  await page.setContent(`<style>html,body{margin:0}svg{display:block;width:${size}px;height:${size}px}</style>${svg}`);
  await page.screenshot({ path: new URL(`../public/icon-${size}.png`, import.meta.url).pathname });
  await page.close();
}
await browser.close();
