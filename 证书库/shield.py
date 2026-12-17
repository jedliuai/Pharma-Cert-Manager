import json
import os
import subprocess
from pathlib import Path

from settings import SETTINGS


class GreenShield:
    def __init__(self):
        exe = os.environ.get("CPP_SHIELD_MCP") or SETTINGS.get("green_shield_mcp")
        self.exe = Path(exe) if exe else None
        self.sequence = 0

    def __enter__(self):
        if self.exe is None or not self.exe.is_file():
            raise RuntimeError("请在本机配置中指定已授权的绿盾 MCP 程序")
        self.process = subprocess.Popen(
            [str(self.exe)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            self.rpc("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "CPP certificate library", "version": "1"},
            })
            self.rpc("notifications/initialized", notification=True)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        self.process.terminate()
        self.process.communicate()

    def rpc(self, method, params=None, notification=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            self.sequence += 1
            payload["id"] = self.sequence
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        if notification:
            return
        for line in self.process.stdout:
            response = json.loads(line)
            if response.get("id") == self.sequence:
                if "error" in response:
                    raise RuntimeError(str(response["error"]))
                return response["result"]
        raise RuntimeError("绿盾 MCP 提前退出")

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        value = result.get("structuredContent")
        if value is None:
            value = json.loads(result["content"][0]["text"])
        if result.get("isError"):
            raise RuntimeError(str(value))
        return value
