(function () {
  "use strict";

  const settingsFrame = window.frameElement;
  const embedded = settingsFrame?.hasAttribute("data-settings-frame");
  if (embedded) document.documentElement.classList.add("settings-embedded");

  const themes = ["one", "five", "ten", "twenty", "fifty", "hundred"];
  const key = "qqsummarizer.color-theme";
  const defaultTheme = "ten";
  let selected = defaultTheme;
  try {
    const stored = localStorage.getItem(key);
    if (themes.includes(stored)) selected = stored;
  } catch (_) {
    // The theme can still be switched for this page when storage is unavailable.
  }
  document.documentElement.dataset.theme = selected;

  function initSummaryStyle() {
    const account = document.querySelector('meta[name="qqs-summary-style"]');
    if (!account) return () => {};
    const root = document.documentElement;
    const legacyKey = "qqsummarizer.summary-style";
    const syncKey = legacyKey + ":" + account.dataset.user;
    const fields = ["title", "short", "long"].flatMap(part =>
      ["size", "light-color", "dark-color"].map(property => part + "-" + property)
    );

    function clean(values) {
      const valid = {};
      for (const field of fields) {
        const value = values?.[field];
        if (field.endsWith("-size")) {
          if (Number.isInteger(value) && value >= 14 && value <= 32) valid[field] = value;
        } else if (typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value)) {
          valid[field] = value.toLowerCase();
        }
      }
      return valid;
    }

    let style = {};
    function apply(values) {
      style = clean(values);
      for (const field of fields) {
        const property = "--summary-" + field;
        if (field in style) root.style.setProperty(property, style[field]);
        else root.style.removeProperty(property);
      }
    }

    const saved = JSON.parse(account.content);
    let legacy = {};
    if (saved === null) {
      try { legacy = clean(JSON.parse(localStorage.getItem(legacyKey))); } catch (_) {}
    }
    apply(saved ?? legacy);

    const queue = [];
    let sending = false;
    let timer;
    let edits = {};
    let syncFields = () => {};
    let status;
    let retry;
    function showStatus(message, failed = false) {
      if (status) status.textContent = message;
      if (retry) retry.hidden = !failed;
    }

    async function sync() {
      if (sending || !queue.length) return;
      sending = true;
      showStatus("正在同步…");
      try {
        while (queue.length) {
          const {action, values} = queue[0];
          const response = await fetch("/settings/summary-style", {
            method: "POST",
            credentials: "same-origin",
            body: new URLSearchParams({
              action, style: JSON.stringify(values), csrf_token: account.dataset.csrf
            }),
            signal: AbortSignal.timeout?.(8000)
          });
          if (!response.ok || response.redirected) throw new Error("Summary style save failed");
          const result = await response.json();
          queue.shift();
          if (!queue.length && !Object.keys(edits).length) {
            apply(result.style);
            syncFields();
          }
          try {
            if (action === "import") localStorage.removeItem(legacyKey);
            localStorage.setItem(syncKey, JSON.stringify({style: result.style, at: Date.now()}));
          } catch (_) {}
        }
        showStatus("已同步到账号");
      } catch (_) {
        showStatus("同步失败，改动目前只在本页预览", true);
      } finally {
        sending = false;
      }
    }

    function flushEdits() {
      clearTimeout(timer);
      if (Object.keys(edits).length) {
        queue.push({action: "update", values: edits});
        edits = {};
      }
      sync();
    }

    window.addEventListener("storage", function (event) {
      if (event.key !== syncKey || !event.newValue || sending || queue.length || Object.keys(edits).length) return;
      try {
        apply(JSON.parse(event.newValue).style);
        syncFields();
      } catch (_) {}
    });

    return function bindSummaryStyle() {
      const controls = document.querySelector("[data-summary-style-controls]");
      if (controls) {
        const inputs = controls.querySelectorAll("[data-summary-style]");
        status = controls.querySelector("[data-summary-style-status]");
        retry = controls.querySelector("[data-summary-style-retry]");
        syncFields = function () {
          const styles = getComputedStyle(root);
          for (const input of inputs) {
            input.value = styles.getPropertyValue("--summary-" + input.dataset.summaryStyle).trim();
          }
        };
        for (const input of inputs) {
          const field = input.dataset.summaryStyle;
          function stage() {
            const raw = field.endsWith("-size") ? Number(input.value) : input.value;
            const value = clean({[field]: raw})[field];
            if (value === undefined || value === style[field]) return;
            edits[field] = value;
            apply({...style, [field]: value});
            clearTimeout(timer);
            timer = setTimeout(flushEdits, 400);
          }
          input.addEventListener("input", stage);
          input.addEventListener("change", function () {
            stage();
            flushEdits();
          });
        }
        controls.querySelector("[data-summary-style-reset]").addEventListener("click", function () {
          clearTimeout(timer);
          edits = {};
          apply({});
          syncFields();
          queue.push({action: "reset", values: {}});
          sync();
        });
        retry.addEventListener("click", flushEdits);
        syncFields();
        controls.hidden = false;
      }
      if (Object.keys(legacy).length) {
        queue.push({action: "import", values: legacy});
        sync();
      }
    };
  }

  const bindSummaryStyle = initSummaryStyle();

  const modeKey = "qqsummarizer.color-mode";
  const modes = ["system", "light", "dark"];
  const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");
  let mode = "system";
  try {
    const storedMode = localStorage.getItem(modeKey);
    if (modes.includes(storedMode)) mode = storedMode;
  } catch (_) {}
  function applyColorMode() {
    const actual = mode === "system" ? (prefersDark.matches ? "dark" : "light") : mode;
    document.documentElement.dataset.colorScheme = actual;
    const select = document.querySelector("[data-color-mode-select]");
    if (select) select.value = mode;
  }
  applyColorMode();
  prefersDark.addEventListener("change", applyColorMode);
  window.addEventListener("storage", function (event) {
    if (event.key === modeKey) {
      mode = modes.includes(event.newValue) ? event.newValue : "system";
      applyColorMode();
    }
    if (event.key === key) {
      selected = themes.includes(event.newValue) ? event.newValue : defaultTheme;
      document.documentElement.dataset.theme = selected;
    }
  });

  function bindColorMode() {
    const select = document.querySelector("[data-color-mode-select]");
    if (!select) return;
    select.closest("[data-color-mode-picker]").hidden = false;
    select.value = mode;
    select.addEventListener("change", function () {
      if (!modes.includes(select.value)) return;
      mode = select.value;
      applyColorMode();
      try {
        localStorage.setItem(modeKey, mode);
      } catch (_) {}
    });
  }

  function bindPicker() {
    const picker = document.querySelector("[data-theme-picker]");
    if (!picker) return;
    const trigger = picker.querySelector("summary");
    const current = picker.querySelector("[data-theme-current]");
    const options = Array.from(picker.querySelectorAll("[data-swatch]"));

    function showTheme() {
      const active = options.find(option => option.dataset.swatch === selected);
      document.documentElement.dataset.theme = selected;
      current.textContent = active.firstElementChild.textContent;
      for (const option of options) option.setAttribute("aria-pressed", String(option === active));
    }

    for (const option of options) {
      option.addEventListener("click", function () {
        selected = option.dataset.swatch;
        showTheme();
        try {
          localStorage.setItem(key, selected);
        } catch (_) {
          // Storage is optional for the current page.
        }
        picker.open = false;
        trigger.focus();
      });
    }
    picker.addEventListener("keydown", function (event) {
      if (event.key !== "Escape" || !picker.open) return;
      event.preventDefault();
      picker.open = false;
      trigger.focus();
    });
    document.addEventListener("pointerdown", function (event) {
      if (picker.open && !picker.contains(event.target)) picker.open = false;
    });
    showTheme();
    picker.hidden = false;
  }

  function bindFontPicker() {
    const select = document.querySelector("[data-ui-font-select]");
    if (!select) return;
    select.closest("[data-font-picker]").hidden = false;
    select.addEventListener("change", function () {
      if (select.value !== "ming" && select.value !== "song") return;
      const secure = location.protocol === "https:" ? "; Secure" : "";
      document.cookie = "qqs_ui_font=" + select.value + "; Path=/; Max-Age=31536000; SameSite=Lax" + secure;
      location.reload();
    });
  }

  function bindAppearance() {
    bindColorMode();
    bindPicker();
    bindFontPicker();
    bindSummaryStyle();
    if (embedded) {
      const main = document.querySelector("main");
      if (!main) return;
      const resize = () => {
        const height = Math.ceil(Math.max(main.getBoundingClientRect().height, main.scrollHeight));
        if (height > 0) settingsFrame.style.height = height + "px";
      };
      resize();
      new ResizeObserver(resize).observe(main);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindAppearance, { once: true });
  } else {
    bindAppearance();
  }
})();
