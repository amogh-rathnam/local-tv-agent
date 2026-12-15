import unittest

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from web_ui import app


class WebTests(unittest.TestCase):
    def test_web_app_starts_a_real_stdio_mcp_session(self):
        with TestClient(app) as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertIn("TV Agent", response.text)
            with client.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:5555"}):
                pass

    def test_websocket_refuses_cross_origin_connections(self):
        with TestClient(app) as client:
            with self.assertRaises(WebSocketDisconnect) as error:
                with client.websocket_connect("/ws", headers={"origin": "https://untrusted.example"}):
                    pass
            self.assertEqual(error.exception.code, 1008)
