"""仪表盘 HTTP 服务：只读状态文件 + 单页 HTML + 控制指令下发。

接口：
    ``GET  /``            单页 HTML（内联 CSS/JS，无外部资源）
    ``GET  /api/state``   状态合并视图（state / metrics / info / control / 最近调用）
    ``POST /api/control`` 下发 ``{"command": "pause|resume|stop"}``

安全边界：
    - 默认只绑定 ``127.0.0.1``；
    - POST 只接受白名单指令，其余返回 400；
    - 不反射任何请求内容到响应体，避免把面板做成开放代理。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from scripts.real_sim.state import VALID_COMMANDS, StateStore

# 面板一次展示的最近调用条数
RECENT_CALLS_LIMIT = 20

PAGE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CXHMS 真实长跑仪表盘</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 20px; font-family: "Segoe UI", "Microsoft YaHei", sans-serif;
         background: #14171c; color: #e6e9ef; }
  header { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  h1 { font-size: 18px; margin: 0 8px 0 0; font-weight: 600; }
  .badge { padding: 2px 10px; border-radius: 999px; font-size: 12px; background: #2a2f38; }
  .badge.running { background: #1f6f43; }
  .badge.paused { background: #8a6d1d; }
  .badge.stopped, .badge.aborted, .badge.error { background: #7d2e2e; }
  .badge.completed { background: #1f5d7a; }
  .muted { color: #93a1b3; font-size: 12px; }
  .grid { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); margin: 16px 0; }
  .card { background: #1b2028; border: 1px solid #262d38; border-radius: 10px; padding: 12px 14px; }
  .card .label { font-size: 12px; color: #93a1b3; margin-bottom: 6px; }
  .card .value { font-size: 20px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .card .sub { font-size: 12px; color: #93a1b3; margin-top: 4px; }
  .bar { height: 8px; background: #262d38; border-radius: 999px; overflow: hidden; margin-top: 10px; }
  .bar > i { display: block; height: 100%; width: 0; background: #3d8bfd; transition: width .4s ease; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; margin: 4px 0 16px; }
  button { background: #2b3644; color: #e6e9ef; border: 1px solid #3a4757; border-radius: 8px;
           padding: 8px 16px; font-size: 14px; cursor: pointer; }
  button:hover { background: #354357; }
  button.danger { border-color: #7d2e2e; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #262d38; }
  th { color: #93a1b3; font-weight: 500; }
  td.num { font-variant-numeric: tabular-nums; }
  section { margin-top: 22px; }
  h2 { font-size: 14px; margin: 0 0 8px; color: #c8d2e0; font-weight: 600; }
  .fail { color: #ff8f8f; }
  .ok { color: #7fd7a0; }
  #flash { font-size: 12px; color: #93a1b3; }
  .cols { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); }
</style>
</head>
<body>
<header>
  <h1>CXHMS 真实长跑仪表盘</h1>
  <span id="status" class="badge">等待启动</span>
  <span class="muted">断点：<span id="runid">-</span></span>
  <span class="muted">更新：<span id="updated">-</span></span>
  <span id="flash"></span>
</header>

<div class="grid">
  <div class="card">
    <div class="label">进度（轮次）</div>
    <div class="value"><span id="iteration">0</span> / <span id="total">0</span></div>
    <div class="sub">当前模拟日 <span id="day">0</span> / <span id="target">0</span></div>
    <div class="bar"><i id="progress"></i></div>
  </div>
  <div class="card">
    <div class="label">调用总数</div>
    <div class="value" id="calls">0</div>
    <div class="sub">成功 <span class="ok" id="ok">0</span> · 失败 <span class="fail" id="fail">0</span></div>
  </div>
  <div class="card">
    <div class="label">对话轮次</div>
    <div class="value" id="turns">0</div>
    <div class="sub">每日 <span id="turnsday">0</span> 轮 · LLM 调用 <span id="llm">0</span></div>
  </div>
  <div class="card">
    <div class="label">延迟 p50 / p95</div>
    <div class="value"><span id="p50">-</span> / <span id="p95">-</span></div>
    <div class="sub">毫秒（近窗口） · 成功率 <span id="success">-</span></div>
  </div>
  <div class="card">
    <div class="label">审计周期</div>
    <div class="value" id="cycles">0</div>
    <div class="sub">最近结论 <span id="verdict">-</span></div>
  </div>
  <div class="card">
    <div class="label">用户侧 agent</div>
    <div class="value" id="agent">-</div>
    <div class="sub">其自身 LLM 调用 <span id="agentcalls">0</span></div>
  </div>
</div>

<div class="row">
  <button onclick="send('pause')">暂停</button>
  <button onclick="send('resume')">继续</button>
  <button class="danger" onclick="send('stop')">停止</button>
</div>

<div class="cols">
  <section>
    <h2>生效参数</h2>
    <table id="params"><tbody></tbody></table>
  </section>
  <section>
    <h2>错误分类</h2>
    <table id="errors"><tbody></tbody></table>
  </section>
</div>

<section>
  <h2>最近调用</h2>
  <table id="recent">
    <thead><tr><th>操作</th><th>类别</th><th>状态</th><th>延迟(ms)</th><th>天</th></tr></thead>
    <tbody></tbody>
  </table>
</section>

<script>
const $ = (id) => document.getElementById(id);
const fmt = (value) => (value === null || value === undefined) ? '-' : String(value);
const esc = (value) => fmt(value).replace(/[&<>"]/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

function setText(id, value) { const node = $(id); if (node) node.textContent = fmt(value); }

async function refresh() {
  try {
    const resp = await fetch('/api/state', {cache: 'no-store'});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = await resp.json();
    render(data);
    $('flash').textContent = '';
  } catch (err) {
    $('flash').textContent = '读取失败：' + err.message;
  }
}

function render(data) {
  const state = data.state || {};
  const metrics = data.metrics || {};
  const info = data.info || {};
  const control = data.control || {};

  const status = state.status || 'idle';
  const badge = $('status');
  badge.textContent = status;
  badge.className = 'badge ' + status;

  setText('runid', state.run_id);
  setText('updated', state.updated_at);
  setText('iteration', state.iteration);
  const total = (state.stride && state.target_days) ? Math.ceil(state.target_days / state.stride) : 0;
  setText('total', total);
  setText('day', state.day);
  setText('target', state.target_days);
  const percent = total > 0 ? Math.min(100, (state.iteration / total) * 100) : 0;
  $('progress').style.width = percent.toFixed(1) + '%';

  setText('calls', state.calls);
  setText('ok', state.ok);
  setText('fail', state.fail);
  setText('turns', state.turns);
  setText('turnsday', state.turns_per_day || info.turns_per_day);
  setText('llm', state.llm_calls);
  setText('agent', info.user_agent || '-');
  setText('agentcalls', state.agent_llm_calls);

  const overall = (metrics.overall) || {};
  setText('p50', overall.p50_ms);
  setText('p95', overall.p95_ms);
  setText('success', overall.success_rate === undefined ? '-' : (overall.success_rate * 100).toFixed(2) + '%');

  const audit = metrics.audit || {};
  setText('cycles', audit.cycles);
  setText('verdict', audit.last_verdict || '-');

  const rows = [];
  const params = info.params || info;
  for (const [key, value] of Object.entries(params)) {
    if (key === 'params' || typeof value === 'object') continue;
    rows.push('<tr><th>' + esc(key) + '</th><td>' + esc(value) + '</td></tr>');
  }
  $('params').querySelector('tbody').innerHTML = rows.join('') || '<tr><td class="muted">暂无</td></tr>';

  const errors = metrics.errors || {};
  const errorRows = Object.entries(errors).map(([kind, count]) =>
    '<tr><th>' + esc(kind) + '</th><td class="num">' + esc(count) + '</td></tr>');
  $('errors').querySelector('tbody').innerHTML =
    errorRows.join('') || '<tr><td class="muted">无失败调用</td></tr>';

  const calls = data.calls || [];
  $('recent').querySelector('tbody').innerHTML = calls.slice().reverse().map((item) =>
    '<tr><td>' + esc(item.op) + '</td><td>' + esc(item.category) + '</td><td class="' +
    (item.ok ? 'ok' : 'fail') + '">' + esc(item.status) + '</td><td class="num">' +
    esc(item.latency_ms) + '</td><td class="num">' + esc(item.day) + '</td></tr>'
  ).join('') || '<tr><td class="muted" colspan="5">暂无调用</td></tr>';
}

async function send(command) {
  try {
    const resp = await fetch('/api/control', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({command: command})
    });
    const data = await resp.json();
    $('flash').textContent = resp.ok ? ('已下发：' + command + '（seq ' + data.seq + '）')
                                     : ('下发失败：' + (data.error || resp.status));
  } catch (err) {
    $('flash').textContent = '下发失败：' + err.message;
  }
  refresh();
}

refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


def _make_handler(store: StateStore) -> Any:
    """构造绑定到指定 ``StateStore`` 的请求处理器类（测试与生产共用）。"""

    class _Handler(BaseHTTPRequestHandler):
        server_version = "CXHMSRealSimDashboard/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            """静默访问日志：面板不污染长跑的终端输出。"""

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str) -> None:
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802（http.server 约定的方法名）
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._send_html(PAGE_HTML)
                return
            if path == "/api/state":
                state = store.load_state()
                self._send_json(
                    200,
                    {
                        "state": state.to_dict() if state is not None else {},
                        "metrics": store.read_metrics(),
                        "info": store.read_info(),
                        "control": store.read_control(),
                        "calls": store.tail_calls(RECENT_CALLS_LIMIT),
                    },
                )
                return
            self._send_json(404, {"error": "未找到该路径"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path != "/api/control":
                self._send_json(404, {"error": "未找到该路径"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "请求体必须是 JSON"})
                return
            command = str((payload or {}).get("command") or "").strip().lower()
            if command not in VALID_COMMANDS:
                self._send_json(
                    400, {"error": f"command 仅支持 {list(VALID_COMMANDS)}"}
                )
                return
            try:
                result = store.write_control(command)
            except (OSError, ValueError) as exc:
                self._send_json(500, {"error": f"写入控制面失败：{type(exc).__name__}: {exc}"})
                return
            self._send_json(200, {"ok": True, "seq": result.get("seq"), "command": command})

    return _Handler


class DashboardServer:
    """面板服务：一个守护线程 + 一个 ``ThreadingHTTPServer``。"""

    def __init__(self, state_dir: str, port: int = 8765, host: str = "127.0.0.1") -> None:
        self.store = StateStore(state_dir)
        self.host = host
        self.port = int(port)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        """实际监听地址（``port=0`` 时返回系统分配的端口）。"""
        port = self.port
        if self._httpd is not None:
            port = int(self._httpd.server_address[1])
        return f"http://{self.host}:{port}/"

    def start(self) -> "DashboardServer":
        """启动面板（绑定失败时抛 ``OSError``，由调用方决定是否降级）。

        Returns:
            自身（便于链式调用）。
        """
        if self._httpd is not None:
            return self
        self.store.ensure()
        httpd = ThreadingHTTPServer((self.host, self.port), _make_handler(self.store))
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        thread = threading.Thread(
            target=httpd.serve_forever, name="real-sim-dashboard", daemon=True
        )
        thread.start()
        self._thread = thread
        return self

    def stop(self) -> None:
        """停止面板（幂等）。"""
        httpd, thread = self._httpd, self._thread
        self._httpd, self._thread = None, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
