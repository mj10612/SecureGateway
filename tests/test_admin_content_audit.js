"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

function node() {
  return {
    children: [],
    attributes: {},
    events: {},
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    value: "",
    checked: false,
    append(...children) { this.children.push(...children); },
    prepend(...children) { this.children.unshift(...children); },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren(...children) { this.children = children; },
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    removeAttribute(name) { delete this.attributes[name]; },
    classList: {
      toggle(cls, force) {
        if (force === undefined) force = !this.contains(cls);
        if (force) this.add(cls); else this.remove(cls);
      },
      add(cls) { this.classes = this.classes || new Set(); this.classes.add(cls); },
      remove(cls) { if (this.classes) this.classes.delete(cls); },
      contains(cls) { return Boolean(this.classes && this.classes.has(cls)); },
    },
    addEventListener(name, listener) { this.events[name] = listener; },
    showModal() { this.open = true; },
    close() { this.open = false; },
    focus() {},
    querySelectorAll() { return []; },
  };
}

const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, node());
    return elements.get(id);
  },
  createElement: node,
  createTextNode(text) { return { textContent: text }; },
};

const window = {
  addEventListener() {},
  location: { hash: "" },
};

const source = fs.readFileSync(path.join(__dirname, "../src/secure_gateway/admin/app.js"), "utf8");
const context = vm.createContext({
  document,
  window,
  globalThis: {},
  setInterval() {},
  clearInterval() {},
  setTimeout(fn) { fn(); },
  clearTimeout() {},
  URL: { createObjectURL() { return "blob:dummy"; }, revokeObjectURL() {} },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
});

vm.runInContext(source, context);

const AuditUI = context.window.AuditUI;
assert.ok(AuditUI, "AuditUI should be exported on window");

// 1. Test formatCountdown
assert.equal(AuditUI.formatCountdown(600), "10:00");
assert.equal(AuditUI.formatCountdown(65), "01:05");
assert.equal(AuditUI.formatCountdown(9), "00:09");
assert.equal(AuditUI.formatCountdown(0), "00:00");
assert.equal(AuditUI.formatCountdown(-5), "00:00");
assert.equal(AuditUI.formatCountdown(null), "00:00");

// 2. Test determineAuditAction across all reasons

// 2.1 Content audit off
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-1", content_audit: "off" },
    null,
    { enabled: false, locked: false, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "꺼짐");
}

// 2.2 Content audit paused
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-2", content_audit: "paused" },
    null,
    { enabled: true, locked: false, paused: true }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "일시 중지");
}

// 2.3 Excluded per request
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-3", content_audit: "excluded" },
    { request_id: "req-3", state: "제외", intent: "excluded", created: null },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "제외");
}

// 2.4 Recorded before enabled
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-4", content_audit: null },
    { request_id: "req-4", state: "과거 기록 없음", intent: null, created: null },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "과거 기록 없음");
}

// 2.5 Record failed
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-5", content_audit: "capture" },
    { request_id: "req-5", state: "기록 실패", intent: "capture", created: null },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "기록 실패");
}

// 2.6 Expired or deleted
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-6", content_audit: "capture" },
    { request_id: "req-6", state: "삭제됨", intent: "capture", created: null },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "삭제됨");
}

// 2.7 Store locked (when record exists but store is locked)
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-7", content_audit: "capture" },
    { request_id: "req-7", state: "완료", intent: "capture", created: 1700000000 },
    { enabled: true, locked: true, paused: false }
  );
  assert.equal(res.enabled, false);
  assert.equal(res.reason, "저장소 잠김");
}

// 2.8 Content audit holds data and store unlocked -> Enabled!
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-8", content_audit: "capture" },
    { request_id: "req-8", state: "완료", intent: "capture", created: 1700000000 },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, true);
  assert.equal(res.reason, null);
  assert.match(res.detail, /치환·복원 감사/);
}

// 2.9 Partial record with data -> Enabled!
{
  const res = AuditUI.determineAuditAction(
    { request_id: "req-9", content_audit: "capture" },
    { request_id: "req-9", state: "부분", intent: "capture", created: 1700000000 },
    { enabled: true, locked: false, paused: false }
  );
  assert.equal(res.enabled, true);
  assert.equal(res.reason, null);
}

