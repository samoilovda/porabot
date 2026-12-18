const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { parseHTML } = require("linkedom");
const tick = () => new Promise((resolve) => setImmediate(resolve));

// Made-up program: the owner's real lists never go into this repository.
function exercise(title, extra) {
  return Object.assign(
    {
      title,
      plan: "3×12",
      sets_min: 3,
      sets_max: 3,
      reps_min: 12,
      reps_max: 12,
      bodyweight: false,
      technique: null,
      previous: "Прошлый раз (пн 01.12): 40 кг 3×12",
      previous_sets: [
        { weight: 40, reps: 12 },
        { weight: 40, reps: 12 },
      ],
    },
    extra || {},
  );
}
function state(workout, extra) {
  return Object.assign(
    {
      language: "ru",
      summary: null,
      parts: [
        {
          id: 1,
          title: "День А",
          note: "",
          last: null,
          exercises: [exercise("Жим", { technique: "smith" })],
        },
        { id: 2, title: "День Б", note: "", last: null, exercises: [] },
      ],
      workout: workout || null,
    },
    extra || {},
  );
}
function going(sets) {
  return {
    id: 5,
    title: "День А",
    part_id: 1,
    items: [
      Object.assign(exercise("Жим", { technique: "smith" }), {
        id: 11,
        position: 0,
        skipped: false,
        sets: sets || [],
      }),
      Object.assign(exercise("Подъём", { bodyweight: true }), {
        id: 12,
        position: 1,
        skipped: false,
        sets: [],
        previous_sets: [{ weight: -20, reps: 8 }],
      }),
    ],
  };
}

async function boot(answers) {
  const { window, document } = parseHTML(
    fs.readFileSync("bot/webapp/gym.html", "utf8"),
  );
  const calls = [],
    opened = [],
    haptics = [],
    intervals = [];
  window.Telegram = {
    WebApp: {
      initData: "local-synthetic-fixture",
      initDataUnsafe: { user: { language_code: "ru" } },
      ready() {},
      expand() {},
      onEvent() {},
      openLink(url) {
        opened.push(url);
      },
      showConfirm(text, cb) {
        cb(true);
      },
      close() {},
      HapticFeedback: {
        impactOccurred(kind) {
          haptics.push(kind);
        },
        notificationOccurred(kind) {
          haptics.push(kind);
        },
      },
    },
  };
  const fetch = async (path, options) => {
    calls.push({
      path,
      method: (options && options.method) || "GET",
      header: options.headers["X-Telegram-Init-Data"],
      body: options && options.body ? JSON.parse(options.body) : null,
    });
    const answer = answers[path] || answers["*"];
    const value = typeof answer === "function" ? answer() : answer;
    const status = value && value.status ? value.status : 200;
    return { ok: status === 200, status, json: async () => value };
  };
  vm.runInNewContext(fs.readFileSync("bot/webapp/gym.js", "utf8"), {
    window,
    document,
    navigator: {},
    fetch,
    JSON,
    Date,
    Promise,
    Error,
    Math,
    String,
    Object,
    setInterval(fn) {
      intervals.push(fn);
      return intervals.length;
    },
    clearInterval() {},
  });
  await tick();
  await tick();
  return { document, calls, opened, haptics, intervals };
}

test("tabs come from the program and an idle part offers Start", async () => {
  const { document, calls } = await boot({ "/api/miniapp/gym": state() });
  assert.equal(calls[0].header, "local-synthetic-fixture");
  const tabs = Array.from(document.querySelectorAll("#gym-tabs button"));
  assert.deepEqual(
    tabs.map((b) => b.textContent),
    ["День А", "День Б"],
  );
  assert.equal(tabs[0].getAttribute("aria-selected"), "true");
  assert.match(document.getElementById("gym-body").textContent, /Начать/);
  assert.match(document.getElementById("gym-body").textContent, /3×12/);
  assert.ok(document.getElementById("gym-finish").hidden);
});

