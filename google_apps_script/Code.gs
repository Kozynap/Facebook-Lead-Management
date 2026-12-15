/**
 * Kozunap lead dashboard: Leads tab, change log, nightly email.
 * "Change Log" rows are only ever appended.
 * "Leads" holds one row per client, updated in place.
 * Secrets and addresses live in Script Properties, not here.
 */
var LEADS_TAB = 'Leads';
var RECENT_ID_WINDOW = 3000;
var MAX_ROWS_PER_REQUEST = 2000;
var MAX_TABS = 5;
var MAX_COLUMNS = 60;
var LOCK_WAIT_MS = 30000;
var TAB_NAME_PATTERN = /^[A-Za-z0-9 _-]{1,40}$/;
var TIME_ZONE = 'Asia/Kolkata';
var NIGHTLY_JOBS = [
  { handler: 'refreshLeadsTab', hour: 1 },
  { handler: 'nightlyEmail', hour: 21 }
];
var SHRINK_ALARM_RATIO = 0.9;
var MAX_RECIPIENTS = 5;
var EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

function doGet() {
  return reply_({ ok: true, service: 'kozunap-log' });
}

function doPost(e) {
  var lock = LockService.getScriptLock();
  var locked = false;
  try {
    var request = parseRequest_(e);
    if (!secretMatches_(request.secret)) {
      return reply_({ ok: false, error: 'Unauthorized' });
    }
    validate_(request);
    lock.waitLock(LOCK_WAIT_MS);
    locked = true;
    var written = {};
    request.tabs.forEach(function (tab) {
      written[tab.name] = tab.name === LEADS_TAB ? upsertRows_(tab) : appendRows_(tab);
    });
    return reply_({ ok: true, appended: written });
  } catch (error) {
    return reply_({ ok: false, error: String(error && error.message ? error.message : error) });
  } finally {
    if (locked) {
      lock.releaseLock();
    }
  }
}

// Run once from the editor to schedule.
function installNightlyJobs() {
  var handlers = NIGHTLY_JOBS.map(function (job) { return job.handler; });
  ScriptApp.getProjectTriggers()
    .filter(function (trigger) { return handlers.indexOf(trigger.getHandlerFunction()) !== -1; })
    .forEach(function (trigger) { ScriptApp.deleteTrigger(trigger); });
  NIGHTLY_JOBS.forEach(function (job) {
    ScriptApp.newTrigger(job.handler)
      .timeBased()
      .atHour(job.hour)
      .nearMinute(0)
      .everyDays(1)
      .inTimezone(TIME_ZONE)
      .create();
  });
}

// A thrown error makes Google email the owner.
function refreshLeadsTab() {
  // Fetch before locking: the dashboard may call back.
  var snapshot = fetchSnapshot_();
  var lock = LockService.getScriptLock();
  lock.waitLock(LOCK_WAIT_MS);
  try {
    replaceRows_(openTab_(LEADS_TAB, snapshot.headers), snapshot);
  } finally {
    lock.releaseLock();
  }
}

function nightlyEmail() {
  var recipients = recipients_();
  var response = fetchFromDashboard_('/api/backup/excel');
  if (header_(response, 'content-type').indexOf('spreadsheetml') === -1) {
    throw new Error('Email failed: the dashboard did not send an Excel file');
  }
  var total = header_(response, 'x-lead-count');
  var changed = header_(response, 'x-status-changes-24h');
  var date = Utilities.formatDate(new Date(), TIME_ZONE, 'yyyy-MM-dd');
  MailApp.sendEmail({
    to: recipients,
    subject: 'Kozynap leads ' + date + ': ' + total + ' leads, ' + changed + ' status changes in 24 hours',
    body: 'The latest lead list is attached.\n\n' +
      'Total leads: ' + total + '\n' +
      'Leads whose status changed in the last 24 hours: ' + changed + '\n\n' +
      'If that is far more than a normal working day, check the Change Log tab straight away.',
    attachments: [response.getBlob().setName('kozynap-leads-' + date + '.xlsx')]
  });
}

function recipients_() {
  var addresses = String(PropertiesService.getScriptProperties().getProperty('BACKUP_EMAILS') || '')
    .split(',')
    .map(function (address) { return address.trim(); })
    .filter(String);
  var valid = addresses.every(function (address) { return EMAIL_PATTERN.test(address); });
  if (!addresses.length || addresses.length > MAX_RECIPIENTS || !valid) {
    throw new Error('Set the BACKUP_EMAILS script property: 1 to 5 addresses, separated by commas');
  }
  return addresses.join(',');
}

