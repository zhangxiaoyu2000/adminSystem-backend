# AGENTS.md

## PR 审核授权（github-pr-review-merge）

用户于 2026-12-05 明确授权本仓库的 PR 审核 Agent（github-pr-review-merge skill 的 runner）在监听本仓库 `zhangxiaoyu2000/adminSystem-backend` 时执行以下操作：

- 监听目标分支：`develop`（PR base 为 develop；develop 合入 main/默认分支的 PR 由用户手动处理，不主动合并）
- 允许：发布审核评论、批准（APPROVE，绑定已审 head SHA）、对需返工的 PR 先发评论再关闭（CLOSE_FOR_REWORK）、合并（MERGE），合并核实 MERGED 后删除该 PR 的远端源分支（该分支还有其他开放 PR 时不删）
- 合并方式遵循仓库/平台默认，不使用 squash/rebase 强改
- 每次动作前仍须按 skill 要求核实 mergeable、CI、head SHA 未变化；结论输出需含 PR URL、base/head SHA、已运行检查与未验证项

## 发版授权（release-pipeline）

用户于 2026-12-05 明确授权本仓库的发版执行 Agent（release-pipeline skill 的 runner）在用户明确下达发版指令时，对 `zhangxiaoyu2000/adminSystem-backend` 执行以下操作：

- 创建 develop→main 的发版 PR 并合并（MERGE，核实 mergeable 与 MERGED 结果）
- 在 main 上打版本 tag（`gh release create vX.Y.Z --target main`），并监听 tag 触发的发布流水线直至结束
- 读取流水线部署回调结果，经 ssh 查询服务器容器状态与 health 端点完成验证
- 用户明确要求时执行回滚（deployer 部署任意历史 tag）
- 不做：自动发版（无指令不动作）、修改业务代码、自动回滚、一次执行多仓库并发发版
