/**
 * Append-only receiver for the Kozunap lead dashboard log.
 * It only ever adds rows: it never edits, reads back or deletes existing data.
 * The shared secret is stored in Script Properties (LOG_SECRET), not in this file.
 */
var RECENT_ID_WINDOW = 3000;
var MAX_ROWS_PER_REQUEST = 2000;
var MAX_TABS = 5;
var MAX_COLUMNS = 60;
var LOCK_WAIT_MS = 30000;
var TAB_NAME_PATTERN = /^[A-Za-z0-9 _-]{1,40}$/;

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
    var appended = {};
    request.tabs.forEach(function (tab) {
      appended[tab.name] = appendRows_(tab);
    });
    return reply_({ ok: true, appended: appended });
  } catch (error) {
    return reply_({ ok: false, error: String(error && error.message ? error.message : error) });
  } finally {
    if (locked) {
      lock.releaseLock();
    }
  }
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

function appendRows_(tab) {
  var spreadsheet = SpreadsheetApp.getActiveSpreadsheet();
  var sheet = spreadsheet.getSheetByName(tab.name) || spreadsheet.insertSheet(tab.name);
  if (sheet.getLastRow() === 0 && tab.headers.length) {
    writeHeaders_(sheet, tab.headers);
  }
  var fresh = dropKnownEvents_(sheet, tab.rows);
  if (!fresh.length) {
    return 0;
  }
  var width = Math.max.apply(null, fresh.map(function (row) { return row.length; }));
  var rows = fresh.map(function (row) { return padRow_(row, width); });
  makeRoom_(sheet, rows.length, width);
  var target = sheet.getRange(sheet.getLastRow() + 1, 1, rows.length, width);
  target.setNumberFormat('@');
  target.setValues(rows);
  neutraliseFormulas_(target, rows);
  return rows.length;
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

function makeRoom_(sheet, rowCount, width) {
  var missingRows = sheet.getLastRow() + rowCount - sheet.getMaxRows();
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

// Second line of defence: a lead name like =IMPORTXML(...) must never run.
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
  module.exports = { doGet: doGet, doPost: doPost };
}
