"""接口契约适配层。

本包把 `public/interface_stub/*.pyi` 声明的服务类落到可实例化的适配实现上，
方法体只做「参数规整 + 委托」，不复刻业务逻辑：

- 契约签名以 `public/interface_stub/` 为准，本包不得改变语义；
- 业务实现仍在原位置（`backend/core/*`、`backend/api/routers/*`），适配层通过
  延迟导入调用，避免 `api → services → api` 的模块级循环导入。
"""
