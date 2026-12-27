"""Ephemeral authenticated loopback viewer for exactly one existing phone."""

import contextlib
import json
import secrets
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from session import directory, request

PAGE = b"""<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fleet phone</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#f9fafb;background:#14181e;font:15px system-ui;
display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:100dvh;gap:12px}
img{display:block;max-height:calc(100dvh - 106px);max-width:96vw;touch-action:none;border-radius:20px}
header,footer{display:flex;align-items:center;gap:12px}button{background:#304155;color:white;
padding:8px 16px;border:0;border-radius:15px}small{color:#b4c5d5}
</style>
<header><strong>Fleet phone</strong><small id="state">Connecting...</small></header>
<img id="phone" draggable="false" alt="Phone display">
<footer hidden><button id="back">Back</button><button id="home">Home</button>
<button id="done">Hand back</button></footer>
<script>
const control=CONTROL, token=location.hash.slice(1), screenImage=document.querySelector('img'),
label=document.querySelector('#state'), buttons=document.querySelector('footer');
history.replaceState(null,'','/');
buttons.style.display=control?'flex':'none';
let closed=false, gesture;
async function call(action,args={}) {
 const res=await fetch('/',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},
 body:JSON.stringify([action,args]),cache:'no-store'});
 if(!res.ok)throw Error('Viewer paused or disconnected');
 return res;
}
async function refresh(){
 if(closed)return;
 try {
   const frame=await (await call('screenshot')).blob();
   if(closed)return;
   const old=screenImage.src;
   screenImage.src=URL.createObjectURL(frame);
   if(old)URL.revokeObjectURL(old);
   label.innerText=control?'You have control':'Watch only';
 }catch(e){label.innerText=e.message;return}
 setTimeout(refresh,140);
}
function point(e) {
 const b=screenImage.getBoundingClientRect();
 return {x:Math.floor((e.clientX-b.left)*screenImage.naturalWidth/b.width),
         y:Math.floor((e.clientY-b.top)*screenImage.naturalHeight/b.height)};
}
if(control){
 screenImage.onpointerdown=e=>{screenImage.setPointerCapture(e.pointerId);gesture=[point(e),performance.now()]};
 screenImage.onpointerup=e=>{
   if(!gesture||closed)return;
   const [start,t]=gesture,end=point(e);gesture=null;
   if(Math.hypot(start.x-end.x,start.y-end.y)<10)call('tap',start);
   else call('swipe',{...start,to_x:end.x,to_y:end.y,ms:Math.min(5000,Math.max(30,Math.round(performance.now()-t)))});
 };
 for(const key of ['back','home'])document.getElementById(key).onclick=()=>call('press',{key});
 document.addEventListener('keydown',e=>{
   if(closed||e.ctrlKey||e.metaKey||e.altKey)return;
   const key=({Enter:'enter',Backspace:'delete',Escape:'back'})[e.key];
   if(key)call('press',{key});else if(e.key.length===1)call('type_text',{text:e.key});else return;
   e.preventDefault();
 });
 document.querySelector('#done').onclick=async()=>{
   closed=true;await call('hand_back');screenImage.remove();buttons.remove();label.innerText='Handed back';
 };
}
refresh();
</script>"""


def viewer(key, control):
    token = secrets.token_urlsafe(32)
    owner = secrets.token_hex(16) if control else None
    allowed = {"screenshot"}
    if control:
        allowed.update({"tap", "swipe", "type_text", "press", "hand_back"})

    class Handler(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, *args):
            pass

        def send(self, code, payload=b"", kind="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != "/":
                return self.send(404)
            return self.send(
                200, PAGE.replace(b"CONTROL", json.dumps(control).encode()), "text/html"
            )

        def do_POST(self):
            host = f"127.0.0.1:{self.server.server_port}"
            if (
                self.path != "/"
                or self.server.finished
                or self.headers.get("Host") != host
                or self.headers.get("Origin") != "http://" + host
                or not secrets.compare_digest(
                    self.headers.get("Authorization", "").encode(),
                    ("Bearer " + token).encode(),
                )
            ):
                return self.send(403)
            try:
                size = int(self.headers["Content-Length"])
                if not 1 <= size <= 16384:
                    return self.send(400)
                action, args = json.loads(self.rfile.read(size))
                if action not in allowed or not isinstance(args, dict):
                    return self.send(403)
                if owner and not self.server.active:
                    request(key, "take_control", owner=owner)
                    self.server.active = True
                result = request(key, action, args, owner)
                self.server.last = time.monotonic()
                if action == "hand_back":
                    self.server.finished = True
                if isinstance(result, bytes):
                    return self.send(200, result, "image/png")
                return self.send(204)
            except (TypeError, ValueError, OSError, EOFError, RuntimeError):
                return self.send(409)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    server.active = server.finished = False
    server.last = time.monotonic()
    return server, token, owner


def view_phone(key, control):
    if not (directory(key) / "control").is_socket():
        raise ValueError("phone is offline")
    server, token, owner = viewer(key, control)
    port = server.server_port
    print(f"Remote viewer: ssh -NT -L {port}:127.0.0.1:{port} {socket.gethostname()}")
    print(f"Private local link: http://127.0.0.1:{port}/#{token}", flush=True)
    try:
        with server:
            while not server.finished and (directory(key) / "control").is_socket():
                server.handle_request()
                if time.monotonic() - server.last > (10 if server.active else 300):
                    break
    finally:
        if owner and server.active and not server.finished:
            with contextlib.suppress(OSError, EOFError, RuntimeError):
                request(key, "hand_back", owner=owner)
