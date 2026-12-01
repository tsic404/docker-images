# docker-images
some slef used docker images

## 项目即事实

镜像列表**不再维护在自动化提示词里**，以仓库本身为准：

| 事实 | 来源 |
|------|------|
| 有哪些镜像 | 含 `Dockerfile` 的一级目录（构建矩阵、周检都按目录枚举） |
| 上游仓库/分支 | `<项目>/upstream.json`；没有该文件时从 Dockerfile 的 `git clone` 行推断 |
| 上游 Dockerfile 路径 | `upstream.json` 的 `dockerfile`；未声明时按上游文件树解析（根 `Dockerfile` 优先，唯一一个嵌套的也接受，多个则报错要求声明） |

新增镜像只需要建目录 + `Dockerfile` + `version.sh`，**不用改任何自动化**。
如果上游仓库里有多个 Dockerfile，或该项目根本没有上游 Dockerfile，加一个
`upstream.json` 说明：

```json
{ "repo": "mem0ai/mem0", "branch": "main", "dockerfile": "server/Dockerfile" }
```

```json
{ "repo": null, "dockerfile": null, "note": "直接使用预发布镜像，无上游 Dockerfile" }
```

## 检查脚本

`.github/scripts/` 下的三个入口都只读，可本地跑：

```bash
python3 .github/scripts/check_upstream.py      # 上游 Dockerfile 漂移
python3 .github/scripts/check_ci.py            # 最近 N 轮构建的健康状况
python3 .github/scripts/report.py              # 两者合并成一份周检报告
```

`report.py` 退出码：`0` 一切正常，`1` 有上游漂移 / 构建失败，`2` 检查自身出错。

## 自动化

| 工作流 | 作用 |
|--------|------|
| `image-build.yaml` | 单个镜像构建（被下面两个调用）；`workflow_dispatch` 可带 `FORCE=true` 在版本未变时强制重建，用来验证 Dockerfile 改动 |
| `images-build.yaml` | 每 3 天一次，按目录枚举全部镜像并行构建 |
| `weekly-check.yaml` | 每周一检查上游漂移 + 最近 3 轮构建健康，写 job summary 并开/更新 `weekly-check` issue；全部正常时自动关闭该 issue |
| `scripts-test.yaml` | 改动脚本时跑不联网的单元测试 |

`weekly-check` 开了 issue 才说明有东西要修；构建"红着没人管"会在这里变成
一条持续更新的待办，而不是沉在 Actions 历史里。

健康检查分两层，都按仓库现状枚举，不维护清单：

- **镜像级**：最近 N 轮 scheduled 构建里每个镜像的 job，报连续失败轮数、失败步骤、日志摘要；
  以及"目录存在但没被排进矩阵"（说明发现逻辑坏了）。
- **工作流级**：所有 workflow 的启用状态与最近一次运行。覆盖镜像级看不到的
  "workflow 自己红了 / 被禁用 / 从没跑过"。失败 job 都能归到某个镜像时，
  只算镜像级问题，不重复计数。
