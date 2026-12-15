#!/usr/bin/env python3
"""
Local LLM agent — connects Qwen3.5-27B (vision + text + tool calling) to MCP tools.

Usage:
    python agent.py

Requires:
    - MLX server running:  ./start_mlx_server.sh
    - MCP server running:  started automatically by this script
"""

import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from openai import OpenAI
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MLX_BASE_URL = os.environ.get("TV_MODEL_BASE_URL", "http://127.0.0.1:8080/v1")
MLX_MODEL = os.environ.get("TV_MODEL_NAME", "mlx-community/Qwen3.5-27B-4bit")
MCP_SERVER_CMD = [sys.executable, str(Path(__file__).with_name("airplay_server.py"))]
MCP_DEVICE_ENV = {key: os.environ[key] for key in ("FIRE_TV_ADDRESS", "LG_TV_HOST", "LG_TV_MACS") if key in os.environ}
SCREENSHOT_PATH = Path(__file__).parent / "tv_screenshot.png"

SYSTEM_PROMPT = """\
You are a helpful local assistant running on this Mac. You can control the Fire TV \
and other AirPlay devices by calling tools. You can also see images — when you receive \
a screenshot from the TV, analyze it to understand what's displayed and help navigate.

Capabilities:
- list_devices: scan network for AirPlay devices, check Fire TV ADB status
- connect_fire_tv: connect to Fire TV via ADB (auto-discovers IP)
- open_app: launch apps on Fire TV (youtube, disney+, prime video, max, netflix, hulu, etc.)
- play_youtube: search and play YouTube videos on Fire TV (query or URL)
- open_url: open a URL in the Fire TV's Silk browser
- search_in_app: type search text into the current app on Fire TV
- remote_control: send remote keys (up/down/left/right/select/back/home/play/pause/volume_up/volume_down)
- screenshot_tv: take a screenshot of the Fire TV to see what's displayed
- start_screen_mirror / stop_screen_mirror: AirPlay screen mirroring from Mac to TV

When the user asks to play something:
1. If not connected, call connect_fire_tv first
2. Use play_youtube for YouTube content (search by description)
3. For other apps, use open_app then search_in_app
4. Use screenshot_tv to see the TV screen and help navigate
5. Use remote_control to navigate menus (up/down/left/right/select/back)
6. After taking actions, use screenshot_tv again to verify the result

When you receive a screenshot, describe what you see and suggest next actions.
"""


def mcp_tools_to_openai(mcp_tools) -> list[dict]:
    """Convert MCP tool definitions to OpenAI function calling format."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.inputSchema,
            },
        }
        for tool in mcp_tools
    ]


def build_tool_result_content(result) -> list[dict] | str:
    """
    Build message content from MCP tool result.
    Handles both text and image content blocks.
    Returns a list (for multimodal) or a string (text-only).
    """
    parts = []
    has_image = False

    for block in result.content:
        if hasattr(block, "text"):
            parts.append({"type": "text", "text": block.text})
        elif hasattr(block, "data") and hasattr(block, "mimeType"):
            # Image content from screenshot_tv
            has_image = True
            parts.append({
                "type": "image_url",
                "image_url": {
                    "url": f"data:{block.mimeType};base64,{block.data}",
                },
            })

    if has_image:
        return parts
    else:
        return "\n".join(p["text"] for p in parts)


async def run_agent():
    client = OpenAI(base_url=MLX_BASE_URL, api_key="local")

    server_params = StdioServerParameters(command=MCP_SERVER_CMD[0], args=MCP_SERVER_CMD[1:], env=MCP_DEVICE_ENV)

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            openai_tools = mcp_tools_to_openai(mcp_tools)

            print("\n=== Local Agent Ready ===")
            print(f"Model : {MLX_MODEL}")
            print(f"Tools : {[t.name for t in mcp_tools]}")
            print("Type 'quit' to exit.\n")

            messages = [{"role": "system", "content": SYSTEM_PROMPT}]

            while True:
                try:
                    user_input = input("You: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nGoodbye.")
                    break

                if user_input.lower() in ("quit", "exit", "q"):
                    print("Goodbye.")
                    break
                if not user_input:
                    continue

                messages.append({"role": "user", "content": user_input})

                # Agentic loop — keep going until no more tool calls
                while True:
                    response = client.chat.completions.create(
                        model=MLX_MODEL,
                        messages=messages,
                        tools=openai_tools,
                        tool_choice="auto",
                    )
                    msg = response.choices[0].message

                    # No tool calls — final answer
                    if not msg.tool_calls:
                        print(f"\nAssistant: {msg.content}\n")
                        messages.append({"role": "assistant", "content": msg.content})
                        break

                    # Execute each tool call
                    messages.append(msg)
                    for tool_call in msg.tool_calls:
                        fn_name = tool_call.function.name
                        fn_args = json.loads(tool_call.function.arguments)
                        print(f"  → Calling tool: {fn_name}({fn_args})")

                        result = await session.call_tool(fn_name, fn_args)
                        content = build_tool_result_content(result)

                        # Log text portions
                        if isinstance(content, str):
                            print(f"  ← Result: {content}")
                        else:
                            text_parts = [p["text"] for p in content if p["type"] == "text"]
                            print(f"  ← Result: {' '.join(text_parts)} [+ image]")

                        messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": content,
                        })


if __name__ == "__main__":
    asyncio.run(run_agent())
