# SXT 正式发布固定执行器（公私双网关 / 中德美三区七节点）

唯一版本来源：`frankichen/github_mcp` 的准确 `main`；本目录由私有 CI 自身的受控 `apply-fixes.sh` 安装为 `/opt/mygithub12-sxt-production-release/<controller SHA>/`，固定命令为 `/usr/local/bin/sxt-production-release`。所有 AI 执行 SXT 正式发布统一使用该固定入口，禁止临时编写脚本代替正式发布工具；私有 CI 通过不等于获得正式发布授权；正式发布后必须验证七节点实际运行版本及服务健康。普通 CI 构建容器不获得生产 SSH、生产配置或 callback 凭据。部署 MyGithut12 只安装代码，不启动 SXT 发布，不自动开关或重建网关。

使用者必须通过现有授权入口在私有 CI 的操作机（已有生产 SSH 权限的用户）运行，不能将此命令当成任意远程 shell；`start_test_deployment` 仍然只发布 gongshi-test，`start_infrastructure_deployment` 仍然只升级 MyGithut12 控制面。当前没有通用生产 MCP 写接口，本固定执行器为正式发布的操作入口。

## 运行契约

```sh
sxt-production-release --inventory
sxt-production-release --from-private-ci \
  --expected-sha <当前SXT完整main_SHA> \
  --private-ci-job-id <准确main的repo-auto-check_job_id> \
  --expected-current-production-sha <七节点实际活动完整SHA> \
  --rolling-compatibility-evidence '<本次准确版本兼容性审核证据>'
```

第二条只准备包及运行配置，不执行数据库 Migration 或切流。实际生产发布在同一已授权命令追加 `--activate --authorization-scope '<明确用户授权范围>'`。已有 staged 包用 `--resume-staged`，未知结果保留 journal 并人工核对。禁止拿 `confirm` 代替用户业务授权。禁止在普通 CI Job 内执行生产命令。

固定执行器通过本机 Controller 的既有认证 callback `/internal/deployments/sxt-production-proof` 实时取得只读证明：准确远端 main/tree、准确 main repo-auto-check、10 个关键步骤、未 superseded 的可复用 attestation、idle Worker、当前已验证 gongshi-test registry 和实际 deployment ID。只接受 SHA/job 两个字段，拒绝 caller 传入 proof、shell、host、secret 或人工成功状态。回调凭据继续使用现有权限 0600 的文件，只访问固定 loopback，禁代理/重定向。每个发布阶段重新获取证明，main 漂移、CI 缺失、测试未发布或控制面不支持就停止。

`--from-private-ci` 从验证通过的测试部署 ID 定位同一构建的保留产物；并与固定测试节点上的实际校验清单和 manifest 哈希比对。后端-only 包在本机通过准确源码的原有 build_frontend_assets 真实构建静态资产（缓存命中须逐文件校验，键包含 Git H5/OpenAPI/icon/构建输入、Node/npm）；不从生产服务器下载前端。完整包校验及来源回读成功后才 staging；复用已有组装包（`--release-dir`）和恢复已 staging 包（`--resume-staged`）均必须对照已验收测试后端清单和本地准确静态缓存重新完成独立来源校验，并核对七节点已 staging 校验清单与 manifest 哈希一致。所有运行状态、资产缓存、receipt、生产资源引用及 SSH known_hosts 仍留在现有受保护的本机目录 `/home/xiaowu/lenshub-resources/infra-20261204/production-release` 及其现有配置目录，严禁提交到 Git。

正式公网/内网 Nginx 网关只复用各生产节点已验证的生产模板，不从 gongshi-test 制品同步网关配置；测试网关模板的 Git 差异不阻塞正式业务发布。Compose 和正式静态 Web 容器实际挂载的 `deploy/nginx/lenshub-test.conf` 仍属于运行结构检查，变更必须先审核运行模板。网关实际配置指纹、双网关 `nginx -t`、切换和健康验证不变。

七节点真实架构检查、等价 runtime 模板、三区数据库预检/备份/正向 Migration、既有 node release_gate、双网关切换和 Worker/Scheduler leader 角色全部保留。跨区签发、短码摘要命名空间、其他不兼容协议须按独立协调切换契约验收，不得用常规 rolling。未完成的路由切换仅允许补偿恢复原路由，不自动回滚已完成 release，不执行 down、删除数据或重建网关。

## 验收

`tests/test_sxt_production_release.py` 和 `tests/test_sxt_artifact_provenance.py` 属于现有 `repo-auto-check` Python workspace；controller 证明测试位于 `services/github-action-service/tests/test_sxt_production_proof.py`。`tests/sxt_production_release_real_nginx.py` 是本机隔离双 Nginx TLS/route/reload 实测（只使用独立回环容器，不需要/不允许生产访问），在有 Docker 的操作机针对发布器改动运行。部署后的真实七节点 `--inventory` 不等同完整生产切流验收。必须在明确发布授权、准确当前 main CI 及实际测试环境验证后才可执行正式切流。
