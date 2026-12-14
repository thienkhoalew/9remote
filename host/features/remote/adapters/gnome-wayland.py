#!/usr/bin/python3
"""Private stdio bridge to Mutter; no listening socket or root input access."""
import json
import math
import os
import re
import signal
import struct
import sys
import threading
import time

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gio, GLib, GLibUnix, Gst

RD = 'org.gnome.Mutter.RemoteDesktop'
SC = 'org.gnome.Mutter.ScreenCast'
DC = 'org.gnome.Mutter.DisplayConfig'
CONNECTOR_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
PIPELINE_DESC = (
    'pipewiresrc name=src do-timestamp=true ! videoconvert ! '
    'video/x-raw,format=RGBA ! appsink name=frames emit-signals=true '
    'max-buffers=1 drop=true sync=false async=false'
)
KEYS = {'enter': 0xff0d, 'tab': 0xff09, 'escape': 0xff1b, 'backspace': 0xff08,
        'delete': 0xffff, 'insert': 0xff63, 'home': 0xff50, 'end': 0xff57,
        'pageup': 0xff55, 'pagedown': 0xff56, 'up': 0xff52, 'down': 0xff54,
        'left': 0xff51, 'right': 0xff53, 'space': 0x20,
        'control': 0xffe3, 'ctrl': 0xffe3, 'shift': 0xffe1, 'alt': 0xffe9,
        'altgraph': 0xfe03, 'command': 0xffeb, 'super': 0xffeb, 'meta': 0xffeb, 'os': 0xffeb,
        'capslock': 0xffe5, 'numlock': 0xff7f, 'scrolllock': 0xff14,
        'printscreen': 0xff61, 'pause': 0xff13, 'break': 0xff13,
        'menu': 0xff67, 'contextmenu': 0xff67, 'clear': 0xff0b, 'help': 0xff6a,
        'return': 0xff0d, 'esc': 0xff1b, 'del': 0xffff, 'ins': 0xff63,
        'pgup': 0xff55, 'pgdn': 0xff56, 'arrowup': 0xff52, 'arrowdown': 0xff54,
        'arrowleft': 0xff51, 'arrowright': 0xff53,
        'audiovolumedown': 0x1008ff11, 'audiovolumemute': 0x1008ff12, 'audiovolumeup': 0x1008ff13,
        'mediaplaypause': 0x1008ff14, 'mediastop': 0x1008ff15,
        'mediatrackprevious': 0x1008ff16, 'mediatracknext': 0x1008ff17,
        'audio_vol_down': 0x1008ff11, 'audio_mute': 0x1008ff12, 'audio_vol_up': 0x1008ff13,
        'audio_play': 0x1008ff14, 'audio_stop': 0x1008ff15,
        'audio_prev': 0x1008ff16, 'audio_next': 0x1008ff17}
KEYS.update({f'f{i}': 0xffbd + i for i in range(1, 25)})
IGNORED_KEYS = {
    'unidentified', 'process', 'dead', 'compose', 'fn', 'fnlock', 'hyper',
    'symbol', 'symbollock', 'modechange', 'convert', 'nonconvert',
    'kanamode', 'hangulmode', 'hanjamode', 'henkan', 'muhenkan',
    'alphanumeric', 'hiragana', 'katakana', 'wakeup', 'eject', 'power',
    'sleep', 'brightnessdown', 'brightnessup',
}
MODIFIER_KEYS = {'control', 'shift', 'alt', 'command', 'super'}
BUTTONS = {'left': 272, 'right': 273, 'middle': 274}


def keysym(key):
    if not isinstance(key, str):
        raise ValueError(f'Invalid key: {key}')
    if key in KEYS:
        return KEYS[key]
    if len(key) == 1:
        code = ord(key)
        return code if code <= 0xff else 0x1000000 | code
    lower = key.lower()
    if lower in KEYS:
        return KEYS[lower]
    return None


