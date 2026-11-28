/* Invite links carry the code in the URL fragment (#code=...) so it stays out
   of server, proxy and Cloudflare logs. Fill the field, then strip the
   fragment from the address bar. */
(function () {
  "use strict";

  var match = window.location.hash.match(/^#code=(.+)$/);
  if (!match) {
    return;
  }

  var code = decodeURIComponent(match[1]);
  var field = document.getElementById("code");
  if (field && !field.value) {
    field.value = code;
  }
  if (window.history && window.history.replaceState) {
    window.history.replaceState(null, "", window.location.pathname);
  }
})();
