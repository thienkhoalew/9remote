import assert from 'node:assert/strict';
import { gnomeWayland as bridge, checkGnomeWayland, listGnomeMonitors } from '../features/remote/adapters/gnomeWayland.js';

const commands = [];
const send = bridge.send;
bridge.send = command => commands.push(command);
try {
  bridge.keyTap('a', ['control']);
  assert.deepEqual(commands, [
    { op: 'tap', key: 'a', modifiers: ['control'] },
  ]);
  commands.length = 0;
  bridge.keyTap('audiovolumedown');
  assert.deepEqual(commands, [
    { op: 'tap', key: 'audiovolumedown', modifiers: [] },
  ]);
  assert.throws(() => bridge.moveMouse(NaN, 1));
  assert.throws(() => bridge.scrollMouse(Infinity, 0));
  assert.throws(() => bridge.keyTap('a', ['invalid']));
  assert.throws(() => bridge.mouseToggle('down', 'invalid'));
  assert.throws(() => bridge.typeString('x'.repeat(10001)));
  commands.length = 0;
  bridge.mouseClick('left', true);
  assert.deepEqual(commands.map(c => c.down), [true, false, true, false]);
  commands.length = 0;
  bridge.release();
  assert.deepEqual(commands, []);
  await assert.rejects(() => bridge.selectMonitor('../bad'), /Invalid monitor connector/);
  await assert.rejects(() => bridge.selectMonitor('--flag'), /Invalid monitor connector/);
  await assert.rejects(() => bridge.selectMonitor('HDMI;rm'), /Invalid monitor connector/);
} finally { bridge.send = send; }

if (process.argv.includes('--live')) {
  checkGnomeWayland();
  const monitors = listGnomeMonitors();
  console.log(`Detected GNOME monitors (${monitors.length}): ${monitors.map(m => `${m.connector}:${m.width}x${m.height}`).join(', ')}`);
  try {
    for (let i = 0; i < 2; i++) {
      await bridge.start();
      const frame = bridge.capture();
      assert.equal(frame.buffer.length, frame.width * frame.height * 4);
      assert.equal(frame.format, 'rgba');
      assert(frame.width > 0 && frame.height > 0);
      if (i === 0 && monitors.length > 1) {
        for (const m of monitors) {
          await bridge.selectMonitor(m.connector);
          const switched = bridge.capture();
          assert.equal(switched.width, m.width);
          assert.equal(switched.height, m.height);
          assert.equal(switched.buffer.length, switched.width * switched.height * 4);
          console.log(`PASS: live GNOME monitor switch -> ${m.connector} (${switched.width}x${switched.height})`);
        }
      }
      if (process.argv.includes('--type-test')) {
        bridge.keyTap('a', ['control']);
        bridge.typeString('9remote Wayland tiếng Việt ✓');
        await new Promise(resolve => setTimeout(resolve, 500));
      }
      console.log(`PASS: live GNOME frame ${frame.width}x${frame.height}, restart ${i + 1}`);
      bridge.stop();
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  } finally { bridge.stop(); }
}
console.log('PASS: GNOME input mapping and invalid input checks');
