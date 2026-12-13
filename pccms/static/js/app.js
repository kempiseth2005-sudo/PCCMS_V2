/* PCCMS front-end: theme toggle, menus, tracking dialog, batch selection, SVG charts. No external libraries. */
(function () {
  "use strict";
  var $ = function (s, r) {
    return (r || document).querySelector(s);
  };
  var $$ = function (s, r) {
    return Array.prototype.slice.call((r || document).querySelectorAll(s));
  };
  var NS = "http://www.w3.org/2000/svg";
  var money = function (v) {
    return "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };
  var short = function (v) {
    return v >= 1000 ? "$" + (v / 1000).toFixed(v >= 10000 ? 0 : 1) + "k" : "$" + Math.round(v);
  };

  // ---- theme
  function setTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    try {
      localStorage.setItem("pccms-theme", t);
    } catch (e) {}
    $$("[data-theme-btn]").forEach(function (b) {
      b.classList.toggle("on", b.dataset.themeBtn === t);
    });
  }
  $$("[data-theme-btn]").forEach(function (b) {
    b.addEventListener("click", function () {
      setTheme(b.dataset.themeBtn);
    });
  });
  setTheme(document.documentElement.getAttribute("data-theme") || "light");

  // ---- dropdown menus
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-menu]");
    $$(".menu.open").forEach(function (m) {
      if (!btn || m !== btn.closest(".menu")) m.classList.remove("open");
    });
    if (btn) {
      btn.closest(".menu").classList.toggle("open");
      e.preventDefault();
    }
  });

  // ---- tracking dialog (row action "Tracking")
  var dlg = $("#tracking-dialog");
  $$("[data-tracking]").forEach(function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      fetch(a.dataset.tracking, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (r) {
          if (!r.ok) throw new Error("http " + r.status);
          return r.json();
        })
        .then(function (d) {
          var L = JSON.parse(dlg.dataset.labels);
          var order =
            d.status === "Reject"
              ? ["Pending", "Send", "Received", "Reject"]
              : ["Pending", "Send", "Received", "BringToAcc", "Settle", "BringFromFinance", "Paid"];
          var cur = order.indexOf(d.status);
          var steps = order.map(function (k) {
            return {
              k: k,
              extra: k === "Pending" ? L.edited + ": " + d.last_edited : d.when[k] ? L.on + ": " + d.when[k] : "",
              when: d.created,
            };
          });
          $("#tr-title").textContent = d.claim_no + " — " + d.patient;
          var ul = $("#tr-list");
          ul.innerHTML = "";
          steps.forEach(function (s, i) {
            var li = document.createElement("li");
            li.className = i < cur ? "done" : i === cur ? "cur" : "";
            var b = document.createElement("strong");
            b.textContent = L[s.k];
            var p = document.createElement("div");
            p.className = "muted";
            p.textContent = i <= cur ? s.extra : "—";
            li.appendChild(b);
            li.appendChild(p);
            if (i === 0) {
              var c = document.createElement("div");
              c.className = "muted";
              c.textContent = L.created + ": " + s.when;
              li.insertBefore(c, p);
            }
            ul.appendChild(li);
          });
          dlg.showModal();
        })
        .catch(function () {
          window.location.reload();
        }); // most likely the session expired: reload shows the login page
    });
  });
  $$("[data-close]").forEach(function (b) {
    b.addEventListener("click", function () {
      b.closest("dialog").close();
    });
  });

  // ---- batch selection (Document to Insurance / Payment from Insurance)
  var batch = $("#batch-form");
  if (batch) {
    // Each row has an "Add" button (a hidden checkbox keeps the form data). Added records are listed in the basket below the table.
    var boxes = $$("input[name=claim_id]", batch),
      all = $("#add-all"),
      cnt = $("#sel-count"),
      tot = $("#sel-total"),
      go = $("#batch-go"),
      basket = $("#basket"),
      L = batch.dataset;
    var upd = function () {
      var n = 0,
        s = 0,
        rows = "";
      boxes.forEach(function (b) {
        var btn = b.parentNode.querySelector("[data-add]");
        if (btn) {
          btn.textContent = b.checked ? L.lAdded : L.lAdd;
          btn.classList.toggle("added", b.checked);
          btn.setAttribute("aria-pressed", b.checked ? "true" : "false");
        }
        if (b.checked) {
          n++;
          s += Number(b.dataset.amount);
          rows +=
            "<tr><td>" +
            b.dataset.no +
            "</td><td>" +
            b.dataset.patient.replace(/[&<>"]/g, "") +
            '</td><td class="num">' +
            money(Number(b.dataset.amount) / 100) +
            '</td><td><button type="button" class="btn sm danger" data-remove="' +
            b.value +
            '">' +
            L.lRemove +
            "</button></td></tr>";
        }
      });
      cnt.textContent = n;
      tot.textContent = money(s / 100);
      go.disabled = n === 0;
      if (basket)
        basket.innerHTML = n
          ? '<table class="basket"><thead><tr><th>' +
            L.lNoLabel +
            "</th><th>" +
            L.lPatientLabel +
            '</th><th class="num">' +
            L.lAmountLabel +
            "</th><th></th></tr></thead><tbody>" +
            rows +
            "</tbody></table>"
          : '<div class="muted">' + L.lEmpty + "</div>";
      if (all) {
        all.textContent = n === boxes.length && n > 0 ? L.lRemoveAll : L.lAddAll;
        all.disabled = boxes.length === 0;
      }
    };
    batch.addEventListener("click", function (e) {
      var add = e.target.closest("[data-add]"),
        rm = e.target.closest("[data-remove]");
      if (add) {
        var c = add.parentNode.querySelector("input[name=claim_id]");
        c.checked = !c.checked;
        upd();
      }
      if (rm) {
        boxes.forEach(function (b) {
          if (b.value === rm.dataset.remove) b.checked = false;
        });
        upd();
      }
    });
    if (all)
      all.addEventListener("click", function () {
        var on = !(
          boxes.length &&
          boxes.every(function (b) {
            return b.checked;
          })
        );
        boxes.forEach(function (b) {
          b.checked = on;
        });
        upd();
      });
    batch.addEventListener("sync", upd);
    upd();
  }

  // ---- Reports: the value box follows the chosen period (day / week / month / year)
  var pk = $("#period-kind"),
    pv = $("#period-value");
  if (pk && pv)
    pk.addEventListener("change", function () {
      if (pk.value !== "all") pv.type = { day: "date", week: "week", month: "month", year: "number" }[pk.value];
      pv.value = "";
      pv.form.submit();
    });

  // ---- forms that ask first (data-confirm)
  $$("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // ---- print / back buttons (inline onclick= and javascript: links are blocked by the Content-Security-Policy)
  $$("[data-print]").forEach(function (b) {
    b.addEventListener("click", function () {
      window.print();
    });
  });
  $$("[data-back]").forEach(function (b) {
    b.addEventListener("click", function () {
      if (history.length > 1) history.back();
      else location.href = "/";
    });
  });

  // ---- filter selects submit their form on change (replaces inline onchange=, which the CSP blocks)
  $$("select[data-autosubmit]").forEach(function (sel) {
    sel.addEventListener("change", function () {
      sel.form.submit();
    });
  });

  // ---- forms that create records: ignore a second click while the first request is on its way
  $$("form[data-once], #batch-form").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (f.dataset.sent) {
        e.preventDefault();
        return;
      }
      f.dataset.sent = "1";
      setTimeout(function () {
        $$("button:not([form]):not([type=button])", f).forEach(function (b) {
          b.disabled = true;
        });
      }, 0);
    });
  });
  window.addEventListener("pageshow", function (e) {
    // coming back with the browser Back button: unlock the form again
    if (e.persisted)
      $$("form[data-once], #batch-form").forEach(function (f) {
        delete f.dataset.sent;
        f.dispatchEvent(new Event("sync"));
        var none = f.id === "batch-form" && !f.querySelector("input[name=claim_id]:checked");
        $$("button", f).forEach(function (b) {
          b.disabled = none && b.id === "batch-go";
        });
      });
  });

  // ---- charts
  function el(n, attrs, parent) {
    var e = document.createElementNS(NS, n);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  var COLORS = {
    Pending: "var(--pending)",
    Send: "var(--send)",
    Received: "var(--received)",
    Reject: "var(--danger)",
    BringToAcc: "var(--toacc)",
    Settle: "var(--settle)",
    BringFromFinance: "var(--paydone)",
    Paid: "var(--paid)",
  };

  function groupedBars(host, data, L) {
    var W = 640,
      H = 260,
      m = { l: 48, r: 10, t: 10, b: 28 };
    if (!data.labels.length) {
      host.innerHTML = '<div class="empty">' + L.none + "</div>";
      return;
    }
    var svg = el(
      "svg",
      { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": host.dataset.title || "chart" },
      host
    );
    var max = 0;
    data.series.forEach(function (s) {
      s.values.forEach(function (v) {
        max = Math.max(max, v);
      });
    });
    max = niceMax(max);
    var iw = W - m.l - m.r,
      ih = H - m.t - m.b;
    for (var i = 0; i <= 4; i++) {
      var y = m.t + ih - (ih * i) / 4;
      el("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, stroke: "var(--border)" }, svg);
      el("text", { x: m.l - 6, y: y + 4, "text-anchor": "end" }, svg).textContent = short((max * i) / 4);
    }
    var gw = iw / data.labels.length,
      bw = Math.min(20, (gw - 8) / data.series.length);
    data.labels.forEach(function (lb, gi) {
      var x0 = m.l + gi * gw + (gw - bw * data.series.length) / 2;
      data.series.forEach(function (s, si) {
        var h = (ih * s.values[gi]) / max;
        var r = el(
          "rect",
          {
            x: x0 + si * bw,
            y: m.t + ih - h,
            width: Math.max(bw - 2, 1),
            height: Math.max(h, 0),
            rx: 3,
            fill: COLORS[s.name],
          },
          svg
        );
        el("title", {}, r).textContent = lb + " · " + L[s.name] + ": " + money(s.values[gi]);
      });
      var tx = el("text", { x: m.l + gi * gw + gw / 2, y: H - 8, "text-anchor": "middle" }, svg);
      tx.textContent = lb.slice(2).replace("-", "/");
    });
    legend(
      host,
      data.series.map(function (s) {
        return [L[s.name], COLORS[s.name]];
      })
    );
  }
  function niceMax(v) {
    if (v <= 0) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(v))),
      n = v / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
  }
  function legend(host, items) {
    var d = document.createElement("div");
    d.className = "legend";
    items.forEach(function (it) {
      var s = document.createElement("span");
      var i = document.createElement("i");
      i.style.background = it[1];
      s.appendChild(i);
      s.appendChild(document.createTextNode(it[0]));
      d.appendChild(s);
    });
    host.appendChild(d);
  }
  function hbars(host, rows, L) {
    if (!rows.length) {
      host.innerHTML = '<div class="empty">' + L.none + "</div>";
      return;
    }
    var max =
      Math.max.apply(
        null,
        rows.map(function (r) {
          return r.value;
        })
      ) || 1;
    rows.forEach(function (r) {
      var d = document.createElement("div");
      d.className = "bar";
      var a = document.createElement("div");
      a.className = "lbl";
      a.textContent = r.label;
      a.title = r.label + " (" + r.count + ")";
      var t = document.createElement("div");
      t.className = "track";
      var f = document.createElement("div");
      f.className = "fill";
      f.style.width = (100 * r.value) / max + "%";
      t.appendChild(f);
      var v = document.createElement("div");
      v.className = "mono";
      v.textContent = money(r.value);
      d.appendChild(a);
      d.appendChild(t);
      d.appendChild(v);
      host.appendChild(d);
    });
  }
  function donut(host, rows, L) {
    var total = rows.reduce(function (s, r) {
      return s + r.value;
    }, 0);
    if (!total) {
      host.innerHTML = '<div class="empty">' + L.none + "</div>";
      return;
    }
    var svg = el("svg", { viewBox: "0 0 200 200", style: "max-width:220px;margin:0 auto", role: "img" }, host);
    var cols = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"],
      a0 = -Math.PI / 2,
      items = [];
    rows.forEach(function (r, i) {
      var a1 = a0 + (2 * Math.PI * r.value) / total,
        big = a1 - a0 > Math.PI ? 1 : 0,
        R = 90,
        ri = 56;
      var p = function (a, rr) {
        return (100 + rr * Math.cos(a)).toFixed(2) + " " + (100 + rr * Math.sin(a)).toFixed(2);
      };
      var path =
        rows.length === 1
          ? "M100 10 A90 90 0 1 1 99.99 10 L99.99 44 A56 56 0 1 0 100 44Z"
          : "M" +
            p(a0, R) +
            " A90 90 0 " +
            big +
            " 1 " +
            p(a1, R) +
            " L" +
            p(a1, ri) +
            " A56 56 0 " +
            big +
            " 0 " +
            p(a0, ri) +
            "Z";
      var pe = el("path", { d: path, fill: cols[i % cols.length] }, svg);
      el("title", {}, pe).textContent =
        r.label + ": " + money(r.value) + " (" + Math.round((100 * r.value) / total) + "%)";
      items.push([r.label + " " + Math.round((100 * r.value) / total) + "%", cols[i % cols.length]]);
      a0 = a1;
    });
    el("text", { x: 100, y: 98, "text-anchor": "middle", style: "font-size:13px;fill:var(--muted)" }, svg).textContent =
      L.total;
    el("text", { x: 100, y: 118, "text-anchor": "middle", class: "val", style: "font-size:15px" }, svg).textContent =
      short(total);
    legend(host, items);
  }
  $$("[data-chart]").forEach(function (h) {
    var data = JSON.parse(h.dataset.json),
      L = JSON.parse(h.dataset.labels || "{}");
    h.classList.add("chart");
    ({ grouped: groupedBars, hbars: hbars, donut: donut })[h.dataset.chart](h, data, L);
  });
})();