// 3. Test memory wiping & clearAuditState
{
  assert.equal(AuditUI.hasDecryptedState(), false);
  AuditUI.clearAuditState();
  assert.equal(AuditUI.hasDecryptedState(), false);

  // Set passphrase input value
  const passEl = document.getElementById("audit-passphrase");
  passEl.value = "secret1234";
  AuditUI.clearAuditState();
  assert.equal(passEl.value, "", "Passphrase must be cleared on clearAuditState");
}

// 4. Test ComparisonView with content audit options and unrestored aliases
const compSource = fs.readFileSync(path.join(__dirname, "../src/secure_gateway/admin/comparison.js"), "utf8");
vm.runInContext(compSource, context);
const ComparisonView = context.window.ComparisonView;
assert.ok(ComparisonView, "ComparisonView should be exported on window");

// 4.1 Custom labels and normal spans
{
  const container = node();
  ComparisonView.render(container, {
    original: "이순신은 장군이다",
    masked: "고길동은 장군이다",
    spans: [
      { original_start: 0, original_end: 3, masked_start: 0, masked_end: 3, alias: "고길동", kind: "person" }
    ],
    uncertain: false,
    originalLabel: "로컬 복원 표시",
    maskedLabel: "모델 수신 마스킹",
  });
  assert.equal(container.children.length, 1);
  const diffBox = container.children[0];
  const split = diffBox.children[1]; // children[0] is toolbar, children[1] is split
  const origPane = split.children[0];
  const maskPane = split.children[1];
  const origHeaderH3 = origPane.children[0].children[0];
  const maskHeaderH3 = maskPane.children[0].children[0];
  assert.equal(origHeaderH3.textContent, "로컬 복원 표시");
  assert.equal(maskHeaderH3.textContent, "모델 수신 마스킹");
}

// 4.2 Unrestored aliases
{
  const container = node();
  ComparisonView.render(container, {
    original: "결과는 고길동입니다",
    masked: "결과는 고길동입니다",
    spans: [
      { original_start: 4, original_end: 7, masked_start: 4, masked_end: 7, alias: "고길동", unrestored: true }
    ],
    uncertain: false,
  });
  const diffBox = container.children[0];
  const split = diffBox.children[1];
  const origPre = split.children[0].children[1];
  const highlightedSpan = origPre.children[1];
  assert.equal(highlightedSpan.className, "diff-span diff-span-unrestored");
  assert.match(highlightedSpan.attributes["aria-label"], /미복원 별칭: 고길동/);
  const badge = highlightedSpan.children[0];
  assert.equal(badge.textContent, "[미복원]");
}

// 4.3 Uncertain notice
{
  const container = node();
  ComparisonView.render(container, {
    original: "원문 텍스트",
    masked: "마스킹 텍스트",
    spans: [],
    uncertain: true,
    uncertainNotice: "대응 관계를 확인할 수 없음 (비밀 패턴 제거됨)",
  });
  const diffBox = container.children[0];
  // With uncertain: true, children[0] is toolbar, children[1] is banner, children[2] is split
  const noticeBanner = diffBox.children[1];
  assert.equal(noticeBanner.className, "diff-uncertain-banner");
  assert.match(noticeBanner.textContent, /대응 관계를 확인할 수 없음 \(비밀 패턴 제거됨\)/);
}

// Python supplies code point offsets. The two panes can have different UTF-16 lengths.
{
  const container = node();
  const unrestored = "⟦🔍unknown⟧";
  ComparisonView.render(container, {
    original: `🔒 pri🔑vate & ${unrestored} tail🎉`,
    masked: `🔒 [ENT_1] & ${unrestored} tail🎉`,
    spans: [
      { original_start: 2, original_end: 10, masked_start: 2, masked_end: 9, alias: "[ENT_1]" },
      { original_start: 13, original_end: 23, masked_start: 12, masked_end: 22, alias: unrestored, unrestored: true },
    ],
  });
  const [originalPane, maskedPane] = container.children[0].children[1].children;
  const originalParts = originalPane.children[1].children;
  const maskedParts = maskedPane.children[1].children;
  assert.deepEqual(originalParts.map(part => part.textContent), ["🔒 ", "pri🔑vate", " & ", unrestored, " tail🎉"]);
  assert.deepEqual(maskedParts.map(part => part.textContent), ["🔒 ", "[ENT_1]", " & ", unrestored, " tail🎉"]);
  assert.match(originalParts[3].className, /diff-span-unrestored/);
  assert.match(maskedParts[3].className, /diff-span-unrestored/);
}

