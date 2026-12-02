(function () {
  "use strict";

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.matches) return;
    var message = form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) {
      event.preventDefault();
      return;
    }
    var typed = form.getAttribute("data-confirm-typed");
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
})();
