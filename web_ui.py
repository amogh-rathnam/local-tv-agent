#!/usr/bin/env python3
"""Loopback-only browser interface for the local TV agent."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
import uvicorn
from openai import AsyncOpenAI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SCRIPT_DIR = Path(__file__).parent
MLX_BASE_URL = os.environ.get("TV_MODEL_BASE_URL", "http://127.0.0.1:8080/v1")
MLX_MODEL = os.environ.get("TV_MODEL_NAME", "mlx-community/Qwen3.5-27B-4bit")
MCP_SERVER_CMD = [sys.executable, str(SCRIPT_DIR / "airplay_server.py")]
MCP_DEVICE_ENV = {key: os.environ[key] for key in ("FIRE_TV_ADDRESS", "LG_TV_HOST", "LG_TV_MACS") if key in os.environ}

WEB_PORT = 5555
WEB_ORIGINS = {f"http://{host}:{WEB_PORT}" for host in ("127.0.0.1", "localhost")}

SYSTEM_PROMPT = """\
You are a helpful local assistant called "Computa" running on this Mac. You can control \
the Fire TV and other AirPlay devices by calling tools. You can also see images — when \
you receive a screenshot from the TV, analyze it to understand what's displayed and help navigate.

When the user says "big screen" or "the big screen", they mean the LG webOS TV.

Capabilities:

LG TV ("big screen") tools:
- lg_power_on: turn on the LG TV via Wake-on-LAN
- lg_connect: connect to the LG TV (do this after power on, wait ~10s)
- lg_open_app: launch an app on the LG TV (youtube, netflix, disney+, prime video, max, hulu, etc.)
- lg_play_youtube: search and play YouTube videos on the LG TV
- lg_open_url: open a URL in the LG TV browser
- lg_remote: send remote keys to LG TV (up/down/left/right/enter/back/home/play/pause/volumeup/volumedown)
- lg_screenshot: take a screenshot of the LG TV
- lg_set_volume: set LG TV volume (0-100)

Fire TV tools:
- list_devices: scan network for AirPlay devices, check Fire TV ADB status
- connect_fire_tv: connect to Fire TV via ADB (auto-discovers IP)
- open_app: launch apps on Fire TV
- play_youtube: search and play YouTube videos on Fire TV
- open_url: open a URL in the Fire TV browser
- search_in_app: type search text into the current app on Fire TV
- remote_control: send remote keys to Fire TV
- screenshot_tv: take a screenshot of the Fire TV

Other:
- start_screen_mirror / stop_screen_mirror: AirPlay screen mirroring from Mac to TV

When the user says "big screen", "the telly", "the TV", or just asks to play something, default to the LG TV.

When the user asks to play something on the LG TV:
1. Call lg_power_on first if the TV might be off
2. Wait a moment, then call lg_connect
3. Use lg_open_app or lg_play_youtube to launch content
4. Use lg_remote to navigate menus
5. Use lg_screenshot to see what's displayed and verify

When you receive a screenshot, describe what you see and suggest next actions.

Keep responses concise — the user is on a phone and may be listening via text-to-speech.

