"use strict";

const element = id => document.getElementById(id);
const cliAliases = { cby: "codebuddy", cxd: "codex" };
const tasks = { read: "代码阅读", diagnose: "问题排查", implement: "功能实现", review: "代码评审" };
const statuses = {
  unknown: "余额未知", "recently-available": "近期可用", reported: "有余额记录",
  exhausted: "额度耗尽", cooling: "冷却中", unverified: "探活未通过",
};
const rejectionReasons = {
  "excluded-or-disabled": "已停用", "insufficient-capability": "能力不足",
  "missing-tools": "缺少工具", "missing-permissions": "缺少权限",
  "cli-unavailable": "本机找不到 CLI", "reserved-for-complex": "额度留给复杂任务",
  cooling: "冷却中", exhausted: "额度耗尽",
};
let config;
let revision;
let catalog;
let adapters;
let observed;
let focused = 0;
let editVersion = 0;
let dirty = false;
let saving = false;
let previewRequest = 0;

function node(tag, label, className) {
  const item = document.createElement(tag);
  item.textContent = label;
  if (className) item.className = className;
  return item;
}

function optionList(select, entries) {
  select.replaceChildren(...entries.map(([value, label]) => new Option(label, value)));
}

function showMessage(text = "") {
  const message = element("message");
  message.hidden = !text;
  message.textContent = text;
}

