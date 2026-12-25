// The session cookie is Secure, and a browser drops it on a plain HTTP page: signing in there
// returns to the sign-in page with no error. isSecureContext is also true on http://localhost,
// where browsers keep the cookie.
(function () {
  "use strict";

  const notice = document.getElementById("plain-http-notice");
  if (notice && !window.isSecureContext) {
    notice.hidden = false;
  }
})();