console.log("Admin content audit UI tests passed cleanly (all 7 reasons & ComparisonView verified).");

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function setupRequests() {
  const elements = new Map();
  const requests = [];
  const comparisons = [];
  const readers = [];
  const get = id => {
    if (!elements.has(id)) elements.set(id, node());
    return elements.get(id);
  };
  const sandbox = vm.createContext({
    document: {
      ...document,
      getElementById(id) { return id === "prev-stat-policy-detail" ? null : get(id); },
    },
    window: { ...window },
    ComparisonView: { render: (_, data) => comparisons.push(data) },
    TextDecoder,
    FileReader: class {
      readAsArrayBuffer(file) { readers.push(this); }
      finish(text) {
        this.result = new TextEncoder().encode(text);
        this.onload();
      }
    },
    fetch(url, options) {
      const pending = deferred();
      requests.push({ url, options, ...pending });
      return pending.promise;
    },
    setInterval() {},
    clearInterval() {},
  });
  vm.runInContext(source, sandbox);
  vm.runInContext('token = "fixture";', sandbox);
  const fire = (id, event = "click", data = { preventDefault() {} }) => get(id).events[event](data);
  return { get, fire, requests, comparisons, readers, audit: sandbox.window.AuditUI };
}

const jsonResponse = data => ({ ok: true, json: async () => data });
const auditRecord = id => ({ metadata: { request_id: id }, stages: {
  input_sent: { original: `sample-${id}`, masked: "masked" },
} });

test("selecting a replacement file immediately invalidates an old preview", async () => {
  const { get, fire, readers, requests, comparisons } = setupRequests();
  fire("tab-file");
  fire("preview-file-input", "change", { target: { files: [{ name: "old.txt", size: 10 }] } });
  readers[0].finish("old sample");
  const old = fire("preview-submit");

  fire("preview-file-input", "change", { target: { files: [{ name: "new.txt", size: 10 }] } });
  requests[0].resolve(jsonResponse({ stats: {}, policy: {}, masked: "old masked" }));
  await old;
  assert.equal(comparisons.length, 0);
  assert.equal(get("preview-submit").disabled, false);
  const premature = fire("preview-submit");
  assert.equal(requests.length, 1);
  await premature;

  readers[1].finish("new sample");
  const latest = fire("preview-submit");
  assert.equal(JSON.parse(requests[1].options.body).text, "new sample");
  requests[1].resolve(jsonResponse({ stats: {}, policy: {}, masked: "new masked" }));
  await latest;
  assert.deepEqual(comparisons.map(item => item.original), ["new sample"]);
});

for (const failure of ["read error", "invalid file", "empty selection"]) {
  test(`${failure} cannot submit the previously selected file`, async () => {
    const { fire, readers, requests } = setupRequests();
    fire("tab-file");
    fire("preview-file-input", "change", { target: { files: [{ name: "old.txt", size: 10 }] } });
    readers[0].finish("old sample");

    const files = failure === "empty selection" ? [] : [{ name: "next.txt", size: 10 }];
    fire("preview-file-input", "change", { target: { files } });
    if (failure === "read error") readers[1].onerror();
    if (failure === "invalid file") readers[1].finish("\0invalid");
    const submission = fire("preview-submit");
    assert.equal(requests.length, 0);
    await submission;
  });
}

test("finishing a file read cannot invalidate a newer direct preview", async () => {
  const { get, fire, readers, requests, comparisons } = setupRequests();
  fire("tab-file");
  fire("preview-file-input", "change", { target: { files: [{ name: "sample.txt", size: 10 }] } });
  fire("tab-direct");
  get("preview-text").value = "direct sample";
  const direct = fire("preview-submit");
  readers[0].finish("file sample");
  assert.equal(get("preview-submit").disabled, true);
  assert.equal(get("preview-status").getAttribute("aria-busy"), "true");
  requests[0].resolve(jsonResponse({ stats: {}, policy: {}, masked: "masked" }));
  await direct;
  assert.deepEqual(comparisons.map(item => item.original), ["direct sample"]);
});