/* ---- Menu tab bar: the hamburger button opens and closes the side menu (remembered between pages). */
(function () {
  "use strict";
  var btn = document.getElementById("navtoggle");
  if (!btn) return;
  var body = document.body,
    small = function () {
      return window.matchMedia("(max-width:900px)").matches;
    };
  var saved = null;
  try {
    saved = localStorage.getItem("pccms-nav");
  } catch (e) {}
  function set(open, remember) {
    body.classList.toggle("nav-closed", !open);
    body.classList.toggle("nav-open", open && small());
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    if (remember && !small()) {
      try {
        localStorage.setItem("pccms-nav", open ? "open" : "closed");
      } catch (e) {}
    }
  }
  set(small() ? false : saved !== "closed", false);
  btn.addEventListener("click", function () {
    set(body.classList.contains("nav-closed"), true);
  });
  var scrim = document.getElementById("navscrim");
  if (scrim)
    scrim.addEventListener("click", function () {
      set(false, false);
    });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && small()) set(false, false);
  });
})();

/* Tracking form: suggest insured names from the main database while typing */
(function () {
  "use strict";
  var f = document.querySelector("form.trackform"),
    inp = document.getElementById("ins-q"),
    dl = document.getElementById("ins-list");
  if (!f || !inp || !dl) return;
  var timer = null;
  inp.addEventListener("input", function () {
    clearTimeout(timer);
    var v = inp.value.trim();
    if (v.length < 2) return;
    timer = setTimeout(function () {
      fetch(f.dataset.urlInsureds + "?q=" + encodeURIComponent(v), { credentials: "same-origin" })
        .then(function (r) {
          return r.json();
        })
        .then(function (j) {
          dl.textContent = "";
          (j.rows || []).forEach(function (x) {
            var o = document.createElement("option");
            o.value = x.full_name;
            dl.appendChild(o);
          });
        })
        .catch(function () {});
    }, 200);
  });
})();

