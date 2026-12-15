#!/usr/bin/env python3
"""
MCP server for controlling Fire TV, LG webOS TV, and AirPlay devices from macOS.

- Fire TV control via ADB (YouTube, Disney+, Prime Video, Max, Netflix)
- LG webOS TV control via aiopylgtv (YouTube, apps, browser, remote)
- AirPlay screen mirroring via Control Center automation
- Device discovery via Bonjour (dns-sd)
"""

import asyncio
import base64
import json
import os
import re
import shlex
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types
from aiowebostv import WebOsClient
from wakeonlan import send_magic_packet

app = Server("tv-control")

CACHE_FILE = Path(__file__).parent / "device_cache.json"
SCREENSHOT_PATH = Path(__file__).parent / "tv_screenshot.png"

# Known streaming app packages on Fire TV
APPS = {
    "youtube": "com.amazon.firetv.youtube",
    "disney": "com.disney.disneyplus",
    "disney+": "com.disney.disneyplus",
    "prime": "com.amazon.avod",
    "prime video": "com.amazon.avod",
    "amazon": "com.amazon.avod",
    "max": "com.hbo.hbomax",
    "hbo": "com.hbo.hbomax",
    "hbo max": "com.hbo.hbomax",
    "netflix": "com.netflix.ninja",
    "hulu": "com.hulu.livingroomplus",
    "peacock": "com.peacocktv.peacockandroid",
    "tubi": "com.tubitv",
    "plex": "com.plexapp.android",
    "silk": "com.amazon.cloud9",
    "browser": "com.amazon.cloud9",
    "web": "com.amazon.cloud9",
}

# ADB key event codes
KEYS = {
    "up": "KEYCODE_DPAD_UP",
    "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT",
    "select": "KEYCODE_DPAD_CENTER",
    "enter": "KEYCODE_DPAD_CENTER",
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "menu": "KEYCODE_MENU",
    "play": "KEYCODE_MEDIA_PLAY_PAUSE",
    "pause": "KEYCODE_MEDIA_PLAY_PAUSE",
    "play_pause": "KEYCODE_MEDIA_PLAY_PAUSE",
    "stop": "KEYCODE_MEDIA_STOP",
    "forward": "KEYCODE_MEDIA_FAST_FORWARD",
    "rewind": "KEYCODE_MEDIA_REWIND",
    "next": "KEYCODE_MEDIA_NEXT",
    "previous": "KEYCODE_MEDIA_PREVIOUS",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "mute": "KEYCODE_VOLUME_MUTE",
    "search": "KEYCODE_SEARCH",
    "power": "KEYCODE_POWER",
}

# LG webOS TV config
LG_TV_KEY_FILE = Path(__file__).parent / "lg_tv_key.txt"
LG_TV_SCREENSHOT = Path(__file__).parent / "lg_screenshot.png"
LG_TV_HOST = os.environ.get("LG_TV_HOST", "LGwebOSTV.local")
LG_TV_MACS = tuple(mac.strip() for mac in os.environ.get("LG_TV_MACS", "").split(",") if mac.strip())
FIRE_TV_ADDRESS = os.environ.get("FIRE_TV_ADDRESS", "").strip()

# Common LG webOS app IDs
LG_APPS = {
    "youtube": "youtube.leanback.v4",
    "netflix": "netflix",
    "disney": "com.disney.disneyplus-prod",
    "disney+": "com.disney.disneyplus-prod",
    "prime": "amazon",
    "prime video": "amazon",
    "amazon": "amazon",
    "hulu": "hulu",
    "max": "com.hbo.hbomax",
    "hbo": "com.hbo.hbomax",
    "peacock": "com.peacocktv.peacockandroid",
    "apple tv": "com.apple.appletv",
    "browser": "com.webos.app.browser",
    "web": "com.webos.app.browser",
}


# --- LG TV helpers ---

_lg_client: WebOsClient | None = None


def _resolve_lg_tv_ip() -> str | None:
    """Resolve the configured hostname or use the last paired address."""
    try:
        return socket.gethostbyname(LG_TV_HOST)
    except OSError:
        return load_cache().get("lg_tv_ip")


def _wake_lg_tv():
    """Send Wake-on-LAN magic packets to the LG TV."""
    for mac in LG_TV_MACS:
        send_magic_packet(mac)


