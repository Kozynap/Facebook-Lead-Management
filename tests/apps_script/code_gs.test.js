"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT = fs.readFileSync(path.join(__dirname, "..", "..", "google_apps_script", "Code.gs"), "utf8");
const SECRET = "a-long-enough-shared-secret";
const DASHBOARD = "https://dashboard.example";
const EMAILS = "first@example.com, second@example.com";

class FakeRange {
  constructor(sheet, row, col, rows, cols) {
    Object.assign(this, { sheet, row, col, rows, cols });
  }
  each(fn) {
    for (let r = 0; r < this.rows; r++) for (let c = 0; c < this.cols; c++) fn(this.row + r, this.col + c, r, c);
  }
  setNumberFormat(format) {
    this.each((row, col) => { this.sheet.cell(row, col).format = format; });
    return this;
  }
  setValues(values) {
    this.each((row, col, r, c) => this.sheet.write(row, col, values[r][c]));
    return this;
  }
  setValue(value) {
    this.sheet.write(this.row, this.col, value);
    return this;
  }
  getValues() {
    const out = [];
    for (let r = 0; r < this.rows; r++) {
      out.push([]);
      for (let c = 0; c < this.cols; c++) out[r].push(this.sheet.cell(this.row + r, this.col + c).value);
    }
    return out;
  }
  getFormulas() {
    this.sheet.formulaReads = (this.sheet.formulaReads || 0) + 1;
    const out = [];
    for (let r = 0; r < this.rows; r++) {
      out.push([]);
      for (let c = 0; c < this.cols; c++) out[r].push(this.sheet.cell(this.row + r, this.col + c).formula);
    }
    return out;
  }
  getCell(r, c) {
    return new FakeRange(this.sheet, this.row + r - 1, this.col + c - 1, 1, 1);
  }
  clearContent() {
    this.each((row, col) => this.sheet.write(row, col, ""));
    return this;
  }
  setFontWeight() {
    this.sheet.boldRows.add(this.row);
    return this;
  }
}

class FakeSheet {
  constructor(name, leakFormulas) {
    Object.assign(this, { name, leakFormulas, grid: new Map(), maxRows: 1000, maxColumns: 26, boldRows: new Set(), frozen: 0 });
  }
  cell(row, col) {
    const key = `${row},${col}`;
    if (!this.grid.has(key)) this.grid.set(key, { value: "", formula: "", format: "" });
    return this.grid.get(key);
  }
  write(row, col, value) {
    const cell = this.cell(row, col);
    const looksLikeFormula = typeof value === "string" && value.startsWith("=");
    const isFormula = looksLikeFormula && (cell.format !== "@" || this.leakFormulas);
    cell.formula = isFormula ? value : "";
    cell.value = value;
  }
  getLastRow() {
    let last = 0;
    for (const [key, cell] of this.grid) if (cell.value !== "") last = Math.max(last, Number(key.split(",")[0]));
    return last;
  }
  getMaxRows() { return this.maxRows; }
  getMaxColumns() { return this.maxColumns; }
  insertRowsAfter(_, count) { this.maxRows += count; }
  insertColumnsAfter(_, count) { this.maxColumns += count; }
  deleteColumns(_, count) { this.maxColumns -= count; }
  getName() { return this.name; }
  setName(name) { this.name = name; }
  getRange(row, col, rows = 1, cols = 1) {
    if (row + rows - 1 > this.maxRows || col + cols - 1 > this.maxColumns) throw new Error("outside the dimensions of the sheet");
    return new FakeRange(this, row, col, rows, cols);
  }
  setFrozenRows(count) { this.frozen = count; }
  rowValues(row) {
    return Array.from({ length: 12 }, (_, i) => this.cell(row, i + 1).value).filter((v) => v !== "");
  }
}

class FakeBook {
  constructor() { this.list = []; }
  get(name) { return this.list.find((sheet) => sheet.name === name); }
  has(name) { return Boolean(this.get(name)); }
  get size() { return this.list.length; }
  names() { return this.list.map((sheet) => sheet.name).sort(); }
}