test("late file readers cannot replace a newer file or restore a cleared file", async () => {
  const { fire, readers, requests } = setupRequests();
  fire("tab-file");
  const select = name => fire("preview-file-input", "change", { target: { files: [{ name, size: 10 }] } });
  select("first.txt");
  select("second.txt");
  readers[1].finish("second sample");
  readers[0].finish("first sample");
  const preview = fire("preview-submit");
  assert.equal(JSON.parse(requests[0].options.body).text, "second sample");
  requests[0].resolve(jsonResponse({ stats: {}, policy: {}, masked: "masked" }));
  await preview;

  select("third.txt");
  fire("preview-clear");
  readers[2].finish("third sample");
  await fire("preview-submit");
  assert.equal(requests.length, 1);
});

test("clearing a preview discards its late JSON without releasing a newer submission", async () => {
  const { get, fire, requests, comparisons } = setupRequests();
  get("preview-text").value = "first sample";
  const body = deferred();
  const reading = deferred();
  const first = fire("preview-submit");
  requests[0].resolve({ ok: true, json() { reading.resolve(); return body.promise; } });
  await reading.promise;

  fire("preview-clear");
  assert.equal(get("preview-text").value, "");
  assert.equal(get("preview-submit").disabled, false);

  get("preview-text").value = "second sample";
  const second = fire("preview-submit");
  const data = { stats: {}, policy: {}, masked: "masked" };
  body.resolve(data);
  await first;
  assert.equal(comparisons.length, 0);
  assert.equal(get("preview-summary-bar").hidden, true);
  assert.equal(get("preview-submit").disabled, true);
  assert.equal(get("preview-status").getAttribute("aria-busy"), "true");

  requests[1].resolve(jsonResponse(data));
  await second;
  assert.deepEqual(comparisons.map(item => item.original), ["second sample"]);
  assert.equal(get("preview-submit").disabled, false);
});

for (const action of ["nav-overview", "logout"]) {
  test(`leaving a preview via ${action} ignores a late network error`, async () => {
    const { get, fire, requests } = setupRequests();
    get("preview-text").value = "sample";
    const preview = fire("preview-submit");
    fire(action);
    requests[0].reject(new Error("late error"));
    await preview;
    assert.equal(get("preview-status").textContent, "");
    assert.equal(get("preview-status").getAttribute("aria-busy"), undefined);
  });
}

test("late audit details preserve the current record and its review and delete targets", async () => {
  const { get, fire, requests, audit, comparisons } = setupRequests();
  const first = audit.loadAuditRequest("first");
  const second = audit.loadAuditRequest("second");
  assert.equal(get("audit-btn-delete").disabled, true);
  await fire("audit-review-form", "submit");
  assert.equal(requests.length, 2);
  requests[1].resolve(jsonResponse(auditRecord("second")));
  await second;
  requests[0].resolve(jsonResponse(auditRecord("first")));
  await first;

  assert.equal(get("audit-meta-id").textContent, "second");
  assert.deepEqual(comparisons.map(item => item.original), ["sample-second"]);
  const review = fire("audit-review-form", "submit");
  assert.equal(JSON.parse(requests[2].options.body).request_id, "second");
  fire("audit-btn-delete");
  assert.match(get("audit-delete-target-text").textContent, /second/);
  const deletion = fire("audit-delete-confirm-btn");
  assert.deepEqual(JSON.parse(requests[3].options.body).request_ids, ["second"]);

  const third = audit.loadAuditRequest("third");
  assert.equal(get("audit-delete-dialog").open, false);
  requests[4].resolve(jsonResponse(auditRecord("third")));
  await third;
  requests[2].reject(new Error("late review error"));
  requests[3].resolve(jsonResponse({}));
  await Promise.all([review, deletion]);
  assert.equal(get("audit-review-feedback").textContent, "");
  assert.equal(get("audit-meta-id").textContent, "third");
});

