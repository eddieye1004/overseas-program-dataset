/* 工具站 v1 前端：原生 JS，浏览器端过滤 window.SITE_DATA。 */
(function () {
  var entries = window.SITE_DATA.entries;
  var meta = window.SITE_DATA.meta;
  var listEl = document.getElementById("list");
  var countEl = document.getElementById("count");
  var TODAY = new Date(meta.build_date + "T00:00:00");

  function $(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }
  function checked(cls) { return $("." + cls + ":checked").map(function (i) { return i.value; }); }
  function radio(name) { var el = document.querySelector('input[name="' + name + '"]:checked'); return el ? el.value : ""; }

  function dlText(e) {
    var dl = e.deadline;
    if (dl.bucket === "dated") {
      var days = Math.round((new Date(dl.close_date + "T00:00:00") - TODAY) / 86400000);
      return "距截止 " + days + " 天（" + dl.close_date + "）";
    }
    if (dl.bucket === "monthly") return "预计 " + dl.est_year + " 年 " + dl.est_month + " 月截止（按往年规律，未官宣）";
    if (dl.bucket === "rolling") return "全年滚动";
    return dl.status_label || "窗口未公布";
  }
  function dlBadge(e) {
    var dl = e.deadline;
    if (dl.bucket === "rolling") return "全年滚动";
    if (dl.is_open) return "已开放";
    if (dl.bucket === "dated") return "窗口期";
    if (dl.bucket === "monthly") return "预计";
    return dl.status_label || "";
  }
  function matchState(e) {
    var mp = document.getElementById("m-passport").value;
    var ms = document.getElementById("m-status").value;
    if (!mp || !ms || !e.match || !e.match[mp]) return null;
    return e.match[mp][ms];
  }
  var MATCH_LABEL = { can: "可申（仍须核对窗口与材料）", cannot: "不可申", unknown: "信息不足" };

  function pass(e) {
    var q = document.getElementById("f-q").value.trim().toLowerCase();
    if (q) {
      var hay = (e.name + " " + (e.name_en || "") + " " + (e.authority || "") + " " + (e.summary || "")).toLowerCase();
      if (hay.indexOf(q) < 0) return false;
    }
    var cs = checked("f-country"); if (cs.length && cs.indexOf(e.country_code) < 0) return false;
    var ts = checked("f-type"); if (ts.length && ts.indexOf(e.type) < 0) return false;
    var fee = radio("f-fee"); if (fee && e.fee_tier !== fee) return false;
    var dl = radio("f-dl");
    if (dl) {
      var d = e.deadline;
      if (dl === "open" && !(d.is_open || d.bucket === "rolling")) return false;
      if (dl === "d30" && !(d.bucket === "dated" && d.days <= 30)) return false;
      if (dl === "d90" && !(d.bucket === "dated" && d.days <= 90)) return false;
      if (dl === "rolling" && d.bucket !== "rolling") return false;
      if (dl === "monthly" && d.bucket !== "monthly") return false;
    }
    var gpa = radio("f-gpa");
    if (gpa && e.gpa_min) {
      var parts = gpa.split("@"); var val = parseFloat(parts[0]); var scale = parts[1];
      if (e.gpa_min.scale === scale && val < e.gpa_min.value) return false;
      /* 跨分制不换算、不排除（数据口径，见页脚说明） */
    }
    var ls = checked("f-lang");
    if (ls.length && !ls.some(function (x) { return e.lang.indexOf(x) >= 0; })) return false;
    return true;
  }

  function render() {
    var rows = entries.filter(pass);
    countEl.textContent = "共 " + rows.length + " / " + entries.length + " 条";
    listEl.innerHTML = rows.map(function (e) {
      var ms = matchState(e);
      var mh = ms ? '<span class="match m-' + ms + '">' + MATCH_LABEL[ms] + "</span>" : "";
      var pp = e.passport_mainland === "eligible" ? '<span class="badge ok">大陆护照可申</span>'
        : e.passport_mainland === "not_eligible" ? '<span class="badge no">大陆护照不可申</span>' : "";
      return '<article class="card"><h3><a href="p/' + e.id + '.html">' + e.name + "</a></h3>" +
        '<p class="meta">' + e.country + " · " + e.type_label + ' · <span class="badge">' + dlBadge(e) + "</span> " + pp + " " + mh + "</p>" +
        '<p class="dl">' + dlText(e) + "</p>" +
        (e.funding_line ? '<p class="fund">资助：' + e.funding_line + "</p>" : "") +
        '<p class="sum">' + (e.summary || "") + "</p></article>";
    }).join("");
  }

  ["f-q"].forEach(function (id) { document.getElementById(id).addEventListener("input", render); });
  $("input").forEach(function (i) { i.addEventListener("change", render); });
  var mp = document.getElementById("m-passport"), ms = document.getElementById("m-status");
  try {
    mp.value = localStorage.getItem("ts-passport") || "";
    ms.value = localStorage.getItem("ts-status") || "";
  } catch (err) {}
  [mp, ms].forEach(function (el) {
    el.addEventListener("change", function () {
      try {
        localStorage.setItem("ts-passport", mp.value);
        localStorage.setItem("ts-status", ms.value);
      } catch (err) {}
      render();
    });
  });
  render();
})();