function makeEnvironment({ secret = SECRET, leakFormulas = false, dashboard = DASHBOARD, today = "2026-12-14", emails = EMAILS } = {}) {
  const sheets = new FakeBook();
  const state = { today, reply: { code: 200, body: "", headers: {} }, fetches: [], triggers: [], logs: [], mail: [] };
  const spreadsheet = {
    getSheetByName: (name) => sheets.get(name) || null,
    getSheets: () => [...sheets.list],
    insertSheet: (name) => {
      if (sheets.has(name)) throw new Error("A sheet with that name already exists");
      const sheet = new FakeSheet(name, leakFormulas);
      sheets.list.push(sheet);
      return sheet;
    },
    deleteSheet: (sheet) => { sheets.list.splice(sheets.list.indexOf(sheet), 1); },
  };
  const properties = { LOG_SECRET: secret, DASHBOARD_URL: dashboard, BACKUP_EMAILS: emails };
  const sandbox = {
    SpreadsheetApp: { getActiveSpreadsheet: () => spreadsheet },
    LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
    PropertiesService: { getScriptProperties: () => ({ getProperty: (key) => properties[key] ?? null }) },
    ContentService: {
      MimeType: { JSON: "json" },
      createTextOutput: (content) => ({ content, setMimeType() { return this; } }),
    },
    Utilities: { formatDate: () => state.today },
    UrlFetchApp: {
      fetch: (url, options) => {
        state.fetches.push({ url, options });
        const reply = state.reply;
        return {
          getResponseCode: () => reply.code,
          getContentText: () => reply.body,
          getHeaders: () => reply.headers,
          getBlob: () => ({ bytes: reply.body, setName(name) { this.name = name; return this; } }),
        };
      },
    },
    ScriptApp: {
      getProjectTriggers: () => [...state.triggers],
      deleteTrigger: (trigger) => { state.triggers.splice(state.triggers.indexOf(trigger), 1); },
      newTrigger: (handler) => {
        const trigger = { handler, getHandlerFunction: () => handler };
        const builder = {
          timeBased: () => builder,
          atHour: (hour) => { trigger.hour = hour; return builder; },
          nearMinute: (minute) => { trigger.minute = minute; return builder; },
          everyDays: (days) => { trigger.days = days; return builder; },
          inTimezone: (zone) => { trigger.zone = zone; return builder; },
          create: () => { state.triggers.push(trigger); return trigger; },
        };
        return builder;
      },
    },
    MailApp: { sendEmail: (message) => state.mail.push(message) },
    console: { log: (message) => state.logs.push(message) },
    module: { exports: {} },
  };
  vm.createContext(sandbox);
  vm.runInContext(SCRIPT, sandbox);
  const post = (body) => JSON.parse(sandbox.doPost({ postData: { contents: JSON.stringify(body) } }).content);
  const serve = (rows, headers = ["Lead ID", "Full name", "Status"]) => {
    state.reply = { code: 200, body: JSON.stringify({ headers, rows }) };
  };
  return { sheets, post, sandbox, state, serve };
}
const tab = (rows, name = "Change Log", headers = ["Event ID", "Time", "Action"]) => ({ name, headers, rows });
const request = (tabs, secret = SECRET) => ({ secret, tabs });

test("a wrong or missing secret writes nothing", () => {
  const { sheets, post } = makeEnvironment();
  assert.deepEqual(post(request([tab([["e1", "t", "a"]])], "not-the-secret")), { ok: false, error: "Unauthorized" });
  assert.equal(post({ tabs: [tab([["e1", "t", "a"]])] }).ok, false);
  assert.equal(sheets.size, 0);
});

test("script without a configured secret refuses everyone", () => {
  const { sheets, post } = makeEnvironment({ secret: null });
  assert.equal(post(request([tab([["e1", "t", "a"]])], "")).ok, false);
  assert.equal(sheets.size, 0);
});

test("creates the tab with a bold frozen header, then appends rows", () => {
  const { sheets, post } = makeEnvironment();
  const reply = post(request([tab([["e1", "t1", "upload"], ["e2", "t2", "lead_edit"]])]));
  assert.deepEqual(reply, { ok: true, appended: { "Change Log": 2 } });
  const sheet = sheets.get("Change Log");
  assert.deepEqual(sheet.rowValues(1), ["Event ID", "Time", "Action"]);
  assert.ok(sheet.boldRows.has(1));
  assert.equal(sheet.frozen, 1);
  assert.deepEqual(sheet.rowValues(2), ["e1", "t1", "upload"]);
  assert.deepEqual(sheet.rowValues(3), ["e2", "t2", "lead_edit"]);
});

