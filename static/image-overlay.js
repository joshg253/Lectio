/* Click an article picture to open it over the whole app (opt-in per feed or folder). Shared by the app and Read Mode; a native modal
 * <dialog> supplies the Escape key, the focus trap and the inert background. */
(function () {
  "use strict";

  var PICTURES = ".entry-content img, .entry-readability-content img, img.entry-lead-image, img.entry-readability-lead-image, "
    + "#reader-article img";
  var SMALL = 64; // emoji and share icons, shown smaller than this both ways, keep their click
  var supported = typeof HTMLDialogElement === "function" && "showModal" in HTMLDialogElement.prototype;
  var dialog = null;

  function enabled() {
    return !!document.querySelector("[data-post-image-overlay='1'], [data-image-overlay='1']");
  }

  function build() {
    var el = document.createElement("dialog");
    el.className = "image-overlay";
    el.setAttribute("aria-label", "Image");
    var close = document.createElement("button");
    close.type = "button";
    close.className = "image-overlay-close";
    close.setAttribute("aria-label", "Close");
    close.textContent = "×";
    var picture = document.createElement("img");
    el.append(close, picture);
    // Anywhere but the picture itself closes it, the backdrop included.
    el.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (ev.target !== picture) el.close();
    });
    // Keys and swipes stay here, so the list and pager behind do not move. Escape still closes: that is the dialog's default action.
    ["keydown", "keyup", "touchstart", "touchend"].forEach(function (type) {
      el.addEventListener(type, function (ev) { ev.stopPropagation(); }, { passive: true });
    });
    document.body.appendChild(el);
    return el;
  }

  document.addEventListener("click", function (ev) {
    // A modified click still follows the link around the picture.
    if (ev.button !== 0 || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
    var img = ev.target && ev.target.closest ? ev.target.closest(PICTURES) : null;
    if (!img || !supported || !enabled() || Math.max(img.width, img.height) < SMALL) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (!dialog || !dialog.isConnected) dialog = build();
    var picture = dialog.querySelector("img");
    // Set before src: the same Referer rule as the article copy, or a hotlink-protected host answers with its placeholder.
    picture.referrerPolicy = img.referrerPolicy || "no-referrer";
    // With a srcset, let the browser pick for the whole window, not the narrow pane.
    picture.sizes = "100vw";
    picture.srcset = img.srcset;
    picture.src = img.currentSrc || img.src;
    picture.alt = img.alt;
    picture.title = img.title; // webcomics keep a second joke in the hover text
    dialog.showModal();
    dialog.scrollTop = 0;
  }, true);
})();
