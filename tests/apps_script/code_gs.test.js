"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT = fs.readFileSync(path.join(__dirname, "..", "..", "google_apps_script", "Code.gs"), "utf8");
const SECRET = "a-long-enough-shared-secret";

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
  getRange(row, col, rows = 1, cols = 1) {
    if (row + rows - 1 > this.maxRows || col + cols - 1 > this.maxColumns) throw new Error("outside the dimensions of the sheet");
    return new FakeRange(this, row, col, rows, cols);
  }
  setFrozenRows(count) { this.frozen = count; }
  rowValues(row) {
    return Array.from({ length: 12 }, (_, i) => this.cell(row, i + 1).value).filter((v) => v !== "");
  }
}

function makeEnvironment({ secret = SECRET, leakFormulas = false } = {}) {
  const sheets = new Map();
  const spreadsheet = {
    getSheetByName: (name) => sheets.get(name) || null,
    insertSheet: (name) => { const sheet = new FakeSheet(name, leakFormulas); sheets.set(name, sheet); return sheet; },
  };
  const sandbox = {
    SpreadsheetApp: { getActiveSpreadsheet: () => spreadsheet },
    LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
    PropertiesService: { getScriptProperties: () => ({ getProperty: (key) => (key === "LOG_SECRET" ? secret : null) }) },
    ContentService: {
      MimeType: { JSON: "json" },
      createTextOutput: (content) => ({ content, setMimeType() { return this; } }),
    },
    module: { exports: {} },
  };
  vm.createContext(sandbox);
  vm.runInContext(SCRIPT, sandbox);
  const post = (body) => JSON.parse(sandbox.doPost({ postData: { contents: JSON.stringify(body) } }).content);
  return { sheets, post, sandbox };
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
  const reply = post(request([tab([["e1", "t", "a"]]), tab([["b1", "r", "z"]], "Leads Backup", ["Event ID", "At", "Src"])]));
  assert.deepEqual(reply.appended, { "Change Log": 1, "Leads Backup": 1 });
  assert.ok(sheets.has("Leads Backup"));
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
