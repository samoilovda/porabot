// Draws the frames written by record.py as a chat and packs them into a GIF (needs Chrome and ffmpeg).
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require("playwright-core");

const [, , input, output] = process.argv;
const chrome = process.env.CHROMIUM_PATH ||
  ["/usr/bin/chromium", "/usr/bin/google-chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"].find(fs.existsSync);

const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;");
// Telegram Markdown as far as the bot uses it: *bold*, _italic_, `code`, backslash escapes.
const format = (s) =>
  esc(s).replace(/\\([^\w\s])/g, (_, c) => `&#${c.charCodeAt(0)};`)
    .replace(/\*([^*\n]+)\*/g, "<b>$1</b>").replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/\n/g, "<br>");

const css = `
  * { box-sizing: border-box; margin: 0 }
  body { width: 440px; height: 640px; font: 15px/1.38 -apple-system, "Segoe UI", Roboto, sans-serif; color: #17212b;
         background: #d5e3dc; display: flex; flex-direction: column; overflow: hidden }
  header { background: #fff; padding: 11px 16px; font-weight: 600; border-bottom: 1px solid #c9d6d0 }
  header span { display: block; font-weight: 400; font-size: 13px; color: #6d7f8a }
  main { flex: 1; overflow: hidden; display: flex; flex-direction: column; justify-content: flex-end; padding: 10px 12px }
  .m { max-width: 84%; margin-top: 8px; align-self: flex-start }
  .m.me { align-self: flex-end }
  .t { background: #fff; border-radius: 14px; padding: 8px 12px; width: fit-content; min-width: 40px }
  .me .t { background: #dcf8c6 }
  .r { display: flex; gap: 4px; margin-top: 4px }
  .b { flex: 1; text-align: center; background: #87a698; color: #fff; border-radius: 9px; padding: 6px 4px; font-size: 13px; white-space: nowrap }
  .b.tap { background: #3f6b58 }
  footer { background: #fff; padding: 12px 16px; border-top: 1px solid #c9d6d0; min-height: 46px }
  footer.idle { color: #93a3ad }
  i { display: inline-block; width: 2px; height: 17px; background: #3f8fd0; vertical-align: -3px; margin-left: 1px }`;

function page(frame) {
  let marked = false;
  const messages = frame.chat.slice(-8).map((m, n, all) => {
    const last = !all.slice(n + 1).some((x) => x.bot);
    // Older keyboards are left out: on a phone they have scrolled away.
    const rows = last ? m.buttons.slice(0, 3) : [];
    return `<div class="m ${m.bot ? "" : "me"}"><div class="t">${m.bot ? format(m.text) : esc(m.text)}</div>${rows.map((row) =>
      `<div class="r">${row.map((b) => {
        const tap = frame.tap && !marked && b.includes(frame.tap);
        if (tap) marked = true;
        return `<div class="b ${tap ? "tap" : ""}">${esc(b)}</div>`;
      }).join("")}</div>`).join("")}</div>`;
  }).join("");
  const input = frame.typing ? `<footer>${esc(frame.typing)}<i></i></footer>` : `<footer class="idle">Message</footer>`;
  return `<!doctype html><meta charset="utf-8"><style>${css}</style><header>Porabot<span>bot</span></header><main>${messages}</main>${input}`;
}

(async () => {
  const frames = JSON.parse(fs.readFileSync(input, "utf8"));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "porabot-demo-"));
  const browser = await chromium.launch({ executablePath: chrome });
  const tab = await browser.newPage({ viewport: { width: 440, height: 640 }, deviceScaleFactor: 1.5 });
  const list = [];
  for (const [n, frame] of frames.entries()) {
    await tab.setContent(page(frame));
    const file = path.join(dir, `${String(n).padStart(4, "0")}.png`);
    await tab.screenshot({ path: file });
    list.push(`file '${file}'\nduration ${frame.hold}`);
  }
  await browser.close();
  list.push(list[list.length - 1].split("\n")[0]);
  fs.writeFileSync(path.join(dir, "list.txt"), list.join("\n"));
  execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", path.join(dir, "list.txt"),
    "-vf", "fps=15,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle", output]);
  console.log(output, Math.round(fs.statSync(output).size / 1024), "KB");
})();