test("sending the same events again adds nothing (safe retries)", () => {
  const { sheets, post } = makeEnvironment();
  const body = request([tab([["e1", "t", "a"], ["e2", "t", "b"]])]);
  post(body);
  assert.deepEqual(post(body), { ok: true, appended: { "Change Log": 0 } });
  assert.equal(sheets.get("Change Log").getLastRow(), 3);
});

test("duplicate event ids inside one request are written once", () => {
  const { sheets, post } = makeEnvironment();
  post(request([tab([["e1", "t", "a"], ["e1", "t", "a"]])]));
  assert.equal(sheets.get("Change Log").getLastRow(), 2);
});

test("existing rows are never changed or removed", () => {
  const { sheets, post } = makeEnvironment();
  post(request([tab([["e1", "old", "a"]])]));
  const before = sheets.get("Change Log").rowValues(2);
  post(request([tab([["e2", "new", "b"]])]));
  assert.deepEqual(sheets.get("Change Log").rowValues(2), before);
  assert.deepEqual(sheets.get("Change Log").rowValues(3), ["e2", "new", "b"]);
});

test("formula-looking text is stored as plain text", () => {
  const { sheets, post } = makeEnvironment();
  post(request([tab([["e1", '=HYPERLINK("http://evil.example","x")', "a"]])]));
  const sheet = sheets.get("Change Log");
  assert.equal(sheet.cell(2, 2).formula, "");
  assert.equal(sheet.cell(2, 2).value, '=HYPERLINK("http://evil.example","x")');
});

test("the safety net rewrites a formula even if Sheets would have evaluated it", () => {
  const { sheets, post } = makeEnvironment({ leakFormulas: true });
  post(request([tab([["e1", "=1+1", "a"]])]));
  const cell = sheets.get("Change Log").cell(2, 2);
  assert.equal(cell.formula, "");
  assert.equal(cell.value, "'=1+1");
});

test("several tabs in one request are each filled", () => {
  const { sheets, post } = makeEnvironment();
  const reply = post(request([tab([["e1", "t", "a"]]), tab([["b1", "r", "z"]], "Other Tab", ["Event ID", "At", "Src"])]));
  assert.deepEqual(reply.appended, { "Change Log": 1, "Other Tab": 1 });
  assert.ok(sheets.has("Other Tab"));
});

test("the sheet grid grows when it runs out of rows", () => {
  const { sheets, post } = makeEnvironment();
  post(request([tab([["e1", "t", "a"]])]));
  sheets.get("Change Log").maxRows = 2;
  const reply = post(request([tab([["e2", "t", "a"], ["e3", "t", "a"], ["e4", "t", "a"]])]));
  assert.equal(reply.ok, true);
  assert.equal(sheets.get("Change Log").getLastRow(), 5);
});

test("invalid requests are rejected without writing anything", () => {
  const { sheets, post } = makeEnvironment();
  const bad = [
    request([tab([["e1", "t", "a"]], "bad/name")]),
    request([]),
    request([tab(new Array(2001).fill(["e", "t", "a"]))]),
    request([tab([[]])]),
    request([tab([["e1"]], "Change Log", new Array(61).fill("h"))]),
  ];
  for (const body of bad) assert.equal(post(body).ok, false);
  assert.equal(sheets.size, 0);
});

test("garbage input returns an error instead of crashing", () => {
  const { sandbox } = makeEnvironment();
  const reply = JSON.parse(sandbox.doPost({ postData: { contents: "not json {" } }).content);
  assert.equal(reply.ok, false);
  assert.equal(JSON.parse(sandbox.doPost({}).content).ok, false);
});

test("opening the URL in a browser reveals no data", () => {
  const { sandbox } = makeEnvironment();
  assert.deepEqual(JSON.parse(sandbox.doGet().content), { ok: true, service: "kozunap-log" });
});

const HEADERS = ["Lead ID", "Full name", "Status"];
const lead = (number, status = "New") => [`l:${number}`, `Person ${number}`, status];
const leads = (count) => Array.from({ length: count }, (_, i) => lead(i + 1));
const leadsPost = (rows) => request([{ name: "Leads", headers: HEADERS, rows }]);
const rowsOf = (sheet) => Array.from({ length: sheet.getLastRow() - 1 }, (_, i) => sheet.rowValues(i + 2));

function refresh(env, rows) {
  env.serve(rows);
  env.sandbox.refreshLeadsTab();
}

