/**
 * CRM Sheet, Log tab (t6-core #925): the Import and Refresh buttons. Bound to the sheet; pushed with clasp.
 * It holds no rules and writes no results: it gives each row a key, sends a signed request, and t6 fills the tab.
 *
 * Script Properties (Project Settings): WEBHOOK_URL, SUBMIT_SECRET.
 * Nothing here is a secret, a URL or a sheet id.
 */

var SHEET_NAME = 'Log';
var TYPED_COLUMNS = ['Date', 'Project', 'Kind', 'Note', 'Link', 'By', 'Remind on'];
var DONE_COLUMN = 'Done';
var RESULT_COLUMN = 'Result';
var ENTRY_COLUMN = 'Entry ID';
var REVISION_COLUMN = 'Revision';
var KEY_COLUMN = 'Row key';
var SPARE_ROWS = 500;  // t6 adds rows below the last one, and cannot grow the grid itself

function onOpen() {
  SpreadsheetApp.getUi().createMenu('CRM')
    .addItem('Import', 'importLog')
    .addItem('Refresh', 'refreshLog')
    .addToUi();
}

function importLog() { send_('import'); }

function refreshLog() { send_('refresh'); }

function property_(name) {
  var value = PropertiesService.getScriptProperties().getProperty(name);
  if (!value) throw new Error('Script Property ' + name + ' is not set');
  return value;
}

/** The header row, with the columns t6 needs added at the end and the three bookkeeping ones hidden. */
function header_(sheet) {
  var header = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0].map(String);
  TYPED_COLUMNS.concat([DONE_COLUMN]).forEach(function (name) {
    if (header.indexOf(name) < 0) throw new Error('The ' + SHEET_NAME + ' tab has no ' + name + ' column');
  });
  [RESULT_COLUMN, ENTRY_COLUMN, REVISION_COLUMN, KEY_COLUMN].forEach(function (name) {
    if (header.indexOf(name) >= 0) return;
    header.push(name);
    sheet.getRange(1, header.length).setValue(name).setFontWeight('bold');
    if (name !== RESULT_COLUMN) sheet.hideColumns(header.length);
  });
  return header;
}

/**
 * Give every filled row a key of its own. A row copied with its key is a new row, so it loses the copied entry.
 * A blank row loses its hidden cells, so a contact typed there later is a new entry.
 */
function assignKeys_(sheet, header) {
  var last = sheet.getLastRow();
  if (last < 2) return;
  var values = sheet.getRange(2, 1, last - 1, header.length).getValues();
  var seen = {};
  values.forEach(function (row, i) {
    var filled = TYPED_COLUMNS.some(function (name) { return String(row[header.indexOf(name)]).trim() !== ''; });
    if (!filled) {
      [RESULT_COLUMN, ENTRY_COLUMN, REVISION_COLUMN, KEY_COLUMN].forEach(function (name) {
        if (row[header.indexOf(name)] !== '') sheet.getRange(i + 2, header.indexOf(name) + 1).setValue('');
      });
      return;
    }
    var key = String(row[header.indexOf(KEY_COLUMN)]);
    if (key !== '' && !seen[key]) { seen[key] = true; return; }
    if (key !== '') {
      [ENTRY_COLUMN, REVISION_COLUMN, RESULT_COLUMN].forEach(function (name) { sheet.getRange(i + 2, header.indexOf(name) + 1).setValue(''); });
    }
    key = Utilities.getUuid();
    seen[key] = true;
    sheet.getRange(i + 2, header.indexOf(KEY_COLUMN) + 1).setValue(key);
  });
}

function prepare_(sheet) {
  var header = header_(sheet);
  var spare = sheet.getMaxRows() - sheet.getLastRow();
  if (spare < SPARE_ROWS) sheet.insertRowsAfter(sheet.getMaxRows(), SPARE_ROWS - spare);
  ['Date', 'Remind on'].forEach(function (name) {
    sheet.getRange(2, header.indexOf(name) + 1, sheet.getMaxRows() - 1, 1).setNumberFormat('yyyy-mm-dd');
  });
  assignKeys_(sheet, header);
  SpreadsheetApp.flush();  // t6 reads the tab, so the keys must be saved before the request
}

function send_(action) {
  var ui = SpreadsheetApp.getUi();
  var lock = LockService.getDocumentLock();
  lock.waitLock(30000);
  try {
    var email = Session.getActiveUser().getEmail();
    if (!email) { ui.alert('Google did not give the script your email, so nothing was sent.'); return; }
    var sheet = SpreadsheetApp.getActive().getSheetByName(SHEET_NAME);
    if (!sheet) { ui.alert('There is no ' + SHEET_NAME + ' tab.'); return; }
    prepare_(sheet);
    var body = JSON.stringify({ id: Utilities.getUuid(), email: email, action: action });
    var timestamp = String(Math.floor(Date.now() / 1000));
    var response = UrlFetchApp.fetch(property_('WEBHOOK_URL'), {
      method: 'post',
      contentType: 'application/json',
      payload: body,
      headers: { 'X-T6-Sheet-Timestamp': timestamp, 'X-T6-Sheet-Signature': sign_(property_('SUBMIT_SECRET'), timestamp, body) },
      muteHttpExceptions: true
    });
    if (response.getResponseCode() !== 200) {
      ui.alert('The request was refused (' + response.getResponseCode() + '). Nothing was changed in t6.');
      return;
    }
    SpreadsheetApp.getActive().toast('Sent. t6 fills this tab in a moment; see the Result column.');
  } finally {
    lock.releaseLock();
  }
}

/** Lower-case hex HMAC-SHA256 of `{timestamp}:{body}`, keyed with the secret; both are UTF-8, matching t6's sheet_signature(). */
function sign_(secret, timestamp, body) {
  var bytes = Utilities.computeHmacSha256Signature(timestamp + ':' + body, secret);
  return bytes.map(function (b) { return ('0' + ((b + 256) % 256).toString(16)).slice(-2); }).join('');
}