async def get_lg_client() -> WebOsClient:
    """Get or create a connected LG TV client."""
    global _lg_client

    client_key = None
    if LG_TV_KEY_FILE.exists():
        client_key = LG_TV_KEY_FILE.read_text().strip() or None

    if _lg_client is None or not _lg_client.is_connected():
        ip = _resolve_lg_tv_ip()
        if not ip:
            raise ConnectionError("Cannot find LG TV on network. Is it on?")

        # Cache the IP
        cache = load_cache()
        cache["lg_tv_ip"] = ip
        save_cache(cache)

        _lg_client = WebOsClient(ip, client_key=client_key)
        await _lg_client.connect()
        if _lg_client.client_key and _lg_client.client_key != client_key:
            fd = os.open(LG_TV_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as key_file:
                key_file.write(_lg_client.client_key)

    return _lg_client


# --- Device cache ---

def load_cache() -> dict:
    if CACHE_FILE.exists():
        return json.loads(CACHE_FILE.read_text())
    return {}


def save_cache(cache: dict):
    CACHE_FILE.write_text(json.dumps(cache, indent=2))


# --- ADB helpers ---

def adb_shell(address: str, *args: str) -> str:
    """Pass fixed ADB arguments and quote each device-side shell argument."""
    result = subprocess.run(
        ["adb", "-s", address, "shell", shlex.join(args)],
        capture_output=True, text=True, timeout=10, check=True,
    )
    return result.stdout.strip()


def ensure_adb_connected() -> str:
    """Connect only to the operator-configured, authorized device."""
    if not re.fullmatch(r"[A-Za-z0-9.-]+:\d{1,5}", FIRE_TV_ADDRESS):
        return "ERROR: Set FIRE_TV_ADDRESS to the authorized TV's address and port."
    result = subprocess.run(
        ["adb", "connect", FIRE_TV_ADDRESS],
        capture_output=True, text=True, timeout=10,
    )
    if result.stdout.strip().startswith(("connected to ", "already connected to ")):
        return FIRE_TV_ADDRESS
    return "ERROR: Could not connect. Check the device address and approve ADB on the TV."


# --- Bonjour discovery ---

def discover_devices(scan_seconds: int = 10) -> list[dict]:
    proc = subprocess.Popen(
        ["dns-sd", "-B", "_airplay._tcp", "local"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(scan_seconds)
    proc.kill()
    output = proc.stdout.read()

    devices = []
    seen = set()
    for line in output.strip().split("\n"):
        parts = line.split()
        if len(parts) >= 7 and parts[1] == "Add":
            name = " ".join(parts[6:])
            if name not in seen:
                seen.add(name)
                devices.append({"name": name})
    return devices


# --- AppleScript helpers (for AirPlay screen mirroring) ---

def run_applescript(script: str) -> str:
    result = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def find_device_mac(device_name: str) -> str | None:
    cache = load_cache()
    device_name_lower = device_name.lower()
    for key, val in cache.items():
        if device_name_lower in key.lower() and re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", str(val), re.I):
            return val

    devices = discover_devices(15)
    for dev in devices:
        if device_name_lower in dev["name"].lower():
            escaped = dev["name"].replace(" ", "\\032")
            query = f"{escaped}._airplay._tcp.local"
            proc = subprocess.Popen(
                ["dns-sd", "-Q", query, "TXT"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(5)
            proc.kill()
            output = proc.stdout.read()
            hex_match = re.search(r"bytes:\s*((?:[0-9A-Fa-f]{2}\s*)+)", output)
            if hex_match:
                try:
                    decoded = bytes.fromhex(hex_match.group(1).replace(" ", "")).decode("ascii", errors="ignore")
                    mac_match = re.search(r"deviceid=((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})(?:\b|$)", decoded)
                    if mac_match:
                        mac = mac_match.group(1).upper()
                        cache[dev["name"]] = mac
                        save_cache(cache)
                        return mac
                except Exception:
                    pass
    return None


def click_screen_mirror_device(mac: str) -> str:
    ax_id = f"screen-mirroring-device-AirPlay:{mac}"
    script = f"""
    tell application "System Events"
        tell process "ControlCenter"
            key code 53
            delay 0.3
            set ccItem to first menu bar item of menu bar 1 whose description is "Control Center"
            click ccItem
            delay 1.0
            set w to window 1
            set topGroup to group 1 of w
            set mirrorChk to first checkbox of topGroup whose value of attribute "AXIdentifier" is "controlcenter-screen-mirroring"
            click mirrorChk
            delay 3.0
            set panelGroup to group 1 of window 1
            set scrollArea to scroll area 1 of panelGroup
            set deviceGroup to group 1 of scrollArea
            set foundDevice to false
            repeat with elem in UI elements of deviceGroup
                set ident to ""
                try
                    set ident to value of attribute "AXIdentifier" of elem
                end try
                if ident is "{ax_id}" then
                    click elem
                    set foundDevice to true
                    exit repeat
                end if
            end repeat
            if not foundDevice then
                key code 53
                key code 53
                error "Device not found in Screen Mirroring panel."
            end if
        end tell
    end tell
    return "Connected"
    """
    return run_applescript(script)


# --- MCP Tool definitions ---

@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="list_devices",
            description="Scan the network for AirPlay devices and check Fire TV ADB connection status.",
            inputSchema={
                "type": "object",
                "properties": {
                    "scan_seconds": {
                        "type": "integer",
                        "description": "Bonjour scan duration in seconds (default 10).",
                        "default": 10,
                    }
                },
                "required": [],
            },
        ),
        types.Tool(
            name="connect_fire_tv",
            description="Connect to Fire TV via ADB. Auto-discovers IP via Bonjour if needed.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="open_app",
            description=(
                "Open a streaming app on Fire TV. Supported: youtube, disney+, "
                "prime video, max/hbo, netflix, hulu, peacock, tubi, plex."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "App name (e.g. 'youtube', 'disney+', 'netflix', 'max').",
                    }
                },
                "required": ["app_name"],
            },
        ),
        types.Tool(
            name="play_youtube",
            description=(
                "Search YouTube and play a video on Fire TV. "
                "Accepts a search query or direct YouTube URL."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "YouTube search query or URL (e.g. 'lofi hip hop', 'https://youtube.com/watch?v=...').",
                    }
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="search_in_app",
            description=(
                "Type a search query into the currently open app on Fire TV. "
                "Opens the search/keyboard UI and types the text."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The search text to type.",
                    }
                },
                "required": ["text"],
            },
        ),
        types.Tool(
            name="remote_control",
            description=(
                "Send remote control commands to Fire TV. "
                "Keys: up, down, left, right, select/enter, back, home, "
                "play/pause, stop, forward, rewind, volume_up, volume_down, mute, power. "
                "Can send multiple keys in sequence."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of key names to press in sequence (e.g. ['down', 'down', 'select']).",
                    },
                    "delay": {
                        "type": "number",
                        "description": "Delay between key presses in seconds (default 0.3).",
                        "default": 0.3,
                    },
                },
                "required": ["keys"],
            },
        ),
        types.Tool(
            name="screenshot_tv",
            description=(
                "Take a screenshot of the Fire TV screen and return it as base64 PNG. "
                "Use this to see what's currently displayed on the TV."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="open_url",
            description=(
                "Open a URL in the Fire TV's Silk browser. "
                "Use this to browse websites, watch web videos, or navigate to any URL on the TV."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to open (e.g. 'https://google.com').",
                    }
                },
                "required": ["url"],
            },
        ),
        types.Tool(
            name="start_screen_mirror",
            description=(
                "Start AirPlay screen mirroring from Mac to a named device. "
                "Use this to mirror the Mac desktop to a TV."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "device_name": {
                        "type": "string",
                        "description": "AirPlay device name (partial match OK).",
                    }
                },
                "required": ["device_name"],
            },
        ),
        types.Tool(
            name="stop_screen_mirror",
            description="Stop AirPlay screen mirroring.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        # --- LG webOS TV tools ---
        types.Tool(
            name="lg_power_on",
            description=(
                "Turn on the LG TV using Wake-on-LAN. "
                "The TV must have 'Turn on via Wi-Fi' / 'Mobile TV On' enabled in settings. "
                "Wait ~10 seconds after calling this before trying to connect."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="lg_connect",
            description=(
                "Connect to the LG webOS TV. First time requires accepting a prompt on the TV. "
                "Must be called before other lg_ commands."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="lg_open_app",
            description=(
                "Open an app on the LG TV. Supported: youtube, netflix, disney+, "
                "prime video, max/hbo, hulu, peacock, apple tv, browser."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "App name (e.g. 'youtube', 'netflix', 'disney+').",
                    }
                },
                "required": ["app_name"],
            },
        ),
        types.Tool(
            name="lg_play_youtube",
            description="Play a YouTube video on the LG TV by video ID or URL.",
            inputSchema={
                "type": "object",
                "properties": {
                    "video_id": {
                        "type": "string",
                        "description": "YouTube video ID or full URL.",
                    }
                },
                "required": ["video_id"],
            },
        ),
        types.Tool(
            name="lg_open_url",
            description="Open a URL in the LG TV's built-in web browser.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to open.",
                    }
                },
                "required": ["url"],
            },
        ),
        types.Tool(
            name="lg_remote",
            description=(
                "Send remote control commands to the LG TV. "
                "Keys: up, down, left, right, ok/select/enter, back, home, "
                "play, pause, volume_up, volume_down, mute, power_off."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of keys to press (e.g. ['down', 'down', 'ok']).",
                    }
                },
                "required": ["keys"],
            },
        ),
        types.Tool(
            name="lg_screenshot",
            description="Take a screenshot of the LG TV screen.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="lg_set_volume",
            description="Set the LG TV volume to a specific level (0-100).",
            inputSchema={
                "type": "object",
                "properties": {
                    "level": {
                        "type": "integer",
                        "description": "Volume level (0-100).",
                    }
                },
                "required": ["level"],
            },
        ),
    ]


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent | types.ImageContent]:
    try:
        if name == "list_devices":
            return [types.TextContent(type="text", text=_list_devices(arguments.get("scan_seconds", 10)))]
        elif name == "connect_fire_tv":
            return [types.TextContent(type="text", text=_connect_fire_tv())]
        elif name == "open_app":
            return [types.TextContent(type="text", text=_open_app(arguments["app_name"]))]
        elif name == "play_youtube":
            return [types.TextContent(type="text", text=_play_youtube(arguments["query"]))]
        elif name == "search_in_app":
            return [types.TextContent(type="text", text=_search_in_app(arguments["text"]))]
        elif name == "remote_control":
            return [types.TextContent(type="text", text=_remote_control(arguments["keys"], arguments.get("delay", 0.3)))]
        elif name == "screenshot_tv":
            return _screenshot_tv()
        elif name == "open_url":
            return [types.TextContent(type="text", text=_open_url(arguments["url"]))]
        elif name == "start_screen_mirror":
            return [types.TextContent(type="text", text=_start_screen_mirror(arguments["device_name"]))]
        elif name == "stop_screen_mirror":
            return [types.TextContent(type="text", text=_stop_screen_mirror())]
        # LG TV tools
        elif name == "lg_power_on":
            return [types.TextContent(type="text", text=await _lg_power_on())]
        elif name == "lg_connect":
            return [types.TextContent(type="text", text=await _lg_connect())]
        elif name == "lg_open_app":
            return [types.TextContent(type="text", text=await _lg_open_app(arguments["app_name"]))]
        elif name == "lg_play_youtube":
            return [types.TextContent(type="text", text=await _lg_play_youtube(arguments["video_id"]))]
        elif name == "lg_open_url":
            return [types.TextContent(type="text", text=await _lg_open_url(arguments["url"]))]
        elif name == "lg_remote":
            return [types.TextContent(type="text", text=await _lg_remote(arguments["keys"]))]
        elif name == "lg_screenshot":
            return await _lg_screenshot()
        elif name == "lg_set_volume":
            return [types.TextContent(type="text", text=await _lg_set_volume(arguments["level"]))]
        else:
            raise ValueError(f"Unknown tool: {name}")
    except Exception as e:
        return [types.TextContent(type="text", text=f"Error: {e}")]


