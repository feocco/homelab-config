(function () {
  var FILTER_ID = "homelab-tile-filter";
  var INPUT_ID = "homelab-tile-filter-input";
  var EMPTY_ID = "homelab-filter-empty";
  var HIDDEN = "homelab-filter-hidden";
  var PLACEHOLDER = "Filter services and links...";
  var applying = false;
  var observer = null;

  function inputEl() {
    return document.getElementById(INPUT_ID);
  }

  function query() {
    var input = inputEl();
    return input ? input.value : "";
  }

  function tiles() {
    return Array.prototype.slice.call(document.querySelectorAll("li.service, li.bookmark"));
  }

  function groups() {
    return Array.prototype.slice.call(document.querySelectorAll(".services-group, .bookmark-group"));
  }

  function textOf(el) {
    return (el && el.textContent ? el.textContent : "").replace(/\s+/g, " ").trim();
  }

  function haystack(tile) {
    var group = tile.closest(".services-group, .bookmark-group");
    var heading = group && group.querySelector(".service-group-name, .bookmark-group-name");
    var link = tile.querySelector("a[href]");
    return [
      tile.getAttribute("data-name") || "",
      textOf(tile.querySelector(".service-name, .bookmark-name")),
      textOf(tile.querySelector(".service-description, .bookmark-description")),
      textOf(heading),
      link ? link.getAttribute("href") || "" : "",
    ]
      .join(" ")
      .toLowerCase();
  }

  function applyFilter() {
    var q = query().trim().toLowerCase();
    var visibleCount = 0;
    tiles().forEach(function (tile) {
      var match = !q || haystack(tile).indexOf(q) !== -1;
      tile.classList.toggle(HIDDEN, !match);
      if (match) visibleCount += 1;
    });
    groups().forEach(function (group) {
      var anyVisible = Array.prototype.some.call(
        group.querySelectorAll("li.service, li.bookmark"),
        function (tile) {
          return !tile.classList.contains(HIDDEN);
        }
      );
      group.classList.toggle(HIDDEN, Boolean(q) && !anyVisible);
    });
    var empty = document.getElementById(EMPTY_ID);
    if (empty) empty.hidden = !(q && visibleCount === 0);
  }

  function firstVisibleLink() {
    var match = tiles().filter(function (tile) {
      return !tile.classList.contains(HIDDEN);
    })[0];
    return match ? match.querySelector("a[href]") : null;
  }

  function openFirstMatch() {
    if (!query().trim()) return;
    var link = firstVisibleLink();
    if (link) link.click();
  }

  function resetFilter() {
    var input = inputEl();
    if (!input) return;
    input.value = "";
    applyFilter();
    input.focus();
  }

  function hideInternetSearchWidgets() {
    Array.prototype.forEach.call(document.querySelectorAll(".information-widget-search"), function (widget) {
      widget.hidden = true;
      widget.setAttribute("aria-hidden", "true");
      Array.prototype.forEach.call(widget.querySelectorAll("form"), function (form) {
        if (form.getAttribute("data-homelab-blocked") === "1") return;
        form.setAttribute("data-homelab-blocked", "1");
        form.addEventListener("submit", function (event) {
          event.preventDefault();
          event.stopPropagation();
        });
      });
    });
  }

  function bind(form) {
    if (form.getAttribute("data-bound") === "1") return;
    form.setAttribute("data-bound", "1");
    var input = form.querySelector("input");
    var clear = form.querySelector("[data-filter-clear]");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      openFirstMatch();
    });
    input.addEventListener("input", applyFilter);
    input.addEventListener("search", applyFilter);
    input.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        event.preventDefault();
        resetFilter();
      } else if (event.key === "Enter") {
        event.preventDefault();
        openFirstMatch();
      }
    });
    if (clear) {
      clear.addEventListener("click", function (event) {
        event.preventDefault();
        resetFilter();
      });
    }
  }

  function ensureUi() {
    var host = document.getElementById("widgets-wrap") || document.getElementById("information-widgets");
    if (!host) return;
    hideInternetSearchWidgets();
    var form = document.getElementById(FILTER_ID);
    if (!form) {
      form = document.createElement("form");
      form.id = FILTER_ID;
      form.setAttribute("role", "search");
      form.setAttribute("action", "");
      form.innerHTML =
        '<label class="homelab-filter-label" for="' +
        INPUT_ID +
        '">Filter</label>' +
        '<input id="' +
        INPUT_ID +
        '" type="search" placeholder="' +
        PLACEHOLDER +
        '" autocomplete="off" enterkeyhint="go">' +
        '<button type="button" data-filter-clear aria-label="Clear filter">Clear</button>';
      host.insertBefore(form, host.firstChild);
    } else if (form.parentNode !== host) {
      host.insertBefore(form, host.firstChild);
    }
    bind(form);
    var empty = document.getElementById(EMPTY_ID);
    if (!empty) {
      empty = document.createElement("p");
      empty.id = EMPTY_ID;
      empty.hidden = true;
      empty.textContent = "No matching items";
      var layout =
        document.getElementById("layout-groups") ||
        document.getElementById("services") ||
        document.getElementById("bookmarks");
      if (layout && layout.parentNode) layout.parentNode.insertBefore(empty, layout);
      else host.parentNode.appendChild(empty);
    }
    applyFilter();
  }

  function start() {
    ensureUi();
    if (observer) return;
    observer = new MutationObserver(function () {
      if (applying) return;
      applying = true;
      try {
        ensureUi();
      } finally {
        applying = false;
      }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