def list_monitors(bus):
    try:
        res = bus.call_sync(
            DC, '/org/gnome/Mutter/DisplayConfig', DC, 'GetCurrentState',
            None, None, Gio.DBusCallFlags.NONE, 5000, None).unpack()
        _, phys_monitors, logical_monitors, _ = res
        phys_map = {}
        for spec, modes, mprops in phys_monitors:
            cur = next((md for md in modes if md[6].get('is-current')), None)
            if cur is None:
                cur = next((md for md in modes if md[6].get('is-preferred')), None)
            if cur is None and modes:
                cur = modes[0]
            if not cur:
                continue
            phys_map[tuple(spec)] = (int(cur[1]), int(cur[2]), mprops.get('display-name') or '')
        out = []
        for x, y, scale, transform, is_primary, monitor_specs, _ in logical_monitors:
            if not monitor_specs:
                continue
            spec = tuple(monitor_specs[0])
            info = phys_map.get(spec)
            if not info:
                continue
            w, h, display_name = info
            if transform in (1, 3, 5, 7):
                w, h = h, w
            connector = spec[0]
            if not isinstance(connector, str) or not CONNECTOR_RE.fullmatch(connector):
                continue
            label = f'{connector} ({display_name})' if display_name and display_name != connector else connector
            out.append({
                'connector': connector,
                'name': label,
                'width': w,
                'height': h,
                'x': int(x),
                'y': int(y),
                'scale': float(scale),
                'primary': bool(is_primary),
            })
        out.sort(key=lambda m: (m['x'], m['y'], m['connector']))
        return out
    except Exception:
        return []