# --- Tool implementations ---

def _list_devices(scan_seconds: int) -> str:
    lines = []

    # Check ADB status
    addr = ensure_adb_connected()
    if "ERROR" not in addr:
        model = adb_shell(addr, "getprop", "ro.product.model")
        lines.append(f"Fire TV: Connected via ADB ({addr}, model: {model})")
    else:
        lines.append(f"Fire TV: Not connected ({addr})")

    # Bonjour scan
    devices = discover_devices(scan_seconds)
    hostname = subprocess.run(["hostname"], capture_output=True, text=True).stdout.strip()
    mac_name = hostname.replace(".local", "").replace("-", " ").lower()
    filtered = [d for d in devices if mac_name not in d["name"].lower().replace("\u2019", "'").replace("'", "").replace("-", " ")]

    if filtered:
        lines.append("\nAirPlay devices on network:")
        for d in filtered:
            lines.append(f"  - {d['name']}")

    return "\n".join(lines)


def _connect_fire_tv() -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr
    model = adb_shell(addr, "getprop", "ro.product.model")
    return f"Connected to Fire TV at {addr} (model: {model})"


def _open_app(app_name: str) -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr

    package = APPS.get(app_name.lower())
    if not package:
        return f"Unknown app '{app_name}'. Supported: {', '.join(sorted(set(APPS.values())))}"

    adb_shell(addr, "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")
    return f"Opened {app_name} ({package}) on Fire TV."


