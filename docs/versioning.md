# Orbit 版本管理

前后端作为一个产品交付。以 [后端项目元数据](../backend/pyproject.toml) 的 `project.version` 为准，前端包和锁文件根包同步。开发分支中的数字是发布目标，是否已发布以 [变更日志](../CHANGELOG.md) 和对应 Git 标签为准。`0249a4c` 是追溯确定的 `0.1.0` 基线，不需要重写历史或补发旧版本。

产品版本采用 `MAJOR.MINOR.PATCH`，标签为 `vMAJOR.MINOR.PATCH`。`0.x` 阶段新功能和不兼容变更升次版本，兼容修复升补丁版本；不兼容变更必须写明升级步骤。公开接口稳定后再进入 `1.0.0`，此后不兼容变更升主版本。HTTP API、Runtime 协议和 Alembic 迁移各自编号，不随产品版本自动升级。

## 日常开发

1. 从 `main` 建立 `feat/`、`fix/`、`refactor/`、`docs/` 或 `chore/` 分支。提交采用 `类型(可选范围): 摘要`，例如 `feat(runtime): persist execution records`。通过 PR 合入主线。
2. 在变更日志顶部的 `## [X.Y.Z] - Unreleased` 下按需记录 Added、Changed、Fixed、Removed 和 Breaking Changes。只写已实现的行为，注明数据库迁移及兼容性影响。
3. 新周期开始时更新后端版本，在 `frontend` 下运行 `npm version X.Y.Z --no-git-tag-version --ignore-scripts` 同步前端，再添加对应的未发布标题。不要为每个 PR 单独升版。
4. 在仓库根目录执行 `python3.11 scripts/check-version.py`。检查工具使用 Python 3.11+ 标准库，不改变应用的 Python 3.10 最低要求。

## 主线合并条件

`main` 禁止删除和强制推送。必须通过 PR 合并，当前不要求他人审批，但必须解决所有审查讨论。以下三项 GitHub Actions 检查均为必需：

| 检查名 | 验证内容 |
| --- | --- |
| `version` | 产品版本、锁文件与变更日志一致 |
| `contracts` | 后端协议与原型、前端生成产物、协议测试及类型检查 |
| `persistence` | Runtime 依赖一致性、PostgreSQL 迁移、仓储与聊天执行验收、会话回归、回滚与重新升级 |

以 PR 页面对应提交的检查结果为准。若检查一直显示 `Expected`，先核对 PR 是否包含工作流及其依赖、是否触发 `pull_request`、任务名是否与规则一致。不要用空任务代替验证。更名时先让新检查运行，再由维护者更新规则，最后移除旧检查。

## 手动发布

涉及 Runtime 升级时，在发布说明中列出数据库迁移、检查点初始化、Worker 和前后端部署顺序，参照[部署指南](../backend/README.md#runtime-chat-deployment)。先在隔离库演练升级与回滚。CI 的降级测试仅验证迁移脚本可执行，不代表生产数据可无损回退；生产升级前应排空任务并确认备份可恢复。

1. 发布 PR 将顶部标题中的 `Unreleased` 改为实际发布日期 `YYYY-MM-DD`，核对升级说明。运行 `python3.11 scripts/check-version.py --tag vX.Y.Z` 预检，等待测试和 CI 通过。
2. 合入 `main` 后核对发布提交及其检查结果。由维护者在该提交创建带注释的 `vX.Y.Z` 标签并推送。`v*` 标签允许创建，禁止修改、强推和删除，推送前务必核对版本号和提交。
3. 标签推送会再次校验版本和日志，不会自动发布。检查通过后，维护者在 GitHub 选择该标签创建 Release，正文采用对应的日志条目。若需修正已发布代码，发布新版本。