test("Start sends the part and shows the exercises with steppers", async () => {
  const { document, calls } = await boot({
    "/api/miniapp/gym": state(),
    "/api/miniapp/gym/start": state(going()),
  });
  document.querySelector(".gym-start").click();
  await tick();
  await tick();
  assert.deepEqual(calls[1], {
    path: "/api/miniapp/gym/start",
    method: "POST",
    header: "local-synthetic-fixture",
    body: { part_id: 1 },
  });
  assert.equal(document.querySelectorAll(".gym-card[data-item]").length, 2);
  assert.ok(!document.getElementById("gym-finish").hidden);
  // Prefilled from last time: 40 kg × 12; assistance shown as a positive number.
  const values = Array.from(document.querySelectorAll(".stepper-value")).map(
    (o) => o.textContent,
  );
  assert.deepEqual(values, ["40", "12", "20", "8"]);
});

test("a marked set posts weight and reps, starts the rest timer and vibrates at the end", async () => {
  const { document, calls, haptics, intervals } = await boot({
    "/api/miniapp/gym": state(going()),
    "/api/miniapp/gym/set": state(going([{ weight: 42.5, reps: 12 }])),
  });
  const card = document.querySelector('.gym-card[data-item="11"]');
  card.querySelector('[data-field="weight"] .stepper-plus').click();
  card.querySelector(".gym-mark").click();
  await tick();
  await tick();
  assert.deepEqual(calls[1].body, { item_id: 11, weight: 42.5, reps: 12 });
  assert.match(
    document.querySelector('.gym-card[data-item="11"] .gym-sets').textContent,
    /42.5 кг × 12/,
  );
  assert.match(document.querySelector(".gym-mark").textContent, /Подход 2/);
  const timer = document.getElementById("rest-timer");
  assert.ok(!timer.hidden);
  assert.match(document.getElementById("rest-time").textContent, /1:30/);
  const realNow = Date.now;
  Date.now = () => realNow() + 91000;
  try {
    intervals[intervals.length - 1]();
  } finally {
    Date.now = realNow;
  }
  assert.ok(haptics.includes("success"));
  assert.match(document.getElementById("rest-time").textContent, /Пора/);
});

test("assisted bodyweight set is sent as a negative weight", async () => {
  const { document, calls } = await boot({
    "/api/miniapp/gym": state(going()),
    "/api/miniapp/gym/set": state(going()),
  });
  document.querySelector('.gym-card[data-item="12"] .gym-mark').click();
  await tick();
  assert.deepEqual(calls[1].body, { item_id: 12, weight: -20, reps: 8 });
});

test("Technique opens the site page of that exercise outside Telegram", async () => {
  const { document, opened } = await boot({
    "/api/miniapp/gym": state(going()),
  });
  const cards = document.querySelectorAll(".gym-card[data-item]");
  assert.equal(cards[1].querySelector(".gym-technique"), null);
  cards[0].querySelector(".gym-technique").click();
  assert.deepEqual(opened, ["https://fit.samoilov.icu/#smith"]);
});

test("Finish posts and shows the summary", async () => {
  const { document, calls } = await boot({
    "/api/miniapp/gym": state(going([{ weight: 40, reps: 12 }])),
    "/api/miniapp/gym/finish": state(null, {
      summary: "🏁 День А: записано 1 из 2",
    }),
  });
  document.getElementById("gym-finish").click();
  await tick();
  await tick();
  assert.equal(calls[1].path, "/api/miniapp/gym/finish");
  assert.match(
    document.getElementById("gym-body").textContent,
    /записано 1 из 2/,
  );
  assert.match(document.getElementById("gym-body").textContent, /Итог в чате/);
});

test("a stranger sees that the screen is not available", async () => {
  const { document } = await boot({ "*": { status: 404 } });
  assert.match(document.getElementById("gym-status").textContent, /недоступен/);
});