def _open_url(url: str) -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr
    if urlsplit(url).scheme not in {"http", "https"}:
        return "Only HTTP and HTTPS URLs are supported."
    adb_shell(addr, "am", "start", "-a", "android.intent.action.VIEW", "-d", url, "com.amazon.cloud9")
    return f"Opened {url} in Silk browser on Fire TV."


def _play_youtube(query: str) -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr

    parsed = urlsplit(query)
    if parsed.scheme in {"http", "https"} and parsed.hostname in {"youtube.com", "www.youtube.com", "youtu.be"}:
        url = query
    else:
        url = "https://www.youtube.com/results?" + urlencode({"search_query": query})
    adb_shell(addr, "am", "start", "-a", "android.intent.action.VIEW", "-d", url)
    return f"Opened YouTube for: {query}"


def _search_in_app(text: str) -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr

    adb_shell(addr, "input", "keyevent", "KEYCODE_SEARCH")
    time.sleep(1)
    adb_shell(addr, "input", "text", text.replace(" ", "%s"))
    time.sleep(0.5)
    return f"Typed '{text}' into search."


def _remote_control(keys: list[str], delay: float = 0.3) -> str:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return addr

    results = []
    for key in keys:
        keycode = KEYS.get(key.lower())
        if not keycode:
            results.append(f"Unknown key: {key}")
            continue
        adb_shell(addr, "input", "keyevent", keycode)
        results.append(f"Pressed {key}")
        time.sleep(delay)

    return ", ".join(results)


