/*
 * SPELLCODE — 1:1 결투 서버 (Render 웹 서비스용)
 *
 *  - public/index.html(게임)을 그대로 내려 주고, 같은 주소의 WebSocket 으로 결투를 중계합니다.
 *  - 같은 '결투 코드'를 입력한 두 사람을 한 방에 넣고, 3판 2선승제 라운드 진행(시작·종료·점수)을 서버가 판정합니다.
 *  - 전투 판정은 각 클라이언트가 같은 전투 코어(SIMCORE)로 처리하고, 서버는 메시지를 상대에게 전달만 합니다.
 *    (위치·체력은 본인 기준, 마법 간파는 시전자 기준, 피해는 맞는 사람 기준)
 */
const http = require('http');
const fs = require('fs');
const path = require('path');
const { WebSocketServer } = require('ws');

const PORT = process.env.PORT || 3000;
const PUBLIC_DIR = path.join(__dirname, 'public');
const WINS_NEEDED = 2;          // 3판 2선승
const COUNTDOWN_MS = 3000;      // 라운드 시작 전 카운트다운
const BETWEEN_ROUNDS_MS = 2500; // 라운드 종료 후 다음 라운드까지
const MAX_MSG_BYTES = 16 * 1024;
const RELAY_TYPES = new Set(['st', 'cast', 'dmg', 'fx', 'act']);

const MIME = { '.webmanifest': 'application/manifest+json; charset=utf-8', '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif', '.ico': 'image/x-icon', '.mp3': 'audio/mpeg', '.json': 'application/json' };

const server = http.createServer((req, res) => {
  const url = decodeURIComponent((req.url || '/').split('?')[0]);
  if (url === '/healthz') { res.writeHead(200, { 'Content-Type': 'text/plain' }); return res.end('ok'); }
  const rel = url === '/' ? 'index.html' : url.replace(/^\/+/, '');
  const file = path.normalize(path.join(PUBLIC_DIR, rel));
  if (!file.startsWith(PUBLIC_DIR)) { res.writeHead(403); return res.end(); }
  fs.stat(file, (err, st) => {
    if (err || !st.isFile()) { res.writeHead(404, { 'Content-Type': 'text/plain' }); return res.end('not found'); }
    // assets/ 아래 파일명은 내용 해시라서 내용이 바뀌면 이름도 바뀜 → 오래 캐시해도 안전
    const cache = rel.startsWith('assets/') ? 'public, max-age=31536000, immutable' : 'no-cache';
    // ETag: 파일 크기+수정 시각. 바뀌지 않았으면 본문 없이 304 → index.html(1.6MB)을 다시 받지 않음
    const etag = `W/"${st.size.toString(16)}-${Math.floor(st.mtimeMs).toString(16)}"`;
    const headers = { 'Cache-Control': cache, ETag: etag };
    const inm = String(req.headers['if-none-match'] || '').split(',').map(s => s.trim());
    if (inm.includes(etag) || inm.includes('*')) { res.writeHead(304, headers); return res.end(); }
    fs.readFile(file, (err2, data) => {
      if (err2) { res.writeHead(404, { 'Content-Type': 'text/plain' }); return res.end('not found'); }
      res.writeHead(200, { ...headers, 'Content-Type': MIME[path.extname(file)] || 'application/octet-stream' });
      res.end(data);
    });
  });
});

const wss = new WebSocketServer({ server, maxPayload: MAX_MSG_BYTES });
/** code → room { code, players: [ws|null, ws|null], score: [0,0], round, active, timers: [] } */
const rooms = new Map();

const send = (ws, msg) => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg)); };
const both = (room, msg) => room.players.forEach(p => send(p, msg));

function clearTimers(room) { room.timers.forEach(clearTimeout); room.timers = []; }
function later(room, ms, fn) { room.timers.push(setTimeout(fn, ms)); }

function startRound(room) {
  room.round += 1;
  room.active = false;
  both(room, { t: 'round', n: room.round, score: room.score, delay: COUNTDOWN_MS });
  later(room, COUNTDOWN_MS, () => { room.active = true; });
}

function endRound(room, loserSide) {
  if (!room.active) return;
  room.active = false;
  const winner = 1 - loserSide;
  room.score[winner] += 1;
  both(room, { t: 'roundEnd', n: room.round, winner, score: room.score });
  if (room.score[winner] >= WINS_NEEDED) {
    later(room, 1500, () => { both(room, { t: 'matchEnd', winner, score: room.score }); closeRoom(room); });
  } else {
    later(room, BETWEEN_ROUNDS_MS, () => startRound(room));
  }
}

function closeRoom(room) {
  clearTimers(room);
  room.players.forEach(p => { if (p) { p.room = null; } });
  rooms.delete(room.code);
}

function join(ws, rawCode) {
  const code = String(rawCode ?? '').trim().slice(0, 24);
  if (!code) return send(ws, { t: 'error', msg: '결투 코드를 입력하세요.' });
  if (ws.room) leave(ws);
  let room = rooms.get(code);
  if (!room) { room = { code, players: [null, null], score: [0, 0], round: 0, active: false, timers: [] }; rooms.set(code, room); }
  const side = room.players.indexOf(null);
  if (side < 0 || room.round > 0) return send(ws, { t: 'full', msg: '이미 결투가 진행 중인 코드입니다. 다른 코드를 입력하세요.' });
  room.players[side] = ws; ws.room = room; ws.side = side;
  if (room.players.every(Boolean)) {
    room.players.forEach((p, i) => send(p, { t: 'match', side: i, code }));
    later(room, 600, () => startRound(room));
  } else {
    send(ws, { t: 'waiting', code });
  }
}

function leave(ws) {
  const room = ws.room;
  if (!room) return;
  ws.room = null;
  const other = room.players[1 - ws.side];
  room.players[ws.side] = null;
  if (room.round > 0 || other) send(other, { t: 'left' });
  if (other) other.room = null;
  closeRoom(room);
}

wss.on('connection', ws => {
  ws.isAlive = true;
  ws.room = null;
  ws.on('pong', () => { ws.isAlive = true; });
  ws.on('message', data => {
    let msg;
    try { msg = JSON.parse(data); } catch { return; }
    if (!msg || typeof msg.t !== 'string') return;
    if (msg.t === 'join') return join(ws, msg.code);
    if (msg.t === 'leave') return leave(ws);
    const room = ws.room;
    if (!room || room.round === 0) return;
    if (msg.t === 'down') { if (msg.n === room.round) endRound(room, ws.side); return; }
    if (RELAY_TYPES.has(msg.t)) send(room.players[1 - ws.side], msg);
  });
  ws.on('close', () => leave(ws));
  ws.on('error', () => {});
});

// 끊긴 연결 정리 + 프록시가 유휴 연결을 끊지 않도록 주기적 ping
setInterval(() => {
  for (const ws of wss.clients) {
    if (!ws.isAlive) { ws.terminate(); continue; }
    ws.isAlive = false;
    try { ws.ping(); } catch {}
  }
}, 25000);

server.listen(PORT, () => console.log(`SPELLCODE server on :${PORT}`));