IMPORTANT: Always USE the tools by calling them — never just describe or mention tool names \
in your text response. When the user asks you to do something, call the appropriate tool \
function immediately. Do not ask for permission, just do it.
"""


# ── MCP session management ──────────────────────────────────────────

mcp_session: ClientSession | None = None
mcp_tools: list = []
openai_tools: list = []
_mcp_cleanup = None


def mcp_tools_to_openai(tools) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.inputSchema,
            },
        }
        for t in tools
    ]


def build_tool_result_content(result) -> list[dict] | str:
    parts = []
    has_image = False
    for block in result.content:
        if hasattr(block, "text"):
            parts.append({"type": "text", "text": block.text})
        elif hasattr(block, "data") and hasattr(block, "mimeType"):
            has_image = True
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{block.mimeType};base64,{block.data}"},
            })
    if has_image:
        return parts
    return "\n".join(p["text"] for p in parts)


async def start_mcp():
    global mcp_session, mcp_tools, openai_tools, _mcp_cleanup
    server_params = StdioServerParameters(
        command=MCP_SERVER_CMD[0], args=MCP_SERVER_CMD[1:], env=MCP_DEVICE_ENV
    )
    read_stream, write_stream = await _open_mcp(server_params)
    mcp_session = ClientSession(read_stream, write_stream)
    await mcp_session.__aenter__()
    await mcp_session.initialize()
    mcp_tools = (await mcp_session.list_tools()).tools
    openai_tools = mcp_tools_to_openai(mcp_tools)
    print(f"MCP ready — tools: {[t.name for t in mcp_tools]}")


async def _open_mcp(params):
    """Open MCP stdio client and return streams (keeps process alive)."""
    ctx = stdio_client(params)
    global _mcp_cleanup
    _mcp_cleanup = ctx
    read, write = await ctx.__aenter__()
    return read, write


@asynccontextmanager
async def lifespan(app: FastAPI):
    await start_mcp()
    try:
        yield
    finally:
        if mcp_session:
            await mcp_session.__aexit__(None, None, None)
        if _mcp_cleanup:
            await _mcp_cleanup.__aexit__(None, None, None)


# ── FastAPI app ─────────────────────────────────────────────────────

app = FastAPI(lifespan=lifespan)
llm = AsyncOpenAI(base_url=MLX_BASE_URL, api_key="local")

_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def strip_thinking(text: str) -> str:
    """Remove <think>...</think> blocks from model output."""
    return _THINK_RE.sub("", text).strip()


@app.get("/")
async def index():
    return HTMLResponse(HTML_PAGE)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    if ws.headers.get("origin") not in WEB_ORIGINS:
        await ws.close(code=1008)
        return
    await ws.accept()
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    try:
        while True:
            data = await ws.receive_json()
            user_text = data.get("text", "").strip()
            if not user_text:
                continue

            messages.append({"role": "user", "content": user_text})

            # Agent loop
            while True:
                response = await llm.chat.completions.create(
                    model=MLX_MODEL,
                    messages=messages,
                    tools=openai_tools,
                    tool_choice="auto",
                )
                msg = response.choices[0].message

                if not msg.tool_calls:
                    text = strip_thinking(msg.content or "")
                    messages.append({"role": "assistant", "content": text})
                    await ws.send_json({"type": "reply", "text": text})
                    break

                # Execute tool calls
                messages.append(msg)
                for tc in msg.tool_calls:
                    fn_name = tc.function.name
                    fn_args = json.loads(tc.function.arguments)
                    await ws.send_json({
                        "type": "tool",
                        "text": f"Running {fn_name}...",
                    })

                    result = await mcp_session.call_tool(fn_name, fn_args)
                    content = build_tool_result_content(result)

                    # Send text portions to client
                    if isinstance(content, str):
                        tool_text = content
                    else:
                        tool_text = " ".join(
                            p["text"] for p in content if p.get("type") == "text"
                        )
                    await ws.send_json({
                        "type": "tool_result",
                        "text": f"{fn_name}: {tool_text[:200]}",
                    })

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": content,
                    })

    except WebSocketDisconnect:
        pass


# ── HTML/JS/CSS (single-page, mobile-first) ────────────────────────

HTML_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>TV Agent</title>
<style>
  :root {
    --bg: #0a0a0a; --surface: #1a1a1a; --border: #2a2a2a;
    --text: #e0e0e0; --muted: #888; --accent: #6C63FF; --accent2: #4CAF50;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { height: 100%; overflow: hidden; }
  body {
    font-family: -apple-system, system-ui, sans-serif;
    background: var(--bg); color: var(--text);
    display: flex; flex-direction: column;
  }

  /* Header */
  header {
    padding: 12px 16px; background: var(--surface);
    border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 10px;
    padding-top: max(12px, env(safe-area-inset-top));
  }
  header h1 { font-size: 18px; font-weight: 600; }
  #status-label {
    font-size: 12px; font-weight: 500; flex-shrink: 0;
    padding: 2px 8px; border-radius: 8px;
    background: rgba(255,255,255,0.1);
  }

  /* Chat area */
  #chat {
    flex: 1; overflow-y: auto; padding: 16px;
    display: flex; flex-direction: column; gap: 12px;
    -webkit-overflow-scrolling: touch;
  }
  .msg {
    max-width: 85%; padding: 10px 14px;
    border-radius: 16px; font-size: 15px; line-height: 1.4;
    word-wrap: break-word;
  }
  .msg.user {
    align-self: flex-end; background: var(--accent);
    color: #fff; border-bottom-right-radius: 4px;
  }
  .msg.assistant {
    align-self: flex-start; background: var(--surface);
    border: 1px solid var(--border); border-bottom-left-radius: 4px;
  }
  .msg.tool {
    align-self: flex-start; background: transparent;
    border: 1px solid var(--border); color: var(--muted);
    font-size: 13px; padding: 6px 12px; border-radius: 10px;
  }

  /* Input area */
  #input-area {
    padding: 10px 12px; background: var(--surface);
    border-top: 1px solid var(--border);
    display: flex; gap: 8px; align-items: flex-end;
    padding-bottom: max(10px, env(safe-area-inset-bottom));
  }
  #text-input {
    flex: 1; background: var(--bg); border: 1px solid var(--border);
    border-radius: 20px; padding: 10px 16px; color: var(--text);
    font-size: 16px; outline: none; resize: none;
    max-height: 100px; line-height: 1.4;
  }
  #text-input::placeholder { color: var(--muted); }

  .btn {
    width: 44px; height: 44px; border-radius: 50%;
    border: none; cursor: pointer; display: flex;
    align-items: center; justify-content: center;
    flex-shrink: 0; transition: transform 0.1s;
  }
  .btn:active { transform: scale(0.9); }
  #send-btn { background: var(--accent); }
  #mic-btn { background: var(--surface); border: 2px solid var(--border); }
  #mic-btn.listening {
    border-color: var(--accent); background: rgba(108,99,255,0.2);
    animation: pulse 1.5s infinite;
  }
  #mic-btn.always-on {
    border-color: var(--accent); background: rgba(108,99,255,0.35);
    animation: pulse 1.5s infinite;
  }
  #mic-label {
    position: absolute; top: -20px; left: 50%; transform: translateX(-50%);
    font-size: 10px; color: var(--muted); white-space: nowrap; display: none;
  }
  .mic-wrap.active #mic-label { display: block; }
  .mic-wrap { position: relative; }
  @keyframes pulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(108,99,255,0.3); }
    50% { box-shadow: 0 0 0 10px rgba(108,99,255,0); }
  }

  /* Speaker toggle */
  #speaker-btn {
    position: absolute; right: 16px; top: 50%; transform: translateY(-50%);
    background: none; border: none; cursor: pointer; padding: 4px;
  }
  header { position: relative; }

  /* SVG icons */
  svg { fill: currentColor; }
</style>
</head>
<body>

<header>
  <span id="status-label">Offline</span>
  <h1>Computa</h1>
  <button id="speaker-btn" title="Toggle voice replies">
    <svg width="22" height="22" viewBox="0 0 24 24"><path id="speaker-icon" d="M3 9v6h4l5 5V4L7 9H3zm13.5 3c0-1.77-1.02-3.29-2.5-4.03v8.05c1.48-.73 2.5-2.25 2.5-4.02zM14 3.23v2.06c2.89.86 5 3.54 5 6.71s-2.11 5.85-5 6.71v2.06c4.01-.91 7-4.49 7-8.77s-2.99-7.86-7-8.77z" fill="#e0e0e0"/></svg>
  </button>
</header>

<div id="chat"></div>

<div id="input-area">
  <div class="mic-wrap">
    <span id="mic-label">Listening...</span>
    <button class="btn" id="mic-btn" title="Voice input">
      <svg width="22" height="22" viewBox="0 0 24 24"><path d="M12 14c1.66 0 3-1.34 3-3V5c0-1.66-1.34-3-3-3S9 3.34 9 5v6c0 1.66 1.34 3 3 3zm-1-9c0-.55.45-1 1-1s1 .45 1 1v6c0 .55-.45 1-1 1s-1-.45-1-1V5zm6 6c0 2.76-2.24 5-5 5s-5-2.24-5-5H5c0 3.53 2.61 6.43 6 6.92V21h2v-3.08c3.39-.49 6-3.39 6-6.92h-2z" fill="#e0e0e0"/></svg>
    </button>
  </div>
  <textarea id="text-input" rows="1" placeholder="Say 'hey computa' or type..."></textarea>
  <button class="btn" id="send-btn" title="Send">
    <svg width="22" height="22" viewBox="0 0 24 24"><path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z" fill="#fff"/></svg>
  </button>
</div>

<script>
const chat = document.getElementById('chat');
const input = document.getElementById('text-input');
const sendBtn = document.getElementById('send-btn');
const micBtn = document.getElementById('mic-btn');
const statusLabel = document.getElementById('status-label');
const speakerBtn = document.getElementById('speaker-btn');
const speakerIcon = document.getElementById('speaker-icon');

let ws, voiceEnabled = true, recognition;

// ── WebSocket ───────────────────────────────────────────────────
function connect() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onopen = () => { statusLabel.textContent = 'Connected'; };
  ws.onclose = () => {
    statusLabel.textContent = 'Offline';
    setTimeout(connect, 2000);
  };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === 'reply') {
      addMsg(msg.text, 'assistant');
      if (voiceEnabled) speak(msg.text);
    } else if (msg.type === 'tool' || msg.type === 'tool_result') {
      addMsg(msg.text, 'tool');
    }
  };
}
connect();

// ── Chat UI ─────────────────────────────────────────────────────
function addMsg(text, role) {
  const div = document.createElement('div');
  div.className = `msg ${role}`;
  div.textContent = text;
  chat.appendChild(div);
  chat.scrollTop = chat.scrollHeight;
}

function send() {
  const text = input.value.trim();
  if (!text || !ws || ws.readyState !== 1) return;
  addMsg(text, 'user');
  ws.send(JSON.stringify({ text }));
  input.value = '';
  input.style.height = 'auto';
}

sendBtn.addEventListener('click', send);
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
});
// Auto-resize textarea
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 100) + 'px';
});

// ── Voice input (Web Speech API) ────────────────────────────────
//
// Tap mic       = push-to-talk (speak, auto-sends when you stop)
// Double-tap    = toggle always-listening "hey computa" wake word mode
//
const WAKE = /^hey\s+comput[ae](r)?\b[,.]?\s*/i;
const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let alwaysListen = false;
let pttActive = false;  // push-to-talk in progress
const micLabel = document.getElementById('mic-label');
const micWrap = micBtn.parentElement;

if (SpeechRecognition) {
  recognition = new SpeechRecognition();
  recognition.interimResults = true;
  recognition.lang = 'en-US';

  function startPTT() {
    // Push-to-talk: one shot, auto-stops
    pttActive = true;
    recognition.continuous = false;
    speechSynthesis.cancel();
    try { recognition.start(); } catch(e) {}
    micBtn.classList.add('listening');
    micWrap.classList.add('active');
    micLabel.textContent = 'Speak now...';
  }

  function startAlwaysListen() {
    alwaysListen = true;
    recognition.continuous = true;
    speechSynthesis.cancel();
    try { recognition.start(); } catch(e) {}
    micBtn.classList.remove('listening');
    micBtn.classList.add('always-on');
    micWrap.classList.add('active');
    micLabel.textContent = 'Say "hey computa"';
  }

  function stopAll() {
    alwaysListen = false;
    pttActive = false;
    try { recognition.stop(); } catch(e) {}
    micBtn.classList.remove('listening', 'always-on');
    micWrap.classList.remove('active');
    input.value = '';
  }

  recognition.onresult = (e) => {
    const latest = e.results[e.results.length - 1];
    const transcript = latest[0].transcript.trim();

    if (alwaysListen) {
      // Wake-word mode
      if (latest.isFinal) {
        const match = transcript.match(WAKE);
        if (match) {
          const command = transcript.slice(match[0].length).trim();
          if (command) {
            speechSynthesis.cancel();
            input.value = command;
            send();
          }
        }
      }
    } else {
      // Push-to-talk mode: show live transcript, send when final
      input.value = transcript;
      if (latest.isFinal && transcript) {
        send();
      }
    }
  };

  recognition.onend = () => {
    if (alwaysListen) {
      // Keep listening for wake word
      setTimeout(() => { try { recognition.start(); } catch(e) {} }, 200);
    } else {
      // PTT finished — send whatever we have
      pttActive = false;
      micBtn.classList.remove('listening');
      micWrap.classList.remove('active');
      const pending = input.value.trim();
      if (pending) send();
    }
  };

  recognition.onerror = (e) => {
    if (alwaysListen && e.error !== 'not-allowed') {
      setTimeout(() => { try { recognition.start(); } catch(e) {} }, 500);
    } else {
      pttActive = false;
      micBtn.classList.remove('listening', 'always-on');
      micWrap.classList.remove('active');
    }
  };

  // Single tap = push-to-talk, double tap = toggle always-listen
  let tapCount = 0, tapTimer;
  micBtn.addEventListener('click', () => {
    tapCount++;
    if (tapCount === 1) {
      tapTimer = setTimeout(() => {
        tapCount = 0;
        // Single tap
        if (alwaysListen) {
          stopAll();
        } else if (pttActive) {
          // Tap again to stop early and send
          try { recognition.stop(); } catch(e) {}
        } else {
          startPTT();
        }
      }, 300);
    } else if (tapCount >= 2) {
      clearTimeout(tapTimer);
      tapCount = 0;
      // Double tap — toggle always-listen
      if (alwaysListen) {
        stopAll();
      } else {
        if (pttActive) { try { recognition.stop(); } catch(e) {} pttActive = false; }
        startAlwaysListen();
      }
    }
  });
} else {
  micBtn.parentElement.style.display = 'none';
}

// ── Voice output (TTS) ─────────────────────────────────────────
function speak(text) {
  if (!('speechSynthesis' in window)) return;
  speechSynthesis.cancel();
  const utt = new SpeechSynthesisUtterance(text);
  utt.rate = 1.05;
  // Resume listening after TTS finishes (if in always-listen mode)
  utt.onend = () => {
    if (alwaysListen) {
      try { recognition.start(); } catch(e) {}
    }
  };
  speechSynthesis.speak(utt);
}

// Speaker toggle
speakerBtn.addEventListener('click', () => {
  voiceEnabled = !voiceEnabled;
  speakerIcon.setAttribute('fill', voiceEnabled ? '#e0e0e0' : '#555');
  if (!voiceEnabled) speechSynthesis.cancel();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=WEB_PORT)
