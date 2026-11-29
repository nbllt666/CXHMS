"""真实服务调用层：HTTP / SSE / WebSocket。

设计要点：
    - 单个 ``httpx.Client`` 复用连接（keep-alive），避免每次调用重建 TCP 握手；
    - 每次调用落一条 :class:`CallRecord`（含重试次数、错误分类、耗时、TTFT）；
    - 网络层异常不外抛给调用方，由旅程决定是否继续；
    - 重试只针对「可能自愈」的失败：连接错误 / 超时 / 5xx，退避 0.3s、0.9s；
      4xx 属契约或参数错误，重试只会放大噪声，故不重试；
    - ``latency_ms`` 为各次尝试耗时之和，不含重试退避的 sleep，避免退避污染分位数。

错误分类口径（``CallRecord.error_kind``）：
    ``connection`` 连接/传输层失败（DNS、拒绝连接、连接被重置等）
    ``timeout``    连接/读/写超时
    ``http_4xx``   客户端错误，重试无意义
    ``http_5xx``   服务端错误，可重试
    ``parse``      响应体解析失败（非 JSON / SSE 行无法解析）
"""

from __future__ import annotations

import json
import ssl
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from scripts.real_sim.contracts import CallRecord, RealSimConfig
from scripts.sandbox_longterm.latency import percentile

# 复用系统证书上下文：httpx 默认每次新建 Client 都会加载 certifi（本机约 7s）
_SSL_CONTEXT = ssl.create_default_context()

# 错误分类常量（与 contracts.CallRecord.error_kind 注释一一对应）
ERROR_CONNECTION = "connection"
ERROR_TIMEOUT = "timeout"
ERROR_HTTP_4XX = "http_4xx"
ERROR_HTTP_5XX = "http_5xx"
ERROR_PARSE = "parse"

# 指数退避：第 1 次重试等 0.3s，第 2 次 0.9s，之后沿用最后一档
RETRY_BACKOFF_S: Tuple[float, ...] = (0.3, 0.9)

DETAIL_LIMIT = 300


def _sleep(seconds: float) -> None:
    """退避等待（独立成函数，便于测试替换）。"""
    time.sleep(seconds)


def _backoff(retry_index: int) -> float:
    """按重试序号取退避时长，超出档位后保持最后档。"""
    if not RETRY_BACKOFF_S:
        return 0.0
    position = min(max(retry_index, 1), len(RETRY_BACKOFF_S)) - 1
    return RETRY_BACKOFF_S[position]