/* Claim form: show the files / photos picked so far */
(function () {
  "use strict";
  var inp = document.getElementById("files");
  if (!inp) return;
  var box = document.createElement("div");
  box.className = "hint";
  inp.parentNode.insertBefore(box, inp.nextSibling);
  inp.addEventListener("change", function () {
    box.textContent = inp.files.length
      ? inp.files.length +
        " ✔ " +
        Array.prototype.map
          .call(inp.files, function (f) {
            return f.name;
          })
          .join(", ")
      : "";
  });
})();

/* Claim form: alert at the Admit date when it is outside the policy period, and do not allow saving */
(function () {
  "use strict";
  var inp = document.getElementById("admit_date");
  if (!inp || !inp.dataset.periodMsg) return;
  var form = inp.form,
    msg = document.createElement("div");
  msg.className = "alert err";
  msg.setAttribute("role", "alert");
  msg.hidden = true;
  msg.textContent = "⚠ " + inp.dataset.periodMsg;
  inp.parentNode.appendChild(msg);
  function check() {
    var v = inp.value,
      bad = !!v && (v < inp.min || v > inp.max);
    msg.hidden = !bad;
    inp.setCustomValidity(bad ? inp.dataset.periodMsg : "");
    Array.prototype.forEach.call(
      form.querySelectorAll("button:not([type=button]):not([formnovalidate])"),
      function (b) {
        b.disabled = bad;
      }
    );
  }
  inp.addEventListener("input", check);
  inp.addEventListener("change", check);
  form.addEventListener("submit", function (e) {
    check();
    if (!msg.hidden) {
      e.preventDefault();
      inp.focus();
    }
  });
  check();
})();

