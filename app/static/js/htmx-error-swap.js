// luxarch:htmx-error-swap asset v4 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit htmx-error-swap`.
// Canonical fleet HTMX error swap — emitted by `luxarch --emit htmx-error-swap`.
//
// Fleet ruling (`luxarch --playbook htmx-error-ux`): an unexpected error propagates
// to the global exception handler (`luxarch --emit exception-handler`), which returns status 500 with
// an HTML error PARTIAL and the header `HX-Error-Swap: true` when the request was an HX-Request.
//
// HTMX does NOT swap a 4xx/5xx response by default: it fires `htmx:beforeSwap` with `shouldSwap`
// false, swaps nothing and fires `htmx:responseError`, so without this listener the user presses the
// button and the page does not change at all. This turns `shouldSwap` on in `htmx:beforeSwap` (HTMX's
// documented way to swap an error response), but ONLY for a response carrying the marker header, so a
// raw 500 or a DEBUG stack trace (or any un-negotiated 5xx) is never injected into the page. HTMX
// then swaps the card itself, with the request's own target and swap style. The listener runs in the
// capture phase, before every bubbling `htmx:beforeSwap` listener, so a page's own hooks see the same
// `shouldSwap` and target for a marked error as for any response that swaps.
//
// A request that asked for no swap (`hx-swap="none"`, inherited, `HX-Reswap: none`, or `swap: "none"`
// in `htmx.ajax`) has its own element as its target: a hidden form, a button. HTMX's `none` swap
// leaves that element alone, and the card is shown in the page's error region instead: the element
// with id `htmx-error-region` (place one in the base layout, styled as a fixed notice; when the page
// has none, one is appended to the body). The element that made the request also receives the event
// `htmx-error-swap:unswapped` (bubbling; detail: `xhr`, `html`, `region`), for an app that shows the
// error its own way.
//
// Load it once, globally (e.g. in your base layout's JS bundle).
(function () {
  "use strict";

  function firstWord(spec) {
    return String(spec || "").trim().split(/\s+/)[0];
  }

  function marked(xhr) {
    return !!(xhr && xhr.getResponseHeader("HX-Error-Swap") === "true");
  }

  // The swap style the request resolved to, in HTMX's order: the response's HX-Reswap, else the
  // swap `htmx.ajax` was given, else the nearest hx-swap (HTMX inherits it from an ancestor), else
  // HTMX's default.
  function swapStyle(detail, elt) {
    var reswap = detail.xhr.getResponseHeader("HX-Reswap");
    if (reswap) {
      return firstWord(reswap);
    }
    var override = detail.etc && detail.etc.swapOverride;
    if (override) {
      return firstWord(override);
    }
    var holder = elt && elt.closest ? elt.closest("[hx-swap],[data-hx-swap]") : null;
    if (holder) {
      return firstWord(holder.getAttribute("hx-swap") || holder.getAttribute("data-hx-swap"));
    }
    var config = window.htmx && window.htmx.config;
    return firstWord((config && config.defaultSwapStyle) || "innerHTML");
  }

  function errorRegion() {
    var region = document.getElementById("htmx-error-region");
    if (!region) {
      region = document.createElement("div");
      region.id = "htmx-error-region";
      region.setAttribute("role", "alert");
      document.body.appendChild(region);
    }
    return region;
  }

  document.addEventListener(
    "htmx:beforeSwap",
    function (evt) {
      if (evt.detail && marked(evt.detail.xhr)) {
        evt.detail.shouldSwap = true;
      }
    },
    true
  );

  document.addEventListener("htmx:responseError", function (evt) {
    var detail = evt.detail || {};
    var elt = detail.elt || detail.target;
    if (!(elt && marked(detail.xhr)) || swapStyle(detail, elt) !== "none") {
      return;
    }
    var region = errorRegion();
    region.innerHTML = detail.xhr.response;
    region.hidden = false;
    elt.dispatchEvent(
      new CustomEvent("htmx-error-swap:unswapped", {
        bubbles: true,
        detail: { xhr: detail.xhr, html: detail.xhr.response, region: region },
      })
    );
  });
})();
