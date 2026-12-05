"""AgentService 适配层测试：契约签名一致性 + 委托行为。

对应 E2 裁决 A（为已冻结的 ``AgentService`` 契约补适配层实现）。

覆盖范围：
    1. 签名一致性：用 ast 解析 ``public/interface_stub/agent_service.pyi`` 与
       ``backend/api/services/agent_service.py``，逐方法比对参数名列表、
       默认值个数、``is_async``，三者必须完全一致。
    2. 委托行为：monkeypatch ``backend.api.routers.agents`` 的 ``_impl_*`` 实现体为
       ``AsyncMock``（E2-A4 起适配层不再回调同名 endpoint，避免无限递归），
       断言适配层以正确参数调用、返回值原样透传；
       ``create_agent`` / ``update_agent`` 额外断言传下去的是对应 Pydantic
       模型实例且字段值正确。
    3. 返回形状归一（E2-A1）：``list_agents`` 把路由 ``{status, agents, total}`` 折叠为
       契约声明的 ``List[Dict]``；形状不可识别时原样透传。
    4. 异常语义（E2-A3）：路由 404 → ``AgentNotFoundError``；400/500 原样上抛。
    5. 存储隔离：``AGENTS_CONFIG_PATH`` 重定向到 ``tmp_path``，测试期间不得
       读写真实 ``data/agents.json``（本测试全程不触发任何持久化）。

约束：本测试只读 ``public/interface_stub/agent_service.pyi``，不修改 public/。
"""

import ast
import inspect
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

# --------------------------------------------------------------------------- #
# 路径锚点（rules-0 §三：绝对路径解析，不使用相对路径）
# --------------------------------------------------------------------------- #
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STUB_PATH = _PROJECT_ROOT / "public" / "interface_stub" / "agent_service.pyi"
_ADAPTER_PATH = _PROJECT_ROOT / "backend" / "api" / "services" / "agent_service.py"

# 契约声明的 6 个方法（agent_service.pyi v1.0.0）
EXPECTED_METHODS: List[str] = [
    "list_agents",
    "get_agent",
    "create_agent",
    "update_agent",
    "delete_agent",
    "get_default_agent",
]


