"use strict";
const $ = id => document.getElementById(id);
const el = (tag, text) => {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
};
function action(text, click) {
  const node = el("button", text);
  node.type = "button";
  node.onclick = click;
  return node;
}
let request = 0, topics, snapshot;
const names = {area:"全部大类", topic:"全部专题", subject:"全部对象", law:"全部性质", representation:"不限条件"};
function options(id, choices = [], value = "") {
  const select = $(id);
  select.replaceChildren(new Option(names[id], ""));
  for (const [key, label] of choices) select.add(new Option(label, key));
  select.value = value;
  select.disabled = !choices.length;
  if (select.selectedIndex < 0) select.selectedIndex = 0;
}
async function read(route, params = new URLSearchParams()) {
  if (snapshot) params.set("snapshot", snapshot);
  const response = await fetch(route + "?" + params);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}
function fail(e) { $("status").textContent = e.message; }
function scope() {
  const params = new URLSearchParams();
  if ($("library").value) params.set("library", $("library").value);
  return params;
}
function topicOptions(area, topic) {
  const choices = Object.entries(topics).filter(([key]) => !area || key.startsWith(area + "."));
  options("topic", choices.map(([key, t]) => [key, (area ? "" : t.area + " · ") + t.include]), topic);
}
async function navigate(path = "", representation = "", search = true) {
  const seq = ++request;
  const parts = path.split(".");
  const area = parts[0];
  const topic = parts.slice(0, 2).join(".");
  if (area) $("area").value = area;
  topicOptions($("area").value, topic);
  for (const id of ["subject","law","representation"]) options(id);
  $("boundary").replaceChildren();
  $("detail").replaceChildren();
  $("matches").replaceChildren();
  $("pager").hidden = true;
  if (topics[topic]) {
    $("status").textContent = "正在读取数学路径…";
    const row = topics[topic];
    $("boundary").append(el("span", row.boundary || row.include));
    const near = topics[row.neighbor];
    if (near) $("boundary").append(action("相邻专题 · " + near.include, () => follow(row.neighbor)));
    for (let n = 2; n <= Math.min(4, parts.length); ++n) {
      const prefix = parts.slice(0, n).join(".");
      const params = scope();
      params.set("path", prefix);
      const data = await read("/children", params);
      if (seq !== request) return;
      if (n < 4) {
        const selected = parts.length > n ? parts.slice(0, n + 1).join(".") : "";
        options(n === 2 ? "subject" : "law",
          data.children.map(c => [c.path, c.path.split(".").pop() + " · " + c.count + (c.reviewed ? " ★" : "")]), selected);
      }
      if (n === parts.length) {
        $("boundary").prepend(el("b", prefix + " · " + data.count + " 条　"));
        options("representation", Object.entries(data.facets).map(([k,v]) => [k,k+" · "+v]), representation);
      }
    }
  }
  // A path may belong to a different version. Never silently broaden its scope.
  if ((parts.length > 1 && currentPath() !== path) || (representation && $("representation").value !== representation)) {
    $("status").textContent = "此版本缺少选定路径或条件。请选择其他路径，或切换库和版本。";
    return;
  }
  if (search) await query();
}
function currentPath() {
  return $("law").value || $("subject").value || $("topic").value;
}
function follow(path) {
  $("q").value = $("facet").value = "";
  navigate(path).catch(fail);
}
async function inspect(id) {
  const seq = ++request;
  const data = await read("/inspect", new URLSearchParams({id}));
  if (seq !== request) return;
  const row = data.entry, card = $("detail");
  card.replaceChildren(el("small", row.library.repository + " · " + row.library.commit),
    el("h2", row.fqn), el("p", row.evidence + " / " + row.availability + " · 当前目标尚未验证"));
  if (row.migration) {
    card.append(el("p", "此名称自 " + row.migration.since + " 起弃用。替代声明"),
      el("pre", [row.migration.replacement_import, row.migration.replacement].filter(Boolean).join("\n")));
  }
  for (const path of row.paths) {
    const prefix = row.reviewed.includes(path) ? "已标注 " : "建议 ";
    card.append(action(prefix + path, () => follow(path)));
  }
  if (row.facets.length) card.append(el("p", "表示与条件　" + row.facets.join(" · ")));
  card.append(el("p", row.doc), el("h3", row.evidence === "registry" ? "编译类型" : "源码签名"),
    el("pre", [...row.variables, row.statement].join("\n")));
  if (row.consumer) card.append(el("h3", "普通消费者 · 检查声明"), el("pre", row.consumer),
    action("复制 import 和 #check", () => navigator.clipboard.writeText(row.consumer).catch(fail)));
  const link = el("a", "打开固定版本的源码 ↗");
  link.href = row.source;
  link.target = "_blank";
  link.rel = "noreferrer";
  card.append(link);
  if (row.snippet) {
    const code = el("details", "");
    code.append(el("summary", "本地源码片段"), el("pre", row.snippet));
    card.append(code);
  }
  for (const c of row.claims) {
    card.append(el("h3", c.paper_id + " · " + c.title));
    for (const ref of c.references) card.append(el("p", [ref.id, ref.locator, ref.statement].filter(Boolean).join(" · ")));
  }
  for (const [title, rows] of [["直接依赖", data.references], ["证明中的调用者", data.uses]]) {
    card.append(el("h3", title));
    if (!rows.length) card.append(el("small", "已检查范围内无记录，未检查的引用仍未知。"));
    for (const dep of rows) card.append(action(dep.path[0].kind + " · " + dep.declaration.fqn,
      () => inspect(dep.declaration.id).catch(fail)));
  }
  for (const b of $("matches").children) b.classList.toggle("active", b.dataset.id === String(id));
}
async function query(offset = 0) {
  const seq = ++request, params = scope();
  const url = new URLSearchParams({q:$("q").value.trim(), library:$("library").value});
  const path = currentPath(), rep = $("representation").value, facet = $("facet").value.trim();
  for (const [key,value] of Object.entries({path, rep, filter:facet})) {
    if (value) {
      params.append("filter",value);
      url.set(key,value);
    }
  }
  params.set("q", url.get("q"));
  if (offset) { params.set("offset",offset); url.set("offset",offset); }
  history.replaceState(null, "", "?" + url);
  $("status").textContent = "正在查询本地索引…";
  $("matches").replaceChildren();
  $("detail").replaceChildren();
  $("pager").hidden = true;
  if (!params.get("q") && !params.has("filter")) {
    $("status").textContent = "请选择专题或输入数学问题。";
    return;
  }
  const result = await read("/search", params);
  if (seq !== request) return;
  $("status").textContent = result.results.length ?
    "第 " + (offset+1) + "–" + (offset+result.results.length) + " 条候选 · ★ 表示该路径已有标注，适用性仍需验证" :
    "当前范围未命中。可放宽条件或切换到全部版本。";
  $("previous").disabled = !offset;
  $("next").disabled = !result.more;
  $("pager").hidden = !result.more && !offset;
  $("previous").onclick = () => query(Math.max(0,offset-20)).catch(fail);
  $("next").onclick = () => query(offset+20).catch(fail);
  for (const row of result.results) {
    const star = row.reviewed.some(p => !path || p === path || p.startsWith(path + "."));
    const node = action((star ? "★ " : "") + row.fqn.split(".").pop(), () => inspect(row.id).catch(fail));
    node.dataset.id = row.id;
    node.append(el("small", row.module), el("small", row.availability + " · " + row.evidence + " · " + row.library.commit.slice(0,8)));
    $("matches").append(node);
  }
  if (result.results.length) await inspect(result.results[0].id);
}
$("form").onsubmit = event => { event.preventDefault(); query().catch(fail); };
for (const id of ["area","topic","subject","law"]) {
  $(id).onchange = () => {
    const ids = ["area","topic","subject","law"].slice(0,["area","topic","subject","law"].indexOf(id)+1);
    follow(ids.reverse().map(k => $(k).value).find(Boolean) || "");
  };
}
$("representation").onchange = () => query().catch(fail);
$("library").onchange = () => navigate(currentPath(), $("representation").value).catch(fail);
read("/topics").then(async data => {
  topics = data.topics;
  snapshot = data.coverage.snapshot;
  $("stats").textContent = (data.coverage.counts.registry || 0).toLocaleString() + " 条编译记录 · 按版本计";
  for (const lib of data.coverage.libraries) {
    const label = lib.namespace + " · " + lib.commit.slice(0,8) + " · " + lib.availability;
    $("library").add(new Option(label,lib.repository+"@"+lib.commit+":"+lib.namespace));
    $("coverage").append(el("div",label));
  }
  for (const warning of data.coverage.warnings) $("coverage").append(el("div",warning));
  const areas = new Map(Object.entries(topics).map(([key,t]) => [key.split(".")[0],t.area]));
  options("area", [...areas]);
  for (const text of ["受控非门 基态", "Kraus", "trace distance", "compress"]) {
    $("examples").append(action(text, () => {
      $("q").value = text;
      $("facet").value = $("area").value = "";
      navigate("").catch(fail);
    }));
  }
  const params = new URLSearchParams(location.search);
  if (params.has("library")) {
    $("library").value = params.get("library");
    if ($("library").selectedIndex < 0) throw new Error("链接中的库版本不在当前快照。");
  }
  $("q").value = params.get("q") ?? (params.has("filter") || params.has("path") ? "" : "受控非门 基态");
  $("facet").value = params.get("filter") || "";
  const path = params.get("path") || "", rep = params.get("rep") || "";
  await navigate(path, rep, false);
  if (currentPath() === path && $("representation").value === rep)
    await query(Number(params.get("offset")) || 0);
}).catch(fail);
