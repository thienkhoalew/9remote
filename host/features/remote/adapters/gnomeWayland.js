import { spawn, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

export const useGnomeWayland = process.platform === 'linux' &&
  Boolean(process.env.WAYLAND_DISPLAY) && /gnome/i.test(process.env.XDG_CURRENT_DESKTOP || '');

const helperPath = fileURLToPath(new URL('./gnome-wayland.py', import.meta.url));

const CONNECTOR_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MONITORS_CACHE_TTL_MS = 2000;
const MONITORS_FORCE_COOLDOWN_MS = 500;
let monitorsCache = { at: 0, list: [] };

export function checkGnomeWayland() {
  execFileSync('/usr/bin/python3', [helperPath, '--check'], { timeout: 10000, stdio: 'pipe' });
}

export function listGnomeMonitors({ force = false } = {}) {
  const now = Date.now();
  const minAge = force ? MONITORS_FORCE_COOLDOWN_MS : MONITORS_CACHE_TTL_MS;
  if (monitorsCache.at && now - monitorsCache.at < minAge) {
    return monitorsCache.list;
  }
  try {
    const out = execFileSync('/usr/bin/python3', [helperPath, '--monitors'], {
      timeout: 5000,
      maxBuffer: 256 * 1024,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    const parsed = JSON.parse(out);
    if (!Array.isArray(parsed)) return [];
    const validated = parsed.filter((m) =>
      m &&
      typeof m.connector === 'string' && CONNECTOR_RE.test(m.connector) &&
      typeof m.width === 'number' && Number.isFinite(m.width) && m.width > 0 && m.width <= 16384 &&
      typeof m.height === 'number' && Number.isFinite(m.height) && m.height > 0 && m.height <= 16384 &&
      typeof m.x === 'number' && Number.isFinite(m.x) &&
      typeof m.y === 'number' && Number.isFinite(m.y) &&
      typeof m.scale === 'number' && Number.isFinite(m.scale) && m.scale > 0
    );
    monitorsCache = { at: now, list: validated };
    return validated;
  } catch {
    return monitorsCache.list;
  }
}

let child = null;
let starting = null;
let latest = null;
let failure = null;
let lastError = '';
let activeConnector = '';
let activeSeq = 0;
let knownConnectors = new Set();
let pendingSwitch = null;
let switchQueue = Promise.resolve();

function rejectPendingSwitch(error) {
  if (!pendingSwitch) return;
  const sw = pendingSwitch;
  pendingSwitch = null;
  clearTimeout(sw.timer);
  sw.reject(error);
}

export const gnomeWayland = {
  usesStreamLocalCoords: true,
  getActiveConnector() {
    return activeConnector;
  },
  async start(initialConnector = null) {
    if (starting) {
      await starting;
      if (initialConnector && initialConnector !== activeConnector) {
        await this.selectMonitor(initialConnector);
      }
      return;
    }
    if (child && latest) {
      if (initialConnector && initialConnector !== activeConnector) {
        await this.selectMonitor(initialConnector);
      }
      return;
    }
    failure = null;
    latest = null;
    lastError = '';
    rejectPendingSwitch(new Error('GNOME capture restarted'));

    const monitors = listGnomeMonitors();
    knownConnectors = new Set(monitors.map(m => m.connector).filter(Boolean));
    if (initialConnector && knownConnectors.has(initialConnector)) {
      activeConnector = initialConnector;
    } else {
      const primary = monitors.find(m => m.primary) || monitors[0];
      activeConnector = primary?.connector || '';
    }
    activeSeq = 0;

    const args = activeConnector ? [helperPath, '--monitor', activeConnector] : [helperPath];
    const current = spawn('/usr/bin/python3', args,
      { stdio: ['pipe', 'pipe', 'pipe'] });
    child = current;
    let pending = null;
    starting = new Promise((resolve, reject) => {
      const fail = (error) => {
        if (child === current) {
          failure = error;
          latest = null;
          child = null;
          rejectPendingSwitch(error);
        }
        clearTimeout(timer);
        current.kill();
        reject(error);
      };
      const timer = setTimeout(() => fail(new Error(`GNOME capture timed out. ${lastError}`)), 15000);
      current.once('error', fail);
      current.stdin.on('error', fail);
      current.stderr.on('data', (data) => {
        lastError = (lastError + data.toString()).slice(-4000);
        console.error(`[GNOME Wayland] ${data.toString().trim()}`);
      });
      current.once('exit', (code, signal) => {
        clearTimeout(timer);
        if (child === current) fail(new Error(`GNOME bridge stopped (${code ?? signal}). ${lastError}`));
      });
      current.stdout.on('readable', () => {
        if (child !== current) { current.stdout.read(); return; }
        try {
          while (true) {
            if (!pending) {
              const header = current.stdout.read(16);
              if (!header) return;
              const seq = header.readUInt32BE(0);
              const width = header.readUInt32BE(4);
              const height = header.readUInt32BE(8);
              const length = header.readUInt32BE(12);
              if (!width || !height || width > 16384 || height > 16384 || length !== width * height * 4 || length > 128 * 1024 * 1024) {
                throw new Error('Invalid GNOME frame dimensions');
              }
              pending = { seq, width, height, length };
            }
            const buffer = current.stdout.read(pending.length);
            if (!buffer) return;
            const frameInfo = pending;
            pending = null;
            if (frameInfo.seq !== activeSeq) continue;
            latest = { buffer, width: frameInfo.width, height: frameInfo.height, channels: 4, format: 'rgba' };
            clearTimeout(timer);
            resolve();
            if (pendingSwitch && pendingSwitch.seq === frameInfo.seq) {
              const sw = pendingSwitch;
              pendingSwitch = null;
              clearTimeout(sw.timer);
              sw.resolve();
            }
          }
        } catch (error) { fail(error); }
      });
    });
    try { await starting; } finally { starting = null; }
  },
  async selectMonitor(connector) {
    if (typeof connector !== 'string' || !CONNECTOR_RE.test(connector)) {
      throw new Error('Invalid monitor connector');
    }
    const run = async () => {
      if (!child || failure) {
        await this.start(connector);
        return;
      }
      if (!knownConnectors.has(connector)) {
        this.stop();
        await this.start(connector);
        return;
      }
      if (activeConnector === connector && latest && !pendingSwitch) return;
      activeSeq = (activeSeq + 1) >>> 0;
      const seq = activeSeq;
      activeConnector = connector;
      rejectPendingSwitch(new Error('Superseded by newer monitor selection'));
      const switchPromise = new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          if (pendingSwitch && pendingSwitch.seq === seq) {
            pendingSwitch = null;
            reject(new Error(`GNOME monitor switch to ${connector} timed out`));
          }
        }, 8000);
        pendingSwitch = { seq, resolve, reject, timer };
      });
      this.send({ op: 'select_monitor', connector, seq });
      await switchPromise;
    };
    const next = switchQueue.then(run, run);
    switchQueue = next.catch(() => {});
    return next;
  },
  stop() {
    const old = child;
    child = null;
    latest = null;
    rejectPendingSwitch(new Error('GNOME capture stopped'));
    if (old) {
      old.stdin.end();
      old.stdout.destroy();
      old.kill('SIGTERM');
      const timer = setTimeout(() => old.kill('SIGKILL'), 2000);
      timer.unref();
      old.once('exit', () => clearTimeout(timer));
    }
  },
  capture() {
    if (failure) throw failure;
    if (!latest) throw new Error('GNOME capture is not ready');
    return latest;
  },
  send(command) {
    if (!child || failure) throw failure || new Error('GNOME input is not ready');
    const line = JSON.stringify(command) + '\n';
    if (Buffer.byteLength(line) > 65536 || child.stdin.writableLength > 1024 * 1024) {
      this.stop();
      throw new Error('GNOME input queue exceeded limit; session stopped to release held keys');
    }
    child.stdin.write(line);
  },
  getScreenSize() { const { width, height } = this.capture(); return { width, height }; },
  setMouseDelay() {},
  setKeyboardDelay() {},
  moveMouse(x, y) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error('Invalid pointer coordinates');
    this.send({ op: 'move', x, y });
  },
  dragMouse(x, y) { this.moveMouse(x, y); },
  mouseToggle(state, button = 'left') {
    if (!['left', 'right', 'middle'].includes(button) || !['up', 'down'].includes(state)) throw new Error('Invalid mouse button');
    this.send({ op: 'button', button, down: state === 'down' });
  },
  mouseClick(button = 'left', double = false) {
    for (let n = 0; n < (double ? 2 : 1); n++) { this.mouseToggle('down', button); this.mouseToggle('up', button); }
  },
  scrollMouse(x, y) {
    if (![x, y].every(v => Number.isFinite(v) && Math.abs(v) <= 10000)) throw new Error('Invalid scroll amount');
    this.send({ op: 'scroll', x, y });
  },
  keyToggle(key, state) {
    if (typeof key !== 'string' || key.length > 32 || !['up', 'down'].includes(state)) throw new Error('Invalid key');
    this.send({ op: 'key', key, down: state === 'down' });
  },
  keyTap(key, modifiers = []) {
    if (typeof key !== 'string' || !key.length || key.length > 32) throw new Error('Invalid key');
    if (typeof modifiers === 'string') modifiers = [modifiers];
    if (!Array.isArray(modifiers) || modifiers.length > 8 || !modifiers.every(k => ['control', 'shift', 'alt', 'command', 'super'].includes(k))) throw new Error('Invalid modifiers');
    this.send({ op: 'tap', key, modifiers });
  },
  release() {
    if (!child || failure) return;
    try { this.send({ op: 'release' }); } catch {}
  },
  typeString(text) {
    if (typeof text !== 'string' || text.length > 10000) throw new Error('Invalid text');
    this.send({ op: 'text', text });
  },
};

process.once('exit', () => child?.kill('SIGTERM'));