def _screenshot_tv() -> list[types.TextContent | types.ImageContent]:
    addr = ensure_adb_connected()
    if "ERROR" in addr:
        return [types.TextContent(type="text", text=addr)]

    # Capture screenshot via ADB
    result = subprocess.run(
        ["adb", "-s", addr, "exec-out", "screencap", "-p"],
        capture_output=True, timeout=10,
    )
    if result.returncode != 0 or not result.stdout:
        return [types.TextContent(type="text", text=f"Screenshot failed: {result.stderr.decode()}")]

    # Save locally and return as base64
    SCREENSHOT_PATH.write_bytes(result.stdout)
    b64 = base64.b64encode(result.stdout).decode("ascii")

    return [
        types.ImageContent(type="image", data=b64, mimeType="image/png"),
        types.TextContent(type="text", text=f"Screenshot saved to {SCREENSHOT_PATH}"),
    ]


def _start_screen_mirror(device_name: str) -> str:
    mac = find_device_mac(device_name)
    if not mac:
        devices = discover_devices(15)
        available = [d["name"] for d in devices]
        return (
            f"Could not find '{device_name}'.\n"
            f"Available: {', '.join(available) if available else 'none found'}"
        )
    click_screen_mirror_device(mac)
    return f"Screen mirroring started to '{device_name}'."


def _stop_screen_mirror() -> str:
    script = """
    tell application "System Events"
        tell process "ControlCenter"
            key code 53
            delay 0.3
            set ccItem to first menu bar item of menu bar 1 whose description is "Control Center"
            click ccItem
            delay 1.0
            set w to window 1
            set topGroup to group 1 of w
            set mirrorChk to first checkbox of topGroup whose value of attribute "AXIdentifier" is "controlcenter-screen-mirroring"
            click mirrorChk
            delay 3.0
            set panelGroup to group 1 of window 1
            set scrollArea to scroll area 1 of panelGroup
            set deviceGroup to group 1 of scrollArea
            set foundDevice to false
            repeat with elem in UI elements of deviceGroup
                try
                    if (role of elem is "AXCheckBox") and (value of elem is 1) then
                        click elem
                        set foundDevice to true
                        exit repeat
                    end if
                end try
            end repeat
            if not foundDevice then
                key code 53
                key code 53
                return "No active session."
            end if
        end tell
    end tell
    return "Disconnected"
    """
    return run_applescript(script)


# --- LG TV tool implementations ---

