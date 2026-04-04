#!/usr/bin/env python3
"""
ClawDeck — Stream Deck controller for Claude Code terminal sessions

Maps any Elgato Stream Deck to terminal windows arranged in a grid.
Supports: Original, MK2, Mini, XL, Neo, Plus (auto-detected at startup).

GRID MODE (default) — example on 5x3 Original:
  ┌─────┬─────┬─────┬─────┬─────┐
  │ T1  │ T2  │ T3  │ T4  │ T5  │
  ├─────┼─────┼─────┼─────┼─────┤
  │ T6  │ T7  │ T8  │ T9  │ T10 │
  ├─────┼─────┼─────┼─────┼─────┤
  │ T11 │ T12 │ T13 │ T14 │  ⏎  │
  └─────┴─────┴─────┴─────┴─────┘
  - Tap a terminal button → activate that window (turns amber)
  - Tap the already-active button → enter Nav Mode
  - Hold any terminal button (>=0.5s) → activate + trigger Whisprflow (fn)
  - Last key always sends Enter to active window

NAV MODE (tap the active terminal) — example on 5x3 Original:
  ┌─────┬─────┬─────┬─────┬─────┐
  │  1  │  2  │  3  │  4  │  5  │  ← ROYGB number keys
  ├─────┼─────┼─────┼─────┼─────┤
  │     │     │  ↑  │     │BACK │
  ├─────┼─────┼─────┼─────┼─────┤
  │ MIC │  ←  │  ↓  │  →  │  ⏎  │
  └─────┴─────┴─────┴─────┴─────┘
  - Number keys send keystrokes (for Claude Code multi-choice)
  - Arrow cluster for navigation (slate-blue zone)
  - MIC triggers Whisprflow (fn double-press)
  - Enter sends Return (stays in Nav Mode for multi-question flows)
  - BACK returns to Grid Mode

Active terminal is amber; all others are black.
"""

__version__ = "0.4.0"

import time
import threading
import subprocess
import sys
import json
import os
from pathlib import Path
import logging
from logging.handlers import RotatingFileHandler

