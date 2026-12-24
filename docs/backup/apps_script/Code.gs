// Butler 백업 수신 스크립트 (업로드 전용). 설정 방법: docs/backup_guide.md
// 권한은 drive.file(이 스크립트가 만든 파일만) 하나이고, 고급 Drive 서비스(v3)를 씁니다.
// 읽기·내려받기·삭제 기능은 밖에 제공하지 않습니다.

var FOLDER_NAME = 'Butler 백업';
var NAME_RE = /^butler_\d{8}_\d{6}\.bkp$/;
var MAX_BYTES = 20 * 1024 * 1024;
var KEEP_RECENT = 30;
var KEEP_MONTHS = 12;
var KEEP_DAYS = 30;
var DAILY_LIMIT = 10;
var TIME_ZONE = 'Asia/Seoul';

function doPost(e) {
  try {
    return reply_(handle_(e));
  } catch (err) {
    console.error(err && err.message);
    return reply_({ ok: false, error: 'server_error' });
  }
}

function reply_(body) {
  return ContentService.createTextOutput(JSON.stringify(body)).setMimeType(ContentService.MimeType.JSON);
}

function handle_(e) {
  if (!e || !e.postData || e.postData.contents.length > MAX_BYTES * 2) return { ok: false, error: 'bad_request' };
  var body;
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return { ok: false, error: 'bad_request' };
  }
  var token = PropertiesService.getScriptProperties().getProperty('BACKUP_TOKEN');
  if (!token || typeof body.token !== 'string' || body.token !== token) return { ok: false, error: 'unauthorized' };
  if (typeof body.data !== 'string' || typeof body.sha256 !== 'string') return { ok: false, error: 'bad_request' };

  var bytes = Utilities.base64Decode(body.data);
  if (bytes.length === 0 || bytes.length > MAX_BYTES) return { ok: false, error: 'too_large' };
  if (sha256Hex_(bytes) !== body.sha256) return { ok: false, error: 'hash_mismatch' };

  var lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    var folderId = folderId_();
    // 파일 이름의 시각은 스크립트가 정합니다.
    var stamp = stamp_(new Date());
    var name = 'butler_' + stamp + '.bkp';
    var today = 'butler_' + stamp.substring(0, 8) + '_';
    // 휴지통으로 옮긴 파일도 그날 업로드 수에 셉니다.
    var existing = listFiles_("'" + folderId + "' in parents");
    var todays = existing.filter(function (f) { return NAME_RE.test(f.name) && f.name.indexOf(today) === 0; });
    if (todays.length >= DAILY_LIMIT) return { ok: false, error: 'daily_limit' };
    if (todays.some(function (f) { return f.name === name; })) return { ok: false, error: 'duplicate_name' };

    var blob = Utilities.newBlob(bytes, 'application/octet-stream', name);
    var file = Drive.Files.create({ name: name, parents: [folderId] }, blob, { fields: 'id,size' });
    if (Number(file.size) !== bytes.length) return { ok: false, error: 'save_failed' };

    // 새 파일이 저장된 것을 확인한 뒤에만 정리합니다. 정리에 실패해도 업로드는 성공입니다.
    try {
      cleanup_(folderId);
    } catch (err) {
      console.error('cleanup failed: ' + (err && err.message));
    }
    return { ok: true, name: name, size: bytes.length, sha256: body.sha256 };
  } finally {
    lock.releaseLock();
  }
}

function sha256Hex_(bytes) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes).map(function (b) {
    return ('0' + (b & 0xff).toString(16)).slice(-2);
  }).join('');
}

function folderId_() {
  var query = "name = '" + FOLDER_NAME + "' and mimeType = 'application/vnd.google-apps.folder' and trashed = false";
  var found = Drive.Files.list({ q: query, fields: 'files(id)' }).files;
  if (found.length > 0) return found[0].id;
  return Drive.Files.create({ name: FOLDER_NAME, mimeType: 'application/vnd.google-apps.folder' }).id;
}

function stamp_(date) {
  return Utilities.formatDate(date, TIME_ZONE, 'yyyyMMdd_HHmmss');
}

function listFiles_(query) {
  var files = [];
  var pageToken = null;
  do {
    var page = Drive.Files.list({ q: query, fields: 'nextPageToken,files(id,name)', pageSize: 1000, pageToken: pageToken });
    files = files.concat(page.files);
    pageToken = page.nextPageToken;
  } while (pageToken);
  return files;
}

// 최근 30일 파일은 모두 남깁니다. 그보다 오래된 것은 최근 30개이거나 달마다 첫 백업(최근 12개월)이면 남기고,
// 나머지만 휴지통으로 옮깁니다(영구 삭제 아님). 이름 형식이 다르거나 날짜가 미래인 파일은 건드리지 않습니다.
function cleanup_(folderId) {
  var now = new Date();
  var latest = 'butler_' + stamp_(now) + '.bkp';
  var cutoff = 'butler_' + stamp_(new Date(now.getTime() - KEEP_DAYS * 24 * 60 * 60 * 1000)) + '.bkp';
  var files = listFiles_("'" + folderId + "' in parents and trashed = false").filter(function (f) {
    return NAME_RE.test(f.name) && f.name <= latest;
  });
  files.sort(function (a, b) { return a.name < b.name ? -1 : 1; }); // 오래된 것부터

  var monthFirst = {};
  files.forEach(function (f) {
    var month = f.name.substring(7, 13);
    if (!monthFirst[month]) monthFirst[month] = f.id;
  });
  var keep = {};
  Object.keys(monthFirst).sort().slice(-KEEP_MONTHS).forEach(function (m) { keep[monthFirst[m]] = true; });
  files.slice(-KEEP_RECENT).forEach(function (f) { keep[f.id] = true; });

  files.forEach(function (f) {
    if (f.name < cutoff && !keep[f.id]) Drive.Files.update({ trashed: true }, f.id);
  });
}
