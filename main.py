import argparse
import asyncio
import json
import time
import cv2
import numpy as np
import mss
import pyautogui
import pyperclip
from threading import Thread
from aiohttp import web, WSMsgType
from aiohttp.client_exceptions import ClientConnectionResetError

# [新增] 引入 pynput 用於發送 Unicode 文字 (解決中文輸入問題)
from pynput.keyboard import Controller

# --- 全域設定 ---
pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0 
SCREEN_WIDTH, SCREEN_HEIGHT = pyautogui.size()
PASSWORD = "123456"
SCROLL_SENSITIVITY = 5

# [新增] 初始化鍵盤控制器
keyboard_controller = Controller()

# --- 剪貼簿管理 ---
class ClipboardManager:
    def __init__(self):
        self.last_text = ""
        self.last_update_time = 0.0
        self.clients = set()
        self.running = True
        # 移除 paused 旗標，因為現在不需要暫停監聽了
    
    def start(self):
        t = Thread(target=self._monitor_loop, daemon=True)
        t.start()
        
    def _monitor_loop(self):
        while self.running:
            try:
                text = pyperclip.paste()
                if text and text != self.last_text:
                    self.last_text = text
                    self.last_update_time = time.time() * 1000
                    self.broadcast(text, self.last_update_time)
            except Exception: pass
            time.sleep(1.0)
            
    def broadcast(self, text, timestamp):
        msg = json.dumps({"cmd": "clipboard", "text": text, "timestamp": timestamp})
        dead = set()
        for c in self.clients:
            try:
                if hasattr(c, 'send_str'): asyncio.run_coroutine_threadsafe(c.send_str(msg), loop)
                elif hasattr(c, 'send') and c.readyState == 'open': c.send(msg)
            except: dead.add(c)
        self.clients -= dead
        
    def update_from_client(self, text, timestamp):
        if timestamp > self.last_update_time:
            try:
                # 這裡純粹是為了「同步剪貼簿」，而不是為了輸入文字
                pyperclip.copy(text)
                self.last_text = text
                self.last_update_time = timestamp
            except: pass

clipboard_manager = ClipboardManager()
loop = asyncio.new_event_loop()

# --- 螢幕截取 ---
class ScreenManager:
    def __init__(self):
        self.sct = mss.mss()
        try: self.monitor = self.sct.monitors[1]
        except: self.monitor = self.sct.monitors[0]
    def grab_frame(self):
        return np.array(self.sct.grab(self.monitor))

screen_manager = ScreenManager()

# --- 設定 ---
class SessionSettings:
    def __init__(self):
        self.fps = 30
        self.scale = 0.6
        self.quality = 50

# --- 安全釋放邏輯 ---
def release_all_inputs():
    try:
        pyautogui.mouseUp(button='left', _pause=False)
        pyautogui.mouseUp(button='right', _pause=False)
        pyautogui.mouseUp(button='middle', _pause=False)
        keys = ['ctrl', 'shift', 'alt', 'win']
        for k in keys: pyautogui.keyUp(k, _pause=False)
    except: pass

