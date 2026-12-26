# GitMirror · 部署与日常维护

在 GitLab 私有控制仓库上运行。**控制仓库负责运行，目标仓库只收 Git 对象**。
不需要 Web 服务或数据库。安装命令和完整参数见 [README](../README.md)。

## 首次部署

1. 克隆通用源码，只把 `main` 推到空的私有控制仓库。用另一独立目录 `git init -b instance`，
   从 [示例](../mirrors.example.toml) 复制 `mirrors.toml`，改好地址并启用，推到同一私有仓库的 `instance`。
   配置目录不要添加公开远端。两个分支禁止强推，仅可信维护者可写。
2. 关闭 Auto DevOps 和共享 Runner，绑定专用、受保护、允许无标签任务的 Docker Runner。
   Job 不用特权、不挂 Docker Socket。普通流水线变量覆盖权限设为“无人”，使用 Inputs。
   只开放可信 Git 站点的 HTTPS 出站，按信任域拆分控制仓库。不要把管理员凭据放进 CI。
3. 目标仓库保持私有，关闭 CI/CD、Auto DevOps 和共享 Runner。新库不要自动生成 README。
   GitLab 19.1+ 在目标项目 Job token 权限中启用推送和允许名单跨项目推送，名单只加控制项目，
   细粒度权限选 Repositories 读写。若关闭 CI 后菜单隐藏，先配权限再关闭并复核。
   调度所有者还要有目标受保护分支/标签的写权限。旧版可用每目标单独的项目令牌
   `write_repository`，以 protected + masked CI 变量保存，TOML 只写 `target_token_env` 变量名。
4. 在构建 → 流水线 → 新建流水线选择受保护的 `main`，依次跑 `validate`、`dry-run`、`sync`。
   `mirror` 留空为全部，填写名称为单项。计划任务填 `*/15 * * * *`，输入 `mode=sync`。
   默认仅预演，调度精度取决于实例。启用流水线失败通知。验证首轮、下一轮无变化和目标无流水线。

## 排障和变更

- 修改配置只提交 `instance`。暂停用 `enabled=false`，移除任务不删除归档。目标不能重复。
- `unchanged` 只比较远端引用；`planned` 是预演；`updated` 表示推送后回读匹配。
  `retained` 表示上游已不存在的目标引用，**不会删除**。
- `blocked` 表示分支非快进或标签对象被改写，整库不写，其他仓库继续。先暂停受影响项，
  保存双方引用清单和独立 bundle，再由维护者决定保留旧线还是另建目标。不要自动强推。
- `failed` 检查证书、路由、变量保护、令牌过期、允许名单、触发者权限和分支保护。
  日志不输出 Git 原始错误。按仓库查看受限的 JSON 制品和 JUnit；失败修复后先单库预演。
- 更新时只快进通用 `main`，测试后再推私有端。回滚先暂停计划，用 `git revert` 撤销对应分支的提交，
  核对目标引用和预演后恢复。主分支徽章仅代表最近一次流水线，不代表各档案的新鲜度。
- 仅镜像分支、标签和这些引用能到达的 Git 对象。LFS 文件、子模块、Issue、发布资产、镜像包和数据库另备份。