class Bridge:
    def __init__(self, initial_connector=None):
        Gst.init(None)
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.loop = GLib.MainLoop()
        self.pipeline = None
        self.rd = None
        self.stream = None
        self.started = False
        self.held_keys = set()
        self.held_buttons = set()
        self.width = self.height = 0
        self.last_frame = 0
        self.frame_lock = threading.Lock()
        self.active_seq = 0
        self.streams = {}
        self.stream_to_connector = {}
        self.active_connector = initial_connector
        self.input_buffer = b''
        self.commands = []
        self.pasting = False
        self.paste_sent = False
        self.paste_timer = None
        self.warned_keys = set()
        self.clipboard_text = b''

    def call(self, service, path, interface, method, signature=None, args=()):
        value = GLib.Variant(signature, args) if signature else None
        return self.bus.call_sync(service, path, interface, method, value,
                                  None, Gio.DBusCallFlags.NONE, 5000, None).unpack()

    def remote(self, method, signature=None, args=()):
        return self.call(RD, self.rd, RD + '.Session', method, signature, args)

    def remote_async(self, method, signature=None, args=()):
        value = GLib.Variant(signature, args) if signature else None
        self.bus.call(RD, self.rd, RD + '.Session', method, value,
                      None, Gio.DBusCallFlags.NO_AUTO_START, 5000, None, None)

    def start(self):
        self.rd = self.call(RD, '/org/gnome/Mutter/RemoteDesktop', RD, 'CreateSession')[0]
        session_id = self.call(RD, self.rd, 'org.freedesktop.DBus.Properties',
                               'Get', '(ss)', (RD + '.Session', 'SessionId'))[0]
        sc = self.call(SC, '/org/gnome/Mutter/ScreenCast', SC, 'CreateSession',
                       '(a{sv})', ({'remote-desktop-session-id': GLib.Variant('s', session_id)},))[0]
        monitors = list_monitors(self.bus)
        if monitors:
            if not any(m['connector'] == self.active_connector for m in monitors):
                primary = next((m for m in monitors if m['primary']), monitors[0])
                self.active_connector = primary['connector']
            for m in monitors:
                conn = m['connector']
                sp = self.call(SC, sc, SC + '.Session', 'RecordMonitor', '(sa{sv})',
                               (conn, {'cursor-mode': GLib.Variant('u', 0)}))[0]
                self.streams[conn] = {
                    'stream_path': sp,
                    'node': None,
                    'width': m['width'],
                    'height': m['height'],
                }
                self.stream_to_connector[sp] = conn
                self.bus.signal_subscribe(SC, SC + '.Stream', 'PipeWireStreamAdded', sp,
                                          None, Gio.DBusSignalFlags.NONE, self.pipewire_ready)
            active_info = self.streams[self.active_connector]
            self.stream = active_info['stream_path']
            self.width, self.height = active_info['width'], active_info['height']
        else:
            self.active_connector = ''
            sp = self.call(SC, sc, SC + '.Session', 'RecordMonitor', '(sa{sv})',
                           ('', {'cursor-mode': GLib.Variant('u', 0)}))[0]
            self.streams[''] = {'stream_path': sp, 'node': None, 'width': 0, 'height': 0}
            self.stream_to_connector[sp] = ''
            self.stream = sp
            self.bus.signal_subscribe(SC, SC + '.Stream', 'PipeWireStreamAdded', sp,
                                      None, Gio.DBusSignalFlags.NONE, self.pipewire_ready)
        self.bus.signal_subscribe(RD, RD + '.Session', 'Closed', self.rd,
                                  None, Gio.DBusSignalFlags.NONE, lambda *args: self.loop.quit())
        self.remote('Start')
        self.started = True
        self.remote('EnableClipboard', '(a{sv})', ({},))
        self.bus.signal_subscribe(RD, RD + '.Session', 'SelectionTransfer', self.rd,
                                  None, Gio.DBusSignalFlags.NONE, self.clipboard_transfer)
        GLib.io_add_watch(sys.stdin.fileno(), GLib.IO_IN | GLib.IO_HUP, self.input_ready)
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.stop_loop)
        GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.stop_loop)
        self.loop.run()

    def stop_loop(self):
        self.loop.quit()
        return False

    def start_pipeline(self, connector, pipe_seq):
        info = self.streams.get(connector)
        if not info or info['node'] is None:
            return
        node = info['node']
        if not isinstance(node, int) or isinstance(node, bool) or node < 0:
            raise ValueError(f'Invalid PipeWire node id: {node}')
        if self.pipeline:
            old = self.pipeline
            self.pipeline = None
            old.set_state(Gst.State.NULL)
        pipe = Gst.parse_launch(PIPELINE_DESC)
        pipe.get_by_name('src').set_property('path', str(node))
        self.pipeline = pipe
        pipe.get_by_name('frames').connect('new-sample', lambda sink, s=pipe_seq: self.frame(sink, s))
        bus = pipe.get_bus()
        bus.add_signal_watch()
        bus.connect('message::error', lambda b, m, p=pipe: self.pipeline_error(b, m, p))
        pipe.set_state(Gst.State.PLAYING)

    def pipewire_ready(self, connection, sender, path, interface, signal_name, parameters):
        node = parameters.unpack()[0]
        conn = self.stream_to_connector.get(path)
        if conn is None:
            return
        self.streams[conn]['node'] = node
        if conn == self.active_connector and self.pipeline is None:
            self.start_pipeline(conn, self.active_seq)

    def pipeline_error(self, bus, message, pipe=None):
        if pipe is not None and pipe is not self.pipeline:
            return
        error, debug = message.parse_error()
        print(f'PipeWire: {error}', file=sys.stderr, flush=True)
        self.loop.quit()

    def frame(self, sink, pipe_seq=0):
        sample = sink.emit('pull-sample')
        if sample is None:
            return Gst.FlowReturn.OK
        now = time.monotonic()
        with self.frame_lock:
            if pipe_seq != self.active_seq:
                return Gst.FlowReturn.OK
            if self.last_frame > 0 and now - self.last_frame < 1 / 15:
                return Gst.FlowReturn.OK
            caps = sample.get_caps().get_structure(0)
            width, height = caps.get_value('width'), caps.get_value('height')
            buffer = sample.get_buffer()
            data = buffer.extract_dup(0, buffer.get_size())
            if len(data) != width * height * 4:
                print('Unexpected RGBA stride', file=sys.stderr, flush=True)
                self.loop.quit()
                return Gst.FlowReturn.ERROR
            self.width, self.height = width, height
            try:
                sys.stdout.buffer.write(struct.pack('!IIII', pipe_seq, width, height, len(data)))
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            except BrokenPipeError:
                devnull = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull, sys.stdout.fileno())
                finally:
                    os.close(devnull)
                self.loop.quit()
                return Gst.FlowReturn.EOS
            self.last_frame = now
            return Gst.FlowReturn.OK

    def resolve_keysym(self, key):
        symbol = keysym(key)
        if symbol is None:
            lower = key.lower()
            if lower not in IGNORED_KEYS and lower not in self.warned_keys:
                self.warned_keys.add(lower)
                print(f'Wayland input: Ignored unsupported key: {key}', file=sys.stderr, flush=True)
        return symbol

    def key(self, symbol, down):
        if not down and symbol not in self.held_keys:
            return
        self.remote_async('NotifyKeyboardKeysym', '(ub)', (symbol, down))
        if down:
            self.held_keys.add(symbol)
        else:
            self.held_keys.discard(symbol)

    def button(self, button, down):
        self.remote_async('NotifyPointerButton', '(ib)', (button, down))
        if down:
            self.held_buttons.add(button)
        else:
            self.held_buttons.discard(button)

    def release(self):
        flushed = bool(self.held_keys or self.held_buttons)
        for symbol in list(self.held_keys):
            self.key(symbol, False)
        for button in list(self.held_buttons):
            self.button(button, False)
        if flushed:
            try:
                self.bus.flush_sync(None)
            except Exception:
                pass

    def input_ready(self, fd, condition):
        chunk = os.read(fd, 65536)
        if not chunk:
            return self.stop_loop()
        self.input_buffer += chunk
        if len(self.input_buffer) > 131072:
            print('Wayland input buffer exceeded limit', file=sys.stderr, flush=True)
            return self.stop_loop()
        while b'\n' in self.input_buffer:
            line, self.input_buffer = self.input_buffer.split(b'\n', 1)
            try:
                if len(line) > 65536:
                    raise ValueError('Input command too large')
                if len(self.commands) >= 4096:
                    print('Too many queued input commands; closing session', file=sys.stderr, flush=True)
                    return self.stop_loop()
                self.commands.append(json.loads(line))
            except Exception as error:
                print(f'Wayland input: {error}', file=sys.stderr, flush=True)
        self.drain_commands()
        return True

    def drain_commands(self):
        flushed = False
        while self.commands and not self.pasting:
            cmd = self.commands.pop(0)
            if isinstance(cmd, dict):
                op = cmd.get('op')
                if op == 'move':
                    while self.commands and isinstance(self.commands[0], dict) and self.commands[0].get('op') == 'move':
                        cmd = self.commands.pop(0)
                elif op == 'scroll':
                    while self.commands and isinstance(self.commands[0], dict) and self.commands[0].get('op') == 'scroll':
                        nxt = self.commands[0]
                        try:
                            nx, ny = float(nxt['x']), float(nxt['y'])
                            cx, cy = float(cmd['x']), float(cmd['y'])
                        except (KeyError, TypeError, ValueError):
                            break
                        if not (math.isfinite(nx) and math.isfinite(ny) and math.isfinite(cx) and math.isfinite(cy)):
                            break
                        self.commands.pop(0)
                        cmd = {
                            'op': 'scroll',
                            'x': max(-10000.0, min(10000.0, cx + nx)),
                            'y': max(-10000.0, min(10000.0, cy + ny)),
                        }
                elif op == 'text':
                    while self.commands and isinstance(self.commands[0], dict) and self.commands[0].get('op') == 'text':
                        cur_text = cmd.get('text')
                        nxt_text = self.commands[0].get('text')
                        if not isinstance(cur_text, str) or not isinstance(nxt_text, str) or len(cur_text) + len(nxt_text) > 10000:
                            break
                        self.commands.pop(0)
                        cmd = {'op': 'text', 'text': cur_text + nxt_text}
            try:
                self.command(cmd)
                flushed = True
            except Exception as error:
                print(f'Wayland input: {error}', file=sys.stderr, flush=True)
        if flushed:
            try:
                self.bus.flush_sync(None)
            except Exception:
                pass

    def _finish_paste(self):
        self.paste_timer = None
        self.paste_sent = False
        self.clipboard_text = b''
        self.pasting = False
        self.drain_commands()
        return False

    def clipboard_transfer(self, connection, sender, path, interface, signal_name, parameters):
        mime, serial = parameters.unpack()
        if mime not in ('text/plain;charset=utf-8', 'text/plain') or not self.clipboard_text:
            try:
                self.remote('SelectionWriteDone', '(ub)', (serial, False))
            except Exception:
                pass
            return
        try:
            result, fds = self.bus.call_with_unix_fd_list_sync(
                RD, self.rd, RD + '.Session', 'SelectionWrite', GLib.Variant('(u)', (serial,)),
                None, Gio.DBusCallFlags.NONE, 5000, None, None)
            fd = fds.get(result.unpack()[0])
            try:
                data = memoryview(self.clipboard_text)
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
            self.remote('SelectionWriteDone', '(ub)', (serial, True))
            if self.pasting and self.paste_sent:
                if self.paste_timer is not None:
                    GLib.source_remove(self.paste_timer)
                self.paste_timer = GLib.timeout_add(40, self._finish_paste)
        except Exception as error:
            print(f'Wayland clipboard: {error}', file=sys.stderr, flush=True)

    def paste_text(self, text):
        self.release()
        self.clipboard_text = text.encode('utf-8')
        self.remote('SetSelection', '(a{sv})',
                    ({'mime-types': GLib.Variant('as', ['text/plain;charset=utf-8', 'text/plain'])},))
        self.pasting = True
        self.paste_sent = False
        if self.paste_timer is not None:
            GLib.source_remove(self.paste_timer)
            self.paste_timer = None

        def paste():
            try:
                self.key(keysym('control'), True)
                self.key(ord('v'), True)
                self.key(ord('v'), False)
            finally:
                self.key(keysym('control'), False)
                try:
                    self.bus.flush_sync(None)
                except Exception:
                    pass
            self.paste_sent = True
            self.paste_timer = GLib.timeout_add(200, self._finish_paste)
            return False

        GLib.timeout_add(15, paste)

    def command(self, data):
        if not isinstance(data, dict):
            raise ValueError('Invalid input command')
        op = data.get('op')
        if op == 'move':
            x, y = float(data['x']), float(data['y'])
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError('Invalid pointer coordinates')
            self.remote_async('NotifyPointerMotionAbsolute', '(sdd)',
                              (self.stream, max(0, min(self.width - 1, x)), max(0, min(self.height - 1, y))))
        elif op == 'button':
            self.button(BUTTONS[data['button']], data['down'] is True)
        elif op == 'scroll':
            x, y = float(data['x']), float(data['y'])
            if not all(math.isfinite(v) and abs(v) <= 10000 for v in (x, y)):
                raise ValueError('Invalid scroll amount')
            self.remote_async('NotifyPointerAxis', '(ddu)', (x, -y, 0))
            self.remote_async('NotifyPointerAxis', '(ddu)', (0., 0., 1))
        elif op == 'key':
            symbol = self.resolve_keysym(data['key'])
            if symbol is not None:
                self.key(symbol, data['down'] is True)
        elif op == 'tap':
            modifiers = data.get('modifiers', [])
            if not isinstance(modifiers, list) or len(modifiers) > 8:
                raise ValueError('Invalid modifiers')
            symbol = self.resolve_keysym(data['key'])
            if symbol is None:
                return
            mod_syms = []
            for mod in modifiers:
                if mod not in MODIFIER_KEYS:
                    raise ValueError(f'Invalid modifier: {mod}')
                mod_sym = keysym(mod)
                if mod_sym is not None:
                    mod_syms.append(mod_sym)
            try:
                for mod_sym in mod_syms:
                    self.key(mod_sym, True)
                self.key(symbol, True)
                self.key(symbol, False)
            finally:
                for mod_sym in reversed(mod_syms):
                    self.key(mod_sym, False)
        elif op == 'text':
            text = data['text']
            if not isinstance(text, str) or len(text) > 10000:
                raise ValueError('Invalid text')
            if any(ord(char) > 127 for char in text):
                self.paste_text(text)
            else:
                for char in text:
                    symbol = self.resolve_keysym({'\n': 'enter', '\r': 'enter', '\t': 'tab'}.get(char, char))
                    if symbol is not None:
                        self.key(symbol, True)
                        self.key(symbol, False)
        elif op == 'release':
            self.release()
        elif op == 'select_monitor':
            connector = data.get('connector')
            raw_seq = data.get('seq', 0)
            if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 0 or raw_seq > 0xFFFFFFFF:
                raise ValueError('Invalid monitor sequence number')
            seq = raw_seq
            if not isinstance(connector, str) or not CONNECTOR_RE.fullmatch(connector) or connector not in self.streams:
                raise ValueError(f'Unknown monitor connector: {connector}')
            with self.frame_lock:
                self.active_seq = seq
                self.last_frame = 0
            if self.pipeline:
                old = self.pipeline
                self.pipeline = None
                old.set_state(Gst.State.NULL)
            info = self.streams[connector]
            self.active_connector = connector
            self.stream = info['stream_path']
            if info['width'] and info['height']:
                self.width, self.height = info['width'], info['height']
            self.start_pipeline(connector, seq)
        else:
            raise ValueError('Unknown input command')

    def close(self):
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
        if self.started:
            try:
                self.release()
                self.remote('Stop')
            except GLib.Error:
                pass


if __name__ == '__main__':
    if '--check' in sys.argv:
        Gst.init(None)
        for name in ('pipewiresrc', 'videoconvert', 'appsink'):
            if not Gst.ElementFactory.find(name):
                raise SystemExit(f'Missing GStreamer plugin: {name}')
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for name in (RD, SC):
            result = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                                  'org.freedesktop.DBus', 'NameHasOwner',
                                  GLib.Variant('(s)', (name,)), None, 0, 5000, None)
            if not result.unpack()[0]:
                raise SystemExit(f'GNOME service not available: {name}')
        raise SystemExit(0)
    if '--monitors' in sys.argv:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        print(json.dumps(list_monitors(bus)))
        raise SystemExit(0)
    initial_connector = None
    if '--monitor' in sys.argv:
        idx = sys.argv.index('--monitor')
        if idx + 1 < len(sys.argv):
            candidate = sys.argv[idx + 1]
            if CONNECTOR_RE.fullmatch(candidate):
                initial_connector = candidate
    bridge = Bridge(initial_connector=initial_connector)
    try:
        bridge.start()
    except Exception as error:
        print(f'GNOME Wayland: {error}', file=sys.stderr, flush=True)
        sys.exit(1)
    finally:
        bridge.close()