LG_BUTTON_MAP = {
    "up": "UP", "down": "DOWN", "left": "LEFT", "right": "RIGHT",
    "ok": "ENTER", "select": "ENTER", "enter": "ENTER",
    "back": "BACK", "home": "HOME", "exit": "EXIT",
    "play": "PLAY", "pause": "PAUSE", "stop": "STOP",
    "rewind": "REWIND", "forward": "FASTFORWARD",
    "volume_up": "VOLUMEUP", "volume_down": "VOLUMEDOWN",
    "mute": "MUTE", "channel_up": "CHANNELUP", "channel_down": "CHANNELDOWN",
    "red": "RED", "green": "GREEN", "blue": "BLUE", "yellow": "YELLOW",
    "0": "0", "1": "1", "2": "2", "3": "3", "4": "4",
    "5": "5", "6": "6", "7": "7", "8": "8", "9": "9",
}


async def _lg_power_on() -> str:
    if not LG_TV_MACS:
        return "Set LG_TV_MACS to your LG TV's network MAC for Wake-on-LAN."
    # Try aiowebostv power_on (sends WoL internally)
    cache = load_cache()
    ip = cache.get("lg_tv_ip") or LG_TV_HOST
    client_key = None
    if LG_TV_KEY_FILE.exists():
        client_key = LG_TV_KEY_FILE.read_text().strip() or None
    client = WebOsClient(ip, client_key=client_key)
    for mac in LG_TV_MACS:
        try:
            await client.power_on(mac)
        except Exception:
            pass
    # Also send raw WoL as fallback
    _wake_lg_tv()
    return "Wake-on-LAN packets sent to LG TV. Wait ~10 seconds, then call lg_connect."


async def _lg_connect() -> str:
    try:
        client = await get_lg_client()
        apps = await client.get_apps()
        app_names = [a["title"] for a in apps[:10]]
        return f"Connected to LG TV at {LG_TV_IP}. Available apps include: {', '.join(app_names)}..."
    except Exception as e:
        return f"Failed to connect to LG TV: {e}. Make sure the TV is on and accept the pairing prompt."


async def _lg_open_app(app_name: str) -> str:
    client = await get_lg_client()
    app_id = LG_APPS.get(app_name.lower())

    if not app_id:
        # Try to find by searching installed apps
        apps = await client.get_apps()
        for a in apps:
            if app_name.lower() in a["title"].lower():
                app_id = a["id"]
                break

    if not app_id:
        apps = await client.get_apps()
        available = [f"{a['title']} ({a['id']})" for a in apps[:20]]
        return f"Unknown app '{app_name}'. Available: {', '.join(available)}"

    await client.launch_app(app_id)
    return f"Opened {app_name} ({app_id}) on LG TV."


async def _lg_play_youtube(video_id: str) -> str:
    client = await get_lg_client()

    # Extract video ID from URL if needed
    if "youtube.com" in video_id or "youtu.be" in video_id:
        match = re.search(r"(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})", video_id)
        if match:
            video_id = match.group(1)

    # Launch YouTube with the video via contentTarget param
    await client.launch_app_with_params(
        "youtube.leanback.v4",
        {"contentTarget": f"https://www.youtube.com/tv#/watch?v={video_id}"}
    )
    return f"Playing YouTube video {video_id} on LG TV."


async def _lg_open_url(url: str) -> str:
    client = await get_lg_client()
    await client.launch_app_with_params(
        "com.webos.app.browser",
        {"target": url}
    )
    return f"Opened {url} on LG TV browser."


async def _lg_remote(keys: list[str]) -> str:
    client = await get_lg_client()
    results = []
    for key in keys:
        button_name = LG_BUTTON_MAP.get(key.lower())
        if not button_name:
            # Special cases that use dedicated methods
            if key.lower() == "power_off":
                await client.power_off()
                results.append("Powered off")
            else:
                results.append(f"Unknown key: {key}")
            continue
        await client.button(button_name)
        results.append(f"Pressed {key}")
        await asyncio.sleep(0.3)
    return ", ".join(results)


async def _lg_screenshot() -> list[types.TextContent | types.ImageContent]:
    try:
        client = await get_lg_client()
        img_bytes = await client.get_screenshot()
        LG_TV_SCREENSHOT.write_bytes(img_bytes)
        b64 = base64.b64encode(img_bytes).decode("ascii")
        return [
            types.ImageContent(type="image", data=b64, mimeType="image/png"),
            types.TextContent(type="text", text=f"Screenshot saved to {LG_TV_SCREENSHOT}"),
        ]
    except Exception as e:
        return [types.TextContent(type="text", text=f"Screenshot failed: {e}. This feature may not be supported on your TV model.")]


async def _lg_set_volume(level: int) -> str:
    client = await get_lg_client()
    await client.set_volume(level)
    return f"LG TV volume set to {level}."


async def main():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
