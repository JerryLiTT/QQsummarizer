(function () {
  "use strict";

  document.querySelectorAll("[data-disclosure]").forEach(function (toggle) {
    var content = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.hidden = false;
    toggle.addEventListener("click", function () {
      var expanded = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", String(!expanded));
    });
    content.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && toggle.offsetWidth && toggle.getAttribute("aria-expanded") === "true") {
        toggle.setAttribute("aria-expanded", "false");
        toggle.focus();
      }
    });
  });

  var readerMenu = document.querySelector("[data-reader-menu]");
  if (readerMenu) {
    var rail = document.querySelector(".sidebar");
    document.addEventListener("pointerdown", function (event) {
      if (!rail.contains(event.target) && !readerMenu.contains(event.target)) {
        readerMenu.setAttribute("aria-expanded", "false");
      }
    });
    readerMenu.addEventListener("keydown", function (event) {
      if (event.key === "Escape") readerMenu.setAttribute("aria-expanded", "false");
      if (event.key === "ArrowDown" && readerMenu.getAttribute("aria-expanded") === "true") {
        event.preventDefault();
        rail.querySelector(".navigation a").focus();
      }
    });
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.matches) return;
    var submitter = event.submitter;
    var message = form.getAttribute("data-confirm") || submitter?.getAttribute("data-confirm");
    if (message && !window.confirm(message)) {
      event.preventDefault();
      return;
    }
    var typed = form.getAttribute("data-confirm-typed") || submitter?.getAttribute("data-confirm-typed");
    if (typed) {
      var answer = window.prompt(message || "请输入确认文字：" + typed);
      if (answer !== typed) {
        event.preventDefault();
      }
    }
  });

  document.querySelectorAll("select[data-autosubmit]").forEach(function (select) {
    select.addEventListener("change", function () {
      if (select.form) select.form.submit();
    });
  });

  document.querySelectorAll("[data-toggle-target]").forEach(function (button) {
    button.addEventListener("click", function () {
      var target = document.querySelector(button.getAttribute("data-toggle-target"));
      if (target) {
        target.hidden = !target.hidden;
      }
    });
  });

  var settings = document.querySelector("[data-settings-layout]");
  if (settings) {
    var categories = Array.from(document.querySelectorAll("[data-settings-categories] a"));
    var menuToggle = document.querySelector(".nav-toggle");
    var panels = Array.from(settings.querySelectorAll("[data-settings-panel]"));
    var configForm = settings.querySelector("#settings-config");
    var savebar = settings.querySelector("[data-settings-savebar]");
    var invalidPanel = null;

    function showSettingsPanel(focusHeading) {
      var selected = panels.find(function (panel) { return "#" + panel.id === location.hash; }) || panels[0];
      panels.forEach(function (panel) { panel.hidden = panel !== selected; });
      categories.forEach(function (link) {
        if (link.hash === "#" + selected.id) link.setAttribute("aria-current", "location");
        else link.removeAttribute("aria-current");
      });
      if (savebar) savebar.hidden = !selected.querySelector('[form="settings-config"]');
      configForm.action = "/settings#" + selected.id;
      selected.querySelectorAll("iframe[data-src]").forEach(function (frame) {
        if (!frame.hasAttribute("src")) frame.src = frame.dataset.src;
        frame.hidden = false;
      });
      if (focusHeading) selected.querySelector("h2").focus();
    }

    window.addEventListener("hashchange", function () { showSettingsPanel(true); });
    categories.forEach(function (link) {
      link.addEventListener("click", function (event) {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        if (menuToggle && menuToggle.offsetWidth) menuToggle.setAttribute("aria-expanded", "false");
        if (location.hash === link.hash) showSettingsPanel(true);
      });
    });
    settings.addEventListener("invalid", function (event) {
      if (event.target.form !== configForm || invalidPanel) return;
      invalidPanel = event.target.closest("[data-settings-panel]");
      if (invalidPanel && invalidPanel.hidden) {
        history.replaceState(history.state, "", "#" + invalidPanel.id);
        showSettingsPanel(false);
      }
      window.setTimeout(function () { invalidPanel = null; }, 0);
    }, true);
    showSettingsPanel(false);
  }

  var qqCard = document.querySelector("[data-overview-qq]");
  if (qqCard) {
    var state = document.getElementById("overview-qq-state");
    var detail = document.getElementById("overview-qq-detail");
    var indicator = document.getElementById("overview-qq-indicator");
    var retry = document.getElementById("overview-qq-retry");
    var attention = document.getElementById("overview-qq-attention");
    var empty = document.getElementById("attention-empty");
    var states = {
      logged_in: ["在线", "", "ok"],
      live_qr: ["等待扫码", "打开 QQ 控制台查看二维码", "warn", "QQ 等待扫码"],
      waiting_injection: ["正在连接", "QQ 正在初始化连接", "info"],
      clicking_login: ["正在登录", "已发起 QQ 登录", "info"],
      no_window: ["等待登录窗口", "打开 QQ 控制台检查登录窗口", "warn", "QQ 登录窗口未就绪"],
      offline: ["离线", "打开 QQ 控制台检查连接", "bad", "QQ 已离线"]
    };
    var unknown = ["状态未知", "QQ 控制台暂未确认登录状态", "warn", "QQ 登录状态待确认"];
    var unavailable = ["读取失败", "暂时无法读取 QQ 登录状态", "bad", "QQ 登录状态读取失败"];

    function renderQQ(result) {
      var action = result[3];
      state.textContent = result[0];
      detail.textContent = result[1];
      detail.hidden = !result[1];
      indicator.dataset.tone = result[2];
      attention.hidden = !action;
      attention.dataset.tone = result[2];
      if (action) {
        attention.querySelector("[data-qq-attention-title]").textContent = action;
        attention.querySelector("[data-qq-attention-detail]").textContent = result[1];
      }
      if (empty) empty.hidden = Boolean(action);
    }

    async function readQQ() {
      if (retry.disabled || document.hidden) return;
      retry.disabled = true;
      var controller = new AbortController();
      var timeout = window.setTimeout(function () { controller.abort(); }, 8000);
      try {
        var response = await fetch("/api/qq-status", {
          credentials: "same-origin",
          cache: "no-store",
          signal: controller.signal
        });
        if (!response.ok || response.redirected) throw new Error("QQ status unavailable");
        var data = await response.json();
        var key = data.state;
        var result = Object.prototype.hasOwnProperty.call(states, key) ? states[key] : unknown;
        renderQQ(result);
        retry.hidden = result !== unknown;
      } catch {
        renderQQ(unavailable);
        retry.hidden = false;
      } finally {
        window.clearTimeout(timeout);
        retry.disabled = false;
      }
    }

    retry.addEventListener("click", readQQ);
    document.addEventListener("visibilitychange", readQQ);
    readQQ();
    window.setInterval(readQQ, 15000);
  }

  var results = document.getElementById("messages-results");
  var liveToggle = document.getElementById("messages-live-toggle");
  if (results && liveToggle) {
    var liveStatus = document.getElementById("messages-live-status");
    var liveUrl = new URL(window.location.href);
    liveUrl.searchParams.set("fragment", "results");
    var paused = false;
    var refreshing = false;
    liveToggle.hidden = false;

    function readingResults() {
      var selection = window.getSelection();
      return results.contains(document.activeElement) ||
        (selection && !selection.isCollapsed && results.contains(selection.anchorNode));
    }

    async function refreshMessages() {
      if (paused || refreshing || document.hidden || readingResults()) return;
      refreshing = true;
      var controller = new AbortController();
      var timeout = window.setTimeout(function () { controller.abort(); }, 8000);
      try {
        var response = await fetch(liveUrl, {
          credentials: "same-origin", cache: "no-store", signal: controller.signal
        });
        if (response.redirected || response.status === 401 || response.status === 403) {
          paused = true;
          liveToggle.hidden = true;
          liveStatus.textContent = "登录已过期，请重新登录";
          return;
        }
        if (!response.ok) throw new Error("Unable to refresh messages");
        var next = new DOMParser().parseFromString(await response.text(), "text/html").getElementById(results.id);
        if (!next) throw new Error("Missing message results");
        if (paused || document.hidden || readingResults()) return;
        if (!next.isEqualNode(results)) {
          var previousTable = results.querySelector(".table-wrap");
          var nextTable = next.querySelector(".table-wrap");
          if (previousTable && nextTable) {
            var scrollLeft = previousTable.scrollLeft;
            results.replaceWith(next);
            nextTable.scrollLeft = scrollLeft;
          } else {
            results.replaceWith(next);
          }
          results = next;
        }
        if (liveStatus.textContent !== "每 5 秒自动刷新") liveStatus.textContent = "每 5 秒自动刷新";
      } catch {
        if (!paused && !document.hidden) liveStatus.textContent = "刷新失败，正在重试";
      } finally {
        window.clearTimeout(timeout);
        refreshing = false;
      }
    }

    liveToggle.addEventListener("click", function () {
      paused = !paused;
      liveToggle.textContent = paused ? "继续刷新" : "暂停刷新";
      liveStatus.textContent = paused ? "已暂停自动刷新" : "正在恢复刷新";
      if (!paused) refreshMessages();
    });
    document.addEventListener("visibilitychange", refreshMessages);
    window.setInterval(refreshMessages, 5000);
  }

  var reader = document.querySelector("[data-summary-reader], [data-summary-detail]");
  if (reader) {
    var resizeHandle = reader.querySelector("[data-summary-resizer]");
    var channelToggle = reader.querySelector("[data-summary-toggle]");
    if (resizeHandle) {
      var channelWidth = Number(resizeHandle.getAttribute("aria-valuenow"));
      var widthKey = "qqsummarizer.summary-channel-width";
      var minimum = Number(resizeHandle.getAttribute("aria-valuemin"));
      var maximum = Number(resizeHandle.getAttribute("aria-valuemax"));
      function applyChannelWidth(width, save) {
        channelWidth = Math.max(minimum, Math.min(maximum, Math.round(width)));
        reader.style.setProperty("--channel-width", channelWidth + "px");
        resizeHandle.setAttribute("aria-valuenow", String(channelWidth));
        resizeHandle.setAttribute("aria-valuetext", channelWidth + " 像素");
        if (save) {
          try { localStorage.setItem(widthKey, String(channelWidth)); } catch (_) {}
        }
      }
      try {
        var savedWidth = Number(localStorage.getItem(widthKey));
        if (Number.isFinite(savedWidth) && savedWidth >= minimum) applyChannelWidth(savedWidth, false);
      } catch (_) {}
      resizeHandle.hidden = false;
      var dragStart;
      resizeHandle.addEventListener("pointerdown", function (event) {
        if (event.button !== 0) return;
        event.preventDefault();
        dragStart = {x: event.clientX, width: channelWidth};
        reader.setPointerCapture(event.pointerId);
        reader.classList.add("is-resizing");
      });
      function updateDrag(event) {
        if (dragStart && reader.hasPointerCapture(event.pointerId)) {
          applyChannelWidth(dragStart.width + event.clientX - dragStart.x, false);
        }
      }
      reader.addEventListener("pointermove", updateDrag);
      reader.addEventListener("pointerup", updateDrag);
      reader.addEventListener("lostpointercapture", function () {
        if (!dragStart) return;
        dragStart = null;
        reader.classList.remove("is-resizing");
        applyChannelWidth(channelWidth, true);
      });
      resizeHandle.addEventListener("keydown", function (event) {
        var nextWidth = {
          ArrowLeft: channelWidth - 16, ArrowRight: channelWidth + 16,
          Home: minimum, End: maximum
        }[event.key];
        if (!Number.isFinite(nextWidth)) return;
        event.preventDefault();
        applyChannelWidth(nextWidth, true);
      });
    }
    if (channelToggle) {
      channelToggle.hidden = false;
      channelToggle.addEventListener("click", function () {
        var collapsed = reader.classList.toggle("channels-collapsed");
        var label = collapsed ? "展开群列表" : "收起群列表";
        channelToggle.setAttribute("aria-expanded", String(!collapsed));
        channelToggle.setAttribute("aria-label", label);
        channelToggle.title = label;
      });
    }
    var search = reader.querySelector("[data-summary-search]");
    if (search) {
      var trigger = search.querySelector("summary");
      var hoveredOpen = false;
      trigger.addEventListener("pointerenter", function (event) {
        if (event.pointerType === "mouse" && !search.open) {
          hoveredOpen = true;
          search.open = true;
        }
      });
      trigger.addEventListener("click", function (event) {
        if (hoveredOpen) {
          hoveredOpen = false;
          event.preventDefault();
          search.querySelector("[type=search]").focus();
        }
      });
      search.addEventListener("pointerleave", function () {
        if (hoveredOpen && !search.contains(document.activeElement)) {
          search.open = false;
          hoveredOpen = false;
        }
      });
      search.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && search.open) {
          search.open = false;
          hoveredOpen = false;
          trigger.focus();
        }
      });
      document.addEventListener("pointerdown", function (event) {
        if (!search.contains(event.target)) {
          search.open = false;
          hoveredOpen = false;
        }
      });
    }

    var channels = reader.querySelector(".summary-channel-list");
    var selectedChannel = channels?.querySelector("[aria-current=page]");
    if (selectedChannel && channels.clientHeight > 0 &&
        selectedChannel.getBoundingClientRect().bottom > channels.getBoundingClientRect().bottom) {
      channels.scrollTop += selectedChannel.getBoundingClientRect().top - channels.getBoundingClientRect().top;
    }
    var readThrough = reader.dataset.readThrough;
    var refreshNotice = reader.querySelector(".summary-refresh");
    var requestPending = false;
    async function updateReading() {
      if (requestPending || document.hidden) return;
      requestPending = true;
      try {
        if (readThrough) {
          var marked = await fetch("/summaries/" + readThrough + "/read", {
            method: "POST", credentials: "same-origin",
            body: new URLSearchParams({csrf_token: reader.dataset.csrf}),
            signal: AbortSignal.timeout?.(8000)
          });
          if (marked.status === 204) readThrough = null;
        }
        if (!channels) return;
        var response = await fetch("/api/summaries/unread", {
          credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout?.(8000)
        });
        if (!response.ok) return;
        var data = await response.json();
        var groups = new Set(data.groups);
        channels.querySelectorAll("[data-group-id]").forEach(function (link) {
          link.querySelector(".summary-unread").hidden = !groups.has(link.dataset.groupId);
        });
        if (refreshNotice && selectedChannel && reader.dataset.readThrough) {
          refreshNotice.hidden = !groups.has(selectedChannel.dataset.groupId);
        }
      } catch (_) {
        // Keep the last displayed read state until the next successful check.
      } finally {
        requestPending = false;
      }
    }
    document.addEventListener("visibilitychange", updateReading);
    window.setInterval(updateReading, 15000);
    updateReading();
  }
})();