function header_(response, wanted) {
  var headers = response.getHeaders();
  var found = Object.keys(headers).filter(function (name) { return name.toLowerCase() === wanted; })[0];
  return found ? String(headers[found]) : 'unknown';
}

function fetchFromDashboard_(path) {
  var properties = PropertiesService.getScriptProperties();
  var dashboard = String(properties.getProperty('DASHBOARD_URL') || '').replace(/\/+$/, '');
  var secret = properties.getProperty('LOG_SECRET');
  if (!/^https:\/\/[A-Za-z0-9.-]+$/.test(dashboard)) {
    throw new Error('Set the DASHBOARD_URL script property to your https:// dashboard address');
  }
  if (!secret || secret.length < 16) {
    throw new Error('Set the LOG_SECRET script property');
  }
  var response = UrlFetchApp.fetch(dashboard + path, {
    headers: { 'X-Backup-Key': secret },
    muteHttpExceptions: true,
    followRedirects: false
  });
  if (response.getResponseCode() !== 200) {
    throw new Error('Nightly job failed: the dashboard answered HTTP ' + response.getResponseCode());
  }
  return response;
}

function fetchSnapshot_() {
  var snapshot = JSON.parse(fetchFromDashboard_('/api/backup/snapshot').getContentText());
  if (!snapshot || !Array.isArray(snapshot.headers) || !Array.isArray(snapshot.rows)) {
    throw new Error('Refresh failed: unexpected reply from the dashboard');
  }
  return snapshot;
}

function replaceRows_(sheet, snapshot) {
  var before = Math.max(0, sheet.getLastRow() - 1);
  if (snapshot.rows.length < before * SHRINK_ALARM_RATIO) {
    throw new Error('ALERT: the dashboard has ' + snapshot.rows.length + ' leads but the Leads tab has ' +
      before + '. The tab was not changed. If this drop is expected, delete the Leads tab and run refreshLeadsTab.');
  }
  var width = snapshot.headers.length;
  var rows = snapshot.rows.map(function (row) { return padRow_(row, width); });
  writeHeaders_(sheet, snapshot.headers);
  if (rows.length) {
    makeRoom_(sheet, rows.length + 1, width);
    writeAsText_(sheet.getRange(2, 1, rows.length, width), rows);
  }
  if (before > rows.length) {
    sheet.getRange(rows.length + 2, 1, before - rows.length, width).clearContent();
  }
}

function upsertRows_(tab) {
  var width = tab.headers.length;
  if (!width) {
    throw new Error('Leads rows need headers');
  }
  var sheet = openTab_(tab.name, tab.headers);
  var latest = latestById_(tab.rows, width);
  var rowNumbers = rowNumbersById_(sheet);
  var fresh = [];
  Object.keys(latest).forEach(function (id) {
    if (rowNumbers[id]) {
      writeAsText_(sheet.getRange(rowNumbers[id], 1, 1, width), [latest[id]]);
    } else {
      fresh.push(latest[id]);
    }
  });
  appendBlock_(sheet, fresh, width);
  return Object.keys(latest).length;
}

// Later rows for the same lead win.
function latestById_(rows, width) {
  var latest = Object.create(null);
  rows.forEach(function (row) {
    var id = String(row[0]);
    if (id) {
      latest[id] = padRow_(row.slice(0, width), width);
    }
  });
  return latest;
}

// Looked up every time, so sorting is safe.
function rowNumbersById_(sheet) {
  var numbers = Object.create(null);
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    sheet.getRange(2, 1, lastRow - 1, 1).getValues().forEach(function (cellRow, index) {
      numbers[String(cellRow[0])] = index + 2;
    });
  }
  return numbers;
}

function parseRequest_(e) {
  if (!e || !e.postData || !e.postData.contents) {
    throw new Error('Empty request');
  }
  var request = JSON.parse(e.postData.contents);
  if (!request || typeof request !== 'object') {
    throw new Error('Malformed request');
  }
  return request;
}

function secretMatches_(supplied) {
  var expected = PropertiesService.getScriptProperties().getProperty('LOG_SECRET');
  if (!expected || expected.length < 16 || typeof supplied !== 'string') {
    return false;
  }
  return constantTimeEquals_(expected, supplied);
}

function constantTimeEquals_(a, b) {
  var difference = a.length ^ b.length;
  for (var i = 0; i < Math.max(a.length, b.length); i++) {
    difference |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  }
  return difference === 0;
}

