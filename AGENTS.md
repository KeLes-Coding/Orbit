# Orbit 开发指南

适用于整个仓库。默认用中文沟通，沿用所在模块的命名、语言和格式。

## 开始工作

若本机有 `docs/AI_HANDOFF.md`，先阅读其中的环境记录和历史基线。该文档仅供本地交接，不随仓库分发；当前进度以工作区代码和测试为准。

1. 先用 `git status --short --branch` 和 `git log -1 --oneline` 确认分支、基线与未提交改动。未跟踪文件也可能是正在进行的工作，不要覆盖、清理或顺手纳入本次变更。
2. 先读相关入口、调用方和测试。区分已发布版本、当前分支实现和设计目标，不把工作区内容当成远端已验证的代码。
3. 一次只处理一个可独立验证的目标。工程规范、CI 修复和业务功能尽量分开提交；要独立合入主线，必须从 `main` 的基线拆分，不能只看分支最后一次提交。
4. Git 仅做本地只读检查。切换或创建分支、暂存、提交、推送、打标签，以及 PR 合并和发布均由维护者手动执行。需要交接时给出精确文件清单，不建议 `git add .`。

## 代码边界

- `backend/app/`：FastAPI 路由在 `api/v1/`，业务编排在 `services/`，数据库访问在 `repositories/`，表模型在 `models/`。变更持久化结构时新增 Alembic 迁移，不改写已发布的迁移。
- `frontend/src/`：React + TypeScript。先检查 `api/`、`hooks/`、`stores/` 和 `components/` 中已有的请求、状态与展示逻辑，不在组件中重复实现协议解析。
- Runtime 变更先读[协议文档](./docs/runtime-protocol-v1.md)第 8 节和附录，核对实际接入范围。消息分支与执行记录是不同结构；断开流订阅不等于取消执行。
- 跨端契约以 `backend/app/protocol/` 为源。修改后在 `frontend/` 执行 `npm run protocol:generate`，检查并一同交付生成的 `src/protocol/schema.json` 和 `src/protocol/types.ts`，不要手改产物。

## 本地验证

按 [README](./README.md) 准备环境。根目录的 `Orbit/` 是本地虚拟环境，不是源码。以下命令假设已激活项目环境；对齐 CI 使用 Python 3.11 和 Node.js 22。协议生成和检查需要能在同一终端调用该环境的 `python`。

| 变更范围 | 工作目录 | 检查 |
| --- | --- | --- |
| 产品版本、包元数据、变更日志 | 仓库根目录 | `python scripts/check-version.py` |
| 会话服务 | `backend/` | `python -m pytest tests/test_conversation_refactor.py` |
| Runtime 契约及原型 | `backend/` | 安装 `prototype` 可选依赖后运行 `python -m pytest tests/protocol prototypes/langgraph_runtime.py` |
| 前端依赖与契约 | `frontend/` | 在干净环境执行 `npm ci`，再运行 `npm run protocol:check && npm run protocol:test && npm run typecheck` |
| Runtime 持久化与聊天执行 | `backend/` | 安装 `.[runtime]`，执行 `python -m pip check`，在隔离测试库迁移后运行 `python -m pytest tests/test_runtime_repository.py tests/test_runtime_acceptance.py tests/test_conversation_refactor.py` |

- 数据库测试只用一次性 PostgreSQL 实例。明确确认 `ORBIT_DATABASE_URL`（迁移）和 `ORBIT_TEST_DATABASE_URL`（测试）指向同一隔离库后，才执行 `python -m alembic upgrade head`。按 [CI 工作流](./.github/workflows/protocol.yml) 验证回滚与重新升级。未设置测试地址时持久化测试会跳过，不能算通过。
- 并发派发测试需要独占测试库，不与其他 Worker 或浏览器验收共用。仓库根目录执行 `Orbit/bin/python scripts/start-dev.py --check` 仅预检；`--run` 会启动 Worker 并消费排队任务。
- 不读取或输出真实密钥，不提交 `.env`、用户上传文件或本机环境。未经授权不迁移业务库、不调用付费模型。镜像配置留在本机，npm 锁文件使用可在 CI 访问的官方源地址。

## 交付

遵循[版本管理规范](./docs/versioning.md)。按改动更新文档及 [Unreleased](./CHANGELOG.md)，普通 PR 不升版。报告改动范围、实际执行的检查、跳过项和风险。区分本地结果与对应提交的 GitHub Actions 结果，不把开发分支推送成功当成 PR 已通过。
