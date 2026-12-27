# Fork 稳定版的 Go 401 保护

[稳定版工作流](../.github/workflows/fork-stable.yml) 在只读检查任务里运行 [package.py](package.py)。每个新稳定版从匹配版本的官方安装包取出 Go 源码，校验发行包摘要和源码标识，再应用 [gateway401.patch](gateway401.patch)。补丁和构建逻辑保存在上游合并时受保护的 `fork-ci/`。

通用 APISIX 授权拒绝页触发单账号临时冷却，当前聊天请求停止并返回 503 和 `Retry-After`，不会把同一请求转给其他账号。明确的会话撤销和手动停用继续生效。

[go_overlay.py](go_overlay.py) 校验 Go 模块，运行 pool、server、upstream 三个包的测试，逐项确认五个 401 测试和会话撤销测试通过，再试编译 Linux amd64 服务。发布包只带源码，构建产物单独丢弃。源码标识按补丁后的内容重算，封包后重新解出核对。

在 Actions 选择 **Fork stable release**，勾选 **verify_only** 可对 main 的最近稳定基线演练打包。临时构建号仅用于测试，工作流不会为演练创建标签或发布 Release。

遇到冲突、遗漏测试、编译或归档校验失败时，发布停止。先在匹配的官方源码上核对行为，更新补丁并复跑演练。若官方已经提供同等保护，保留回归测试并明确迁移实现。不要跳过检查直接发布原包。

使用此工作流新生成的正式安装包里的 `upstream/` 升级 Go。已发布的旧包保持原样。仅更新 Manager 时，正在运行的 Go 服务不会随此补丁的提交而变化。
