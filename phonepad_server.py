#!/usr/bin/env python3
"""
phonepad_server.py — runs on your Pop!_OS PC.

Receives gamepad / keyboard / mouse state from the PhonePad Android app
(WiFi mode) over TCP and feeds it into ONE virtual /dev/input device via
uinput that exposes gamepad axes, keyboard keys, and a relative mouse all at
once — so the OS and every game/emulator sees a real generic input device,
no extra drivers needed.

Install deps once:
    pip install evdev --break-system-packages

Run:
    python3 phonepad_server.py

Then in the app tap "Switch to WiFi", enter your PC's IP (run `hostname -I`
to find it), and hit Connect. Switch between Gamepad/Keyboard modes freely
on the phone — both flow through this same connection.

Verify it's working:
    sudo apt install joystick evtest
    jstest /dev/input/js0      # gamepad axes/buttons
    sudo evtest                # pick "PhonePad", watch keyboard/mouse events
"""

import asyncio
import json
import sys

try:
    import evdev
    from evdev import UInput, AbsInfo, ecodes as e
except ImportError:
    print("evdev not found. Install it:\n  pip install evdev --break-system-packages")
    sys.exit(1)

HOST = "0.0.0.0"
PORT = 7777

# -------------------------------------------------------------------
# Gamepad mapping — mirrors HidGamepadDescriptor.kt exactly (unchanged)
# -------------------------------------------------------------------

GAMEPAD_BTN_BITS = {
    0:  e.BTN_A,
    1:  e.BTN_B,
    2:  e.BTN_X,
    3:  e.BTN_Y,
    4:  e.BTN_TL,      # LB
    5:  e.BTN_TR,      # RB
    6:  e.BTN_SELECT,  # Back
    7:  e.BTN_START,
    8:  e.BTN_MODE,    # Guide
    9:  e.BTN_THUMBL,  # L3
    10: e.BTN_THUMBR,  # R3
}

HAT_TO_XY = {
    0: (0, -1), 1: (1, -1), 2: (1, 0), 3: (1, 1),
    4: (0, 1), 5: (-1, 1), 6: (-1, 0), 7: (-1, -1),
    8: (0, 0), 15: (0, 0),
}

# -------------------------------------------------------------------
# Keyboard mapping — mirrors HidKeyCodes.kt exactly
# -------------------------------------------------------------------

HID_TO_EVDEV_KEY = {
    0x04: e.KEY_A, 0x05: e.KEY_B, 0x06: e.KEY_C, 0x07: e.KEY_D,
    0x08: e.KEY_E, 0x09: e.KEY_F, 0x0A: e.KEY_G, 0x0B: e.KEY_H,
    0x0C: e.KEY_I, 0x0D: e.KEY_J, 0x0E: e.KEY_K, 0x0F: e.KEY_L,
    0x10: e.KEY_M, 0x11: e.KEY_N, 0x12: e.KEY_O, 0x13: e.KEY_P,
    0x14: e.KEY_Q, 0x15: e.KEY_R, 0x16: e.KEY_S, 0x17: e.KEY_T,
    0x18: e.KEY_U, 0x19: e.KEY_V, 0x1A: e.KEY_W, 0x1B: e.KEY_X,
    0x1C: e.KEY_Y, 0x1D: e.KEY_Z,
    0x1E: e.KEY_1, 0x1F: e.KEY_2, 0x20: e.KEY_3, 0x21: e.KEY_4,
    0x22: e.KEY_5, 0x23: e.KEY_6, 0x24: e.KEY_7, 0x25: e.KEY_8,
    0x26: e.KEY_9, 0x27: e.KEY_0,
    0x28: e.KEY_ENTER, 0x29: e.KEY_ESC, 0x2A: e.KEY_BACKSPACE,
    0x2B: e.KEY_TAB, 0x2C: e.KEY_SPACE,
    0x4F: e.KEY_RIGHT, 0x50: e.KEY_LEFT, 0x51: e.KEY_DOWN, 0x52: e.KEY_UP,
}

# Modifier bitmask -> evdev keycode (mirrors HidKeyboardMouseDescriptor.kt)
MODIFIER_BITS = {
    0x01: e.KEY_LEFTCTRL, 0x02: e.KEY_LEFTSHIFT,
    0x04: e.KEY_LEFTALT,  0x08: e.KEY_LEFTMETA,
    0x10: e.KEY_RIGHTCTRL, 0x20: e.KEY_RIGHTSHIFT,
    0x40: e.KEY_RIGHTALT,  0x80: e.KEY_RIGHTMETA,
}

MOUSE_BTN_BITS = {
    0x01: e.BTN_LEFT, 0x02: e.BTN_RIGHT, 0x04: e.BTN_MIDDLE,
}

# -------------------------------------------------------------------
# Build one combined virtual device
# -------------------------------------------------------------------

abs_cap = {
    e.ABS_X:  AbsInfo(0, 0, 255, 5, 15, 0),
    e.ABS_Y:  AbsInfo(0, 0, 255, 5, 15, 0),
    e.ABS_RX: AbsInfo(0, 0, 255, 5, 15, 0),
    e.ABS_RY: AbsInfo(0, 0, 255, 5, 15, 0),
    e.ABS_Z:  AbsInfo(0, 0, 255, 5, 0,  0),
    e.ABS_RZ: AbsInfo(0, 0, 255, 5, 0,  0),
    e.ABS_HAT0X: AbsInfo(0, -1, 1, 0, 0, 0),
    e.ABS_HAT0Y: AbsInfo(0, -1, 1, 0, 0, 0),
}

all_keys = (
    list(GAMEPAD_BTN_BITS.values())
    + list(HID_TO_EVDEV_KEY.values())
    + list(MODIFIER_BITS.values())
    + list(MOUSE_BTN_BITS.values())
)

