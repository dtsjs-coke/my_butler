// 백업 수신 스크립트(docs/backup/apps_script/Code.gs)를 가짜 Drive·Utilities 로 실행합니다. 네트워크 없음.
// 실행:  node scripts/test_backup_apps_script.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const crypto = require('crypto');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'docs', 'backup', 'apps_script', 'Code.gs'), 'utf8');
const TOKEN = 'test-token';
const DAY = 24 * 60 * 60 * 1000;
const FOLDER_MIME = 'application/vnd.google-apps.folder';

const results = [];
function check(name, ok, detail) {
  results.push(ok);
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}` + (ok || detail === undefined ? '' : `  -> ${JSON.stringify(detail)}`));
}

// 한국 시각 'yyyyMMdd_HHmmss'
function kst(ms) {
  const s = new Date(ms + 9 * 60 * 60 * 1000).toISOString();
  return s.slice(0, 10).replace(/-/g, '') + '_' + s.slice(11, 19).replace(/:/g, '');
}

function makeEnv() {
  const env = { now: Date.parse('2026-01-01T04:00:00+09:00'), files: [], seq: 0, updates: 0, shortSave: false, folderArgs: null };

  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [env.now])); }
  }

  const Drive = {
    Files: {
      list({ q }) {
        const parent = /'([^']+)' in parents/.exec(q);
        const found = env.files.filter((f) => (parent ? f.parent === parent[1] : f.mimeType === FOLDER_MIME) &&
          !(q.includes('trashed = false') && f.trashed));
        return { files: found.map((f) => ({ id: f.id, name: f.name })) };
      },
      create(resource, ...rest) {
        const file = {
          id: 'id' + (++env.seq), name: resource.name, mimeType: resource.mimeType,
          parent: resource.parents && resource.parents[0], trashed: false,
        };
        if (resource.mimeType === FOLDER_MIME) env.folderArgs = rest.length;
        env.files.push(file);
        const blob = rest[0];
        return { id: file.id, size: blob ? String(blob.bytes.length - (env.shortSave ? 1 : 0)) : undefined };
      },
      update(patch, id) {
        env.updates += 1;
        env.files.find((f) => f.id === id).trashed = patch.trashed;
      },
    },
  };
  const Utilities = {
    base64Decode: (text) => Array.from(Buffer.from(text, 'base64'), (b) => (b > 127 ? b - 256 : b)),
    computeDigest: (_, bytes) => Array.from(crypto.createHash('sha256').update(Buffer.from(bytes.map((b) => b & 0xff))).digest(),
      (b) => (b > 127 ? b - 256 : b)),
    DigestAlgorithm: { SHA_256: 'sha256' },
    newBlob: (bytes, type, name) => ({ bytes, type, name }),
    formatDate: (date, zone, format) => {
      if (zone !== 'Asia/Seoul' || format !== 'yyyyMMdd_HHmmss') throw new Error('unexpected format');
      return kst(date.getTime());
    },
  };
  const context = {
    Drive,
    Utilities,
    Date: FakeDate,
    console: { error: () => {} },
    PropertiesService: { getScriptProperties: () => ({ getProperty: () => TOKEN }) },
    LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
    ContentService: {
      MimeType: { JSON: 'json' },
      createTextOutput: (text) => ({ text, setMimeType() { return this; } }),
    },
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context);

  env.upload = (changes = {}) => {
    const data = Buffer.from('backup-' + (++env.seq));
    const body = Object.assign({
      token: TOKEN, data: data.toString('base64'), sha256: crypto.createHash('sha256').update(data).digest('hex'),
    }, changes);
    return JSON.parse(context.doPost({ postData: { contents: JSON.stringify(body) } }).text);
  };
  env.folderId = () => (env.files.find((f) => f.mimeType === FOLDER_MIME) || {}).id;
  env.add = (name) => env.files.push({ id: 'x' + (++env.seq), name, parent: env.folderId(), trashed: false });
  env.live = () => env.files.filter((f) => !f.trashed && f.mimeType !== FOLDER_MIME).map((f) => f.name).sort();
  env.at = (iso) => { env.now = Date.parse(iso); };
  return env;
}

// 1. 거부
{
  const env = makeEnv();
  check('토큰이 틀리면 거부', env.upload({ token: 'wrong' }).error === 'unauthorized' && env.files.length === 0);
  check('해시가 다르면 거부', env.upload({ sha256: '0'.repeat(64) }).error === 'hash_mismatch' && env.files.length === 0);
  check('빈 내용 거부', env.upload({ data: '', sha256: 'x' }).error === 'too_large' && env.files.length === 0);
  const big = Buffer.alloc(20 * 1024 * 1024 + 1);
  check('20MB 초과 거부', env.upload({ data: big.toString('base64') }).error === 'too_large' && env.files.length === 0);
}

// 2. 이름은 서버 시각, 폴더는 선택 인자 없이 생성
{
  const env = makeEnv();
  env.at('2026-03-05T23:30:00+09:00');
  const reply = env.upload({ name: 'butler_20990101_000000.bkp' });
  check('이름은 서버 시각(보낸 name 무시)', reply.ok === true && reply.name === 'butler_20260305_233000.bkp' &&
    env.live().join() === reply.name, reply);
  check('폴더 만들기에 선택 인자 없음', env.folderArgs === 0, env.folderArgs);
  check('같은 초의 두 번째는 duplicate_name', env.upload().error === 'duplicate_name');
}

// 3. 하루 10개
{
  const env = makeEnv();
  const replies = [];
  for (let i = 0; i < 11; i++) {
    env.now += 60 * 1000;
    replies.push(env.upload());
  }
  check('하루 10개까지, 11번째는 daily_limit', replies.slice(0, 10).every((r) => r.ok) && replies[10].error === 'daily_limit' &&
    env.live().length === 10);
  env.now += DAY;
  check('다음 날은 다시 가능', env.upload().ok === true);
}

// 4. 저장 실패 시 정리 안 함
{
  const env = makeEnv();
  env.upload();
  for (let i = 0; i < 60; i++) env.add(`butler_202401${String((i % 28) + 1).padStart(2, '0')}_0${String(i).padStart(5, '0')}.bkp`);
  env.now += 60 * 1000;
  env.shortSave = true;
  const reply = env.upload();
  check('저장 확인 실패 → save_failed, 정리 안 함', reply.error === 'save_failed' && env.updates === 0, reply);
}

// 5. 500일 연속
{
  const env = makeEnv();
  const start = env.now;
  for (let i = 0; i < 500; i++) {
    env.now = start + i * DAY;
    env.upload();
  }
  const live = env.live();
  const cutoff = 'butler_' + kst(env.now - 30 * DAY) + '.bkp';
  const recent = live.filter((n) => n >= cutoff);
  const older = live.filter((n) => n < cutoff);
  const olderIsMonthFirst = older.every((n) => n.slice(13, 15) === '01');
  check('500일 연속: 최근 30일 모두(31개) + 그 밖의 달 첫 백업', recent.length === 31 && olderIsMonthFirst &&
    older.length >= 10 && older.length <= 12, { recent: recent.length, older });
}

// 6. 하루 여러 개
{
  const env = makeEnv();
  const start = env.now;
  for (let day = 0; day < 40; day++) {
    for (let n = 0; n < 5; n++) {
      env.now = start + day * DAY + n * 60 * 1000;
      env.upload();
    }
  }
  const cutoff = 'butler_' + kst(env.now - 30 * DAY) + '.bkp';
  const all = env.files.filter((f) => f.mimeType !== FOLDER_MIME);
  check('하루 여러 개: 30일 안의 파일은 하나도 안 지움', all.filter((f) => f.name >= cutoff).every((f) => !f.trashed));
  const older = env.live().filter((n) => n < cutoff);
  check('하루 여러 개: 30일 밖은 달 첫 백업만', older.length === 1 && older[0] === 'butler_20260101_040000.bkp', older);
}

// 7. 한 달 넘게 쉰 뒤 재개
{
  const env = makeEnv();
  const start = env.now;
  for (let i = 0; i < 20; i++) {
    env.now = start + i * DAY;
    env.upload();
  }
  env.now = start + 100 * DAY;
  env.upload();
  check('쉰 뒤 첫 업로드: 최근 30개 안의 옛 파일은 남음', env.live().length === 21, env.live().length);
  for (let i = 1; i < 35; i++) {
    env.now = start + (100 + i) * DAY;
    env.upload();
  }
  const january = env.live().filter((n) => n.startsWith('butler_202601'));
  check('재개 후: 옛 달은 첫 백업만 남음', january.join() === 'butler_20260101_040000.bkp', january);
}

// 8. 미래 날짜·형식이 다른 파일
{
  const env = makeEnv();
  env.upload();
  const odd = ['memo.txt', 'butler_old.bkp'];
  const future = [];
  for (let i = 0; i < 40; i++) future.push(`butler_2099${String((i % 12) + 1).padStart(2, '0')}01_0000${String(i).padStart(2, '0')}.bkp`);
  odd.concat(future).forEach(env.add);
  env.at('2026-03-10T04:00:00+09:00');
  env.upload();
  const live = env.live();
  check('미래·형식 밖 파일은 지우지 않음', odd.concat(future).every((n) => live.includes(n)));
  check('미래 파일이 있어도 실제 백업은 남음(세지 않음)', live.includes('butler_20260101_040000.bkp') && env.updates === 0, env.updates);
}

const passed = results.filter(Boolean).length;
console.log(`\n 결과: ${passed}/${results.length} 통과`);
process.exit(passed === results.length ? 0 : 1);