# --- WebSocket ---
async def websocket_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    settings = SessionSettings()
    client_ip = request.remote
    
    try:
        auth = json.loads(await ws.receive_str())
        if auth.get("password") != PASSWORD: 
            await ws.close()
            return ws
        print(f"[+] 裝置連線: {client_ip}")
    except: 
        await ws.close()
        return ws
    
    clipboard_manager.clients.add(ws)
    
    async def sender():
        try:
            while not ws.closed:
                loop_start = time.time()
                img = screen_manager.grab_frame()
                
                target_w = int(SCREEN_WIDTH * settings.scale)
                target_h = int(SCREEN_HEIGHT * settings.scale)
                target_w = (target_w & ~1); target_h = (target_h & ~1)
                target_w = max(16, target_w); target_h = max(16, target_h)

                f = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
                f = cv2.cvtColor(f, cv2.COLOR_BGRA2BGR)
                _, b = cv2.imencode('.jpg', f, [cv2.IMWRITE_JPEG_QUALITY, settings.quality])
                
                try: await ws.send_bytes(b.tobytes())
                except: break
                
                elapsed = time.time() - loop_start
                wait = (1.0 / settings.fps) - elapsed
                if wait > 0: await asyncio.sleep(wait)
                else: await asyncio.sleep(0)     
        except Exception: pass
        
    t = asyncio.create_task(sender())
    
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                cmd = data.get("cmd")
                
                if cmd == "configure":
                    if "fps" in data: settings.fps = int(data["fps"])
                    if "scale" in data: settings.scale = float(data["scale"])
                elif cmd == "clipboard":
                    # 這是手動同步剪貼簿的功能
                    if data.get("text"): clipboard_manager.update_from_client(data["text"], data.get("timestamp", 0))
                elif cmd == "reset":
                    loop.run_in_executor(None, release_all_inputs)
                else:
                    loop.run_in_executor(None, execute_input, cmd, data)
    finally:
        t.cancel()
        try: await t
        except: pass
        clipboard_manager.clients.discard(ws)
        loop.run_in_executor(None, release_all_inputs)
        print(f"[-] 裝置斷線: {client_ip}")
    return ws

def execute_input(cmd, data):
    try:
        if 'x' in data and 'y' in data:
            x, y = data['x'], data['y']
            if 0 <= x <= 1 and 0 <= y <= 1:
                pyautogui.moveTo(x * SCREEN_WIDTH, y * SCREEN_HEIGHT, _pause=False)

        if cmd == "mousedown":
            pyautogui.mouseDown(button=data.get('btn', 'left'), _pause=False)
        elif cmd == "mouseup":
            pyautogui.mouseUp(button=data.get('btn', 'left'), _pause=False)
        elif cmd == "keydown": 
            key = map_key(data.get('key'))
            if key: pyautogui.keyDown(key, _pause=False)
        elif cmd == "keyup": 
            key = map_key(data.get('key'))
            if key: pyautogui.keyUp(key, _pause=False)
        elif cmd == "wheel": 
            delta = int(float(data.get('delta', 0)) * SCROLL_SENSITIVITY)
            pyautogui.scroll(-delta, _pause=False)
        
        # [優化] 使用 pynput 直接發送 Unicode，不汙染剪貼簿
        elif cmd == "text":
            text = data.get('text', '')
            if text:
                try:
                    keyboard_controller.type(text)
                except Exception as e:
                    print(f"[Input Error] {e}")

    except Exception: pass

def map_key(k):
    if not k: return ""
    k = k.lower()
    m = {
        "control": "ctrl", "meta": "win", "shift": "shift", "alt": "alt", 
        "escape": "esc", "enter": "enter", "backspace": "backspace", 
        "delete": "delete", "arrowup": "up", "arrowdown": "down", 
        "arrowleft": "left", "arrowright": "right", " ": "space", 
        "tab": "tab", "capslock": "capslock", "f1": "f1", "f2": "f2",
        "f3": "f3", "f4": "f4", "f5": "f5", "f6": "f6", "f7": "f7",
        "f8": "f8", "f9": "f9", "f10": "f10", "f11": "f11", "f12": "f12",
        "pageup": "pgup", "pagedown": "pgdn", "home": "home", "end": "end",
        "insert": "insert", "printscreen": "printscreen"
    }
    return m.get(k, k)

async def index(r): return web.Response(content_type="text/html", text=open("index.html","r",encoding='utf-8').read())

if __name__ == "__main__":
    asyncio.set_event_loop(loop)
    clipboard_manager.start()
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/ws", websocket_handler)
    
    print("="*50)
    print(f" Web Remote (pynput Input) Running")
    print(f" Password: {PASSWORD}")
    print(f" Access:   http://0.0.0.0:8080")
    print("="*50)
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)