async function request(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function modelReference(profile) {
  const cli = adapters[profile.cli]?.label ?? profile.cli;
  let model = profile.model;
  if (profile.provider && (cli !== "pi" || !model.startsWith(profile.provider + "/"))) {
    model = profile.provider + "/" + model;
  }
  return cli + ":" + model + "@" + (profile.reasoning || "default");
}

function renderList() {
  const buttons = config.profiles.map((profile, index) => {
    const button = node("button", "", "model-button");
    button.type = "button";
    button.setAttribute("aria-current", index === focused ? "true" : "false");
    const label = adapters[profile.cli]?.label ?? profile.cli;
    const state = profile.enabled === false ? "已停用" : statuses[observed.get(modelReference(profile))] ?? "余额未知";
    button.append(
      node("strong", profile.model || "新模型"),
      node("small", [label, profile.provider, state].filter(Boolean).join(" · ")),
    );
    button.addEventListener("click", () => {
      focused = index;
      for (const [position, item] of Array.from(element("models").children).entries()) {
        item.setAttribute("aria-current", position === focused ? "true" : "false");
      }
      renderEditor();
    });
    return button;
  });
  element("models").replaceChildren(...buttons);
  element("model-count").textContent = String(buttons.length);
}

function builtinFor(profile) {
  let name = profile.model;
  if (profile.cli === "pi") {
    const provider = profile.provider || name.split("/")[0];
    if (name.startsWith(provider + "/")) name = name.slice(provider.length + 1);
  }
  return Object.hasOwn(catalog, name) ? catalog[name] : {};
}

function renderCapabilities() {
  const profile = config.profiles[focused];
  const manual = Object.hasOwn(profile, "capabilities");
  element("override").checked = manual;
  const levels = manual ? profile.capabilities : builtinFor(profile);
  const fields = Object.entries(tasks).map(([task, label]) => {
    const input = document.createElement("select");
    input.id = "cap-" + task;
    optionList(input, [[0, "未定级"], [1, "1 · 轻量"], [2, "2 · 常规"], [3, "3 · 复杂"]]);
    input.value = levels[task] ?? 0;
    input.disabled = !manual;
    input.addEventListener("change", () => {
      profile.capabilities[task] = Number(input.value);
      markDirty();
    });
    const field = node("label", label);
    field.append(input);
    return field;
  });
  element("capabilities").replaceChildren(...fields);
}

function renderReasoning(profile) {
  const cli = cliAliases[profile.cli] ?? profile.cli;
  optionList(element("reasoning"), [
    ["", "CLI 默认"], ...(adapters[cli]?.efforts ?? []).map(level => [level, level]),
  ]);
  element("reasoning").value = profile.reasoning || "";
}

function renderEditor() {
  const profile = config.profiles[focused];
  element("editor").hidden = !profile;
  if (!profile) return;
  element("enabled").checked = profile.enabled !== false;
  for (const key of ["cli", "model", "provider", "account", "priority", "weight"]) {
    element(key).value = profile[key] ?? (key === "priority" ? 100 : key === "weight" ? 1 : "");
  }
  element("cli").value = cliAliases[profile.cli] ?? profile.cli;
  for (const key of ["tools", "permissions"]) element(key).value = (profile[key] ?? []).join(", ");
  renderReasoning(profile);
  element("pool").value = profile.pool ?? "";
  renderCapabilities();
  element("remove").disabled = config.profiles.length < 2;
}

function clearPreview() {
  previewRequest += 1;
  element("preview-result").hidden = true;
}

function markDirty() {
  editVersion += 1;
  dirty = true;
  element("save-status").textContent = "有未保存修改";
  clearPreview();
}

function changeProfile(input) {
  const profile = config.profiles[focused];
  const key = input.dataset.key;
  if (input.type === "checkbox") {
    profile[key] = input.checked;
  } else if (input.type === "number") {
    profile[key] = Number.isNaN(input.valueAsNumber) ? null : input.valueAsNumber;
  } else if (key === "tools" || key === "permissions") {
    profile[key] = input.value.split(/[,，]/).map(value => value.trim()).filter(Boolean);
  } else {
    profile[key] = input.value.trim();
    if (!profile[key] && ["provider", "reasoning", "pool"].includes(key)) delete profile[key];
  }
  if (key === "cli") {
    if (!adapters[profile.cli].efforts.includes(profile.reasoning)) delete profile.reasoning;
    renderReasoning(profile);
  }
  if (["cli", "model", "provider"].includes(key)) renderCapabilities();
  if (["cli", "model", "provider", "reasoning", "enabled"].includes(key)) renderList();
  markDirty();
}

async function load() {
  try {
    const result = await request("/api/settings");
    config = result.config;
    revision = result.revision;
    catalog = result.catalog;
    adapters = result.adapters;
    observed = new Map(result.status.map(item => [item.reference, item.state]));
    focused = Math.min(focused, config.profiles.length - 1);
    dirty = false;
    element("config-path").textContent = result.path;
    element("save-status").textContent = revision === "new" ? "正在使用模板" : "已读取配置";
    optionList(element("cli"), Object.entries(adapters).map(([key, adapter]) => [key, adapter.label]));
    optionList(element("pool"), [["", "独立记录"], ...Object.keys(config.pools ?? {}).map(pool => [pool, pool])]);
    element("catalog").replaceChildren(...Object.keys(catalog).sort().map(model => new Option(model)));
    for (const id of ["save", "add", "run-preview"]) element(id).disabled = false;
    renderList();
    renderEditor();
    clearPreview();
    showMessage();
  } catch (error) {
    showMessage(error.message);
    element("save-status").textContent = "读取失败";
  }
}

function checkEditor() {
  const form = element("model-form");
  const invalid = form.querySelector(":invalid");
  if (invalid?.closest("details")) invalid.closest("details").open = true;
  return form.reportValidity();
}

async function save() {
  if (!checkEditor() || saving) return;
  saving = true;
  element("save").disabled = true;
  element("reload").disabled = true;
  const submitted = editVersion;
  try {
    const result = await request("/api/save", { config, revision });
    revision = result.revision;
    dirty = submitted !== editVersion;
    element("save-status").textContent = dirty ? "有未保存修改" : "配置已保存";
    showMessage();
  } catch (error) {
    showMessage(error.message);
  } finally {
    saving = false;
    element("save").disabled = false;
    element("reload").disabled = false;
  }
}

function renderPreview(result) {
  const preview = element("preview-result");
  const chosen = result.selected;
  preview.replaceChildren();
  if (chosen) {
    preview.append(node("strong", "选中 " + chosen.reference));
    const status = statuses[chosen.quota_state] ?? chosen.quota_state;
    preview.append(node("p", `能力 ${chosen.capability} · 优先级 ${chosen.priority} · 权重 ${chosen.weight} · ${status}`));
    if (result.candidates.length > 1) {
      const alternatives = result.candidates.slice(1).map(item => item.reference);
      preview.append(node("p", "其他候选 " + alternatives.join("、"), "other-candidates"));
    }
  } else {
    preview.append(node("strong", "当前没有符合条件的模型"));
  }
  const reasons = document.createElement("ul");
  for (const rejected of result.rejected) {
    reasons.append(node("li", rejected.reference + " · " + rejected.reasons.map(reason => rejectionReasons[reason] ?? reason).join("、")));
  }
  if (reasons.childElementCount) preview.append(reasons);
  preview.hidden = false;
}

for (const input of document.querySelectorAll("[data-key]")) {
  input.addEventListener(input.tagName === "SELECT" || input.type === "checkbox" ? "change" : "input",
                         () => changeProfile(input));
}
element("model-form").addEventListener("submit", event => event.preventDefault());
element("override").addEventListener("change", event => {
  const profile = config.profiles[focused];
  if (event.target.checked) profile.capabilities = { ...builtinFor(profile) };
  else delete profile.capabilities;
  renderCapabilities();
  markDirty();
});
element("save").addEventListener("click", save);
element("reload").addEventListener("click", () => {
  if (!dirty || window.confirm("重新读取会丢弃本页未保存的修改。继续读取？")) load();
});
window.addEventListener("beforeunload", event => {
  if (!dirty) return;
  event.preventDefault();
  event.returnValue = "";
});
element("add").addEventListener("click", () => {
  const cli = "pi";
  config.profiles.push({ cli, model: "", account: "pi-local", priority: 20, weight: 1 });
  focused = config.profiles.length - 1;
  renderList();
  renderEditor();
  markDirty();
  element("cli").focus();
});
element("remove").addEventListener("click", () => {
  config.profiles.splice(focused, 1);
  focused = Math.min(focused, config.profiles.length - 1);
  renderList();
  renderEditor();
  markDirty();
  element("models").children[focused].focus();
});
element("preview-form").addEventListener("input", clearPreview);
element("preview-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!checkEditor()) return;
  const data = Object.fromEntries(new FormData(event.currentTarget));
  const preview = element("preview-result");
  const current = ++previewRequest;
  preview.hidden = false;
  preview.textContent = "正在试算";
  try {
    const result = await request("/api/preview", { ...data, config });
    if (current === previewRequest) renderPreview(result);
  } catch (error) {
    if (current === previewRequest) preview.textContent = error.message;
  }
});
optionList(element("task"), Object.entries(tasks));
element("task").value = "implement";
load();