for (const action of ["nav-overview", "logout", "audit-lock-btn", "auto-lock"]) {
  test(`audit JSON finishing after ${action} cannot restore decrypted state`, async () => {
    const { get, fire, requests, audit, comparisons } = setupRequests();
    const body = deferred();
    const reading = deferred();
    const detail = audit.loadAuditRequest("sample");
    requests[0].resolve({ ok: true, json() { reading.resolve(); return body.promise; } });
    await reading.promise;
    const cleanup = action === "auto-lock" ? audit.autoLockStore() : fire(action);
    body.resolve(auditRecord("sample"));
    await detail;
    assert.equal(audit.hasDecryptedState(), false);
    assert.equal(get("audit-request-view").hidden, true);
    assert.equal(comparisons.length, 0);
    if (requests[1]) requests[1].resolve(jsonResponse({}));
    await cleanup;
  });
}

for (const [id, event] of [
  ["preview-text", "input"],
  ["preview-lang", "change"],
  ["preview-mode", "change"],
  ["tab-file", "click"],
  ["tab-direct", "click"],
]) {
  test(`changing ${id} discards a pending preview and allows a new submission`, async () => {
    const { get, fire, requests, comparisons } = setupRequests();
    get("preview-text").value = "old sample";
    const old = fire("preview-submit");
    fire(id, event);
    assert.equal(get("preview-submit").disabled, false);
    assert.equal(get("preview-status").getAttribute("aria-busy"), undefined);
    requests[0].resolve(jsonResponse({ stats: {}, policy: {}, masked: "old masked" }));
    await old;
    assert.equal(comparisons.length, 0);
    assert.notEqual(get("preview-status").textContent, "처리 중…");
    // A direct input can be submitted immediately after changing the inputs.
    get("pane-direct").hidden = false;
    get("preview-text").value = "new sample";
    const latest = fire("preview-submit");
    requests[1].resolve(jsonResponse({ stats: {}, policy: {}, masked: "new masked" }));
    await latest;
    assert.deepEqual(comparisons.map(item => item.original), ["new sample"]);
  });
}

test("pending deletes block duplicate confirmations only for the current record", async () => {
  const { get, fire, requests, audit } = setupRequests();
  const button = "audit-delete-confirm-btn";
  const first = audit.loadAuditRequest("first");
  requests[0].resolve(jsonResponse(auditRecord("first")));
  await first;
  fire("audit-btn-delete");
  const deletion = fire(button);
  fire(button);
  assert.equal(requests.length, 2);

  const second = audit.loadAuditRequest("second");
  requests[2].resolve(jsonResponse(auditRecord("second")));
  await second;
  fire("audit-btn-delete");
  const next = fire(button);
  assert.deepEqual(JSON.parse(requests[3].options.body).request_ids, ["second"]);
  requests[1].reject(new Error("stale"));
  await deletion;
  assert.equal(get(button).disabled, true);
  assert.equal(get("audit-delete-status").textContent.includes("stale"), false);
  requests[3].reject(new Error("retry"));
  await next;
  assert.equal(get(button).disabled, false);
  assert.equal(get("audit-delete-status").textContent, "retry");
});

test("review saves cannot overlap or release another record's save button", async () => {
  const { audit, requests, get, fire } = setupRequests();
  const select = async id => {
    const detail = audit.loadAuditRequest(id);
    requests.at(-1).resolve(jsonResponse(auditRecord(id)));
    await detail;
  };
  const submit = () => fire("audit-review-form", "submit");
  const button = get("audit-review-submit");
  await select("first");
  const first = submit();
  assert.equal(button.disabled, true);
  await submit();
  assert.equal(requests.length, 2);

  await select("second");
  assert.equal(button.disabled, false);
  const second = submit();
  requests[1].resolve(jsonResponse({}));
  await first;
  assert.equal(button.disabled, true);
  requests[3].reject(new Error("save failed"));
  await second;
  assert.equal(button.disabled, false);

  get("audit-review-memo").value = "retry";
  const retry = submit();
  requests[4].resolve(jsonResponse({}));
  await retry;
  assert.equal(button.disabled, false);
  assert.equal(get("audit-review-prev-memo").textContent, "retry");
});