test("New then Home Visit Done: one row changes, the change log keeps both", () => {
  const { sheets, post } = makeEnvironment();
  const event = (id, from, to) => [id, "t", `${from} to ${to}`];
  post(request([tab([event("e1", "", "New")]), { name: "Leads", headers: HEADERS, rows: [["l:1", "Ramesh", "New"]] }]));
  post(request([tab([event("e2", "New", "Home Visit Done")]),
    { name: "Leads", headers: HEADERS, rows: [["l:1", "Ramesh", "Home Visit Done"]] }]));
  assert.deepEqual(rowsOf(sheets.get("Leads")), [["l:1", "Ramesh", "Home Visit Done"]]);
  assert.deepEqual(rowsOf(sheets.get("Change Log")).map((row) => row[2]), [" to New", "New to Home Visit Done"]);
});

test("updating one client leaves the others alone and adds only new ones", () => {
  const { sheets, post } = makeEnvironment();
  post(leadsPost([lead(1), lead(2), lead(3)]));
  post(leadsPost([lead(2, "Cold"), lead(4)]));
  assert.deepEqual(rowsOf(sheets.get("Leads")), [lead(1), lead(2, "Cold"), lead(3), lead(4)]);
});

test("several changes to one client in one request keep the last", () => {
  const { sheets, post } = makeEnvironment();
  post(leadsPost([lead(1, "Warm"), lead(1, "Cold"), lead(1, "Bulk Order")]));
  assert.deepEqual(rowsOf(sheets.get("Leads")), [lead(1, "Bulk Order")]);
});

test("sending the same update twice changes nothing", () => {
  const { sheets, post } = makeEnvironment();
  post(leadsPost([lead(1), lead(2)]));
  post(leadsPost([lead(1), lead(2)]));
  assert.equal(sheets.get("Leads").getLastRow(), 3);
});

test("a client is found by ID even after the tab is re-sorted", () => {
  const { sheets, post } = makeEnvironment();
  post(leadsPost([lead(1), lead(2)]));
  const sheet = sheets.get("Leads");
  sheet.getRange(2, 1, 2, 3).setValues([lead(2), lead(1)]);
  post(leadsPost([lead(1, "Warm")]));
  assert.deepEqual(rowsOf(sheet), [lead(2), lead(1, "Warm")]);
});

test("an updated cell that looks like a formula stays plain text", () => {
  const { sheets, post } = makeEnvironment({ leakFormulas: true });
  post(leadsPost([lead(1)]));
  post(leadsPost([["l:1", "=1+1", "New"]]));
  const cell = sheets.get("Leads").cell(2, 2);
  assert.equal(cell.formula, "");
  assert.equal(cell.value, "'=1+1");
});

test("hundreds of updates with phone numbers need no slow read-backs", () => {
  const { sheets, post } = makeEnvironment();
  const withPhones = (status) => Array.from({ length: 300 }, (_, i) => [`l:${i}`, "+919000000000", status]);
  post(leadsPost(withPhones("New")));
  post(leadsPost(withPhones("Warm")));
  assert.equal(sheets.get("Leads").formulaReads, undefined);
  assert.equal(sheets.get("Leads").getLastRow(), 301);
});

test("text starting with + that is not a number is still checked", () => {
  const { sheets, post } = makeEnvironment({ leakFormulas: true });
  post(leadsPost([["l:1", "+HYPERLINK(1)", "New"]]));
  assert.equal(sheets.get("Leads").formulaReads, 1);
});

test("the nightly refresh fills the tab with every current lead", () => {
  const env = makeEnvironment();
  refresh(env, [lead(1, "Warm"), lead(2)]);
  refresh(env, [lead(1, "Cold"), lead(2), lead(3)]);
  assert.deepEqual(rowsOf(env.sheets.get("Leads")), [lead(1, "Cold"), lead(2), lead(3)]);
  assert.deepEqual(env.sheets.names(), ["Leads"]);
});

test("the refresh clears rows for leads that no longer exist", () => {
  const env = makeEnvironment();
  refresh(env, leads(20));
  refresh(env, leads(19));
  assert.equal(env.sheets.get("Leads").getLastRow(), 20);
});

test("a sudden drop in leads raises an alert and leaves the tab untouched", () => {
  const env = makeEnvironment();
  refresh(env, leads(100));
  assert.throws(() => refresh(env, leads(10)), /ALERT/);
  assert.equal(env.sheets.get("Leads").getLastRow(), 101);
});