capabilities = {
    e.EV_KEY: all_keys,
    e.EV_ABS: list(abs_cap.items()),
    e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL],
}

def make_uinput():
    ui = UInput(capabilities, name="PhonePad", vendor=0x045E, product=0x028E, version=0x0110)
    print(f"[PhonePad] Virtual device created at {ui.device.path}")
    return ui

# -------------------------------------------------------------------
# Per-connection state (diffed against previous packet to emit clean
# key-down / key-up events, since HID reports are snapshots not events)
# -------------------------------------------------------------------

class ClientState:
    def __init__(self):
        self.prev_keys: set = set()
        self.prev_mods: int = 0
        self.prev_mouse_buttons: int = 0

def apply_gamepad(ui: UInput, data: dict):
    buttons = data.get("b", 0)
    hat     = int(data.get("hat", 8))
    for bit, btn_code in GAMEPAD_BTN_BITS.items():
        ui.write(e.EV_KEY, btn_code, 1 if (buttons >> bit) & 1 else 0)
    hx, hy = HAT_TO_XY.get(hat, (0, 0))
    ui.write(e.EV_ABS, e.ABS_HAT0X, hx)
    ui.write(e.EV_ABS, e.ABS_HAT0Y, hy)
    ui.write(e.EV_ABS, e.ABS_X,  int(data.get("lx", 128)))
    ui.write(e.EV_ABS, e.ABS_Y,  int(data.get("ly", 128)))
    ui.write(e.EV_ABS, e.ABS_RX, int(data.get("rx", 128)))
    ui.write(e.EV_ABS, e.ABS_RY, int(data.get("ry", 128)))
    ui.write(e.EV_ABS, e.ABS_Z,  int(data.get("lt", 0)))
    ui.write(e.EV_ABS, e.ABS_RZ, int(data.get("rt", 0)))
    ui.syn()

def apply_keyboard(ui: UInput, data: dict, state: ClientState):
    mods = int(data.get("mod", 0))
    keys = set(int(k) for k in data.get("keys", []))

    for bit, code in MODIFIER_BITS.items():
        was = bool(state.prev_mods & bit)
        now = bool(mods & bit)
        if now != was:
            ui.write(e.EV_KEY, code, 1 if now else 0)

    released = state.prev_keys - keys
    pressed = keys - state.prev_keys
    for hid_code in released:
        evcode = HID_TO_EVDEV_KEY.get(hid_code)
        if evcode is not None:
            ui.write(e.EV_KEY, evcode, 0)
    for hid_code in pressed:
        evcode = HID_TO_EVDEV_KEY.get(hid_code)
        if evcode is not None:
            ui.write(e.EV_KEY, evcode, 1)

    ui.syn()
    state.prev_mods = mods
    state.prev_keys = keys

def apply_mouse(ui: UInput, data: dict, state: ClientState):
    buttons = int(data.get("buttons", 0))
    dx = int(data.get("dx", 0))
    dy = int(data.get("dy", 0))
    wheel = int(data.get("wheel", 0))

    for bit, code in MOUSE_BTN_BITS.items():
        was = bool(state.prev_mouse_buttons & bit)
        now = bool(buttons & bit)
        if now != was:
            ui.write(e.EV_KEY, code, 1 if now else 0)

    if dx != 0:
        ui.write(e.EV_REL, e.REL_X, dx)
    if dy != 0:
        ui.write(e.EV_REL, e.REL_Y, dy)
    if wheel != 0:
        ui.write(e.EV_REL, e.REL_WHEEL, wheel)

    ui.syn()
    state.prev_mouse_buttons = buttons

def reset_all(ui: UInput, state: ClientState):
    for btn_code in GAMEPAD_BTN_BITS.values():
        ui.write(e.EV_KEY, btn_code, 0)
    for axis in [e.ABS_X, e.ABS_Y, e.ABS_RX, e.ABS_RY]:
        ui.write(e.EV_ABS, axis, 128)
    for axis in [e.ABS_Z, e.ABS_RZ, e.ABS_HAT0X, e.ABS_HAT0Y]:
        ui.write(e.EV_ABS, axis, 0)
    for code in HID_TO_EVDEV_KEY.values():
        ui.write(e.EV_KEY, code, 0)
    for code in MODIFIER_BITS.values():
        ui.write(e.EV_KEY, code, 0)
    for code in MOUSE_BTN_BITS.values():
        ui.write(e.EV_KEY, code, 0)
    ui.syn()
    state.prev_keys = set()
    state.prev_mods = 0
    state.prev_mouse_buttons = 0

async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ui: UInput):
    addr = writer.get_extra_info("peername")
    print(f"[PhonePad] Phone connected from {addr}")
    state = ClientState()
    try:
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not line:
                break
            try:
                data = json.loads(line.decode())
                kind = data.get("type", "gamepad")
                if kind == "gamepad":
                    apply_gamepad(ui, data)
                elif kind == "keyboard":
                    apply_keyboard(ui, data, state)
                elif kind == "mouse":
                    apply_mouse(ui, data, state)
            except (json.JSONDecodeError, KeyError) as ex:
                print(f"[PhonePad] Bad packet: {ex}")
    except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        print(f"[PhonePad] Phone disconnected from {addr}")
        writer.close()
        reset_all(ui, state)

async def main():
    ui = make_uinput()
    server = await asyncio.start_server(lambda r, w: handle_client(r, w, ui), HOST, PORT)
    print(f"[PhonePad] Listening on {HOST}:{PORT}")
    print(f"[PhonePad] Your PC IPs: run `hostname -I` to find which one to enter in the app")
    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[PhonePad] Server stopped.")
