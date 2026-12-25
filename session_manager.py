import os
import socket
import asyncio
from typing import Dict
from playwright.async_api import async_playwright
import vault_db


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SessionManager:
    """Strictly reserves 1 permanent Chrome profile + CDP port per Telegram user_id."""

    def __init__(self):
        self._sessions: Dict[int, object] = {}
        self._ports: Dict[int, int] = {}
        self._lock = asyncio.Lock()

    def get_profile_dir(self, user_id: int) -> str:
        uid = int(user_id)
        path = os.path.abspath(f"./profiles/user_{uid}")
        os.makedirs(path, exist_ok=True)
        return path

    def get_cdp_port(self, user_id: int) -> int:
        uid = int(user_id)
        if uid not in self._ports:
            self._ports[uid] = _find_free_port()
        return self._ports[uid]

    async def get_or_create(self, user_id: int, session_factory):
        uid = int(user_id)
        async with self._lock:
            if uid not in self._sessions:
                port = self.get_cdp_port(uid)
                profile_dir = self.get_profile_dir(uid)
                self._sessions[uid] = session_factory(uid, profile_dir=profile_dir, cdp_port=port)
            return self._sessions[uid]

    async def close_user(self, user_id: int):
        uid = int(user_id)
        async with self._lock:
            sess = self._sessions.pop(uid, None)
        if sess:
            await sess.close()


SESSION_MANAGER = SessionManager()