test("the refresh sends the key in a header and never follows redirects", () => {
  const env = makeEnvironment({ dashboard: "https://dashboard.example/" });
  refresh(env, leads(1));
  const [{ url, options }] = env.state.fetches;
  assert.equal(url, "https://dashboard.example/api/backup/snapshot");
  assert.equal(options.headers["X-Backup-Key"], SECRET);
  assert.equal(options.followRedirects, false);
  assert.equal(url.includes(SECRET), false);
});

test("a refused or broken reply raises an error and writes nothing", () => {
  for (const reply of [{ code: 401, body: "{}" }, { code: 302, body: "" }, { code: 200, body: "<html>" }, { code: 200, body: "{}" }]) {
    const env = makeEnvironment();
    env.state.reply = reply;
    assert.throws(() => env.sandbox.refreshLeadsTab());
    assert.equal(env.sheets.size, 0);
  }
});

test("missing or unsafe settings stop before any request", () => {
  for (const options of [{ dashboard: null }, { dashboard: "http://dashboard.example" }, { dashboard: "https://a.example/path?x=1" }, { secret: null }]) {
    const env = makeEnvironment(options);
    assert.throws(() => env.sandbox.refreshLeadsTab(), /script property/);
    assert.equal(env.state.fetches.length, 0);
  }
});

test("installing twice leaves one 1 AM refresh and one 9 PM email, India time", () => {
  const env = makeEnvironment();
  env.sandbox.installNightlyJobs();
  env.sandbox.installNightlyJobs();
  const summary = env.state.triggers.map((t) => `${t.handler} ${t.hour}:${t.minute} every ${t.days} ${t.zone}`);
  assert.deepEqual(summary.sort(), [
    "nightlyEmail 21:0 every 1 Asia/Kolkata",
    "refreshLeadsTab 1:0 every 1 Asia/Kolkata",
  ]);
});
const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const excelReply = (headers = {}) => ({
  code: 200,
  body: "PK-excel-bytes",
  headers: { "Content-Type": XLSX, "X-Lead-Count": "20134", "X-Status-Changes-24h": "37", ...headers },
});

test("the 9 PM email sends today's Excel file to every configured address", () => {
  const env = makeEnvironment();
  env.state.reply = excelReply();
  env.sandbox.nightlyEmail();
  assert.equal(env.state.mail.length, 1);
  const [mail] = env.state.mail;
  assert.equal(mail.to, "first@example.com,second@example.com");
  assert.equal(mail.subject, "Kozynap leads 2026-12-14: 20134 leads, 37 status changes in 24 hours");
  assert.equal(mail.attachments[0].name, "kozynap-leads-2026-12-14.xlsx");
  assert.equal(mail.attachments[0].bytes, "PK-excel-bytes");
  assert.equal(env.state.fetches[0].url, "https://dashboard.example/api/backup/excel");
  assert.equal(env.state.fetches[0].options.headers["X-Backup-Key"], SECRET);
});

test("header names are matched whatever their letter case", () => {
  const env = makeEnvironment();
  env.state.reply = { code: 200, body: "x", headers: { "content-type": XLSX, "x-lead-count": "5", "x-status-changes-24h": "0" } };
  env.sandbox.nightlyEmail();
  assert.match(env.state.mail[0].subject, /5 leads, 0 status changes/);
});

test("no email goes out when the addresses are missing or wrong", () => {
  const tooMany = Array.from({ length: 6 }, (_, i) => `a${i}@example.com`).join(",");
  for (const emails of [null, "", "not-an-address", "a@example.com, broken", tooMany]) {
    const env = makeEnvironment({ emails });
    env.state.reply = excelReply();
    assert.throws(() => env.sandbox.nightlyEmail(), /BACKUP_EMAILS/);
    assert.equal(env.state.fetches.length + env.state.mail.length, 0);
  }
});

test("no email goes out when the dashboard does not return an Excel file", () => {
  for (const reply of [{ code: 401, body: "{}", headers: {} }, { code: 200, body: "<html>", headers: { "Content-Type": "text/html" } }]) {
    const env = makeEnvironment();
    env.state.reply = reply;
    assert.throws(() => env.sandbox.nightlyEmail());
    assert.equal(env.state.mail.length, 0);
  }
});