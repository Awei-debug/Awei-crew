// 界面还原的视觉审查用的截图工具：无头 Chrome + CDP，不依赖任何 npm 包（Node 24 自带 WebSocket）。
//
// 无头运行，不弹窗口、不抢焦点；用临时用户目录，不碰用户自己的浏览器配置；
// 调试端口只监听 127.0.0.1；结束时关闭浏览器并删掉临时目录。
//
// 用法（场景脚本里）：
//   import { withPage } from "./shot.mjs";
//   await withPage({ width: 1440, height: 900 }, async (page) => {
//     await page.goto("http://127.0.0.1:8765/<原型目录>/index.html");
//     await page.waitFor("document.querySelector('.leaflet-container')");
//     await page.click("button.some-entry");
//     await page.sleep(400);                       // 等动画结束
//     await page.screenshot("shots/<任务号>/proto-1440-default.png");
//   });

import { spawn, spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";

const CHROME = process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function getJson(url, timeout = 10_000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    try {
      const res = await fetch(url);
      if (res.ok) return await res.json();
    } catch {
      // 浏览器还没起来
    }
    await sleep(100);
  }
  throw new Error("连不上无头 Chrome：" + url);
}

function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  let id = 0;
  const pending = new Map();
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    const waiter = msg.id && pending.get(msg.id);
    if (!waiter) return;
    pending.delete(msg.id);
    if (msg.error) waiter.reject(new Error(msg.error.message));
    else waiter.resolve(msg.result);
  };
  const ready = new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error("CDP 连接失败"));
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const i = ++id;
    pending.set(i, { resolve, reject });
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  return { ws, ready, send };
}

export async function withPage({ width = 1440, height = 900, port = 9333 } = {}, fn) {
  const profile = mkdtempSync(join(tmpdir(), "fidelity-chrome-"));
  const chrome = spawn(CHROME, [
    "--headless=new",
    `--remote-debugging-port=${port}`,
    "--remote-debugging-address=127.0.0.1",
    `--user-data-dir=${profile}`,
    `--window-size=${width},${height}`,
    "--hide-scrollbars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "about:blank",
  ], { stdio: "ignore" });

  let browser = null;
  try {
    const version = await getJson(`http://127.0.0.1:${port}/json/version`);
    browser = connect(version.webSocketDebuggerUrl);
    await browser.ready;
    const targets = await getJson(`http://127.0.0.1:${port}/json/list`);
    const target = targets.find((t) => t.type === "page");
    const tab = connect(target.webSocketDebuggerUrl);
    await tab.ready;
    const { send } = tab;
    await send("Page.enable");
    await send("Runtime.enable");
    await send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false });

    const page = {
      send,
      sleep,
      async eval(expression) {
        const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
        if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description ?? r.exceptionDetails.text);
        return r.result.value;
      },
      async waitFor(expression, timeout = 10_000) {
        const end = Date.now() + timeout;
        while (Date.now() < end) {
          if (await page.eval(`!!(${expression})`)) return;
          await sleep(100);
        }
        throw new Error("等待超时：" + expression);
      },
      async goto(url) {
        await send("Page.navigate", { url });
        await sleep(100);
        await page.waitFor("document.readyState === 'complete'", 30_000);
      },
      /** 元素中心点的视口坐标；找不到元素就报错。 */
      async center(selector) {
        const box = await page.eval(`(() => {
          const el = document.querySelector(${JSON.stringify(selector)});
          if (!el) return null;
          el.scrollIntoView({ block: "nearest", inline: "nearest" });
          const r = el.getBoundingClientRect();
          return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })()`);
        if (!box) throw new Error("找不到元素：" + selector);
        return box;
      },
      async move(x, y) {
        await send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
      },
      async hover(selector) {
        const { x, y } = await page.center(selector);
        await page.move(x, y);
      },
      /** 真实的鼠标点击（经过 hover、mousedown、mouseup、click）。modifiers：Alt=1、Ctrl=2、Meta=4、Shift=8。 */
      async clickAt(x, y, modifiers = 0) {
        await page.move(x, y);
        await send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1, modifiers });
        await send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1, modifiers });
      },
      async click(selector, modifiers = 0) {
        const { x, y } = await page.center(selector);
        await page.clickAt(x, y, modifiers);
      },
      /** 拖动：从 (x1,y1) 按下，分 steps 步移到 (x2,y2) 松开。 */
      async drag(x1, y1, x2, y2, steps = 10) {
        await page.move(x1, y1);
        await send("Input.dispatchMouseEvent", { type: "mousePressed", x: x1, y: y1, button: "left", clickCount: 1 });
        for (let i = 1; i <= steps; i++) {
          const x = x1 + ((x2 - x1) * i) / steps;
          const y = y1 + ((y2 - y1) * i) / steps;
          await send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y, button: "left", buttons: 1 });
        }
        await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: x2, y: y2, button: "left", clickCount: 1 });
      },
      /** 按键，key 用 DOM 的 key 名，如 "Escape"、"ArrowRight"、"Enter"。 */
      async key(key, modifiers = 0) {
        await send("Input.dispatchKeyEvent", { type: "keyDown", key, code: key, modifiers });
        await send("Input.dispatchKeyEvent", { type: "keyUp", key, code: key, modifiers });
      },
      async type(text) {
        await send("Input.insertText", { text });
      },
      async screenshot(path) {
        mkdirSync(dirname(path), { recursive: true });
        const r = await send("Page.captureScreenshot", { format: "png" });
        writeFileSync(path, Buffer.from(r.data, "base64"));
        return path;
      },
    };
    return await fn(page);
  } finally {
    try {
      if (browser) await Promise.race([browser.send("Browser.close"), sleep(2000)]);
    } catch {
      // 浏览器已经退出
    }
    await sleep(300);
    if (chrome.exitCode === null) spawnSync("taskkill", ["/PID", String(chrome.pid), "/T", "/F"], { stdio: "ignore" });
    for (let i = 0; i < 10; i++) {
      try {
        rmSync(profile, { recursive: true, force: true });
        break;
      } catch {
        await sleep(300);
      }
    }
  }
}
