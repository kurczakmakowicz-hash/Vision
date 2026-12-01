// Small progressive enhancements. Everything works without this file;
// the server checks every rule again.
(function () {
  "use strict";

  // "Are you sure?" on irreversible actions, and no double-submits
  // (a double tap on "Buy in" must not buy in twice).
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      if (form.dataset.sent) {
        event.preventDefault();
        return;
      }
      if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
        event.preventDefault();
        return;
      }
      form.dataset.sent = "1";
    });
  });
  // Coming back with the browser's Back button should give a usable form again.
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-sent]").forEach(function (form) {
      delete form.dataset.sent;
    });
  });

  // Share the invite link: the phone's share sheet if there is one, else copy it.
  document.querySelectorAll("[data-share]").forEach(function (button) {
    var source = document.querySelector("[data-share-source]");
    var label = button.textContent;
    var say = function (text) {
      button.textContent = text;
      window.setTimeout(function () { button.textContent = label; }, 2000);
    };
    var copy = function () {
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(source.value).then(function () { say("Copied"); }, select);
      } else {
        select();
      }
    };
    var select = function () {
      source.focus();
      source.select();
      say("Now copy it");
    };
    button.addEventListener("click", function () {
      if (navigator.share) {
        navigator.share({ title: button.dataset.shareTitle, url: source.value }).catch(function (err) {
          if (err && err.name !== "AbortError") copy();
        });
      } else {
        copy();
      }
    });
    source.addEventListener("focus", function () { source.select(); });
  });

  // "50", "50.5", "50,50" -> minor units, or null if it is not an amount yet.
  function toMinor(text) {
    var cleaned = text.trim().replace(/\s/g, "").replace(",", ".");
    if (cleaned === "") return 0;
    if (!/^\d{1,9}(\.\d{1,2})?$/.test(cleaned)) return null;
    var parts = cleaned.split(".");
    var frac = ((parts[1] || "") + "00").slice(0, 2);
    return parseInt(parts[0], 10) * 100 + parseInt(frac, 10);
  }

  function fmt(minor) {
    var whole = Math.floor(minor / 100);
    var frac = String(minor % 100).padStart(2, "0");
    return whole + "." + frac;
  }

  // Live chip count while the host types the final stacks.
  var settle = document.querySelector("form[data-settle]");
  var dirty = false;
  if (settle) {
    var pot = parseInt(settle.dataset.pot, 10);
    var tally = settle.querySelector("[data-tally]");
    var inputs = settle.querySelectorAll('input[name^="final_"]');
    var update = function () {
      var total = 0;
      var bad = false;
      inputs.forEach(function (input) {
        var value = toMinor(input.value);
        if (value === null) bad = true;
        else total += value;
      });
      tally.classList.remove("match", "over");
      if (bad) {
        tally.textContent = "One of the amounts is not a number yet.";
      } else if (total === pot) {
        tally.textContent = "Counted " + fmt(total) + " of " + fmt(pot) + ". It adds up.";
        tally.classList.add("match");
      } else if (total < pot) {
        tally.textContent = "Counted " + fmt(total) + " of " + fmt(pot) + ". Still " + fmt(pot - total) + " to hand out.";
      } else {
        tally.textContent = "Counted " + fmt(total) + " of " + fmt(pot) + ". That is " + fmt(total - pot) + " too much.";
        tally.classList.add("over");
      }
    };
    inputs.forEach(function (input) {
      input.addEventListener("input", function () {
        dirty = true;
        update();
      });
    });
  }

  // An open game refreshes itself so new buy-ins show up, but never while
  // somebody is typing into the page.
  var live = document.querySelector("[data-autorefresh]");
  if (live) {
    document.addEventListener("input", function () { dirty = true; });
    var seconds = parseInt(live.dataset.autorefresh, 10) || 15;
    window.setInterval(function () {
      var active = document.activeElement;
      var typing = active && (active.tagName === "INPUT" || active.tagName === "SELECT");
      if (!dirty && !typing && !document.hidden) window.location.reload();
    }, seconds * 1000);
  }
})();
