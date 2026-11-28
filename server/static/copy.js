/* Copy-to-clipboard for [data-copy-target] buttons. No dependencies, no
   inline handlers; the CSP only allows scripts served from /static. */
(function () {
  "use strict";

  function fallbackCopy(text) {
    var buffer = document.createElement("textarea");
    buffer.value = text;
    buffer.setAttribute("readonly", "");
    buffer.className = "copy-buffer";
    document.body.appendChild(buffer);
    buffer.select();
    try {
      document.execCommand("copy");
    } finally {
      document.body.removeChild(buffer);
    }
    return Promise.resolve();
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return fallbackCopy(text);
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest ? event.target.closest("[data-copy-target]") : null;
    if (!button) {
      return;
    }
    var selector = button.getAttribute("data-copy-target");
    var target = selector ? document.querySelector(selector) : null;
    if (!target) {
      return;
    }
    event.preventDefault();
    copyText(target.textContent.trim()).then(function () {
      var original = button.textContent;
      button.textContent = "Copied";
      window.setTimeout(function () {
        button.textContent = original;
      }, 2000);
    });
  });
})();
