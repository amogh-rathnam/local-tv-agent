# Local TV Agent

[![Checks](https://github.com/amogh-rathnam/local-tv-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/amogh-rathnam/local-tv-agent/actions/workflows/ci.yml)

A macOS assistant that turns chat commands into TV remote actions. The MCP server exposes fixed tools for browsing apps, sending remote keys, and capturing screenshots on an explicitly configured Fire TV or a paired LG webOS TV. A local OpenAI-compatible model can drive the tools from the terminal or a browser.

## Set up

Requires macOS and Python 3.11+. Install Android Platform Tools for Fire TV. Turn on ADB debugging only on your own TV and approve the Mac on the TV. LG webOS shows a pairing request on first connection.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

export FIRE_TV_ADDRESS=192.0.2.10:5555  # replace with your TV's address
export TV_MODEL_BASE_URL=http://127.0.0.1:8080/v1
export TV_MODEL_NAME=your-loaded-model
python agent.py
```

Start a compatible model server with tool calling enabled before running the agent. Vision-capable models can interpret screenshots. Use `python web_ui.py` and open http://127.0.0.1:5555 for the local browser interface. To use an MCP client directly, configure it to run `airplay_server.py` over stdio.

Optional settings are `LG_TV_HOST` for LG discovery and `LG_TV_MACS` for Wake-on-LAN. Screen Mirroring uses the macOS Control Center UI and may require Accessibility and Automation permission. The device cache, pairing key, and screenshots are written locally and ignored by Git.
