/* The owner's gym screen. Records go through the same server code as the
   walk through the program in the chat; the server checks initData. */
(function () {
  "use strict";
  var TECHNIQUE_URL = "https://fit.samoilov.icu/#";
  var REST_SECONDS = 90;
  var WEIGHT_STEP = 2.5;
  var STRINGS = {
    en: {
      title: "Gym",
      loading: "Loading…",
      start: "Start",
      restart: "The workout “{title}” will end. Start this part?",
      plan: "Plan",
      kg: "kg",
      assist: "assist, kg",
      reps: "reps",
      mark: "✓ Set {n}",
      undo: "↩ Remove set",
      technique: "Technique",
      finish: "🏁 Finish",
      finishAsk: "Finish the workout?",
      sent: "Saved. The summary is in the chat.",
      close: "Close",
      rest: "Rest",
      restDone: "Time for the next set!",
      empty: "No program yet. Add a part in the bot: Health → Gym.",
      lastDone: "last: {date}",
      never: "not done yet",
      open: "Open this screen from the bot in Telegram.",
      auth: "Close this screen and open it again from the bot.",
      owner: "This screen is not available.",
      gone: "This workout has already ended. The screen is updated.",
      error: "Could not save. Try again.",
      rate: "Too many taps. Wait a few seconds.",
      retry: "Try again",
    },
    ru: {
      title: "Зал",
      loading: "Загрузка…",
      start: "Начать",
      restart: "Тренировка «{title}» закончится. Начать эту часть?",
      plan: "План",
      kg: "кг",
      assist: "помощь, кг",
      reps: "повторы",
      mark: "✓ Подход {n}",
      undo: "↩ Убрать подход",
      technique: "Техника",
      finish: "🏁 Закончить",
      finishAsk: "Закончить тренировку?",
      sent: "Записано. Итог в чате.",
      close: "Закрыть",
      rest: "Отдых",
      restDone: "Пора на следующий подход!",
      empty: "Программы пока нет. Добавь часть в боте: Здоровье → Зал.",
      lastDone: "прошлый раз: {date}",
      never: "ещё не было",
      open: "Открой этот экран из бота в Telegram.",
      auth: "Закрой экран и открой его снова из бота.",
      owner: "Этот экран недоступен.",
      gone: "Эта тренировка уже закончилась. Экран обновлён.",
      error: "Не удалось сохранить. Попробуй ещё раз.",
      rate: "Слишком часто. Подожди несколько секунд.",
      retry: "Повторить",
    },
    es: {
      title: "Gimnasio",
      loading: "Cargando…",
      start: "Empezar",
      restart: "El entrenamiento «{title}» terminará. ¿Empezar esta parte?",
      plan: "Plan",
      kg: "kg",
      assist: "asistencia, kg",
      reps: "repeticiones",
      mark: "✓ Serie {n}",
      undo: "↩ Quitar serie",
      technique: "Técnica",
      finish: "🏁 Terminar",
      finishAsk: "¿Terminar el entrenamiento?",
      sent: "Guardado. El resumen está en el chat.",
      close: "Cerrar",
      rest: "Descanso",
      restDone: "¡Hora de la siguiente serie!",
      empty:
        "Aún no hay programa. Añade una parte en el bot: Salud → Gimnasio.",
      lastDone: "última vez: {date}",
      never: "aún no",
      open: "Abre esta pantalla desde el bot en Telegram.",
      auth: "Cierra la pantalla y ábrela de nuevo desde el bot.",
      owner: "Esta pantalla no está disponible.",
      gone: "Este entrenamiento ya terminó. La pantalla se actualizó.",
      error: "No se pudo guardar. Inténtalo de nuevo.",
      rate: "Demasiados toques. Espera unos segundos.",
      retry: "Reintentar",
    },
    pt: {
      title: "Academia",
      loading: "Carregando…",
      start: "Começar",
      restart: "O treino «{title}» vai terminar. Começar esta parte?",
      plan: "Plano",
      kg: "kg",
      assist: "assistência, kg",
      reps: "repetições",
      mark: "✓ Série {n}",
      undo: "↩ Remover série",
      technique: "Técnica",
      finish: "🏁 Terminar",
      finishAsk: "Terminar o treino?",
      sent: "Salvo. O resumo está no chat.",
      close: "Fechar",
      rest: "Descanso",
      restDone: "Hora da próxima série!",
      empty:
        "Ainda não há programa. Adicione uma parte no bot: Saúde → Academia.",
      lastDone: "última vez: {date}",
      never: "ainda não",
      open: "Abra esta tela pelo bot no Telegram.",
      auth: "Feche a tela e abra-a de novo pelo bot.",
      owner: "Esta tela não está disponível.",
      gone: "Este treino já terminou. A tela foi atualizada.",
      error: "Não foi possível salvar. Tente de novo.",
      rate: "Toques demais. Aguarde alguns segundos.",
      retry: "Tentar novamente",
    },
  };
  var tg = window.Telegram && window.Telegram.WebApp;
  var guess = String(
    (tg &&
      tg.initDataUnsafe &&
      tg.initDataUnsafe.user &&
      tg.initDataUnsafe.user.language_code) ||
      "",
  )
    .toLowerCase()
    .split(/[-_]/)[0];
  var lang = STRINGS[guess] ? guess : "en";
  var t = STRINGS[lang];
  var data = null,
    tab = null,
    drafts = {},
    busy = false,
    finished = false,
    rest = { end: 0, timer: null };

  function el(id) {
    return document.getElementById(id);
  }
  function node(tag, text, className) {
    var n = document.createElement(tag);
    if (text !== undefined && text !== null) n.textContent = text;
    if (className) n.className = className;
    return n;
  }
  function button(text, onClick, className) {
    var b = node("button", text, className);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }
  function fill(text, values) {
    return text.replace(/\{(\w+)\}/g, function (_, k) {
      return values[k];
    });
  }
  function haptic(kind) {
    var h = tg && tg.HapticFeedback;
    if (!h) return;
    if (kind === "done") h.notificationOccurred("success");
    else h.impactOccurred(kind || "light");
  }
  function confirmThen(text, then) {
    if (tg && tg.showConfirm)
      tg.showConfirm(text, function (ok) {
        if (ok) then();
      });
    else if (window.confirm(text)) then();
  }
  function theme(params) {
    var map = {
      bg_color: "--bg",
      text_color: "--text",
      hint_color: "--hint",
      secondary_bg_color: "--secondary-bg",
      button_color: "--button",
      button_text_color: "--button-text",
    };
    Object.keys(map).forEach(function (k) {
      if (params[k])
        document.documentElement.style.setProperty(map[k], params[k]);
    });
  }
  function setStatus(text, retry) {
    var target = el("gym-status");
    target.replaceChildren();
    if (!text) return;
    target.appendChild(node("p", text));
    if (retry) target.appendChild(button(t.retry, retry));
  }

  // --- server ---------------------------------------------------------------

  async function call(path, body) {
    var options = {
      method: body ? "POST" : "GET",
      headers: { "X-Telegram-Init-Data": tg.initData },
    };
    if (body) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    var response = await fetch(path, options);
    if (!response.ok) {
      var error = new Error("request failed");
      error.status = response.status;
      throw error;
    }
    return response.json();
  }
  function errorText(error) {
    if (error.status === 401) return t.auth;
    if (error.status === 403 || error.status === 404) return t.owner;
    if (error.status === 409) return t.gone;
    if (error.status === 429) return t.rate;
    return t.error;
  }
  async function send(path, body) {
    if (busy) return null;
    busy = true;
    try {
      var state = await call(path, body);
      setStatus("");
      show(state);
      return state;
    } catch (error) {
      setStatus(errorText(error));
      if (error.status === 409) load();
      return null;
    } finally {
      busy = false;
    }
  }
  async function load() {
    try {
      show(await call("/api/miniapp/gym"));
      setStatus("");
    } catch (error) {
      setStatus(errorText(error), error.status === 401 ? null : load);
    }
  }

  // --- screen ---------------------------------------------------------------

  function show(state) {
    data = state;
    if (STRINGS[state.language]) {
      lang = state.language;
      t = STRINGS[lang];
      document.documentElement.lang = lang;
    }
    var w = state.workout;
    var ids = tabs().map(function (x) {
      return x.key;
    });
    if (tab === null || ids.indexOf(tab) < 0)
      tab = w ? workoutKey(w) : ids[0] || null;
    render();
  }
  function workoutKey(w) {
    return w.part_id !== null && w.part_id !== undefined
      ? "p" + w.part_id
      : "w";
  }
  function tabs() {
    var list = data.parts.map(function (p) {
      return { key: "p" + p.id, title: p.title, part: p };
    });
    // A part renamed or removed while its workout is on keeps a tab.
    if (data.workout && workoutKey(data.workout) === "w")
      list.unshift({ key: "w", title: data.workout.title, part: null });
    return list;
  }
  function render() {
    el("gym-title").textContent = t.title;
    var finish = el("gym-finish");
    finish.textContent = t.finish;
    finish.hidden = !data.workout || finished;
    var bar = el("gym-tabs");
    bar.replaceChildren();
    var current = null;
    tabs().forEach(function (x) {
      var on = data.workout && workoutKey(data.workout) === x.key;
      var b = button((on ? "● " : "") + x.title, function () {
        tab = x.key;
        render();
      });
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", String(x.key === tab));
      b.dataset.tab = x.key;
      bar.appendChild(b);
      if (x.key === tab) current = x;
    });
    var body = el("gym-body");
    body.replaceChildren();
    if (finished) {
      body.appendChild(node("pre", data.summary || "", "gym-summary"));
      body.appendChild(node("p", t.sent));
      body.appendChild(
        button(
          t.close,
          function () {
            if (tg && tg.close) tg.close();
          },
          "gym-big",
        ),
      );
      return;
    }
    if (!current) {
      body.appendChild(node("p", t.empty));
      return;
    }
    if (data.workout && workoutKey(data.workout) === current.key) {
      data.workout.items.forEach(function (item) {
        body.appendChild(itemCard(item));
      });
      return;
    }
    var part = current.part;
    body.appendChild(
      node(
        "p",
        (part.note ? part.note + " · " : "") +
          (part.last ? fill(t.lastDone, { date: part.last }) : t.never),
        "gym-hint",
      ),
    );
    body.appendChild(
      button(
        t.start,
        function () {
          var go = function () {
            haptic("medium");
            send("/api/miniapp/gym/start", { part_id: part.id });
          };
          if (data.workout)
            confirmThen(fill(t.restart, { title: data.workout.title }), go);
          else go();
        },
        "gym-big gym-start",
      ),
    );
    part.exercises.forEach(function (e) {
      var card = node("article", undefined, "gym-card");
      card.appendChild(header(e));
      body.appendChild(card);
    });
  }
  function header(e) {
    var box = node("div", undefined, "gym-head");
    box.appendChild(node("h3", e.title));
    box.appendChild(node("p", t.plan + ": " + e.plan, "gym-plan"));
    box.appendChild(node("p", e.previous, "gym-hint"));
    if (e.technique)
      box.appendChild(
        button(
          t.technique,
          function () {
            var url = TECHNIQUE_URL + e.technique;
            if (tg && tg.openLink) tg.openLink(url);
            else window.open(url, "_blank");
          },
          "gym-technique",
        ),
      );
    return box;
  }
  function draft(item) {
    if (drafts[item.id]) return drafts[item.id];
    var base =
      item.sets[item.sets.length - 1] ||
      item.previous_sets[item.sets.length] ||
      item.previous_sets[item.previous_sets.length - 1] ||
      {};
    var weight = base.weight || 0;
    drafts[item.id] = {
      // On a bodyweight exercise the weight is the machine's assistance.
      weight: item.bodyweight ? Math.max(0, -weight) : Math.max(0, weight),
      reps: base.reps || item.reps_min || 10,
    };
    return drafts[item.id];
  }
  function setText(s) {
    var reps = "× " + s.reps;
    if (s.weight === null || s.weight === undefined) return reps;
    if (s.weight < 0)
      return t.assist.split(",")[0] + " " + -s.weight + " " + t.kg + " " + reps;
    return s.weight + " " + t.kg + " " + reps;
  }
  function stepper(label, value, step, min, onChange, name) {
    var box = node("div", undefined, "stepper");
    box.dataset.field = name;
    var shown = node("output", String(value), "stepper-value");
    box.appendChild(node("span", label, "stepper-label"));
    var row = node("div", undefined, "stepper-row");
    row.appendChild(
      button(
        "−",
        function () {
          value = Math.max(min, Math.round((value - step) * 100) / 100);
          shown.textContent = String(value);
          onChange(value);
          haptic("light");
        },
        "stepper-minus",
      ),
    );
    row.appendChild(shown);
    row.appendChild(
      button(
        "+",
        function () {
          value = Math.round((value + step) * 100) / 100;
          shown.textContent = String(value);
          onChange(value);
          haptic("light");
        },
        "stepper-plus",
      ),
    );
    box.appendChild(row);
    return box;
  }
  function itemCard(item) {
    var card = node("article", undefined, "gym-card");
    card.dataset.item = String(item.id);
    var done = item.sets.length >= item.sets_min;
    if (done) card.classList.add("gym-done");
    card.appendChild(header(item));
    var list = node("ol", undefined, "gym-sets");
    item.sets.forEach(function (s) {
      list.appendChild(node("li", setText(s)));
    });
    card.appendChild(list);
    var d = draft(item);
    var editor = node("div", undefined, "gym-editor");
    editor.appendChild(
      stepper(
        item.bodyweight ? t.assist : t.kg,
        d.weight,
        WEIGHT_STEP,
        0,
        function (v) {
          d.weight = v;
        },
        "weight",
      ),
    );
    editor.appendChild(
      stepper(
        t.reps,
        d.reps,
        1,
        1,
        function (v) {
          d.reps = v;
        },
        "reps",
      ),
    );
    card.appendChild(editor);
    var actions = node("div", undefined, "gym-actions");
    actions.appendChild(
      button(
        fill(t.mark, { n: item.sets.length + 1 }),
        function () {
          var weight = d.weight
            ? item.bodyweight
              ? -d.weight
              : d.weight
            : null;
          haptic("medium");
          send("/api/miniapp/gym/set", {
            item_id: item.id,
            weight: weight,
            reps: d.reps,
          }).then(function (state) {
            if (state) startRest(REST_SECONDS);
          });
        },
        "gym-big gym-mark",
      ),
    );
    if (item.sets.length)
      actions.appendChild(
        button(
          t.undo,
          function () {
            send("/api/miniapp/gym/undo", { item_id: item.id });
          },
          "gym-undo",
        ),
      );
    card.appendChild(actions);
    return card;
  }

  // --- rest timer -------------------------------------------------------------

  function left() {
    return Math.max(0, Math.ceil((rest.end - Date.now()) / 1000));
  }
  function tickRest() {
    var seconds = left();
    var box = el("rest-timer");
    if (seconds <= 0) {
      stopRest();
      haptic("done");
      if (navigator.vibrate) navigator.vibrate([300, 150, 300]);
      box.hidden = false;
      box.classList.add("rest-over");
      el("rest-time").textContent = t.restDone;
      return;
    }
    box.hidden = false;
    box.classList.remove("rest-over");
    el("rest-time").textContent =
      t.rest +
      " " +
      Math.floor(seconds / 60) +
      ":" +
      String(seconds % 60).padStart(2, "0");
  }
  function startRest(seconds) {
    stopRest();
    rest.end = Date.now() + seconds * 1000;
    rest.timer = setInterval(tickRest, 250);
    tickRest();
  }
  function stopRest() {
    if (rest.timer) clearInterval(rest.timer);
    rest.timer = null;
  }
  function shiftRest(delta) {
    if (!rest.timer) return startRest(Math.max(15, delta));
    rest.end = Math.max(Date.now() + 1000, rest.end + delta * 1000);
    tickRest();
  }
  el("rest-minus").addEventListener("click", function () {
    shiftRest(-15);
  });
  el("rest-plus").addEventListener("click", function () {
    shiftRest(15);
  });
  el("rest-stop").addEventListener("click", function () {
    stopRest();
    el("rest-timer").hidden = true;
  });
  el("gym-finish").addEventListener("click", function () {
    confirmThen(t.finishAsk, function () {
      send("/api/miniapp/gym/finish", {}).then(function (state) {
        if (!state) return;
        finished = true;
        stopRest();
        el("rest-timer").hidden = true;
        haptic("done");
        render();
      });
    });
  });

  if (tg) {
    tg.ready();
    tg.expand();
    theme(tg.themeParams || {});
    if (tg.onEvent)
      tg.onEvent("themeChanged", function () {
        theme(tg.themeParams || {});
      });
  }
  el("gym-title").textContent = t.title;
  if (!tg || !tg.initData) {
    setStatus(t.open);
    return;
  }
  setStatus(t.loading);
  load();
})();