def _payload_chars(json_body: Any = None, params: Any = None) -> int:
    """估算一次请求的字符数（JSON 序列化长度；无请求体时退化为参数长度）。

    token 估算按 chars/4 折算，本函数只负责提供字符数这一原始事实，不做 token 估算。

    Args:
        json_body: 请求体（可为任意可序列化对象）。
        params: 查询参数。

    Returns:
        字符数；无法序列化时退化为 ``str()`` 长度。
    """
    source = json_body if json_body is not None else params
    if source is None:
        return 0
    try:
        return len(json.dumps(source, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(source))


class RealClient:
    """真实后端调用器：一次运行一个实例，线程内串行使用。"""

    def __init__(
        self,
        config: RealSimConfig,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.config = config
        self.records: List[CallRecord] = []
        # base_url + timeout 做成连接复用；transport 仅测试注入 MockTransport 用
        # trust_env=False：本机服务不走系统代理（代理会返回 502/407，误判服务不可用）
        # verify=_SSL_CONTEXT：复用系统证书上下文，避免 httpx 每次加载 certifi 造成秒级停顿
        self._http = httpx.Client(
            base_url=config.backend_base_url,
            timeout=config.request_timeout_s,
            transport=transport,
            trust_env=False,
            verify=_SSL_CONTEXT,
        )

    # ------------------------------------------------------------------ #
    # 记录
    # ------------------------------------------------------------------ #

    def _add_record(
        self,
        op: str,
        method: str,
        path: str,
        category: str,
        day: int,
        status: int,
        latency_ms: float,
        ok: bool,
        attempts: int = 1,
        error_kind: str = "",
        detail: str = "",
        ttft_ms: Optional[float] = None,
        prompt_chars: int = 0,
        completion_chars: int = 0,
    ) -> None:
        self.records.append(
            CallRecord(
                op=op,
                method=method,
                path=path,
                category=category,
                day=day,
                status=status,
                latency_ms=latency_ms,
                ok=ok,
                ttft_ms=ttft_ms,
                attempts=attempts,
                error_kind=error_kind,
                detail=str(detail)[:DETAIL_LIMIT],
                prompt_chars=max(0, int(prompt_chars)),
                completion_chars=max(0, int(completion_chars)),
            )
        )

    def failures(self) -> List[CallRecord]:
        """所有未达预期状态的调用（按发生顺序）。"""
        return [record for record in self.records if not record.ok]

    def summary(self) -> Dict[str, Any]:
        """按 category 汇总：count / ok / 失败分类 / p50·p95·p99（线性插值）。"""

        def stats(items: Sequence[CallRecord]) -> Dict[str, Any]:
            values = sorted(item.latency_ms for item in items)
            total = len(values)
            ok_count = sum(1 for item in items if item.ok)
            errors: Dict[str, int] = {}
            for item in items:
                if item.ok:
                    continue
                kind = item.error_kind or "unknown"
                errors[kind] = errors.get(kind, 0) + 1
            return {
                "count": total,
                "ok": ok_count,
                "fail": total - ok_count,
                "success_rate": round(ok_count / total, 4) if total else 0.0,
                "errors": errors,
                "p50_ms": round(percentile(values, 0.50), 2),
                "p95_ms": round(percentile(values, 0.95), 2),
                "p99_ms": round(percentile(values, 0.99), 2),
            }

        groups: Dict[str, List[CallRecord]] = {}
        for record in self.records:
            groups.setdefault(record.category, []).append(record)
        return {
            "overall": stats(self.records),
            "by_category": {name: stats(items) for name, items in sorted(groups.items())},
        }

    # ------------------------------------------------------------------ #
    # HTTP
    # ------------------------------------------------------------------ #

    def request(
        self,
        op: str,
        method: str,
        path: str,
        category: str = "general",
        day: int = 0,
        json_body: Any = None,
        params: Optional[Dict[str, Any]] = None,
        ok_codes: Sequence[int] = (),
        retries: Optional[int] = None,
    ) -> Optional[httpx.Response]:
        """发起一次带重试的调用。

        ``retries`` 为**额外**尝试次数（总尝试数 = retries + 1），默认取
        ``config.max_retries``。仅在连接错误 / 超时 / 5xx 时重试；4xx 直接返回。

        返回值：成功或收到响应时返回 ``httpx.Response``（哪怕状态码非预期），
        全部尝试都是网络层异常时返回 ``None``。任何情况下都不抛网络异常。
        """
        allowed = tuple(ok_codes)
        budget = self.config.max_retries if retries is None else max(0, int(retries))
        prompt_chars = _payload_chars(json_body, params)
        attempt = 0
        spent_ms = 0.0
        status = -1
        error_kind = ""
        detail = ""

        while True:
            attempt += 1
            started = time.perf_counter()
            try:
                resp = self._http.request(method, path, json=json_body, params=params)
                spent_ms += (time.perf_counter() - started) * 1000.0
                status = resp.status_code
                if 200 <= status < 300 or status in allowed:
                    self._add_record(
                        op, method, path, category, day, status, spent_ms, True, attempt,
                        prompt_chars=prompt_chars,
                    )
                    return resp
                error_kind = (
                    ERROR_HTTP_5XX if status >= 500 else ERROR_HTTP_4XX if status >= 400 else ""
                )
                detail = resp.text
                if status >= 500 and attempt <= budget:
                    _sleep(_backoff(attempt))
                    continue
                self._add_record(
                    op, method, path, category, day, status, spent_ms, False,
                    attempt, error_kind, detail, prompt_chars=prompt_chars,
                )
                return resp
            except httpx.TimeoutException as exc:
                spent_ms += (time.perf_counter() - started) * 1000.0
                error_kind = ERROR_TIMEOUT
                detail = f"{type(exc).__name__}: {exc}"
            except httpx.HTTPError as exc:
                spent_ms += (time.perf_counter() - started) * 1000.0
                error_kind = ERROR_CONNECTION
                detail = f"{type(exc).__name__}: {exc}"
            except Exception as exc:  # 构造请求/编码阶段的异常，同样不抛给旅程
                spent_ms += (time.perf_counter() - started) * 1000.0
                error_kind = ERROR_CONNECTION
                detail = f"{type(exc).__name__}: {exc}"

            if attempt <= budget:
                _sleep(_backoff(attempt))
                continue
            self._add_record(
                op, method, path, category, day, -1, spent_ms, False,
                attempt, error_kind, detail, prompt_chars=prompt_chars,
            )
            return None

    def chat(self, message: str, agent_id: str = "default", day: int = 0) -> str:
        """非流式对话：返回模型回复文本，失败返回空串。"""
        resp = self.request(
            "chat.sync",
            "POST",
            "/api/chat",
            "chat",
            day,
            json_body={"message": message, "agent_id": agent_id, "stream": False},
        )
        if resp is None or resp.status_code != 200:
            return ""
        try:
            payload = resp.json()
        except Exception as exc:
            self._mark_parse_failure(f"{type(exc).__name__}: {exc}")
            return ""
        if not isinstance(payload, dict):
            return ""
        text = str(payload.get("response") or "")
        self._mark_lengths(completion_chars=len(text))
        return text

    def _mark_lengths(
        self,
        prompt_chars: Optional[int] = None,
        completion_chars: Optional[int] = None,
    ) -> None:
        """把内容长度补写到最后一条调用记录（一次调用只占一条记录）。"""
        if not self.records:
            return
        record = self.records[-1]
        if prompt_chars is not None:
            record.prompt_chars = max(0, int(prompt_chars))
        if completion_chars is not None:
            record.completion_chars = max(0, int(completion_chars))

    def _mark_parse_failure(self, detail: str) -> None:
        """把最后一次调用记录改写为解析失败（一次调用只占一条记录）。"""
        if not self.records:
            return
        record = self.records[-1]
        record.ok = False
        record.error_kind = ERROR_PARSE
        record.detail = str(detail)[:DETAIL_LIMIT]

    # ------------------------------------------------------------------ #
    # SSE
    # ------------------------------------------------------------------ #

    def stream_chat(
        self,
        message: str,
        agent_id: str = "default",
        day: int = 0,
    ) -> Dict[str, Any]:
        """流式对话：逐行解析 ``data: `` JSON。

        ``events`` 为**成功解析**的 data 事件数（无法解析的行计入 ``decode_errors``）。
        TTFT = 从发起请求到**首个 content 事件**被解析出来的耗时（毫秒）；
        若整段没有任何 content 事件，则 ``ttft_ms`` 为 ``None``。
        ``latency_ms`` 为整段消费完的总耗时。单次尝试，不重试（流式重试会重复计费）。
        """
        path = "/api/chat/stream"
        started = time.perf_counter()
        status = 0
        events = 0
        decode_errors = 0
        parts: List[str] = []
        ttft_ms: Optional[float] = None
        ok = False
        error_kind = ""
        detail = ""

        try:
            with self._http.stream(
                "POST", path, json={"message": message, "agent_id": agent_id}
            ) as resp:
                status = resp.status_code
                if status >= 400:
                    error_kind = ERROR_HTTP_5XX if status >= 500 else ERROR_HTTP_4XX
                    detail = resp.read().decode("utf-8", "replace")
                else:
                    for raw in resp.iter_lines():
                        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
                        if not line or not line.startswith("data: "):
                            continue
                        try:
                            event = json.loads(line[len("data: "):])
                        except json.JSONDecodeError:
                            decode_errors += 1
                            continue
                        events += 1
                        if not isinstance(event, dict) or event.get("type") != "content":
                            continue
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        parts.append(event.get("content") or "")
                    ok = status == 200 and events > 0
                    if not ok:
                        error_kind = ERROR_PARSE
                        detail = f"events={events} decode_errors={decode_errors} status={status}"
        except httpx.TimeoutException as exc:
            error_kind = ERROR_TIMEOUT
            detail = f"{type(exc).__name__}: {exc}"
        except httpx.HTTPError as exc:
            error_kind = ERROR_CONNECTION
            detail = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            error_kind = ERROR_CONNECTION
            detail = f"{type(exc).__name__}: {exc}"

        latency_ms = (time.perf_counter() - started) * 1000.0
        content = "".join(parts)
        self._add_record(
            "chat.stream", "POST", path, "chat_stream", day, status, latency_ms, ok,
            1, error_kind, detail or f"events={events}", ttft_ms,
            prompt_chars=_payload_chars({"message": message, "agent_id": agent_id}),
            completion_chars=len(content),
        )
        return {
            "events": events,
            "content": content,
            "content_len": len(content),
            "ttft_ms": None if ttft_ms is None else round(ttft_ms, 3),
            "latency_ms": round(latency_ms, 3),
            "status": status,
            "ok": ok,
            "detail": detail,
        }

    # ------------------------------------------------------------------ #
    # WebSocket
    # ------------------------------------------------------------------ #

    def _ws_url(self, path: str) -> str:
        base = self.config.backend_base_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + path
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + path
        return base + path

    def ws_ping(self, agent_id: str = "default", day: int = 0, timeout_s: float = 5.0) -> bool:
        """WebSocket 心跳：等待 connected 帧 → 发 ping → 校验 pong。

        整个动作共享 ``timeout_s`` 预算（默认 5s），不会无限阻塞。
        ``websockets`` 为可选依赖，缺失时返回 False 并在记录里留 note。
        """
        path = f"/ws/{agent_id}"
        started = time.perf_counter()
        deadline = started + timeout_s
        status = 0
        ok = False
        error_kind = ""
        detail = ""

        try:
            from websockets.sync.client import connect as ws_connect
        except ImportError:
            self._add_record(
                "ws.ping", "WS", path, "websocket", day, 0,
                (time.perf_counter() - started) * 1000.0, False, 1, "",
                "websockets 未安装（可选依赖），跳过心跳",
            )
            return False

        try:
            with ws_connect(
                self._ws_url(path),
                open_timeout=max(0.1, min(2.0, timeout_s)),
                close_timeout=1.0,
            ) as socket:
                socket.recv(timeout=max(0.0, deadline - time.perf_counter()))
                socket.send(json.dumps({"type": "ping"}))
                message = socket.recv(timeout=max(0.0, deadline - time.perf_counter()))
                status = 200
                detail = str(message)
                try:
                    payload = json.loads(message) if isinstance(message, (str, bytes)) else {}
                except (json.JSONDecodeError, TypeError):
                    payload = {}
                ok = isinstance(payload, dict) and payload.get("type") == "pong"
        except Exception as exc:
            error_kind = ERROR_TIMEOUT if "Timeout" in type(exc).__name__ else ERROR_CONNECTION
            detail = f"{type(exc).__name__}: {exc}"

        self._add_record(
            "ws.ping", "WS", path, "websocket", day, status,
            (time.perf_counter() - started) * 1000.0, ok, 1, error_kind, detail,
        )
        return ok

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def close(self) -> None:
        """释放连接池。"""
        self._http.close()