/* Officer patient list and Finance "To settle": Add button per row + a Selected list (no tick boxes) */
(function () {
  "use strict";
  var form = document.getElementById("review-form");
  if (!form) return;
  var $$ = function (q, r) {
    return Array.prototype.slice.call((r || document).querySelectorAll(q));
  };
  var boxes = $$("input[name=claim_id]", form),
    all = document.getElementById("add-all"),
    basket = document.getElementById("basket"),
    cnt = document.getElementById("sel-count"),
    tot = document.getElementById("sel-total"),
    L = form.dataset;
  var esc = function (x) {
    return String(x).replace(/[&<>"']/g, "");
  };
  var money = function (c) {
    return "$" + (c / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };
  var upd = function () {
    var n = 0,
      s = 0,
      rows = "";
    boxes.forEach(function (b) {
      var btn = b.parentNode.querySelector("[data-add]");
      if (btn) {
        btn.textContent = b.checked ? L.lAdded : L.lAdd;
        btn.classList.toggle("added", b.checked);
        btn.setAttribute("aria-pressed", b.checked ? "true" : "false");
      }
      if (b.checked) {
        n++;
        s += Number(b.dataset.amount);
        rows +=
          "<tr><td>" +
          esc(b.dataset.no) +
          "</td><td>" +
          esc(b.dataset.who) +
          '</td><td class="num">' +
          money(Number(b.dataset.amount)) +
          '</td><td><button type="button" class="btn sm danger" data-remove="' +
          b.value +
          '">' +
          esc(L.lRemove) +
          "</button></td></tr>";
      }
    });
    if (cnt) cnt.textContent = n;
    if (tot) tot.textContent = money(s);
    if (basket)
      basket.innerHTML = n
        ? '<table class="basket"><thead><tr><th>' +
          esc(L.lNoLabel) +
          "</th><th>" +
          esc(L.lWhoLabel) +
          '</th><th class="num">' +
          esc(L.lAmountLabel) +
          "</th><th></th></tr></thead><tbody>" +
          rows +
          "</tbody></table>"
        : '<div class="muted">' + esc(L.lEmpty) + "</div>";
    $$(".reviewbar button", form).forEach(function (b) {
      b.disabled = n === 0;
    });
    if (all) {
      all.textContent = n === boxes.length && n > 0 ? L.lRemoveAll : L.lAddAll;
      all.disabled = boxes.length === 0;
    }
  };
  form.addEventListener("click", function (e) {
    var add = e.target.closest("[data-add]"),
      rm = e.target.closest("[data-remove]");
    if (add) {
      var c = add.parentNode.querySelector("input[name=claim_id]");
      c.checked = !c.checked;
      upd();
    }
    if (rm) {
      boxes.forEach(function (b) {
        if (b.value === rm.dataset.remove) b.checked = false;
      });
      upd();
    }
  });
  if (all)
    all.addEventListener("click", function () {
      var on = !(
        boxes.length &&
        boxes.every(function (b) {
          return b.checked;
        })
      );
      boxes.forEach(function (b) {
        b.checked = on;
      });
      upd();
    });
  form.addEventListener("sync", upd);
  window.addEventListener("pageshow", upd);
  upd();
})();
