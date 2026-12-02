(() => {
  const get = id => document.getElementById(id);
  async function request(path, values, csrfToken) {
    const options = {cache:"no-store", credentials:"same-origin"};
    if (values !== undefined) {
      options.method = "POST";
      options.body = new URLSearchParams({...values, csrf_token:csrfToken});
    }
    const reply = await fetch("/console/qq/" + path, options);
    if (reply.redirected) throw new Error("登录已过期，请重新进入面板");
    let data;
    try { data = await reply.json(); } catch { throw new Error("暂时无法读取 QQ 控制台"); }
    if (!reply.ok) throw new Error(data.error || "操作未完成");
    return data;
  }

  function showFeedback(element, message, tone) {
    element.textContent = message;
    element.dataset.tone = tone;
  }

  function initConsole(container) {
    const csrfToken = get("qq-csrf").value;
    const screen = get("qq-screen");
    const screenForm = get("qq-screen-form");
    const screenControls = get("qq-screen-controls");
    const screenEnabled = get("qq-screen-enabled");
    const screenSeconds = get("qq-screen-seconds");
    const screenPaused = get("qq-screen-paused");
    const screenStatus = get("qq-screen-status");
    const screenFeedback = get("qq-screen-feedback");
    const login = get("qq-login-state");
    const loginFeedback = get("qq-login-feedback");
    const labels = {logged_in:"已登录", live_qr:"等待扫码", waiting_injection:"正在连接",
      clicking_login:"正在登录", no_window:"等待登录窗口", offline:"离线", unknown:"状态未知"};
    let loading = false;
    let loginState = null;
    let screenSettings = {enabled:screenEnabled.checked, interval_seconds:Number(screenSeconds.value)};
    let screenSettingsVersion = 0;
    let screenPollingSeconds = null;
    let screenTimer = null;

    function renderScreenSettings(settings, copyForm) {
      screenSettings = settings;
      screenPaused.hidden = settings.enabled;
      screenStatus.hidden = !settings.enabled || !screen.hidden;
      if (copyForm) {
        screenEnabled.checked = settings.enabled;
        const value = String(settings.interval_seconds);
        if (screenSeconds.value !== value) screenSeconds.value = value;
      }
    }

    function loadScreen() {
      if (screenPollingSeconds !== null && !document.hidden && screen.complete) {
        screen.src = "/console/qq/screen?t=" + Date.now();
      }
    }

    function updateScreenPolling() {
      const allowed = screenSettings.enabled && loginState !== null && loginState !== "logged_in" && !document.hidden;
      const seconds = allowed ? screenSettings.interval_seconds : null;
      if (seconds === null) {
        screenStatus.hidden = !screenSettings.enabled;
        screenStatus.textContent = loginState === "logged_in" ? "QQ 已登录，无需扫码" : "等待确认登录状态…";
      }
      if (seconds === screenPollingSeconds) return;
      if (screenTimer !== null) clearInterval(screenTimer);
      screenPollingSeconds = seconds;
      if (seconds === null) {
        screenTimer = null;
        screen.hidden = true;
        screen.removeAttribute("src");
        return;
      }
      screenStatus.textContent = "正在加载登录截图…";
      screenStatus.hidden = false;
      screenTimer = setInterval(loadScreen, seconds * 1000);
      loadScreen();
    }

    screen.addEventListener("load", () => {
      if (screenPollingSeconds === null) return;
      screen.hidden = false;
      screenStatus.hidden = true;
    });
    screen.addEventListener("error", () => {
      screen.hidden = true;
      if (screenPollingSeconds === null) return;
      screenStatus.hidden = false;
      screenStatus.textContent = "暂未收到截图，正在等待下次刷新…";
    });

    async function refresh() {
      if (loading || document.hidden) return;
      loading = true;
      const screenVersion = screenSettingsVersion;
      try {
        const data = await request("data?include_roster=false");
        loginState = data.login.state || "unknown";
        login.textContent = labels[loginState] || loginState;
        login.className = "badge " + (loginState === "logged_in" ? "ok" : loginState === "offline" ? "bad" : loginState === "live_qr" ? "warn" : "info");
        if (!screenControls.disabled && screenVersion === screenSettingsVersion) {
          const edits = screenEnabled.checked !== screenSettings.enabled ||
            screenSeconds.value !== String(screenSettings.interval_seconds);
          renderScreenSettings(data.screen, !edits);
        }
        updateScreenPolling();
      } catch (error) {
        loginState = null;
        updateScreenPolling();
        login.textContent = "暂时读不到状态";
        login.className = "badge bad";
        if (screenSettings.enabled) screenStatus.textContent = "登录状态读取失败，暂未显示截图";
      } finally {
        loading = false;
      }
    }

    container.querySelectorAll("[data-qq-action]").forEach(button => {
      button.addEventListener("click", async () => {
        const action = button.dataset.qqAction;
        if (action === "restart" && !window.confirm("重启 QQ 会中断当前 QQ 连接。继续吗？")) return;
        button.disabled = true;
        showFeedback(loginFeedback, "正在执行…", "info");
        try {
          const result = await request(action, {}, csrfToken);
          showFeedback(loginFeedback, result.ok ? "操作已执行" : "当前找不到可操作的登录窗口",
            result.ok ? "ok" : "warn");
          await refresh();
          if (result.ok) loadScreen();
        } catch (error) {
          showFeedback(loginFeedback, error.message, "bad");
        } finally {
          button.disabled = false;
        }
      });
    });

    screenForm.addEventListener("submit", async event => {
      event.preventDefault();
      if (screenControls.disabled) return;
      screenControls.disabled = true;
      showFeedback(screenFeedback, "正在保存…", "info");
      try {
        const settings = await request("screen-settings", {
          enabled:String(screenEnabled.checked), interval_seconds:screenSeconds.value,
        }, csrfToken);
        screenSettingsVersion += 1;
        renderScreenSettings(settings, true);
        updateScreenPolling();
        showFeedback(screenFeedback, "截图设置已保存", "ok");
      } catch (error) {
        showFeedback(screenFeedback, error.message, "bad");
      } finally {
        screenControls.disabled = false;
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) updateScreenPolling();
      else refresh();
    });
    refresh();
    setInterval(refresh, 5000);
  }

  function initRoster(container) {
    const controls = get("qq-roster-controls");
    const form = get("qq-roster-form");
    const enabled = get("qq-roster-enabled");
    const minutes = get("qq-roster-minutes");
    const rosterStatus = get("qq-roster-status");
    const rosterFeedback = get("qq-roster-feedback");
    const groups = get("qq-roster-groups");
    const rosterEmpty = get("qq-roster-empty");
    const csrfToken = form.elements.csrf_token.value;
    const time = new Intl.DateTimeFormat("zh-CN", {dateStyle:"short", timeStyle:"medium", timeZone:"Asia/Shanghai"});
    let loaded = false;
    let loading = false;

    function renderRoster(data, copySettings) {
      const parts = [data.groups.length + " 个群"];
      if (data.last_success_at) parts.push("上次刷新 " + time.format(data.last_success_at * 1000));
      else parts.push("等待首次刷新");
      if (data.last_attempt && !data.last_attempt.ok) parts.push("刷新失败 · " + data.last_attempt.error);
      showFeedback(rosterStatus, parts.join(" · "), data.last_attempt && !data.last_attempt.ok ? "warn" : "muted");
      const entries = data.groups.map(group => {
        const item = document.createElement("li");
        const id = String(group.group_id || "");
        const title = String(group.title || id);
        item.textContent = title === id ? id : title + "（" + id + "）";
        return item;
      });
      groups.replaceChildren(...entries);
      rosterEmpty.hidden = entries.length > 0;
      if (copySettings) {
        enabled.checked = data.settings.enabled;
        minutes.value = data.settings.interval_minutes;
      }
    }

    async function refresh(enableControls = true) {
      if (loading || document.hidden || container.closest("[hidden]")) return;
      loading = true;
      try {
        renderRoster(await request("roster"), !loaded);
        loaded = true;
        if (enableControls) controls.disabled = false;
      } catch (error) {
        showFeedback(rosterStatus, error.message, "bad");
      } finally {
        loading = false;
      }
    }

    async function rosterAction(action, values, pending, done) {
      if (controls.disabled) return;
      controls.disabled = true;
      showFeedback(rosterFeedback, pending, "info");
      try {
        const result = await request(action, values, csrfToken);
        if (result.settings) {
          enabled.checked = result.settings.enabled;
          minutes.value = result.settings.interval_minutes;
        }
        showFeedback(rosterFeedback, done, "ok");
        await refresh(false);
      } catch (error) {
        showFeedback(rosterFeedback, error.message, "bad");
      } finally {
        controls.disabled = !loaded;
      }
    }

    form.addEventListener("submit", event => {
      event.preventDefault();
      rosterAction("roster-settings", {enabled:String(enabled.checked), interval_minutes:minutes.value},
        "正在保存…", "刷新设置已保存");
    });
    get("qq-roster-refresh").addEventListener("click", () =>
      rosterAction("roster-refresh", {}, "正在刷新群列表…", "群列表已刷新"));
    const panel = container.closest("[data-settings-panel]");
    new MutationObserver(() => refresh()).observe(panel, {attributes:true, attributeFilter:["hidden"]});
    document.addEventListener("visibilitychange", () => refresh());
    refresh();
    setInterval(() => {
      if (!loaded) refresh();
    }, 5000);
  }

  const consolePanel = get("qq-controls");
  const rosterPanel = get("qq-roster-settings");
  if (consolePanel) initConsole(consolePanel);
  if (rosterPanel) initRoster(rosterPanel);
})();