def _setup_logging():
    """Configure clawdeck logger with console and file handlers."""
    log_dir = Path.home() / ".clawdeck"
    log_dir.mkdir(exist_ok=True)

    logger = logging.getLogger("clawdeck")
    logger.setLevel(logging.DEBUG)

    # Console: INFO and above
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    logger.addHandler(console)

    # File: DEBUG and above, rotating 1MB x 3 backups
    file_handler = RotatingFileHandler(
        log_dir / "clawdeck.log", maxBytes=1_000_000, backupCount=3
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logger.addHandler(file_handler)

    return logger

logger = _setup_logging()

import objc
from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from Quartz import (
    CGWindowListCopyWindowInfo,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowListOptionAll,
    kCGWindowListExcludeDesktopElements,
    kCGNullWindowID,
    CGGetActiveDisplayList,
    CGDisplayBounds,
    CGMainDisplayID,
    CGEventCreate,
    CGEventCreateKeyboardEvent,
    CGEventGetLocation,
    CGEventPost,
    CGEventGetIntegerValueField,
    CGEventGetFlags,
    CGEventSetFlags,
    CGEventTapCreate,
    kCGHIDEventTap,
    kCGSessionEventTap,
    kCGHeadInsertEventTap,
    kCGEventKeyDown,
    kCGEventFlagsChanged,
)
import CoreFoundation


# ═══════════════════════════════════════════════════════════════════════
# CONFIGURATION — edit these to match your setup
# ═══════════════════════════════════════════════════════════════════════

# All terminal apps to include in the grid (windows from any of these get tiled)
TERMINAL_APPS = {"Terminal", "iTerm2", "iTerm", "Warp", "Alacritty", "kitty", "Hyper", "Ghostty"}
COLS = 5
ROWS = 3
HOLD_THRESHOLD_SEC = 0.5        # hold longer than this → trigger Whisprflow
FN_KEY_CODE = 63                # macOS fn key code for Whisprflow/dictation
POLL_INTERVAL = 0.2             # seconds between active-window checks
SNAP_TOLERANCE = 20             # px — ignore micro-movements smaller than this
SNAP_SETTLE_POLLS = 5           # window must be stable for this many polls (~1s) before snapping
STATUS_DIR = "/tmp/deck-status" # where hook scripts write state files
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OVERLAY_FILE = os.path.join(SCRIPT_DIR, ".deck-overlay.json")
STATUS_STALE_SEC = 3600         # ignore idle/working status after 1 hour
PENDING_INFER_SEC = 2.0         # if "pending" (PreToolUse) sits this long → infer permission
BLINK_INTERVAL = 0.5            # seconds per blink phase (on/off) for permission
TTY_MAP_REFRESH_SEC = 30        # rebuild TTY map every N seconds
ACTIVE_CWD_REFRESH_SEC = 1     # recheck active slot's CWD every N seconds
BRIGHTNESS = 80                 # Stream Deck brightness (0-100)

# Colors (R, G, B)
COLOR_BG_DEFAULT    = (0, 0, 0)         # black
COLOR_FG_DEFAULT    = (255, 255, 255)   # white
COLOR_BG_ACTIVE     = (255, 176, 0)     # amber
COLOR_FG_ACTIVE     = (0, 0, 0)         # black
COLOR_BG_IDLE       = (30, 100, 220)    # blue  — Claude waiting for input
COLOR_FG_IDLE       = (255, 255, 255)   # white
COLOR_BG_WORKING    = (30, 160, 70)     # green — Claude actively working
COLOR_FG_WORKING    = (255, 255, 255)   # white
COLOR_BG_PERMISSION = (200, 50, 50)     # red   — Claude needs permission
COLOR_FG_PERMISSION = (255, 255, 255)   # white
COLOR_BG_ENTER      = (30, 30, 30)      # dark gray
COLOR_FG_ENTER      = (255, 176, 0)     # amber
COLOR_FG_NAV_NUM    = (255, 255, 255)   # white
COLOR_BG_NAV_BACK   = (160, 30, 30)     # saturated red
COLOR_BG_NAV_ARROW  = (30, 35, 55)      # dark slate-blue — arrow zone
COLOR_FG_NAV_ARROW  = (180, 200, 255)   # pale blue — arrow glyphs
COLOR_BG_NAV_ACTION = (230, 230, 230)   # white — MIC / Enter zone
COLOR_FG_NAV_ACTION = (0, 0, 0)         # black — MIC / Enter glyphs
COLOR_BG_NAV_EMPTY  = (15, 15, 15)      # near-black
# ROYGB backgrounds for number keys 1-5
COLOR_BG_NUM_1 = (180, 40, 40)          # red
COLOR_BG_NUM_2 = (200, 120, 20)         # orange
COLOR_BG_NUM_3 = (190, 175, 20)         # yellow
COLOR_BG_NUM_4 = (40, 150, 60)          # green
COLOR_BG_NUM_5 = (40, 80, 200)          # blue


# ═══════════════════════════════════════════════════════════════════════
# CONSTANTS (derived) — defaults for 5x3, overridden per-device at runtime
# ═══════════════════════════════════════════════════════════════════════

TOTAL_KEYS = COLS * ROWS            # 15
GRID_SLOTS = TOTAL_KEYS             # 15 — all slots tile on screen
DECK_TERMINAL_SLOTS = TOTAL_KEYS - 1  # 14 — slots with Stream Deck buttons
ENTER_KEY_INDEX = TOTAL_KEYS - 1    # 14 (bottom-right key = Enter)

MODE_GRID = "grid"
MODE_NAV = "nav"

# ═══════════════════════════════════════════════════════════════════════
# DEVICE PROFILES — supported Stream Deck models by grid size (cols, rows)
# ═══════════════════════════════════════════════════════════════════════

DEVICE_PROFILES = {
    (5, 3): {"name": "Original / MK2"},
    (3, 2): {"name": "Mini"},
    (8, 4): {"name": "XL"},
    (4, 2): {"name": "Neo / Plus"},
}

# ═══════════════════════════════════════════════════════════════════════
# LAYOUTS — keyed by (cols, rows), each maps key index to a terminal name
# Multiple keys with the same name merge into one window.
# Last key is always ENTER.
# ═══════════════════════════════════════════════════════════════════════

LAYOUTS = {
    # ── Original / MK2 (5x3, 15 keys) ──
    (5, 3): {
        "default": [
            "T1",  "T2",  "T3",  "T4",  "T5",
            "T6",  "T7",  "T8",  "T9",  "T10",
            "T11", "T12", "T13", "T14", "ENTER",
        ],
        # Quad: T1 = 2x2 top-left (keys 0,1,5,6)
        "quad": [
            "T1",  "T1",  "T2",  "T3",  "T4",
            "T1",  "T1",  "T5",  "T6",  "T7",
            "T8",  "T9",  "T10", "T11", "ENTER",
        ],
        # Double Quad: T1 = 2x2 top-left, T2 = 2x2 top-middle
        "double_quad": [
            "T1",  "T1",  "T2",  "T2",  "T3",
            "T1",  "T1",  "T2",  "T2",  "T4",
            "T5",  "T6",  "T7",  "T8",  "ENTER",
        ],
        # Wide: T1 = 3x2 top-left
        "wide": [
            "T1",  "T1",  "T1",  "T2",  "T3",
            "T1",  "T1",  "T1",  "T4",  "T5",
            "T6",  "T7",  "T8",  "T9",  "ENTER",
        ],
        # Half: T1 = 2x3 left side
        "half": [
            "T1",  "T1",  "T2",  "T3",  "T4",
            "T1",  "T1",  "T5",  "T6",  "T7",
            "T1",  "T1",  "T8",  "T9",  "ENTER",
        ],
    },
    # ── Mini (3x2, 6 keys) ──
    (3, 2): {
        "default": [
            "T1",  "T2",  "T3",
            "T4",  "T5",  "ENTER",
        ],
        # Quad: T1 = 2x2 top-left + 1 small
        "quad": [
            "T1",  "T1",  "T2",
            "T1",  "T1",  "ENTER",
        ],
    },
    # ── XL (8x4, 32 keys) ──
    (8, 4): {
        "default": [
            "T1",  "T2",  "T3",  "T4",  "T5",  "T6",  "T7",  "T8",
            "T9",  "T10", "T11", "T12", "T13", "T14", "T15", "T16",
            "T17", "T18", "T19", "T20", "T21", "T22", "T23", "T24",
            "T25", "T26", "T27", "T28", "T29", "T30", "T31", "ENTER",
        ],
        # Quad: T1 = 2x2 top-left
        "quad": [
            "T1",  "T1",  "T2",  "T3",  "T4",  "T5",  "T6",  "T7",
            "T1",  "T1",  "T8",  "T9",  "T10", "T11", "T12", "T13",
            "T14", "T15", "T16", "T17", "T18", "T19", "T20", "T21",
            "T22", "T23", "T24", "T25", "T26", "T27", "T28", "ENTER",
        ],
        # Double Quad: T1 = 2x2 top-left, T2 = 2x2 next to it
        "double_quad": [
            "T1",  "T1",  "T2",  "T2",  "T3",  "T4",  "T5",  "T6",
            "T1",  "T1",  "T2",  "T2",  "T7",  "T8",  "T9",  "T10",
            "T11", "T12", "T13", "T14", "T15", "T16", "T17", "T18",
            "T19", "T20", "T21", "T22", "T23", "T24", "T25", "ENTER",
        ],
        # Wide: T1 = 4x2 top-left
        "wide": [
            "T1",  "T1",  "T1",  "T1",  "T2",  "T3",  "T4",  "T5",
            "T1",  "T1",  "T1",  "T1",  "T6",  "T7",  "T8",  "T9",
            "T10", "T11", "T12", "T13", "T14", "T15", "T16", "T17",
            "T18", "T19", "T20", "T21", "T22", "T23", "T24", "ENTER",
        ],
        # Half: T1 = 2x4 left side
        "half": [
            "T1",  "T1",  "T2",  "T3",  "T4",  "T5",  "T6",  "T7",
            "T1",  "T1",  "T8",  "T9",  "T10", "T11", "T12", "T13",
            "T1",  "T1",  "T14", "T15", "T16", "T17", "T18", "T19",
            "T1",  "T1",  "T20", "T21", "T22", "T23", "T24", "ENTER",
        ],
        # Triple: three 2x2 blocks across top
        "triple": [
            "T1",  "T1",  "T2",  "T2",  "T3",  "T3",  "T4",  "T5",
            "T1",  "T1",  "T2",  "T2",  "T3",  "T3",  "T6",  "T7",
            "T8",  "T9",  "T10", "T11", "T12", "T13", "T14", "T15",
            "T16", "T17", "T18", "T19", "T20", "T21", "T22", "ENTER",
        ],
    },
    # ── Neo / Plus (4x2, 8 keys) ──
    (4, 2): {
        "default": [
            "T1",  "T2",  "T3",  "T4",
            "T5",  "T6",  "T7",  "ENTER",
        ],
        # Quad: T1 = 2x2 top-left + 3 small
        "quad": [
            "T1",  "T1",  "T2",  "T3",
            "T1",  "T1",  "T4",  "ENTER",
        ],
    },
}

# Helper to get layout names for a grid size
def _layout_names_for_grid(grid_key):
    return list(LAYOUTS.get(grid_key, LAYOUTS[(5, 3)]).keys())

LAYOUT_NAMES = _layout_names_for_grid((5, 3))  # backward compat default

# ═══════════════════════════════════════════════════════════════════════
# NAV MODE — keymaps and styles per grid size
# ═══════════════════════════════════════════════════════════════════════

# Additional ROYGB colors for XL (keys 6-8)
COLOR_BG_NUM_6 = (100, 40, 180)        # purple
COLOR_BG_NUM_7 = (180, 40, 120)        # magenta
COLOR_BG_NUM_8 = (40, 160, 160)        # teal

NAV_KEYMAPS = {
    # ── Original / MK2 (5x3) ──
    (5, 3): {
        0:  ("num",   "1"),
        1:  ("num",   "2"),
        2:  ("num",   "3"),
        3:  ("num",   "4"),
        4:  ("num",   "5"),
        9:  ("back",  None),
        7:  ("arrow", "Up"),
        10: ("whisprflow", None),
        11: ("arrow", "Left"),
        12: ("arrow", "Down"),
        13: ("arrow", "Right"),
        14: ("enter", None),
    },
    # ── Mini (3x2) — arrows + back + enter ──
    (3, 2): {
        0:  ("back",  None),
        1:  ("arrow", "Up"),
        2:  ("enter", None),
        3:  ("arrow", "Left"),
        4:  ("arrow", "Down"),
        5:  ("arrow", "Right"),
    },
    # ── XL (8x4) — 5 numbers, arrows, MIC, back ──
    (8, 4): {
        0:  ("num",   "1"),
        1:  ("num",   "2"),
        2:  ("num",   "3"),
        3:  ("num",   "4"),
        4:  ("num",   "5"),
        7:  ("back",  None),
        19: ("arrow", "Up"),
        26: ("arrow", "Left"),
        27: ("arrow", "Down"),
        28: ("arrow", "Right"),
        24: ("whisprflow", None),
        31: ("enter", None),
    },
    # ── Neo / Plus (4x2) — arrows, MIC, back ──
    (4, 2): {
        0:  ("whisprflow", None),
        1:  ("arrow", "Up"),
        3:  ("back",  None),
        4:  ("arrow", "Left"),
        5:  ("arrow", "Down"),
        6:  ("arrow", "Right"),
        7:  ("enter", None),
    },
}

NAV_STYLES = {
    # ── Original / MK2 (5x3) ──
    (5, 3): {
        0:  {"label": "1",    "bg": COLOR_BG_NUM_1,      "fg": COLOR_FG_NAV_NUM},
        1:  {"label": "2",    "bg": COLOR_BG_NUM_2,      "fg": COLOR_FG_NAV_NUM},
        2:  {"label": "3",    "bg": COLOR_BG_NUM_3,      "fg": COLOR_FG_NAV_NUM},
        3:  {"label": "4",    "bg": COLOR_BG_NUM_4,      "fg": COLOR_FG_NAV_NUM},
        4:  {"label": "5",    "bg": COLOR_BG_NUM_5,      "fg": COLOR_FG_NAV_NUM},
        9:  {"label": "BACK", "bg": COLOR_BG_NAV_BACK,   "fg": COLOR_FG_DEFAULT},
        7:  {"label": "↑",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        10: {"label": "MIC",  "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
        11: {"label": "←",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        12: {"label": "↓",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        13: {"label": "→",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        14: {"label": "⏎",    "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
    },
    # ── Mini (3x2) ──
    (3, 2): {
        0:  {"label": "BACK", "bg": COLOR_BG_NAV_BACK,   "fg": COLOR_FG_DEFAULT},
        1:  {"label": "↑",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        2:  {"label": "⏎",    "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
        3:  {"label": "←",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        4:  {"label": "↓",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        5:  {"label": "→",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
    },
    # ── XL (8x4) ──
    (8, 4): {
        0:  {"label": "1",    "bg": COLOR_BG_NUM_1,      "fg": COLOR_FG_NAV_NUM},
        1:  {"label": "2",    "bg": COLOR_BG_NUM_2,      "fg": COLOR_FG_NAV_NUM},
        2:  {"label": "3",    "bg": COLOR_BG_NUM_3,      "fg": COLOR_FG_NAV_NUM},
        3:  {"label": "4",    "bg": COLOR_BG_NUM_4,      "fg": COLOR_FG_NAV_NUM},
        4:  {"label": "5",    "bg": COLOR_BG_NUM_5,      "fg": COLOR_FG_NAV_NUM},
        7:  {"label": "BACK", "bg": COLOR_BG_NAV_BACK,   "fg": COLOR_FG_DEFAULT},
        19: {"label": "↑",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        26: {"label": "←",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        27: {"label": "↓",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        28: {"label": "→",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        24: {"label": "MIC",  "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
        31: {"label": "⏎",    "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
    },
    # ── Neo / Plus (4x2) ──
    (4, 2): {
        0:  {"label": "MIC",  "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
        1:  {"label": "↑",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        3:  {"label": "BACK", "bg": COLOR_BG_NAV_BACK,   "fg": COLOR_FG_DEFAULT},
        4:  {"label": "←",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        5:  {"label": "↓",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        6:  {"label": "→",    "bg": COLOR_BG_NAV_ARROW,  "fg": COLOR_FG_NAV_ARROW},
        7:  {"label": "⏎",    "bg": COLOR_BG_NAV_ACTION, "fg": COLOR_FG_NAV_ACTION},
    },
}

# Backward-compat aliases for tests that import the old names
NAV_KEYMAP = NAV_KEYMAPS[(5, 3)]
NAV_BUTTON_STYLES = NAV_STYLES[(5, 3)]

# macOS key codes for arrow keys
ARROW_KEY_CODES = {"Up": 126, "Down": 125, "Left": 123, "Right": 124}

# CGEvent field IDs and modifier masks
kCGKeyboardEventKeycode = 9
MOD_SHIFT   = 0x20000
MOD_CONTROL = 0x40000
MOD_OPTION  = 0x80000
MOD_COMMAND = 0x100000
MOD_FN      = 0x800000

# Common macOS key codes → names (for display only)
KEY_NAMES = {
    0: "A", 1: "S", 2: "D", 3: "F", 4: "H", 5: "G", 6: "Z", 7: "X", 8: "C", 9: "V",
    11: "B", 12: "Q", 13: "W", 14: "E", 15: "R", 16: "Y", 17: "T", 18: "1", 19: "2",
    20: "3", 21: "4", 22: "6", 23: "5", 24: "=", 25: "9", 26: "7", 27: "-", 28: "8",
    29: "0", 31: "O", 32: "U", 34: "I", 35: "P", 37: "L", 38: "J", 40: "K", 45: "N",
    46: "M", 36: "Return", 48: "Tab", 49: "Space", 51: "Delete", 53: "Escape",
    63: "fn", 122: "F1", 120: "F2", 99: "F3", 118: "F4", 96: "F5", 97: "F6",
    98: "F7", 100: "F8", 101: "F9", 109: "F10", 103: "F11", 111: "F12",
    123: "Left", 124: "Right", 125: "Down", 126: "Up",
}


def _format_keystroke(key_code, flags):
    """Build a human-readable label like '⌘⇧A' from key code + modifier flags."""
    parts = []
    if flags & MOD_CONTROL:
        parts.append("⌃")
    if flags & MOD_OPTION:
        parts.append("⌥")
    if flags & MOD_SHIFT:
        parts.append("⇧")
    if flags & MOD_COMMAND:
        parts.append("⌘")
    if flags & MOD_FN:
        parts.append("fn+")
    name = KEY_NAMES.get(key_code, f"key{key_code}")
    parts.append(name)
    return "".join(parts)


# ═══════════════════════════════════════════════════════════════════════
# CONTROLLER
# ═══════════════════════════════════════════════════════════════════════

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

def _rgb_to_hex(rgb):
    return "#{:02x}{:02x}{:02x}".format(*rgb)

def _hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

CONFIG_DEFAULTS = {
    "brightness": BRIGHTNESS,
    "hold_threshold": HOLD_THRESHOLD_SEC,
    "poll_interval": POLL_INTERVAL,
    "snap_enabled": True,
    "auto_column": False,
    "mic_command": "fn",   # "fn" = double fn press, anything else = shell command
    "idle_timeout": STATUS_STALE_SEC,  # seconds before idle/working status resets to black
    "desktop": None,       # None/off = disabled, 1-9 = fixed desktop, "auto" = auto-detect
    "layout": "default",
    "folder_label": "last",  # "last", "two", "full", "off"
    "button_labels": True,   # show folder name on Stream Deck buttons
    "overlay_label": True,   # show folder name bar on screen overlay
    "colors": {
        "active":     _rgb_to_hex(COLOR_BG_ACTIVE),
        "idle":       _rgb_to_hex(COLOR_BG_IDLE),
        "working":    _rgb_to_hex(COLOR_BG_WORKING),
        "permission": _rgb_to_hex(COLOR_BG_PERMISSION),
        "num_1":      _rgb_to_hex(COLOR_BG_NUM_1),
        "num_2":      _rgb_to_hex(COLOR_BG_NUM_2),
        "num_3":      _rgb_to_hex(COLOR_BG_NUM_3),
        "num_4":      _rgb_to_hex(COLOR_BG_NUM_4),
        "num_5":      _rgb_to_hex(COLOR_BG_NUM_5),
        "arrows":     _rgb_to_hex(COLOR_BG_NAV_ARROW),
        "mic_enter":  _rgb_to_hex(COLOR_BG_NAV_ACTION),
        "label_text": "#000000",
    },
}


class DeckController:
    def __init__(self):
        self.config = self._load_config()
        self.mode = MODE_GRID
        self.active_slot = None       # which grid slot (0-13) is focused
        self._key_press_time = {}     # key_index -> press timestamp (for hold detection)
        self.deck = None
        self.running = False
        self.screen = self._get_screen_bounds()
        self._init_fonts()
        self.slot_tty = {}            # slot -> tty name (e.g. "ttys003")
        self.slot_cwd = {}            # slot -> cwd path string
        self.slot_status = {}         # slot -> "idle"|"working"|"permission"|None
        self.blink_on = True          # toggles every BLINK_INTERVAL for red blink
        self._last_blink_toggle = time.time()
        self.overlay_proc = None      # subprocess for screen border overlay
        self._last_tty_refresh = 0    # force immediate TTY map build
        self._last_active_cwd_check = 0  # fast CWD refresh for active slot

        # Snap-to-grid: track window positions to detect drag-and-drop
        self._prev_win_positions = {}   # window_id -> (x, y, w, h)
        self._snap_candidates = {}     # window_id -> {pos, polls_stable, win}
        self._auto_column_slot = None   # slot currently expanded by auto-column (or None)
        self._last_term_wins = []    # cached terminal windows from last poll (for auto-column resize)
        self._controller_win_id = None  # Quartz window ID of the controller terminal

        # Grid dimensions — defaults for 5x3, overridden by _init_grid() after deck.open()
        self._init_grid(COLS, ROWS)

        # Lock for shared state between poll thread and key callback thread.
        # Protects: active_slot, mode, slot_status, slot_tty, slot_cwd,
        # blink_on, _controller_win_id, config
        self._lock = threading.Lock()

    # ─── Grid Setup ────────────────────────────────────────────────────

    def _init_grid(self, cols, rows):
        """Set grid dimensions from detected device. Called with defaults in
        __init__ and again after deck.open() with actual device dimensions."""
        self.cols = cols
        self.rows = rows
        self.total_keys = cols * rows
        self.enter_key_index = self.total_keys - 1
        self.deck_terminal_slots = self.total_keys - 1
        self.grid_key = (cols, rows)

    def _get_available_layouts(self):
        """Layout names available for the current grid size."""
        return list(LAYOUTS.get(self.grid_key, LAYOUTS[(5, 3)]).keys())

    # ─── Config ───────────────────────────────────────────────────────

    def _load_config(self):
        """Load config from config.json, filling in defaults for missing keys.
        Merges nested dicts (like colors) so new defaults get picked up."""
        config = dict(CONFIG_DEFAULTS)
        # Deep copy default colors
        config["colors"] = dict(CONFIG_DEFAULTS.get("colors", {}))
        try:
            with open(CONFIG_FILE) as f:
                saved = json.load(f)
            # Merge colors: defaults first, then saved overrides
            if "colors" in saved:
                config["colors"].update(saved["colors"])
                del saved["colors"]
            config.update(saved)
        except (FileNotFoundError, json.JSONDecodeError) as e:
            logger.debug("Config load skipped: %s", e)
        return config

    def _save_config(self):
        """Persist current config to config.json."""
        try:
            tmp = CONFIG_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.config, f, indent=2)
                f.write("\n")
            os.rename(tmp, CONFIG_FILE)
        except Exception as e:
            logger.error("Config save failed: %s", e)

    def _color(self, key, fallback):
        """Get a color from config, falling back to the constant."""
        colors = self.config.get("colors", {})
        h = colors.get(key)
        if h:
            try:
                return _hex_to_rgb(h)
            except (ValueError, IndexError) as e:
                logger.debug("Invalid color hex for '%s': %s", key, e)
        return fallback

    # ─── Layout ──────────────────────────────────────────────────────

    def _get_layout(self):
        """Get the current layout mapping for this device's grid size."""
        grid_layouts = LAYOUTS.get(self.grid_key, LAYOUTS[(5, 3)])
        name = self.config.get("layout", "default")
        return grid_layouts.get(name, grid_layouts["default"])

    def _get_terminal_names(self):
        """Get unique terminal names in the current layout (excluding ENTER), in order."""
        seen = set()
        names = []
        for name in self._get_layout():
            if name != "ENTER" and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def _get_terminal_slots(self):
        """Map each terminal name to its list of key indices."""
        layout = self._get_layout()
        groups = {}
        for i, name in enumerate(layout):
            if name == "ENTER":
                continue
            groups.setdefault(name, []).append(i)
        return groups

    def _get_terminal_rect(self, terminal_name):
        """Get the screen rectangle for a terminal (merged from all its slots)."""
        layout = self._get_layout()
        slots = [i for i, name in enumerate(layout) if name == terminal_name]
        if not slots:
            return None
        # Find bounding box of all slots
        rects = [self._grid_rect(s) for s in slots]
        x = min(r["x"] for r in rects)
        y = min(r["y"] for r in rects)
        x2 = max(r["x"] + r["w"] for r in rects)
        y2 = max(r["y"] + r["h"] for r in rects)
        return {"x": x, "y": y, "w": x2 - x, "h": y2 - y,
                "cx": (x + x2) // 2, "cy": (y + y2) // 2}

    def _get_column_rect(self, slot):
        """Get a full-height screen rect spanning the column(s) of the given slot's terminal.
        Used by auto-column to expand the active window vertically."""
        if slot is None:
            return None
        terminal_name = self._key_to_terminal(slot)
        if not terminal_name:
            return None
        # Find all columns this terminal occupies
        layout = self._get_layout()
        slots = [i for i, name in enumerate(layout) if name == terminal_name]
        cols = set(s % self.cols for s in slots)
        min_col = min(cols)
        max_col = max(cols)
        cell_w = self.screen["w"] / self.cols
        x = int(self.screen["x"] + min_col * cell_w)
        w = int((max_col - min_col + 1) * cell_w)
        y = self.screen["y"]
        h = self.screen["h"]
        return {"x": x, "y": y, "w": w, "h": h,
                "cx": x + w // 2, "cy": y + h // 2}

    def _find_window_at_rect(self, rect):
        """Find a terminal window matching the given rect (within tolerance).
        Searches _last_term_wins cache."""
        for win in self._last_term_wins:
            if (abs(win["x"] - rect["x"]) <= 5
                    and abs(win["y"] - rect["y"]) <= 5
                    and abs(win["w"] - rect["w"]) <= 20
                    and abs(win["h"] - rect["h"]) <= 20):
                return win
        return None

    def _apply_auto_column(self, old_slot, new_slot):
        """Expand or shrink windows for auto-column mode.
        Called when active_slot changes."""
        if not self.config.get("auto_column"):
            return

        # Shrink the previously expanded window back to its normal grid rect
        if self._auto_column_slot is not None:
            old_name = self._key_to_terminal(self._auto_column_slot)
            if old_name:
                expanded_rect = self._get_column_rect(self._auto_column_slot)
                win = self._find_window_at_rect(expanded_rect)
                if win:
                    normal_rect = self._get_terminal_rect(old_name)
                    self._move_window_to_rect(win, normal_rect)
            self._auto_column_slot = None

        # Expand the new active window to full column height
        if new_slot is not None:
            new_name = self._key_to_terminal(new_slot)
            if new_name:
                normal_rect = self._get_terminal_rect(new_name)
                win = self._find_window_at_rect(normal_rect)
                if win:
                    col_rect = self._get_column_rect(new_slot)
                    self._move_window_to_rect(win, col_rect)
                    self._auto_column_slot = new_slot

    def _key_to_terminal(self, key):
        """Get the terminal name for a key index."""
        layout = self._get_layout()
        if 0 <= key < len(layout):
            name = layout[key]
            return name if name != "ENTER" else None
        return None

    def _terminal_to_active_slot(self, terminal_name):
        """Get the 'primary' key index for a terminal (first key in its group).
        Used as the active_slot identifier."""
        layout = self._get_layout()
        for i, name in enumerate(layout):
            if name == terminal_name:
                return i
        return None

    # ─── Setup ───────────────────────────────────────────────────────

    def _check_accessibility(self):
        """Check if Accessibility permissions are granted for this terminal app.
        If not, opens System Settings to the right pane and waits for the user."""
        # Try a simple System Events query — this will fail without Accessibility
        result = subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to get name of first process'],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            return True

        print()
        print("━━━ Accessibility Permission Required ━━━")
        print("  Your terminal app needs Accessibility access for")
        print("  window management and keystroke sending.")
        print()
        print("  Opening System Settings now...")
        print("  → Toggle ON your terminal app, then press Enter here.")
        print()

        # Open System Settings to the Accessibility pane
        subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"],
            capture_output=True,
        )

        # Wait for the user to grant permission and press Enter
        while True:
            try:
                input("  Press Enter after granting permission...")
            except (KeyboardInterrupt, EOFError):
                sys.exit(1)

            result = subprocess.run(
                ["osascript", "-e", 'tell application "System Events" to get name of first process'],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                print("  Accessibility permission granted!")
                return True
            print("  Not yet — make sure your terminal app is toggled ON, then try again.")

    def _get_terminal_windows(self):
        """Get all on-screen windows from any recognized terminal app via Quartz.
        Returns a list of dicts with owner, pid, id, and bounds."""
        windows = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements,
            kCGNullWindowID,
        )
        results = []
        for w in windows:
            owner = w.get("kCGWindowOwnerName", "")
            if owner not in TERMINAL_APPS:
                continue
            bounds = w.get("kCGWindowBounds", {})
            # Skip tiny windows (toolbars, popovers, etc.)
            if bounds.get("Width", 0) < 100 or bounds.get("Height", 0) < 100:
                continue
            results.append({
                "owner": owner,
                "pid": w.get("kCGWindowOwnerPID"),
                "id": w.get("kCGWindowNumber"),
                "x": int(bounds.get("X", 0)),
                "y": int(bounds.get("Y", 0)),
                "w": int(bounds.get("Width", 0)),
                "h": int(bounds.get("Height", 0)),
            })
        return results

    def _get_screen_bounds(self):
        """Get the usable frame of the screen where the user's mouse cursor is.
        Uses Quartz CGDisplay (top-left coords natively) to avoid NSScreen
        coordinate conversion issues."""
        # Get mouse position in Quartz coords (top-left origin)
        event = CGEventCreate(None)
        mouse = CGEventGetLocation(event) if event else None

        # Get all active displays
        err, display_ids, count = CGGetActiveDisplayList(16, None, None)

        # Find the display containing the mouse cursor
        target_display = CGMainDisplayID()  # fallback
        if mouse and display_ids:
            for did in display_ids[:count]:
                b = CGDisplayBounds(did)
                if (b.origin.x <= mouse.x <= b.origin.x + b.size.width
                        and b.origin.y <= mouse.y <= b.origin.y + b.size.height):
                    target_display = did
                    break

        disp_bounds = CGDisplayBounds(target_display)

        # Detect menu bar and dock by scanning Quartz window list directly.
        # The menu bar is a window owned by "Window Server" at layer 25.
        # The Dock is owned by "Dock". Both are real windows we can measure.
        menu_bar_h = 0
        dock_h = 0
        all_windows = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements,
            kCGNullWindowID,
        )
        dx, dw = int(disp_bounds.origin.x), int(disp_bounds.size.width)
        dy, dh = int(disp_bounds.origin.y), int(disp_bounds.size.height)

        for w in all_windows or []:
            owner = w.get("kCGWindowOwnerName", "")
            layer = w.get("kCGWindowLayer", 0)
            b = w.get("kCGWindowBounds", {})
            bx, by = int(b.get("X", 0)), int(b.get("Y", 0))
            bw, bh = int(b.get("Width", 0)), int(b.get("Height", 0))

            # Menu bar: layer 25, spans full display width, at the top
            if layer == 25 and abs(bx - dx) < 5 and abs(bw - dw) < 5:
                if abs(by - dy) < 5:
                    menu_bar_h = max(menu_bar_h, bh)

            # Dock: owned by "Dock", on this display
            if owner == "Dock" and bx >= dx and bx + bw <= dx + dw + 5:
                # Bottom dock: sits at the bottom of the display
                if by + bh >= dy + dh - 5 and bh < dh / 2:
                    dock_h = max(dock_h, bh)

        if menu_bar_h == 0:
            menu_bar_h = 25  # safe fallback

        x = int(disp_bounds.origin.x)
        y = int(disp_bounds.origin.y) + menu_bar_h
        w = int(disp_bounds.size.width)
        h = int(disp_bounds.size.height) - menu_bar_h - dock_h

        logger.info("Display at (%d, %d), %dx%d, menu_bar=%dpx, dock=%dpx", x, y, w, h, menu_bar_h, dock_h)
        return {"x": x, "y": y, "w": w, "h": h}

    def _init_fonts(self):
        """Load system fonts for button labels."""
        candidates = [
            "/System/Library/Fonts/SFCompact.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/System/Library/Fonts/Geneva.ttf",
            "/Library/Fonts/Arial.ttf",
        ]
        def load(size):
            for path in candidates:
                try:
                    return ImageFont.truetype(path, size)
                except (IOError, OSError):
                    logger.debug("Font not found: %s", path)
                    continue
            return ImageFont.load_default()

        self.font_sm = load(12)
        self.font_md = load(18)
        self.font_lg = load(26)
        self.font_xs = load(9)

    def _pick_font(self, label):
        if len(label) <= 2:
            return self.font_lg
        elif len(label) <= 4:
            return self.font_md
        return self.font_sm

    # ─── Claude Status (Hook Integration) ───────────────────────────

    def _build_tty_map(self):
        """Map each terminal's primary slot to its TTY.
        Uses AppleScript to get the TTY for each window (per app), then
        matches window positions to layout terminal zones.
        Only the first (frontmost) window per zone is used — behind
        windows at the same position are ignored."""
        tty_map = {}

        # Get TTY + bounds for each window, grouped by app
        for app in TERMINAL_APPS:
            window_ttys = self._get_app_window_ttys(app)
            if not window_ttys:
                continue

            # Match each window to a terminal zone by position
            # Skip zones already claimed — AppleScript returns front-to-back,
            # so the first match is the frontmost window at that position.
            for info in window_ttys:
                win_cx = info["x"] + info["w"] / 2
                win_cy = info["y"] + info["h"] / 2
                for name in self._get_terminal_names():
                    r = self._get_terminal_rect(name)
                    if (r["x"] <= win_cx <= r["x"] + r["w"]
                            and r["y"] <= win_cy <= r["y"] + r["h"]):
                        primary = self._terminal_to_active_slot(name)
                        if primary not in tty_map and info.get("tty"):
                            tty_map[primary] = info["tty"]
                        break

        self.slot_tty = tty_map

        # Resolve CWD for each mapped TTY
        cwd_map = {}
        for slot, tty in tty_map.items():
            cwd = self._resolve_tty_cwd(tty)
            if cwd:
                cwd_map[slot] = cwd
        logger.debug("TTY map: %s", tty_map)
        logger.debug("CWD map: %s", {s: Path(c).name for s, c in cwd_map.items()})
        self.slot_cwd = cwd_map

    def _resolve_tty_cwd(self, tty_name):
        """Get the working directory of the most recent shell on a TTY.
        Uses the last shell process (innermost/newest), which reflects
        the current working directory even inside Claude Code sessions.
        Returns the path string, or None if it can't be resolved."""
        try:
            # Find all shell PIDs on this TTY (ps lists oldest first)
            result = subprocess.run(
                ["ps", "-t", tty_name, "-o", "pid=,comm="],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return None

            shell_pid = None
            for line in result.stdout.strip().split("\n"):
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    comm = parts[1].strip().lstrip("-")
                    if comm in ("zsh", "bash", "fish"):
                        shell_pid = parts[0].strip()  # keep overwriting — last one wins
            if not shell_pid:
                return None

            # Get CWD from the shell process
            result = subprocess.run(
                ["lsof", "-a", "-p", shell_pid, "-d", "cwd", "-Fn"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return None

            for line in result.stdout.strip().split("\n"):
                if line.startswith("n"):
                    return line[1:]  # strip the 'n' prefix
            return None
        except Exception:
            logger.debug("Failed to resolve CWD for %s", tty_name, exc_info=True)
            return None

    def _format_cwd(self, path):
        """Format a CWD path according to the folder_label config setting.
        Returns the formatted string for display."""
        if not path:
            return None
        mode = self.config.get("folder_label", "last")
        if mode == "off":
            return None

        home = str(Path.home())
        if path.startswith(home):
            tilde_path = "~" + path[len(home):]
        else:
            tilde_path = path

        if mode == "full":
            return tilde_path
        elif mode == "two":
            parts = Path(path).parts
            return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
        else:  # "last"
            return Path(path).name

    def _get_app_window_ttys(self, app_name):
        """Get TTY and bounds for each window of a terminal app via AppleScript.
        Returns list of dicts with x, y, w, h, tty. Returns [] if app not running."""
        if app_name in ("Terminal",):
            # Terminal.app: 'bounds' gives {left, top, right, bottom}
            #               'tty of tab 1' gives the TTY
            script = '''
tell application "Terminal"
    set output to ""
    repeat with i from 1 to count of windows
        try
            set b to bounds of window i
            set t to tty of tab 1 of window i
            set output to output & (item 1 of b as text) & "," & (item 2 of b as text) & "," & (item 3 of b as text) & "," & (item 4 of b as text) & "," & t & linefeed
        end try
    end repeat
    return output
end tell
'''
        elif app_name in ("iTerm2", "iTerm"):
            # iTerm2: get bounds + tty entirely from iTerm2 scripting.
            # Previous approach mixed System Events (position) with iTerm2 (tty),
            # which could mismatch when window ordering differs between the two.
            script = '''
tell application "iTerm2"
    set output to ""
    repeat with i from 1 to count of windows
        try
            set b to bounds of window i
            set t to tty of current session of current tab of window i
            set output to output & (item 1 of b as text) & "," & (item 2 of b as text) & "," & (item 3 of b as text) & "," & (item 4 of b as text) & "," & t & linefeed
        end try
    end repeat
    return output
end tell
'''
        elif app_name == "Ghostty":
            return self._get_ghostty_window_ttys()
        else:
            return []

        try:
            result = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0 or not result.stdout.strip():
                return []

            windows = []
            for line in result.stdout.strip().split("\n"):
                parts = line.strip().split(",")
                if len(parts) >= 5:
                    try:
                        left, top, right, bottom = (
                            int(parts[0]), int(parts[1]),
                            int(parts[2]), int(parts[3]),
                        )
                        tty = parts[4].strip()
                        # Normalize TTY: "/dev/ttys003" -> "ttys003"
                        if tty.startswith("/dev/"):
                            tty = tty[5:]
                        windows.append({
                            "x": left, "y": top,
                            "w": right - left, "h": bottom - top,
                            "tty": tty,
                        })
                    except ValueError as e:
                        logger.debug("Skipping malformed window line: %s", e)
                        continue
            return windows
        except Exception:
            logger.warning("Failed to get terminal windows", exc_info=True)
            return []

    def _get_ghostty_window_ttys(self):
        """Get TTY and bounds for each Ghostty window via CWD matching.

        Ghostty's AppleScript API exposes 'working directory' but not 'tty'.
        We match each window's CWD against the CWDs of Ghostty's child shell
        processes to resolve TTYs indirectly.

        Limitation: windows sharing the same CWD can't be distinguished —
        only the first match gets a TTY. The rest still tile/activate.

        TODO: Switch to direct 'tty of terminal' once Ghostty ships it
        (see https://github.com/ghostty-org/ghostty/pull/11922).
        """
        # Step 1: Get window bounds (System Events) + CWD (Ghostty scripting)
        # Ghostty's AppleScript dictionary doesn't include 'bounds' on windows,
        # so we get position/size from System Events and CWD from Ghostty.
        script = '''
-- Get CWDs from Ghostty scripting API
tell application "Ghostty"
    set cwds to {}
    repeat with i from 1 to count of windows
        try
            set t to focused terminal of selected tab of window i
            set end of cwds to working directory of t
        on error
            set end of cwds to "?"
        end try
    end repeat
end tell

-- Get bounds from System Events, pair with CWDs
tell application "System Events"
    tell process "Ghostty"
        set output to ""
        set i to 1
        repeat with w in windows
            set p to position of w
            set s to size of w
            set d to item i of cwds
            set output to output & (item 1 of p as text) & "," & (item 2 of p as text) & "," & ((item 1 of p) + (item 1 of s) as text) & "," & ((item 2 of p) + (item 2 of s) as text) & "," & d & linefeed
            set i to i + 1
        end repeat
        return output
    end tell
end tell
'''
        try:
            result = subprocess.run(
                ["osascript", "-e", script], capture_output=True, text=True, timeout=10
            )
            if result.returncode != 0 or not result.stdout.strip():
                return []
        except Exception:
            logger.warning("Failed to query Ghostty windows", exc_info=True)
            return []

        # Parse AppleScript output into window dicts with CWD
        win_entries = []
        for line in result.stdout.strip().split("\n"):
            parts = line.strip().split(",", 4)  # limit split — CWD may contain commas
            if len(parts) >= 5:
                try:
                    left, top, right, bottom = (
                        int(parts[0]), int(parts[1]),
                        int(parts[2]), int(parts[3]),
                    )
                    cwd = parts[4].strip()
                    win_entries.append({
                        "x": left, "y": top,
                        "w": right - left, "h": bottom - top,
                        "cwd": cwd,
                    })
                except ValueError:
                    continue

        if not win_entries:
            return []

        # Step 2: Build CWD → TTY map from Ghostty's child shell processes
        cwd_to_tty = self._build_ghostty_cwd_tty_map()

        # Step 3: Match windows to TTYs by CWD
        used_ttys = set()
        windows = []
        for entry in win_entries:
            tty = cwd_to_tty.get(entry["cwd"])
            if tty and tty not in used_ttys:
                used_ttys.add(tty)
                windows.append({
                    "x": entry["x"], "y": entry["y"],
                    "w": entry["w"], "h": entry["h"],
                    "tty": tty,
                })
            else:
                # No TTY match — still include for tiling/activation
                windows.append({
                    "x": entry["x"], "y": entry["y"],
                    "w": entry["w"], "h": entry["h"],
                    "tty": None,
                })
        return windows

    def _build_ghostty_cwd_tty_map(self):
        """Build a map of CWD → TTY for Ghostty's child shell processes.
        Returns dict like {"/Users/cory/project": "ttys003"}."""
        try:
            # Find Ghostty's PID(s)
            result = subprocess.run(
                ["pgrep", "-xi", "ghostty"], capture_output=True, text=True, timeout=5
            )
            if result.returncode != 0 or not result.stdout.strip():
                return {}

            ghostty_pids = result.stdout.strip().split("\n")

            # Find descendant shell processes with their TTYs.
            # Ghostty's children are in different process groups, so ps -g
            # doesn't work. Walk the tree: ghostty → login → shell.
            all_children = []
            search_pids = [p.strip() for p in ghostty_pids]
            for _ in range(3):  # max 3 levels deep (ghostty → login → shell)
                if not search_pids:
                    break
                next_pids = []
                for pid in search_pids:
                    result = subprocess.run(
                        ["pgrep", "-P", pid],
                        capture_output=True, text=True, timeout=5,
                    )
                    if result.returncode == 0:
                        for cpid in result.stdout.strip().split("\n"):
                            cpid = cpid.strip()
                            if cpid:
                                next_pids.append(cpid)
                                # Get this child's TTY
                                tty_result = subprocess.run(
                                    ["ps", "-o", "tty=", "-p", cpid],
                                    capture_output=True, text=True, timeout=5,
                                )
                                if tty_result.returncode == 0:
                                    tty = tty_result.stdout.strip()
                                    if tty:
                                        all_children.append((cpid, tty))
                search_pids = next_pids

            # For each child with a TTY, resolve its CWD
            cwd_to_tty = {}
            for pid, tty in all_children:
                if tty == "??" or not tty.startswith("ttys"):
                    continue
                result = subprocess.run(
                    ["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.strip().split("\n"):
                        if line.startswith("n"):
                            cwd = line[1:]
                            if cwd not in cwd_to_tty:
                                cwd_to_tty[cwd] = tty
                            break
            return cwd_to_tty
        except Exception:
            logger.debug("Failed to build Ghostty CWD→TTY map", exc_info=True)
            return {}

    def _read_status_files(self):
        """Read hook status files and update slot_status.

        States from hooks:
          pending    — PreToolUse fired (tool about to run)
          working    — PostToolUse fired (tool completed) or UserPromptSubmit
          permission — Notification/permission_prompt (Claude Code confirms)
          idle       — Stop, idle_prompt, elicitation_dialog

        Inference: if "pending" sits for > PENDING_INFER_SEC without a
        PostToolUse updating it, the tool is likely waiting for permission.
        """
        status_dir = Path(STATUS_DIR)
        if not status_dir.exists():
            return

        now = time.time()
        new_status = {}
        tty_to_slot = {tty: slot for slot, tty in self.slot_tty.items()}

        for f in status_dir.iterdir():
            if f.name.startswith("."):
                continue
            try:
                data = json.loads(f.read_text())
                tty = data.get("tty", f.name)
                ts = data.get("ts", 0)
                state = data.get("state", "unknown")
                age = now - ts

                # Permission (red) never expires — stays until a new state arrives.
                # Other states expire after STATUS_STALE_SEC (1 hour).
                idle_timeout = self.config.get("idle_timeout", STATUS_STALE_SEC)
                if idle_timeout and state not in ("permission", "pending") and age > idle_timeout:
                    continue

                # Infer permission: "pending" (PreToolUse) with no PostToolUse
                # after PENDING_INFER_SEC means the tool is waiting for approval.
                if state == "pending":
                    if age >= PENDING_INFER_SEC:
                        state = "permission"  # inferred
                    else:
                        state = "working"     # still fresh — show as working

                slot = tty_to_slot.get(tty)
                if slot is not None:
                    new_status[slot] = state
            except (json.JSONDecodeError, IOError) as e:
                logger.debug("Skipping status file: %s", e)
                continue

        self.slot_status = new_status

    # ─── Screen Border Overlay ────────────────────────────────────────

    def _start_overlay(self):
        """Spawn the overlay helper process."""
        # Clean up stale overlay file from previous runs
        try:
            Path(OVERLAY_FILE).unlink(missing_ok=True)
        except Exception:
            logger.warning("Failed to clean stale overlay file", exc_info=True)

        script_dir = os.path.dirname(os.path.abspath(__file__))
        overlay_script = os.path.join(script_dir, "overlay.py")
        venv_python = os.path.join(script_dir, ".venv", "bin", "python")

        # Use venv python if available, otherwise sys.executable
        python = venv_python if os.path.exists(venv_python) else sys.executable
        cmd = [python, overlay_script]

        try:
            log_path = os.path.join(script_dir, "overlay.log")
            try:
                log_file = open(log_path, "w")
                self._overlay_log = log_file  # keep ref so fd stays open
            except PermissionError:
                logger.debug("Overlay log file permission denied, discarding output")
                # Stale root-owned log from previous sudo run — discard output
                log_file = open(os.devnull, "w")
            self.overlay_proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL,
                stdout=log_file, stderr=log_file,
                start_new_session=True,
            )
        except Exception:
            logger.error("Failed to start overlay", exc_info=True)
            self.overlay_proc = None

    def _stop_overlay(self):
        """Kill the overlay helper and clean up."""
        if self.overlay_proc:
            try:
                self.overlay_proc.terminate()
                self.overlay_proc.wait(timeout=3)
            except Exception:
                logger.warning("Overlay terminate failed, attempting kill", exc_info=True)
                try:
                    self.overlay_proc.kill()
                except Exception:
                    logger.warning("Overlay kill also failed", exc_info=True)
            self.overlay_proc = None
        # Remove overlay file
        try:
            Path(OVERLAY_FILE).unlink(missing_ok=True)
        except Exception:
            logger.warning("Failed to remove overlay file", exc_info=True)

    def _update_overlay(self):
        """Write active window position to the overlay file (atomic)."""
        overlay_path = Path(OVERLAY_FILE)
        if self.active_slot is not None:
            terminal_name = self._key_to_terminal(self.active_slot)
            if self.config.get("auto_column") and self._auto_column_slot == self.active_slot:
                rect = self._get_column_rect(self.active_slot)
            else:
                rect = self._get_terminal_rect(terminal_name) if terminal_name else self._grid_rect(self.active_slot)
            active_color = self._color("active", COLOR_BG_ACTIVE)
            raw_cwd = self.slot_cwd.get(self.active_slot)
            formatted_cwd = self._format_cwd(raw_cwd) if raw_cwd and self.config.get("overlay_label", True) else None
            label_text_color = self._color("label_text", (0, 0, 0))
            data = {"visible": True,
                    "x": rect["x"], "y": rect["y"],
                    "w": rect["w"], "h": rect["h"],
                    "color": list(active_color),
                    "cwd": formatted_cwd,
                    "label_text_color": list(label_text_color)}
        else:
            data = {"visible": False}

        try:
            tmp = overlay_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.rename(overlay_path)
        except Exception:
            logger.warning("Failed to write overlay file", exc_info=True)

    # ─── Grid Geometry ───────────────────────────────────────────────

    def _grid_rect(self, slot):
        """Screen rectangle for a grid slot (0-indexed, row-major)."""
        col = slot % self.cols
        row = slot // self.cols
        cell_w = self.screen["w"] / self.cols
        cell_h = self.screen["h"] / self.rows
        x = self.screen["x"] + col * cell_w
        y = self.screen["y"] + row * cell_h
        return {
            "x": int(x), "y": int(y),
            "w": int(cell_w), "h": int(cell_h),
            "cx": int(x + cell_w / 2),
            "cy": int(y + cell_h / 2),
        }

    # ─── Window Management ───────────────────────────────────────────

    def _get_our_tty(self):
        """Get the TTY name of the terminal running this process."""
        try:
            tty_path = os.ttyname(sys.stdin.fileno())
            return tty_path.replace("/dev/", "")
        except (OSError, AttributeError) as e:
            logger.debug("TTY detection via stdin failed: %s", e)
        # Fallback: tty command
        try:
            result = subprocess.run(["tty"], capture_output=True, text=True, timeout=2)
            if result.returncode == 0 and result.stdout.strip() != "not a tty":
                return result.stdout.strip().replace("/dev/", "")
        except Exception as e:
            logger.debug("TTY detection via tty command failed: %s", e)
        return None

    def _find_controller_window(self, term_wins):
        """Find which terminal window belongs to this controller by matching TTY.
        Returns the window dict, or None if not found."""
        our_tty = self._get_our_tty()
        if not our_tty:
            return None

        # Query all terminal apps for their window TTYs
        for app in TERMINAL_APPS:
            window_ttys = self._get_app_window_ttys(app)
            for info in window_ttys:
                if info["tty"] == our_tty:
                    # Found our TTY — match to a Quartz window by position
                    for win in term_wins:
                        if (abs(win["x"] - info["x"]) <= 5
                                and abs(win["y"] - info["y"]) <= 5):
                            return win
        return None

    def _refresh_controller_win_id(self):
        """Update the cached controller window ID by re-matching TTY."""
        term_wins = self._get_terminal_windows()
        controller_win = self._find_controller_window(term_wins)
        if controller_win:
            self._controller_win_id = controller_win["id"]
        else:
            self._controller_win_id = None

    def tile_windows(self):
        """Arrange terminal windows according to the current layout.
        The controller's own terminal is always placed in slot 14 (bottom-right).
        Remaining windows are matched to layout terminals by proximity."""
        # Refresh screen bounds in case displays changed (monitor plug/unplug, lid close)
        self.screen = self._get_screen_bounds()
        self._last_display_count = self._get_display_count()
        term_wins = self._get_terminal_windows()
        if not term_wins:
            logger.warning("No terminal windows found")
            return

        # Find the controller's own terminal window by TTY
        controller_win = self._find_controller_window(term_wins)
        other_wins = []
        for win in term_wins:
            if controller_win and win["id"] == controller_win["id"]:
                continue
            other_wins.append(win)

        # Place controller window in slot 14 (bottom-right, always single cell)
        if controller_win:
            logger.info("Controller terminal -> slot 14")
            self._move_window_to_rect(controller_win, self._grid_rect(self.enter_key_index))
            self._controller_win_id = controller_win["id"]
        else:
            self._controller_win_id = None

        # Get terminal zones from layout
        terminal_names = self._get_terminal_names()
        terminal_rects = {name: self._get_terminal_rect(name) for name in terminal_names}

        count = min(len(other_wins), len(terminal_names))
        logger.info("Found %d terminal window(s), tiling %d into layout '%s'", len(term_wins), count, self.config.get('layout', 'default'))

        # Match windows to terminal zones by proximity
        assignments = self._match_windows_to_terminals(other_wins[:count], terminal_names, terminal_rects)

        for name, win in sorted(assignments.items()):
            self._move_window_to_rect(win, terminal_rects[name])

    def _match_windows_to_terminals(self, windows, terminal_names, terminal_rects):
        """Match windows to terminal zones by proximity (nearest center-to-center).
        Returns dict of terminal_name -> window."""
        pairs = []
        for win in windows:
            win_cx = win["x"] + win["w"] / 2
            win_cy = win["y"] + win["h"] / 2
            for name in terminal_names:
                r = terminal_rects[name]
                dx = win_cx - r["cx"]
                dy = win_cy - r["cy"]
                pairs.append((dx * dx + dy * dy, name, id(win), win))

        pairs.sort()
        used_names = set()
        used_wins = set()
        assignments = {}
        for dist, name, win_id, win in pairs:
            if name in used_names or win_id in used_wins:
                continue
            assignments[name] = win
            used_names.add(name)
            used_wins.add(win_id)
            if len(assignments) >= len(windows):
                break

        return assignments

    def _move_window_to_rect(self, win, r):
        """Move and resize a window to fill the given rect."""
        script = f'''
tell application "System Events"
    tell process "{win["owner"]}"
        repeat with w in windows
            set p to position of w
            set s to size of w
            set wx to item 1 of p
            set wy to item 2 of p
            set ww to item 1 of s
            set wh to item 2 of s
            if wx = {win["x"]} and wy = {win["y"]} and ww = {win["w"]} and wh = {win["h"]} then
                set position of w to {{{r["x"]}, {r["y"]}}}
                set size of w to {{{r["w"]}, {r["h"]}}}
                return
            end if
        end repeat
    end tell
end tell
'''
        subprocess.run(["osascript", "-e", script], capture_output=True)

    def _is_snapped(self, win):
        """Check if a window is already snapped to a terminal zone."""
        for name in self._get_terminal_names():
            r = self._get_terminal_rect(name)
            if (abs(win["x"] - r["x"]) <= 2
                    and abs(win["y"] - r["y"]) <= 2
                    and abs(win["w"] - r["w"]) <= 2
                    and abs(win["h"] - r["h"]) <= 2):
                return True
        # Also check the enter slot
        r = self._grid_rect(self.enter_key_index)
        if (abs(win["x"] - r["x"]) <= 2
                and abs(win["y"] - r["y"]) <= 2
                and abs(win["w"] - r["w"]) <= 2
                and abs(win["h"] - r["h"]) <= 2):
            return True
        return False

    def _check_snap_to_grid(self):
        """Detect windows that have been dragged and dropped, then snap them
        into the nearest grid slot. Works by tracking position changes:
        1. Window moves → mark as candidate
        2. Window holds still for SNAP_SETTLE_POLLS → snap it
        This avoids snapping mid-drag."""
        term_wins = self._get_terminal_windows()
        current_positions = {}
        win_by_id = {}

        for win in term_wins:
            wid = win["id"]
            current_positions[wid] = (win["x"], win["y"], win["w"], win["h"])
            win_by_id[wid] = win

        snapped_any = False

        for wid, pos in current_positions.items():
            prev_pos = self._prev_win_positions.get(wid)
            win = win_by_id[wid]

            if prev_pos is None:
                # New window — just record it
                continue

            # Check if position changed since last poll
            dx = abs(pos[0] - prev_pos[0])
            dy = abs(pos[1] - prev_pos[1])
            moved = (dx > SNAP_TOLERANCE or dy > SNAP_TOLERANCE
                     or abs(pos[2] - prev_pos[2]) > SNAP_TOLERANCE
                     or abs(pos[3] - prev_pos[3]) > SNAP_TOLERANCE)

            # Auto-column: skip snap checking for the currently expanded window
            if self.config.get("auto_column") and self._auto_column_slot is not None:
                col_rect = self._get_column_rect(self._auto_column_slot)
                if col_rect and (abs(pos[0] - col_rect["x"]) <= SNAP_TOLERANCE
                        and abs(pos[1] - col_rect["y"]) <= SNAP_TOLERANCE):
                    self._snap_candidates.pop(wid, None)
                    continue

            if moved:
                # Window is moving — reset settle counter
                self._snap_candidates[wid] = {"pos": pos, "polls_stable": 0, "win": win}
            elif wid in self._snap_candidates:
                cand = self._snap_candidates[wid]
                # Check if position matches what we recorded as the candidate
                cdx = abs(pos[0] - cand["pos"][0])
                cdy = abs(pos[1] - cand["pos"][1])
                if cdx <= SNAP_TOLERANCE and cdy <= SNAP_TOLERANCE:
                    cand["polls_stable"] += 1
                    cand["win"] = win  # update with latest bounds
                    if cand["polls_stable"] >= SNAP_SETTLE_POLLS:
                        # Window has settled — snap if not already in a slot
                        if not self._is_snapped(win):
                            # Controller always snaps to slot 14
                            if wid == self._controller_win_id:
                                r = self._grid_rect(self.enter_key_index)
                                logger.info("Snapping controller window to slot 14")
                                self._move_window_to_rect(win, r)
                                snapped_any = True
                            else:
                                best_terminal = self._find_nearest_empty_terminal(win)
                                if best_terminal is not None:
                                    r = self._get_terminal_rect(best_terminal)
                                    logger.info("Snapping window to %s", best_terminal)
                                    self._move_window_to_rect(win, r)
                                    snapped_any = True
                        del self._snap_candidates[wid]
                else:
                    # Moved again to a new spot — reset
                    cand["pos"] = pos
                    cand["polls_stable"] = 0
                    cand["win"] = win

        # Update previous positions (re-read after any snaps)
        if snapped_any:
            term_wins = self._get_terminal_windows()
            self._prev_win_positions = {
                w["id"]: (w["x"], w["y"], w["w"], w["h"]) for w in term_wins
            }
            self._snap_candidates.clear()
            # Rebuild TTY map since windows moved
            self._build_tty_map()
            self._update_overlay()
        else:
            self._prev_win_positions = current_positions

        # Clean up candidates for windows that no longer exist
        live_ids = set(current_positions.keys())
        for wid in list(self._snap_candidates.keys()):
            if wid not in live_ids:
                del self._snap_candidates[wid]

        return snapped_any

    def _find_nearest_empty_terminal(self, win):
        """Find the terminal zone closest to the window's center that doesn't
        already have a properly-snapped window in it."""
        win_cx = win["x"] + win["w"] / 2
        win_cy = win["y"] + win["h"] / 2

        # Find which terminals are occupied by snapped windows
        occupied = set()
        for tw in self._get_terminal_windows():
            if tw["id"] == win["id"]:
                continue
            tw_cx = tw["x"] + tw["w"] / 2
            tw_cy = tw["y"] + tw["h"] / 2
            for name in self._get_terminal_names():
                r = self._get_terminal_rect(name)
                if (abs(tw["x"] - r["x"]) <= 5
                        and abs(tw["y"] - r["y"]) <= 5
                        and abs(tw["w"] - r["w"]) <= 5
                        and abs(tw["h"] - r["h"]) <= 5):
                    occupied.add(name)
                    break

        best_name = None
        best_dist = float("inf")
        for name in self._get_terminal_names():
            if name in occupied:
                continue
            r = self._get_terminal_rect(name)
            dx = win_cx - r["cx"]
            dy = win_cy - r["cy"]
            dist = dx * dx + dy * dy
            if dist < best_dist:
                best_dist = dist
                best_name = name

        return best_name

    # macOS virtual key codes for number keys 1-9
    _DESKTOP_KEYCODES = {1: 18, 2: 19, 3: 20, 4: 21, 5: 23, 6: 22, 7: 26, 8: 28, 9: 25}

    def _get_display_count(self):
        """Return the number of active displays."""
        try:
            err, display_ids, count = CGGetActiveDisplayList(16, None, None)
            return count if not err else 1
        except Exception:
            return 1

    def _get_space_count(self):
        """Get the number of user Spaces (desktops) using private CGS API."""
        try:
            import ctypes
            cg = ctypes.cdll.LoadLibrary('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
            cg.CGSMainConnectionID.restype = ctypes.c_uint32
            conn = cg.CGSMainConnectionID()
            cg.CGSCopyManagedDisplaySpaces.restype = ctypes.c_void_p
            cg.CGSCopyManagedDisplaySpaces.argtypes = [ctypes.c_uint32]
            result = cg.CGSCopyManagedDisplaySpaces(conn)
            if result:
                displays = objc.objc_object(c_void_p=ctypes.c_void_p(result))
                # Count spaces across all displays, only type 0 (user spaces)
                total = 0
                for d in displays:
                    for s in d.get("Spaces", []):
                        if s.get("type", 0) == 0:
                            total += 1
                return max(total, 1)
        except Exception:
            logger.debug("Failed to count spaces", exc_info=True)
        return 1

    def _check_desktop_shortcuts(self, desktop_setting):
        """Check if Mission Control 'Switch to Desktop N' shortcuts are enabled.
        Returns a list of desktop numbers that are NOT enabled."""
        # Symbolic hotkey IDs: 118 = Desktop 1, 119 = Desktop 2, etc.
        missing = []
        if isinstance(desktop_setting, int):
            desktops_to_check = [desktop_setting]
        elif desktop_setting == "auto":
            # Only check shortcuts for the actual number of Spaces
            num_spaces = self._get_space_count()
            desktops_to_check = list(range(1, num_spaces + 1))
        else:
            return []
        try:
            result = subprocess.run(
                ["defaults", "read", "com.apple.symbolichotkeys", "AppleSymbolicHotKeys"],
                capture_output=True, text=True, timeout=5)
            output = result.stdout
            for d in desktops_to_check:
                hotkey_id = 117 + d  # 118 = Desktop 1, 119 = Desktop 2, ...
                # Look for the key and check if enabled
                import re
                pattern = rf'{hotkey_id}\s*=\s*\{{[^}}]*enabled\s*=\s*(\d)'
                match = re.search(pattern, output, re.DOTALL)
                if not match or match.group(1) != '1':
                    missing.append(d)
        except Exception:
            logger.debug("Failed to check Mission Control shortcuts", exc_info=True)
        return missing

    def _switch_to_desktop(self, desktop_num):
        """Switch to a specific macOS desktop/Space using Ctrl+{number}.
        Requires 'Switch to Desktop X' shortcuts enabled in System Settings >
        Keyboard > Keyboard Shortcuts > Mission Control."""
        if desktop_num not in self._DESKTOP_KEYCODES:
            logger.warning("Invalid desktop number: %s (must be 1-9)", desktop_num)
            return
        kc = self._DESKTOP_KEYCODES[desktop_num]
        # Ctrl key modifier flag
        ctrl_flag = 1 << 18  # kCGEventFlagMaskControl
        event_down = CGEventCreateKeyboardEvent(None, kc, True)
        CGEventSetFlags(event_down, ctrl_flag)
        CGEventPost(kCGHIDEventTap, event_down)
        event_up = CGEventCreateKeyboardEvent(None, kc, False)
        CGEventSetFlags(event_up, ctrl_flag)
        CGEventPost(kCGHIDEventTap, event_up)
        time.sleep(0.3)  # wait for Space transition animation

    def _get_window_space(self, window_id):
        """Get the Space ID for a Quartz window using private CGS API.
        Returns the space ID or None if unavailable."""
        try:
            import ctypes
            cg = ctypes.cdll.LoadLibrary('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
            cg.CGSMainConnectionID.restype = ctypes.c_uint32
            conn = cg.CGSMainConnectionID()
            cg.CGSCopySpacesForWindows.restype = ctypes.c_void_p
            cg.CGSCopySpacesForWindows.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p]
            from Foundation import NSArray
            win_ids = NSArray.arrayWithArray_([window_id])
            result = cg.CGSCopySpacesForWindows(conn, 7, objc.pyobjc_id(win_ids))
            if result:
                spaces = objc.objc_object(c_void_p=ctypes.c_void_p(result))
                if len(spaces) > 0:
                    return int(spaces[0])
        except Exception:
            logger.debug("Failed to get space for window %s", window_id, exc_info=True)
        return None

    def _get_active_space(self):
        """Get the current active Space ID using private CGS API."""
        try:
            import ctypes
            cg = ctypes.cdll.LoadLibrary('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
            cg.CGSMainConnectionID.restype = ctypes.c_uint32
            conn = cg.CGSMainConnectionID()
            cg.CGSGetActiveSpace.restype = ctypes.c_uint64
            cg.CGSGetActiveSpace.argtypes = [ctypes.c_uint32]
            return int(cg.CGSGetActiveSpace(conn))
        except Exception:
            logger.debug("Failed to get active space", exc_info=True)
        return None

    def _get_space_desktop_number(self, space_id):
        """Map a Space ID to its desktop number (1-based) using private CGS API.
        Returns the desktop number or None."""
        try:
            import ctypes
            cg = ctypes.cdll.LoadLibrary('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
            cg.CGSMainConnectionID.restype = ctypes.c_uint32
            conn = cg.CGSMainConnectionID()
            cg.CGSCopyManagedDisplaySpaces.restype = ctypes.c_void_p
            cg.CGSCopyManagedDisplaySpaces.argtypes = [ctypes.c_uint32]
            result = cg.CGSCopyManagedDisplaySpaces(conn)
            if not result:
                return None
            displays = objc.objc_object(c_void_p=ctypes.c_void_p(result))
            for display in displays:
                spaces = display.get("Spaces", [])
                for i, space in enumerate(spaces):
                    if int(space.get("id64", 0)) == space_id or int(space.get("ManagedSpaceID", 0)) == space_id:
                        return i + 1  # 1-based desktop number
        except Exception:
            logger.debug("Failed to map space %s to desktop number", space_id, exc_info=True)
        return None

    def _ensure_desktop(self, slot):
        """Switch to the correct desktop if the 'desktop' setting is configured.
        For fixed desktop (1-9): always switches to that desktop.
        For 'auto': detects which Space the target window is on and switches."""
        desktop = self.config.get("desktop")
        if not desktop:
            return

        if isinstance(desktop, int) or (isinstance(desktop, str) and desktop.isdigit()):
            # Fixed desktop mode
            self._switch_to_desktop(int(desktop))
            return

        if desktop == "auto":
            # Auto-detect: find the window at this slot and check its Space
            terminal_name = self._key_to_terminal(slot)
            if not terminal_name:
                return
            rect = self._get_terminal_rect(terminal_name)
            if not rect:
                return
            # Query ALL windows (including other Spaces)
            all_wins = CGWindowListCopyWindowInfo(
                kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements,
                kCGNullWindowID,
            )
            target_wid = None
            for w in all_wins or []:
                owner = w.get("kCGWindowOwnerName", "")
                if owner not in TERMINAL_APPS:
                    continue
                b = w.get("kCGWindowBounds", {})
                bw, bh = int(b.get("Width", 0)), int(b.get("Height", 0))
                if bw < 100 or bh < 100:
                    continue
                bx, by = int(b.get("X", 0)), int(b.get("Y", 0))
                if (abs(bx - rect["x"]) <= 30 and abs(by - rect["y"]) <= 30):
                    target_wid = w.get("kCGWindowNumber")
                    break
            if target_wid is None:
                return
            # Check if window is on the current Space
            active_space = self._get_active_space()
            window_space = self._get_window_space(target_wid)
            if active_space and window_space and active_space != window_space:
                desktop_num = self._get_space_desktop_number(window_space)
                if desktop_num:
                    logger.info("Auto-switching to desktop %d for window %d", desktop_num, target_wid)
                    self._switch_to_desktop(desktop_num)

    def _activate_slot(self, slot):
        """Focus the terminal window at the given grid slot (any app).
        For merged layouts, resolves to the terminal's primary slot."""
        # Switch desktop/Space if configured
        self._ensure_desktop(slot)

        terminal_name = self._key_to_terminal(slot)
        if terminal_name:
            # Use the terminal's merged rect for activation
            rect = self._get_terminal_rect(terminal_name)
            # Set active_slot to the primary key for this terminal
            slot = self._terminal_to_active_slot(terminal_name)
        else:
            rect = self._grid_rect(slot)
        cx, cy = rect["cx"], rect["cy"]
        # Single Quartz query — reuse for auto-column and activation
        term_wins = self._get_terminal_windows()
        self._last_term_wins = term_wins

        # Auto-column: shrink old expanded window first
        if self.config.get("auto_column") and self._auto_column_slot is not None:
            self._apply_auto_column(self.active_slot, None)

        target_owner = None
        for w in term_wins:
            if (w["x"] <= cx <= w["x"] + w["w"]
                    and w["y"] <= cy <= w["y"] + w["h"]):
                target_owner = w["owner"]
                break

        if target_owner is None:
            self.active_slot = slot
            self._update_overlay()
            return

        script = f'''
tell application "{target_owner}" to activate
delay 0.05
tell application "System Events"
    tell process "{target_owner}"
        repeat with w in windows
            set p to position of w
            set s to size of w
            set wx to item 1 of p
            set wy to item 2 of p
            set ww to item 1 of s
            set wh to item 2 of s
            if {cx} >= wx and {cx} <= (wx + ww) and {cy} >= wy and {cy} <= (wy + wh) then
                perform action "AXRaise" of w
                return
            end if
        end repeat
    end tell
end tell
'''
        subprocess.run(["osascript", "-e", script], capture_output=True)
        self.active_slot = slot
        # Auto-column: expand new window — re-read windows since activate changed positions
        if self.config.get("auto_column"):
            self._last_term_wins = self._get_terminal_windows()
            self._apply_auto_column(None, slot)
        self._update_overlay()

    def _get_frontmost_slot(self):
        """Detect which grid slot the frontmost terminal window occupies.
        Uses Quartz window list (no subprocess) to avoid title bar flicker."""
        # The Quartz window list is ordered front-to-back.
        # Find the first (frontmost) terminal window and match it to a grid slot.
        windows = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements,
            kCGNullWindowID,
        )
        for w in windows or []:
            layer = w.get("kCGWindowLayer", 0)
            if layer != 0:  # normal windows are layer 0
                continue
            bounds = w.get("kCGWindowBounds", {})
            bw = bounds.get("Width", 0)
            bh = bounds.get("Height", 0)
            if bw < 100 or bh < 100:
                continue
            # First real window — if it's not a terminal app, no terminal is frontmost
            owner = w.get("kCGWindowOwnerName", "")
            if owner not in TERMINAL_APPS:
                return None
            # If this is the controller window, always slot 14
            win_id = w.get("kCGWindowNumber", 0)
            if win_id and win_id == self._controller_win_id:
                return self.enter_key_index
            win_cx = bounds.get("X", 0) + bw / 2
            win_cy = bounds.get("Y", 0) + bh / 2
            # Auto-column: expanded window center shifts, check column rect first
            if self.config.get("auto_column") and self._auto_column_slot is not None:
                col_rect = self._get_column_rect(self._auto_column_slot)
                if col_rect and (col_rect["x"] <= win_cx <= col_rect["x"] + col_rect["w"]
                        and col_rect["y"] <= win_cy <= col_rect["y"] + col_rect["h"]):
                    return self._auto_column_slot
            # Match against terminal zones (handles merged slots)
            for name in self._get_terminal_names():
                r = self._get_terminal_rect(name)
                if (r["x"] <= win_cx <= r["x"] + r["w"]
                        and r["y"] <= win_cy <= r["y"] + r["h"]):
                    return self._terminal_to_active_slot(name)
            return None  # frontmost terminal found but not in any grid slot
        return None  # no terminal window is frontmost

    # ─── Keystroke Sending ───────────────────────────────────────────

    def _trigger_mic(self):
        """Trigger the MIC action based on config:
          'fn'          → double-press fn key (Whisprflow default)
          dict          → learned keystroke (key_code + flags)
          other string  → shell command
        """
        mic_cmd = self.config.get("mic_command", "fn")

        if mic_cmd == "fn":
            # Default: double fn press for Whisprflow
            for _ in range(2):
                event_down = CGEventCreateKeyboardEvent(None, FN_KEY_CODE, True)
                CGEventPost(kCGHIDEventTap, event_down)
                event_up = CGEventCreateKeyboardEvent(None, FN_KEY_CODE, False)
                CGEventPost(kCGHIDEventTap, event_up)
                time.sleep(0.05)

        elif isinstance(mic_cmd, dict) and mic_cmd.get("type") == "keystroke":
            # Learned keystroke
            kc = mic_cmd["key_code"]
            flags = mic_cmd.get("flags", 0)
            event_down = CGEventCreateKeyboardEvent(None, kc, True)
            if flags:
                CGEventSetFlags(event_down, flags)
            CGEventPost(kCGHIDEventTap, event_down)
            event_up = CGEventCreateKeyboardEvent(None, kc, False)
            if flags:
                CGEventSetFlags(event_up, flags)
            CGEventPost(kCGHIDEventTap, event_up)

        elif isinstance(mic_cmd, str):
            # Shell command
            try:
                subprocess.Popen(mic_cmd, shell=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                logger.warning("MIC command failed", exc_info=True)

    def _learn_keystroke(self):
        """Listen for a single keystroke and save it as the MIC action.
        Uses a CGEvent tap to capture the next key press with modifiers."""
        captured = {}

        def callback(proxy, event_type, event, refcon):
            if event_type == kCGEventKeyDown:
                captured["key_code"] = CGEventGetIntegerValueField(
                    event, kCGKeyboardEventKeycode
                )
                captured["flags"] = CGEventGetFlags(event)
                CoreFoundation.CFRunLoopStop(CoreFoundation.CFRunLoopGetCurrent())
                return None  # swallow the event
            elif event_type == kCGEventFlagsChanged:
                # Modifier-only key (like fn alone) — capture on press
                flags = CGEventGetFlags(event)
                key_code = CGEventGetIntegerValueField(
                    event, kCGKeyboardEventKeycode
                )
                # Only capture on press (flags non-zero), skip release
                if flags & (MOD_SHIFT | MOD_CONTROL | MOD_OPTION | MOD_COMMAND | MOD_FN):
                    captured["key_code"] = key_code
                    captured["flags"] = flags
                    CoreFoundation.CFRunLoopStop(CoreFoundation.CFRunLoopGetCurrent())
                    return None
            return event

        # Listen for both key down and modifier-only presses (like fn)
        event_mask = (1 << kCGEventKeyDown) | (1 << kCGEventFlagsChanged)
        tap = CGEventTapCreate(
            kCGSessionEventTap,
            kCGHeadInsertEventTap,
            0,  # active filter (can suppress events)
            event_mask,
            callback,
            None,
        )

        if tap is None:
            logger.error("Failed to create event tap — check Accessibility permissions")
            print("  Failed to create event tap — check Accessibility permissions")
            return

        source = CoreFoundation.CFMachPortCreateRunLoopSource(None, tap, 0)
        loop = CoreFoundation.CFRunLoopGetCurrent()
        CoreFoundation.CFRunLoopAddSource(loop, source, CoreFoundation.kCFRunLoopCommonModes)

        print("  Press the key (or combo) you want for MIC...")

        # Block until a keystroke is captured
        CoreFoundation.CFRunLoopRun()

        # Clean up the tap
        CoreFoundation.CFRunLoopRemoveSource(loop, source, CoreFoundation.kCFRunLoopCommonModes)

        if not captured:
            print("  No keystroke captured")
            return

        key_code = captured["key_code"]
        flags = captured["flags"]
        # Strip low bits from flags — only keep modifier masks
        clean_flags = flags & (MOD_SHIFT | MOD_CONTROL | MOD_OPTION | MOD_COMMAND | MOD_FN)

        label = _format_keystroke(key_code, clean_flags)
        self.config["mic_command"] = {
            "type": "keystroke",
            "key_code": key_code,
            "flags": clean_flags,
            "label": label,
        }
        self._save_config()
        print(f"  mic → {label}")

    def _send_key(self, key_name):
        """Send a single keystroke to the currently active window."""
        if key_name == "Return":
            script = 'tell application "System Events" to key code 36'
        elif key_name in ARROW_KEY_CODES:
            script = f'tell application "System Events" to key code {ARROW_KEY_CODES[key_name]}'
        else:
            # For number keys 1-4
            script = f'tell application "System Events" to keystroke "{key_name}"'
        subprocess.run(["osascript", "-e", script], capture_output=True)

    # ─── Button Rendering ────────────────────────────────────────────

    def _render_button(self, label, bg=COLOR_BG_DEFAULT, fg=COLOR_FG_DEFAULT,
                       border_color=None, border_width=8, subtitle=None):
        """Create a button image for the Stream Deck.
        If border_color is set, draws a colored border around the button.
        If subtitle is set, draws a dark bar across the top with the subtitle text."""
        image = PILHelper.create_image(self.deck, background=bg)
        draw = ImageDraw.Draw(image)
        w, h = image.size

        # Draw border if specified (for active window indicator)
        if border_color:
            for i in range(border_width):
                draw.rectangle(
                    [i, i, w - 1 - i, h - 1 - i],
                    outline=border_color,
                )

        # Draw subtitle bar across top
        bar_h = 0
        if subtitle:
            bar_h = 16
            draw.rectangle([0, 0, w, bar_h], fill=(0, 0, 0, 153))
            # Truncate subtitle if too wide
            sub_bbox = draw.textbbox((0, 0), subtitle, font=self.font_xs)
            sub_tw = sub_bbox[2] - sub_bbox[0]
            if sub_tw > w - 4:
                while sub_tw > w - 10 and len(subtitle) > 3:
                    subtitle = subtitle[:-1]
                    sub_bbox = draw.textbbox((0, 0), subtitle + "…", font=self.font_xs)
                    sub_tw = sub_bbox[2] - sub_bbox[0]
                subtitle = subtitle + "…"
                sub_bbox = draw.textbbox((0, 0), subtitle, font=self.font_xs)
                sub_tw = sub_bbox[2] - sub_bbox[0]
            sub_x = (w - sub_tw) / 2
            sub_y = (bar_h - (sub_bbox[3] - sub_bbox[1])) / 2 - 1
            draw.text((sub_x, sub_y), subtitle, font=self.font_xs, fill=(255, 255, 255))

        # Draw main label (shifted down if subtitle present)
        font = self._pick_font(label)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        x = (w - tw) / 2
        y = (h - th) / 2 - 2 + (bar_h / 2 if bar_h else 0)
        draw.text((x, y), label, font=font, fill=fg)
        return PILHelper.to_native_format(self.deck, image)

    # ─── Display Updates ─────────────────────────────────────────────

    def _update_all_buttons(self):
        """Redraw all buttons for the current mode."""
        if self.mode == MODE_GRID:
            self._draw_grid_mode()
        else:
            self._draw_nav_mode()

    def _get_slot_style(self, slot):
        """Determine bg, fg, and border for a grid slot.
        For merged layouts, all keys in the same terminal share state.
        Status color is always the fill. Active window gets an amber border."""
        # Resolve to primary slot for merged terminals
        terminal_name = self._key_to_terminal(slot)
        primary = self._terminal_to_active_slot(terminal_name) if terminal_name else slot
        is_active = (primary == self.active_slot)
        status = self.slot_status.get(primary)
        active_color = self._color("active", COLOR_BG_ACTIVE)
        border = active_color if is_active else None

        if status == "idle":
            return self._color("idle", COLOR_BG_IDLE), COLOR_FG_IDLE, border
        elif status == "working":
            return self._color("working", COLOR_BG_WORKING), COLOR_FG_WORKING, border
        elif status == "permission":
            perm_color = self._color("permission", COLOR_BG_PERMISSION)
            if self.blink_on:
                return perm_color, COLOR_FG_PERMISSION, border
            else:
                # Blink off phase: dim version of permission color
                dim = tuple(max(c // 4, 10) for c in perm_color)
                return dim, (100, 100, 100), border

        # No Claude status — use amber fill for active, black for inactive
        if is_active:
            return active_color, COLOR_FG_ACTIVE, None
        return COLOR_BG_DEFAULT, COLOR_FG_DEFAULT, None

    def _draw_grid_mode(self):
        layout = self._get_layout()
        for i in range(self.deck_terminal_slots):
            label = layout[i] if i < len(layout) else f"T{i+1}"
            bg, fg, border = self._get_slot_style(i)
            # Resolve CWD subtitle for this slot
            terminal_name = self._key_to_terminal(i)
            primary = self._terminal_to_active_slot(terminal_name) if terminal_name else i
            raw_cwd = self.slot_cwd.get(primary)
            subtitle = self._format_cwd(raw_cwd) if raw_cwd and self.config.get("button_labels", True) else None
            self.deck.set_key_image(
                i, self._render_button(label, bg, fg, border_color=border, subtitle=subtitle)
            )
        # Enter key (always last key, no subtitle)
        self.deck.set_key_image(
            self.enter_key_index,
            self._render_button("⏎", COLOR_BG_ENTER, COLOR_FG_ENTER),
        )

    def _get_nav_style(self, key):
        """Get nav button style with config color overrides."""
        styles = NAV_STYLES.get(self.grid_key, NAV_STYLES[(5, 3)])
        style = styles.get(key)
        if style is None:
            return None
        # Override colors from config
        label = style["label"]
        bg = style["bg"]
        fg = style["fg"]
        # Determine action type from keymap for color overrides
        keymap = NAV_KEYMAPS.get(self.grid_key, NAV_KEYMAPS[(5, 3)])
        action = keymap.get(key)
        if action:
            kind = action[0]
            if kind == "num":
                num_idx = int(action[1])
                bg = self._color(f"num_{num_idx}", bg)
            elif kind == "arrow":
                bg = self._color("arrows", bg)
            elif kind in ("whisprflow", "enter"):
                bg = self._color("mic_enter", bg)
        return {"label": label, "bg": bg, "fg": fg}

    def _draw_nav_mode(self):
        for i in range(self.total_keys):
            border = self._color("active", COLOR_BG_ACTIVE) if i == self.active_slot else None
            style = self._get_nav_style(i)
            if style:
                self.deck.set_key_image(
                    i, self._render_button(
                        style["label"], style["bg"], style["fg"],
                        border_color=border,
                    )
                )
            else:
                self.deck.set_key_image(
                    i, self._render_button(
                        "", COLOR_BG_NAV_EMPTY, border_color=border,
                    )
                )

    # ─── Key Press Handling ──────────────────────────────────────────

    def _on_key_change(self, deck, key, pressed):
        """Stream Deck callback — fires on both press and release.
        Grid mode terminal keys use press/release timing for hold detection:
          tap (<0.5s)  → normal behavior (activate / enter nav)
          hold (>=0.5s) → activate window + trigger Whisprflow
        Enter key and Nav mode keys fire immediately on press."""
        with self._lock:
            self._handle_key(key, pressed)

    def _handle_key(self, key, pressed):
        """Process a key event (called under self._lock)."""
        if self.mode == MODE_GRID:
            # Enter key fires immediately on press (no hold behavior)
            if key == self.enter_key_index:
                if pressed:
                    self._send_key("Return")
                return

            if key >= self.deck_terminal_slots:
                return

            # Resolve merged keys to primary slot
            terminal_name = self._key_to_terminal(key)
            primary = self._terminal_to_active_slot(terminal_name) if terminal_name else key

            if pressed:
                self._key_press_time[key] = time.time()
            else:
                press_time = self._key_press_time.pop(key, None)
                if press_time is None:
                    return
                held = time.time() - press_time
                if held >= self.config["hold_threshold"]:
                    # Long press → activate window + Whisprflow
                    if primary != self.active_slot:
                        self._activate_slot(key)
                        self._update_all_buttons()
                    self._trigger_mic()
                else:
                    # Short tap → normal grid behavior
                    self._handle_grid_key(primary)
        else:
            if pressed:
                self._handle_nav_key(key)

    def _handle_grid_key(self, key):
        # Enter and out-of-range keys are handled in _on_key_change
        if key == self.active_slot:
            # Already active (amber) → enter Nav Mode
            self.mode = MODE_NAV
            self._update_all_buttons()
        else:
            # Different window → activate it
            self._activate_slot(key)
            self._update_all_buttons()

    def _handle_nav_key(self, key):
        keymap = NAV_KEYMAPS.get(self.grid_key, NAV_KEYMAPS[(5, 3)])
        action = keymap.get(key)
        if action is None:
            return

        kind, value = action

        if kind == "back":
            # Return to grid mode
            self.mode = MODE_GRID
            self._update_all_buttons()

        elif kind == "num":
            self._send_key(value)

        elif kind == "arrow":
            self._send_key(value)

        elif kind == "whisprflow":
            self._trigger_mic()

        elif kind == "enter":
            self._send_key("Return")
            # Stay in nav mode — user hits BACK when done.
            # This supports multi-question flows naturally.

    # ─── Active Window Polling ───────────────────────────────────────

    def _poll_active_loop(self):
        """Background thread: sync active_slot and Claude status with the grid."""
        consecutive_errors = 0
        while self.running:
            try:
                with self._lock:
                    if self.mode == MODE_GRID:
                        needs_redraw = False

                        # Periodically refresh TTY map so new/changed terminals get picked up
                        now_tty = time.time()
                        if now_tty - self._last_tty_refresh >= TTY_MAP_REFRESH_SEC:
                            old_cwd = dict(self.slot_cwd)
                            self._build_tty_map()
                            self._refresh_controller_win_id()
                            self._last_tty_refresh = now_tty
                            if self.slot_cwd != old_cwd:
                                self._update_overlay()
                                needs_redraw = True

                            # Check for display changes (monitor plugged/unplugged)
                            if self.config.get("desktop"):
                                new_count = self._get_display_count()
                                if new_count != self._last_display_count:
                                    old_count = self._last_display_count
                                    self._last_display_count = new_count
                                    logger.info("Display count changed: %d → %d", old_count, new_count)
                                    if new_count < old_count:
                                        logger.warning("Monitor disconnected — re-tiling for single display")
                                        self.screen = self._get_screen_bounds()
                                        self.tile_windows()
                                        time.sleep(0.3)
                                        self._build_tty_map()
                                        self._update_overlay()
                                        needs_redraw = True
                                    elif new_count > old_count:
                                        logger.info("Monitor connected — refreshing screen bounds")
                                        self.screen = self._get_screen_bounds()
                                        needs_redraw = True

                        # Snap-to-grid: detect dragged windows and snap them
                        if self.config["snap_enabled"] and self._check_snap_to_grid():
                            needs_redraw = True

                        # Cache terminal windows for auto-column
                        if self.config.get("auto_column"):
                            self._last_term_wins = self._get_terminal_windows()

                        # Check frontmost window
                        slot = self._get_frontmost_slot()
                        if slot != self.active_slot:
                            old_slot = self.active_slot
                            self.active_slot = slot  # None when non-terminal is frontmost
                            self._apply_auto_column(old_slot, slot)
                            self._update_overlay()
                            needs_redraw = True

                        # Fast CWD refresh for active slot only
                        if self.active_slot is not None and now_tty - self._last_active_cwd_check >= ACTIVE_CWD_REFRESH_SEC:
                            tty = self.slot_tty.get(self.active_slot)
                            if tty:
                                cwd = self._resolve_tty_cwd(tty)
                                old_cwd = self.slot_cwd.get(self.active_slot)
                                if cwd and cwd != old_cwd:
                                    self.slot_cwd[self.active_slot] = cwd
                                    self._update_overlay()
                                    needs_redraw = True
                            self._last_active_cwd_check = now_tty

                        # Read Claude Code status from hook files
                        old_status = dict(self.slot_status)
                        self._read_status_files()
                        if self.slot_status != old_status:
                            needs_redraw = True

                        # Toggle blink phase for permission (red) slots
                        now = time.time()
                        if now - self._last_blink_toggle >= BLINK_INTERVAL:
                            self.blink_on = not self.blink_on
                            self._last_blink_toggle = now
                            # Only redraw for blink if any slot is in permission state
                            if "permission" in self.slot_status.values():
                                needs_redraw = True

                        if needs_redraw:
                            self._update_all_buttons()

                consecutive_errors = 0
            except Exception:
                consecutive_errors += 1
                if consecutive_errors <= 10 or consecutive_errors % 100 == 0:
                    level = logging.ERROR if consecutive_errors >= 10 else logging.WARNING
                    logger.log(level, "Poll loop error (consecutive: %d)", consecutive_errors, exc_info=True)
            time.sleep(self.config["poll_interval"])

    # ─── REPL Commands ────────────────────────────────────────────────

    def _handle_command(self, raw):
        parts = raw.split(None, 1)
        if not parts:
            return
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else None

        if cmd == "help":
            print("━━━ Commands ━━━")
            print("  tile                  Re-arrange windows into grid")
            print("  brightness <0-100>    Set Stream Deck brightness")
            print("  hold <seconds>        Set hold threshold for Whisprflow (default 0.5)")
            print("  poll <seconds>        Set poll interval (default 0.2)")
            print("  snap <on|off>         Toggle snap-to-grid")
            print("  desktop <1-9|auto|off> Set desktop/Space for terminals")
            print("  mic <fn|command>      Set MIC key action (fn = Whisprflow, or shell command)")
            print("  mic learn             Press a key to capture it as the MIC action")
            print(f"  layout <name>         Set layout ({', '.join(LAYOUT_NAMES)})")
            print("  settings              Open settings in browser")
            print("  quit                  Exit")

        elif cmd == "tile":
            self.tile_windows()
            time.sleep(0.3)
            self._build_tty_map()
            self._update_overlay()
            self._update_all_buttons()

        elif cmd == "brightness":
            if arg is None:
                print(f"  brightness = {self.config['brightness']}")
                return
            try:
                val = int(arg)
                if not 0 <= val <= 100:
                    raise ValueError
            except ValueError:
                print("  Usage: brightness <0-100>")
                return
            self.config["brightness"] = val
            self.deck.set_brightness(val)
            self._save_config()
            print(f"  brightness → {val}")

        elif cmd == "hold":
            if arg is None:
                print(f"  hold = {self.config['hold_threshold']}s")
                return
            try:
                val = float(arg)
                if val <= 0:
                    raise ValueError
            except ValueError:
                print("  Usage: hold <seconds>  (e.g. hold 0.3)")
                return
            self.config["hold_threshold"] = val
            self._save_config()
            print(f"  hold → {val}s")

        elif cmd == "poll":
            if arg is None:
                print(f"  poll = {self.config['poll_interval']}s")
                return
            try:
                val = float(arg)
                if val <= 0:
                    raise ValueError
            except ValueError:
                print("  Usage: poll <seconds>  (e.g. poll 0.1)")
                return
            self.config["poll_interval"] = val
            self._save_config()
            print(f"  poll → {val}s")

        elif cmd == "snap":
            if arg is None:
                state = "on" if self.config["snap_enabled"] else "off"
                print(f"  snap = {state}")
                return
            if arg.lower() in ("on", "true", "1", "yes"):
                self.config["snap_enabled"] = True
            elif arg.lower() in ("off", "false", "0", "no"):
                self.config["snap_enabled"] = False
            else:
                print("  Usage: snap <on|off>")
                return
            self._save_config()
            state = "on" if self.config["snap_enabled"] else "off"
            print(f"  snap → {state}")

        elif cmd == "desktop":
            if arg is None:
                val = self.config.get("desktop")
                print(f"  desktop = {val if val else 'off'}")
                return
            if arg.lower() in ("off", "none", "0"):
                self.config["desktop"] = None
            elif arg.lower() == "auto":
                self.config["desktop"] = "auto"
            elif arg.isdigit() and 1 <= int(arg) <= 9:
                self.config["desktop"] = int(arg)
            else:
                print("  Usage: desktop <1-9|auto|off>")
                return
            self._save_config()
            val = self.config.get("desktop")
            print(f"  desktop → {val if val else 'off'}")
            # Check if Mission Control shortcuts are enabled
            if val and val != "off":
                missing = self._check_desktop_shortcuts(val)
                if missing:
                    print(f"  ⚠ Mission Control shortcuts not enabled for: {', '.join(f'Desktop {d}' for d in missing)}")
                    print("    Enable in: System Settings > Keyboard > Keyboard Shortcuts > Mission Control")

        elif cmd == "mic":
            if arg is None:
                mc = self.config["mic_command"]
                if isinstance(mc, dict):
                    print(f"  mic = {mc.get('label', mc)}")
                else:
                    print(f"  mic = {mc}")
                return
            if arg.lower() == "learn":
                self._learn_keystroke()
                return
            self.config["mic_command"] = arg
            self._save_config()
            print(f"  mic → {arg}")

        elif cmd == "layout":
            if arg is None:
                print(f"  layout = {self.config.get('layout', 'default')}")
                print(f"  available: {', '.join(LAYOUT_NAMES)}")
                return
            name = arg.lower().strip()
            if name not in LAYOUTS:
                print(f"  Unknown layout: {name}")
                print(f"  available: {', '.join(LAYOUT_NAMES)}")
                return
            self.config["layout"] = name
            self._save_config()
            print(f"  layout → {name}")
            self.tile_windows()
            time.sleep(0.3)
            self._build_tty_map()
            self._update_overlay()
            self._update_all_buttons()

        elif cmd == "settings":
            if hasattr(self, '_settings_port') and self._settings_port:
                import webbrowser
                webbrowser.open(f"http://127.0.0.1:{self._settings_port}/")
                print(f"  Opened settings in browser")
            else:
                print("━━━ Settings ━━━")
                for k, v in self.config.items():
                    print(f"  {k} = {v}")

        elif cmd in ("quit", "exit", "q"):
            raise SystemExit

        else:
            print(f"  Unknown command: {cmd} (type 'help' for commands)")

    # ─── Main Entry Point ────────────────────────────────────────────

    def run(self):
        # Check Accessibility permissions before anything else
        self._check_accessibility()

        devices = DeviceManager().enumerate()
        if not devices:
            logger.error("No Stream Deck found")
            print("No Stream Deck found. Make sure it's plugged in.")
            print("Also verify: brew install hidapi && pip install streamdeck")
            sys.exit(1)

        # The Stream Deck Original exposes multiple HID interfaces.
        # Try each until one opens successfully.
        logger.info("Found %d HID interface(s), attempting to open...", len(devices))
        for i, dev in enumerate(devices):
            try:
                dev.open()
                self.deck = dev
                logger.info("Opened interface %d: %s", i, dev.deck_type())
                break
            except Exception as e:
                logger.warning("Interface %d failed: %s", i, e)
        else:
            logger.error("Could not open any Stream Deck interface")
            print("ERROR: Could not open any Stream Deck interface.")
            print("If this is a permissions issue, try: sudo python main.py")
            sys.exit(1)

        self.deck.reset()
        self.deck.set_brightness(self.config["brightness"])

        # Detect grid dimensions from connected device
        deck_rows, deck_cols = self.deck.key_layout()  # returns (rows, cols)
        self._init_grid(deck_cols, deck_rows)
        key_count = self.deck.key_count()
        profile = DEVICE_PROFILES.get(self.grid_key)
        if profile:
            logger.info("Connected: %s — %s (%dx%d, %d keys)",
                        self.deck.deck_type(), profile["name"],
                        self.cols, self.rows, key_count)
        else:
            logger.error("Unsupported deck: %s (%dx%d, %d keys)",
                         self.deck.deck_type(), self.cols, self.rows, key_count)
            print(f"Unsupported Stream Deck model: {self.deck.deck_type()} ({self.cols}x{self.rows})")
            print("Supported: " + ", ".join(p["name"] for p in DEVICE_PROFILES.values()))
            self.deck.close()
            sys.exit(1)

        # Tile windows into grid
        logger.info("Tiling terminal windows...")
        self.tile_windows()
        time.sleep(0.3)

        # Seed snap detector with current positions
        for w in self._get_terminal_windows():
            self._prev_win_positions[w["id"]] = (w["x"], w["y"], w["w"], w["h"])

        # Build TTY mapping for Claude status hooks
        self._build_tty_map()

        # Ensure status directory exists; clear stale files from previous runs
        os.makedirs(STATUS_DIR, exist_ok=True)
        for f in Path(STATUS_DIR).iterdir():
            try:
                f.unlink()
            except PermissionError:
                logger.debug("Could not unlink %s, falling back to rm", f)
                subprocess.run(["rm", "-f", str(f)], capture_output=True)

        # Initial render
        self._update_all_buttons()

        # Register key callback
        self.deck.set_key_callback(self._on_key_change)

        # Start screen border overlay
        logger.info("Starting screen overlay...")
        self._start_overlay()

        # Start settings server
        self._settings_port = None
        settings_port = self._start_settings_server()

        # Start background poller for active window sync
        self.running = True
        poller = threading.Thread(target=self._poll_active_loop, daemon=True)
        poller.start()

        # Amber ANSI color: 256-color mode (widely supported)
        A = "\033[38;5;214m"
        D = "\033[2m"  # dim
        R = "\033[0m"
        print(f"""
{A}  ██████╗██╗      █████╗ ██╗    ██╗{R}
{A} ██╔════╝██║     ██╔══██╗██║    ██║{R}
{A} ██║     ██║     ███████║██║ █╗ ██║{R}
{A} ██║     ██║     ██╔══██║██║███╗██║{R}
{A} ╚██████╗███████╗██║  ██║╚███╔███╔╝{R}
{A}  ╚═════╝╚══════╝╚═╝  ╚═╝ ╚══╝╚══╝{R}
{A} ██████╗ ███████╗ ██████╗██╗  ██╗{R}
{A} ██╔══██╗██╔════╝██╔════╝██║ ██╔╝{R}
{A} ██║  ██║█████╗  ██║     █████╔╝{R}
{A} ██║  ██║██╔══╝  ██║     ██╔═██╗{R}
{A} ██████╔╝███████╗╚██████╗██║  ██╗{R}
{A} ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝{R}  {D}v{__version__}{R}
""")
        print("  Type 'help' for commands")
        if settings_port:
            print(f"  Settings UI: http://127.0.0.1:{settings_port}")

        # Check desktop/Space configuration at startup
        desktop_cfg = self.config.get("desktop")
        if desktop_cfg:
            missing = self._check_desktop_shortcuts(desktop_cfg)
            if missing:
                print(f"  \033[33m⚠ Desktop switching enabled but Mission Control shortcuts not set for: {', '.join(f'Desktop {d}' for d in missing)}")
                print(f"    Enable in: System Settings > Keyboard > Keyboard Shortcuts > Mission Control\033[0m")

        # Track display count for change detection
        self._last_display_count = self._get_display_count()
        print()

        try:
            while True:
                cmd = input().strip()
                self._handle_command(cmd)
        except (KeyboardInterrupt, EOFError, SystemExit):
            pass
        finally:
            print("\nShutting down...")
            self.running = False
            self._stop_overlay()
            self.deck.reset()
            self.deck.close()
            print("Done.")

    # ─── Settings HTTP Server ─────────────────────────────────────────

    def _start_settings_server(self):
        """Start a local HTTP server for the browser-based settings UI.
        Returns the port number, or None if it couldn't start."""
        from http.server import HTTPServer, BaseHTTPRequestHandler
        from urllib.parse import urlparse

        controller_ref = self
        settings_html_path = os.path.join(SCRIPT_DIR, "settings.html")

        class SettingsHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                path = urlparse(self.path).path
                if path in ("/", "/settings"):
                    with open(settings_html_path, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(content)
                elif path == "/api/settings":
                    self._json_response(controller_ref.config)
                elif path == "/api/layouts":
                    # Optional ?grid=CxR param to preview other device layouts
                    params = dict(p.split("=", 1) for p in urlparse(self.path).query.split("&") if "=" in p)
                    grid_param = params.get("grid")
                    if grid_param and "x" in grid_param:
                        try:
                            pc, pr = grid_param.split("x")
                            grid_key = (int(pc), int(pr))
                        except (ValueError, TypeError):
                            grid_key = controller_ref.grid_key
                    else:
                        grid_key = controller_ref.grid_key
                    cols, rows = grid_key
                    grid_layouts = LAYOUTS.get(grid_key, {})
                    self._json_response({
                        "cols": cols,
                        "rows": rows,
                        "layouts": {name: arr for name, arr in grid_layouts.items()},
                        "devices": {f"{c}x{r}": p["name"] for (c, r), p in DEVICE_PROFILES.items()},
                        "connected": f"{controller_ref.cols}x{controller_ref.rows}",
                    })
                elif path == "/api/status":
                    if controller_ref.running and controller_ref.deck:
                        self._json_response({
                            "running": True,
                            "deck": controller_ref.deck.deck_type(),
                            "grid": f"{controller_ref.cols}x{controller_ref.rows}",
                            "keys": controller_ref.total_keys,
                            "terminals": len(controller_ref.slot_tty),
                            "layouts": controller_ref._get_available_layouts(),
                        })
                    else:
                        self._json_response({"running": False})
                else:
                    self.send_error(404)

            def do_POST(self):
                path = urlparse(self.path).path
                content_len = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_len) if content_len else b""
                if path == "/api/settings":
                    try:
                        new_config = json.loads(body)
                    except json.JSONDecodeError:
                        self._json_response({"ok": False, "error": "Invalid JSON"}, 400)
                        return
                    try:
                        tmp = CONFIG_FILE + ".tmp"
                        with open(tmp, "w") as f:
                            json.dump(new_config, f, indent=2)
                            f.write("\n")
                        os.rename(tmp, CONFIG_FILE)
                    except Exception as e:
                        logger.error("Settings API: config save failed", exc_info=True)
                        self._json_response({"ok": False, "error": str(e)}, 500)
                        return
                    old_layout = controller_ref.config.get("layout")
                    controller_ref.config.update(new_config)
                    if controller_ref.deck and controller_ref.running:
                        try:
                            controller_ref.deck.set_brightness(new_config.get("brightness", 80))
                        except Exception:
                            logger.warning("Failed to set brightness via settings API", exc_info=True)
                        # Re-tile if layout changed
                        if new_config.get("layout") != old_layout:
                            controller_ref.tile_windows()
                            time.sleep(0.3)
                            controller_ref._build_tty_map()
                        # Shrink expanded window if auto-column was turned off
                        if not new_config.get("auto_column", False) and controller_ref._auto_column_slot is not None:
                            old_name = controller_ref._key_to_terminal(controller_ref._auto_column_slot)
                            if old_name:
                                controller_ref._last_term_wins = controller_ref._get_terminal_windows()
                                expanded_rect = controller_ref._get_column_rect(controller_ref._auto_column_slot)
                                win = controller_ref._find_window_at_rect(expanded_rect)
                                if win:
                                    normal_rect = controller_ref._get_terminal_rect(old_name)
                                    controller_ref._move_window_to_rect(win, normal_rect)
                            controller_ref._auto_column_slot = None
                        controller_ref._update_overlay()
                        controller_ref._update_all_buttons()
                    self._json_response({"ok": True})
                elif path == "/api/hooks":
                    result = subprocess.run(
                        [sys.executable, os.path.join(SCRIPT_DIR, "install_hooks.py")],
                        input="y\n", capture_output=True, text=True, timeout=10,
                    )
                    output = (result.stdout + result.stderr).strip()
                    self._json_response({"ok": result.returncode == 0, "output": output})
                else:
                    self.send_error(404)

            def _json_response(self, data, code=200):
                body = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        for port in range(19830, 19850):
            try:
                server = HTTPServer(("127.0.0.1", port), SettingsHandler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self._settings_port = port
                return port
            except OSError:
                logger.debug("Port %d in use, trying next", port)
                continue
        return None


# ═══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        print("Usage: python main.py")
        print()
        print("Runtime commands (type while running):")
        print("  tile                  Re-arrange windows into grid")
        print("  brightness <0-100>    Set Stream Deck brightness")
        print("  hold <seconds>        Set hold threshold for MIC trigger")
        print("  poll <seconds>        Set poll interval")
        print("  snap <on|off>         Toggle snap-to-grid")
        print("  desktop <1-9|auto|off> Set desktop/Space for terminals")
        print("  mic <fn|command>      Set MIC key action")
        print("  mic learn             Capture a keystroke for MIC key")
        print("  settings              Open settings in browser")
        print("  help                  Show all commands")
        print("  quit                  Exit")
        sys.exit(0)
    DeckController().run()