function validate_(request) {
  if (!Array.isArray(request.tabs) || request.tabs.length === 0 || request.tabs.length > MAX_TABS) {
    throw new Error('tabs must be a list of 1-' + MAX_TABS + ' items');
  }
  request.tabs.forEach(function (tab) {
    if (!tab || !TAB_NAME_PATTERN.test(String(tab.name))) {
      throw new Error('Invalid tab name');
    }
    if (!Array.isArray(tab.rows) || tab.rows.length > MAX_ROWS_PER_REQUEST) {
      throw new Error('Too many rows in one request');
    }
    var headers = Array.isArray(tab.headers) ? tab.headers : [];
    if (headers.length > MAX_COLUMNS) {
      throw new Error('Too many columns');
    }
    tab.headers = headers;
    tab.rows.forEach(function (row) {
      if (!Array.isArray(row) || row.length === 0 || row.length > MAX_COLUMNS) {
        throw new Error('Invalid row');
      }
    });
  });
}

function openTab_(name, headers) {
  var spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  var sheet = spreadsheet.getSheetByName(name) || spreadsheet.insertSheet(name);
  if (sheet.getLastRow() === 0 && headers.length) {
    writeHeaders_(sheet, headers);
  }
  return sheet;
}

function appendRows_(tab) {
  var sheet = openTab_(tab.name, tab.headers);
  var fresh = dropKnownEvents_(sheet, tab.rows);
  if (!fresh.length) {
    return 0;
  }
  var width = Math.max.apply(null, fresh.map(function (row) { return row.length; }));
  appendBlock_(sheet, fresh.map(function (row) { return padRow_(row, width); }), width);
  return fresh.length;
}

function appendBlock_(sheet, rows, width) {
  if (!rows.length) {
    return;
  }
  var start = sheet.getLastRow() + 1;
  makeRoom_(sheet, start + rows.length - 1, width);
  writeAsText_(sheet.getRange(start, 1, rows.length, width), rows);
}

function writeAsText_(target, rows) {
  target.setNumberFormat('@');
  target.setValues(rows);
  // Reading back is slow; do it rarely.
  if (rows.some(function (row) { return row.some(couldBeFormula_); })) {
    neutraliseFormulas_(target, rows);
  }
}

// Plain phone numbers like +9190... are harmless.
function couldBeFormula_(value) {
  return /^(=|[+\-](?![\d\s]*$))/.test(value);
}

function writeHeaders_(sheet, headers) {
  var range = sheet.getRange(1, 1, 1, headers.length);
  range.setNumberFormat('@');
  range.setValues([headers]);
  range.setFontWeight('bold');
  sheet.setFrozenRows(1);
}

function padRow_(row, width) {
  var padded = row.map(String);
  while (padded.length < width) {
    padded.push('');
  }
  return padded;
}

function makeRoom_(sheet, lastRowNeeded, width) {
  var missingRows = lastRowNeeded - sheet.getMaxRows();
  if (missingRows > 0) {
    sheet.insertRowsAfter(sheet.getMaxRows(), missingRows);
  }
  var missingColumns = width - sheet.getMaxColumns();
  if (missingColumns > 0) {
    sheet.insertColumnsAfter(sheet.getMaxColumns(), missingColumns);
  }
}

function dropKnownEvents_(sheet, rows) {
  var known = {};
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    var start = Math.max(2, lastRow - RECENT_ID_WINDOW + 1);
    sheet.getRange(start, 1, lastRow - start + 1, 1).getValues().forEach(function (cellRow) {
      known[String(cellRow[0])] = true;
    });
  }
  return rows.filter(function (row) {
    var eventId = String(row[0]);
    if (!eventId || known[eventId]) {
      return false;
    }
    known[eventId] = true;
    return true;
  });
}

// Lead text must never run as formula.
function neutraliseFormulas_(target, rows) {
  var formulas = target.getFormulas();
  for (var r = 0; r < formulas.length; r++) {
    for (var c = 0; c < formulas[r].length; c++) {
      if (formulas[r][c]) {
        var cell = target.getCell(r + 1, c + 1);
        cell.setNumberFormat('@');
        cell.setValue("'" + rows[r][c]);
      }
    }
  }
}

function reply_(payload) {
  return ContentService.createTextOutput(JSON.stringify(payload)).setMimeType(ContentService.MimeType.JSON);
}

if (typeof module !== 'undefined') {
  module.exports = {
    doGet: doGet,
    doPost: doPost,
    refreshLeadsTab: refreshLeadsTab,
    nightlyEmail: nightlyEmail,
    installNightlyJobs: installNightlyJobs
  };
}