# --------------------------------------------------------------------------- #
# ast 解析工具
# --------------------------------------------------------------------------- #
def _parse_class_methods(path: Path, class_name: str) -> Dict[str, Dict[str, Any]]:
    """解析源文件中的类方法签名。

    Args:
        path: 待解析文件（.pyi 或 .py）。
        class_name: 目标类名。

    Returns:
        {method_name: {"args", "n_defaults", "is_async"}}，保持方法定义顺序。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    class_node = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == class_name
        ),
        None,
    )
    assert class_node is not None, f"{path} 未声明 class {class_name}"

    methods: Dict[str, Dict[str, Any]] = {}
    for item in class_node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        methods[item.name] = {
            "args": [a.arg for a in item.args.args],
            "n_defaults": len(item.args.defaults),
            "is_async": isinstance(item, ast.AsyncFunctionDef),
            "kwonly": [a.arg for a in item.args.kwonlyargs],
        }
    return methods


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def stub_methods() -> Dict[str, Dict[str, Any]]:
    """契约存根 ``AgentService`` 的方法签名。"""
    return _parse_class_methods(_STUB_PATH, "AgentService")


@pytest.fixture(scope="module")
def adapter_ast_methods() -> Dict[str, Dict[str, Any]]:
    """适配层 ``AgentService`` 的方法签名（ast 视角）。"""
    return _parse_class_methods(_ADAPTER_PATH, "AgentService")


@pytest.fixture
def service():
    """适配层实例（无状态，直接实例化）。"""
    from backend.api.services.agent_service import AgentService

    return AgentService()


@pytest.fixture
def agents_router():
    """被委托的路由模块（monkeypatch 目标）。"""
    from backend.api.routers import agents

    return agents


@pytest.fixture
def isolated_agents_storage(agents_router, monkeypatch, tmp_path):
    """把 ``AGENTS_CONFIG_PATH`` 重定向到 ``tmp_path``。

    用于证明测试期间不会读写真实 ``data/agents.json``。
    """
    fake_path = tmp_path / "agents.json"
    monkeypatch.setattr(agents_router, "AGENTS_CONFIG_PATH", str(fake_path))
    return fake_path


# --------------------------------------------------------------------------- #
# 一、签名一致性
# --------------------------------------------------------------------------- #
class TestSignatureParity:
    """`.pyi` 契约与适配层实现的签名逐项一致。"""

    def test_stub_declares_expected_methods(self, stub_methods):
        assert sorted(stub_methods) == sorted(EXPECTED_METHODS), (
            f"契约方法集变化：stub={sorted(stub_methods)}"
        )

    def test_adapter_declares_expected_methods(self, adapter_ast_methods):
        assert sorted(adapter_ast_methods) == sorted(EXPECTED_METHODS), (
            f"适配层方法集与契约不一致：{sorted(adapter_ast_methods)}"
        )

    @pytest.mark.parametrize("method_name", EXPECTED_METHODS)
    def test_parameter_names_match(self, stub_methods, adapter_ast_methods, method_name):
        stub_args = stub_methods[method_name]["args"]
        adapter_args = adapter_ast_methods[method_name]["args"]
        assert adapter_args == stub_args, (
            f"{method_name} 参数名不一致：stub={stub_args}, adapter={adapter_args}"
        )

    @pytest.mark.parametrize("method_name", EXPECTED_METHODS)
    def test_default_count_match(self, stub_methods, adapter_ast_methods, method_name):
        stub_n = stub_methods[method_name]["n_defaults"]
        adapter_n = adapter_ast_methods[method_name]["n_defaults"]
        assert adapter_n == stub_n, (
            f"{method_name} 默认值个数不一致：stub={stub_n}, adapter={adapter_n}"
        )

    @pytest.mark.parametrize("method_name", EXPECTED_METHODS)
    def test_is_async_match(self, stub_methods, adapter_ast_methods, method_name):
        stub_async = stub_methods[method_name]["is_async"]
        adapter_async = adapter_ast_methods[method_name]["is_async"]
        assert stub_async is True, f"{method_name} 契约声明非 async，与预期不符"
        assert adapter_async is stub_async, (
            f"{method_name} is_async 不一致：stub={stub_async}, adapter={adapter_async}"
        )

    @pytest.mark.parametrize("method_name", EXPECTED_METHODS)
    def test_no_keyword_only_params(self, stub_methods, adapter_ast_methods, method_name):
        """契约未声明仅关键字参数，适配层也不得引入。"""
        assert stub_methods[method_name]["kwonly"] == []
        assert adapter_ast_methods[method_name]["kwonly"] == []

    @pytest.mark.parametrize("method_name", EXPECTED_METHODS)
    def test_adapter_runtime_is_coroutine(self, service, method_name):
        """运行期视角：适配层 6 个方法均为协程函数。"""
        assert inspect.iscoroutinefunction(getattr(service, method_name)), (
            f"适配层 {method_name} 不是协程函数"
        )

    def test_router_import_is_lazy(self):
        """模块级不得导入 backend.api.routers（避免循环导入）。"""
        tree = ast.parse(_ADAPTER_PATH.read_text(encoding="utf-8"))
        offenders = [
            ast.unparse(node)
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            and "backend.api.routers" in ast.unparse(node)
        ]
        assert not offenders, f"适配层存在模块级 routers 导入：{offenders}"


# --------------------------------------------------------------------------- #
# 二、委托行为（monkeypatch 路由函数为 AsyncMock）
# --------------------------------------------------------------------------- #
class TestDelegation:
    """适配层仅做参数规整与透传，行为由路由函数决定。"""

    async def test_list_agents_normalizes_router_envelope(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        """E2-A1：路由返回 {status, agents, total} 时，契约要求返回内层 agents 列表。"""
        agents = [{"id": "default"}, {"id": "agent-1"}]
        mock = AsyncMock(return_value={"status": "success", "agents": agents, "total": 2})
        monkeypatch.setattr(agents_router, "_impl_list_agents", mock)

        result = await service.list_agents()

        mock.assert_awaited_once_with()
        assert result == agents, "应折叠为契约声明的 List[Dict]"
        assert isinstance(result, list)
        assert not isolated_agents_storage.exists(), "委托失败：发生了真实存储读写"

    @pytest.mark.parametrize(
        "raw_result",
        [
            [{"id": "default"}],
            {"status": "success", "total": 0},
            {"status": "success", "agents": "not-a-list"},
        ],
        ids=["plain-list", "no-agents-key", "agents-not-list"],
    )
    async def test_list_agents_keeps_unrecognized_shapes(
        self, service, agents_router, monkeypatch, isolated_agents_storage, raw_result
    ):
        """形状不可识别时原样透传，不臆造空列表（避免把未知形状伪装成「无 Agent」）。"""
        monkeypatch.setattr(
            agents_router, "_impl_list_agents", AsyncMock(return_value=raw_result)
        )

        result = await service.list_agents()

        assert result is raw_result

    async def test_get_agent_delegates(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        expected = {"status": "success", "agent": {"id": "agent-abc"}}
        mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(agents_router, "_impl_get_agent", mock)

        result = await service.get_agent("agent-abc")

        mock.assert_awaited_once_with("agent-abc")
        assert result is expected
        assert not isolated_agents_storage.exists()

    async def test_create_agent_converts_dict_to_model(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        expected = {"status": "success", "agent": {"id": "agent-1"}, "message": "ok"}
        mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(agents_router, "_impl_create_agent", mock)

        request = {
            "name": "测试助手",
            "description": "适配层测试",
            "temperature": 0.3,
            "use_memory": False,
        }
        result = await service.create_agent(request)

        mock.assert_awaited_once()
        assert mock.await_args.kwargs == {}, "应以单一位置参数调用路由函数"
        passed = mock.await_args.args[0]
        assert isinstance(passed, agents_router.AgentCreateRequest), (
            f"应传入 AgentCreateRequest 实例，实际为 {type(passed)!r}"
        )
        assert passed.name == "测试助手"
        assert passed.description == "适配层测试"
        assert passed.temperature == 0.3
        assert passed.use_memory is False
        # 未提供的字段由 Pydantic 默认值补齐（不丢字段、不写 None）
        assert passed.model == "main"
        assert passed.max_tokens == 0
        assert passed.vision_enabled is False
        assert result is expected
        assert not isolated_agents_storage.exists()

    async def test_update_agent_converts_dict_to_update_model(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        expected = {"status": "success", "agent": {"id": "agent-abc"}, "message": "ok"}
        mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(agents_router, "_impl_update_agent", mock)

        result = await service.update_agent("agent-abc", {"name": "新名字"})

        mock.assert_awaited_once()
        assert mock.await_args.kwargs == {}
        args = mock.await_args.args
        assert args[0] == "agent-abc", "agent_id 应以位置参数透传"
        assert isinstance(args[1], agents_router.AgentUpdateRequest), (
            f"应传入 AgentUpdateRequest 实例，实际为 {type(args[1])!r}"
        )
        assert args[1].name == "新名字"
        assert args[1].model is None
        # 保持路由 exclude_unset=True 的局部更新语义：只有显式传入的键被设置
        assert args[1].model_dump(exclude_unset=True) == {"name": "新名字"}
        assert result is expected
        assert not isolated_agents_storage.exists()

    async def test_delete_agent_delegates(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        expected = {"status": "success", "message": "Agent 'agent-abc' 已删除"}
        mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(agents_router, "_impl_delete_agent", mock)

        result = await service.delete_agent("agent-abc")

        mock.assert_awaited_once_with("agent-abc")
        assert result is expected
        assert not isolated_agents_storage.exists()

    async def test_get_default_agent_delegates(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        expected = {"status": "success", "agent": {"id": "default"}}
        mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(agents_router, "_impl_get_default_agent", mock)

        result = await service.get_default_agent()

        mock.assert_awaited_once_with()
        assert result is expected
        assert not isolated_agents_storage.exists()


# --------------------------------------------------------------------------- #
# 三、异常语义保持（E2-A3：404 → AgentNotFoundError，400 原样上抛）
# --------------------------------------------------------------------------- #
class TestExceptionSemantics:
    """路由 404 按契约映射为 AgentNotFoundError；其余状态码原样上抛。"""

    @pytest.mark.parametrize(
        ("method_name", "call"),
        [
            ("get_agent", lambda service: service.get_agent("agent-x")),
            ("update_agent", lambda service: service.update_agent("agent-x", {"name": "n"})),
            ("delete_agent", lambda service: service.delete_agent("agent-x")),
        ],
        ids=["get_agent", "update_agent", "delete_agent"],
    )
    async def test_404_maps_to_agent_not_found(
        self, service, agents_router, monkeypatch, isolated_agents_storage, method_name, call
    ):
        """路由 404（agent 不存在）→ 契约声明的 AgentNotFoundError，且保留 cause。"""
        from fastapi import HTTPException

        from backend.core.exceptions import AgentNotFoundError

        error = HTTPException(status_code=404, detail="Agent 'agent-x' 不存在")
        monkeypatch.setattr(
            agents_router, f"_impl_{method_name}", AsyncMock(side_effect=error)
        )

        with pytest.raises(AgentNotFoundError) as exc_info:
            await call(service)

        assert exc_info.value.error_code == "AGENT_NOT_FOUND"
        assert exc_info.value.http_status == 404
        assert exc_info.value.details["agent_id"] == "agent-x"
        assert exc_info.value.__cause__ is error, "应保留原始 HTTPException 作为 cause"

    async def test_400_stays_http_exception(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        """400（校验类，如删除默认 Agent）保持 HTTPException，不得映射为 AgentNotFoundError。"""
        from fastapi import HTTPException

        error = HTTPException(status_code=400, detail="不能删除默认 Agent")
        monkeypatch.setattr(agents_router, "_impl_delete_agent", AsyncMock(side_effect=error))

        with pytest.raises(HTTPException) as exc_info:
            await service.delete_agent("default")

        assert exc_info.value is error, "异常实例应原样上抛（不得重建或包装）"
        assert exc_info.value.status_code == 400

    async def test_500_stays_http_exception(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        """500（服务端错误）不得折叠成 AgentNotFoundError。"""
        from fastapi import HTTPException

        error = HTTPException(status_code=500, detail="内部服务器错误")
        monkeypatch.setattr(agents_router, "_impl_get_agent", AsyncMock(side_effect=error))

        with pytest.raises(HTTPException) as exc_info:
            await service.get_agent("agent-x")

        assert exc_info.value.status_code == 500

    async def test_runtime_error_from_storage_not_converted(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        """agents.json 读取失败时路由抛 RuntimeError（fail-fast），适配层不拦截。"""
        monkeypatch.setattr(
            agents_router,
            "_impl_list_agents",
            AsyncMock(side_effect=RuntimeError("agents.json 加载失败")),
        )

        with pytest.raises(RuntimeError, match="agents.json 加载失败"):
            await service.list_agents()


# --------------------------------------------------------------------------- #
# 四、存储隔离（全链路 mock，不触真实 data/agents.json）
# --------------------------------------------------------------------------- #
class TestStorageIsolation:
    """全部方法在 mock 状态下运行，确认零真实落盘。"""

    async def test_all_methods_do_not_touch_storage(
        self, service, agents_router, monkeypatch, isolated_agents_storage
    ):
        for name in EXPECTED_METHODS:
            monkeypatch.setattr(agents_router, f"_impl_{name}", AsyncMock(return_value={}))

        await service.list_agents()
        await service.get_agent("agent-abc")
        await service.create_agent({"name": "临时助手"})
        await service.update_agent("agent-abc", {"name": "临时助手2"})
        await service.delete_agent("agent-abc")
        await service.get_default_agent()

        assert agents_router.AGENTS_CONFIG_PATH == str(isolated_agents_storage), (
            "AGENTS_CONFIG_PATH 未被重定向，测试存在污染真实数据的风险"
        )
        assert not isolated_agents_storage.exists(), "不应产生任何 agents.json 写入"
        assert not list(isolated_agents_storage.parent.glob("agents.json*")), (
            "tmp 目录下不应出现 agents.json 或其 .tmp 中间文件"
        )
