# MyGithut12 在线 SQLite 备份与 CI I/O 隔离

## 2026-10-17 事故结论

直接原因已通过暂停/恢复对照确认：Controller 容器内一次性 `python -`
备份子进程（宿主机 PID 3185697）持续写盘，阻塞同一 NVMe 上的 Podman。
源 `/data/mygithub12.db` 只读；目标为
`/data/backups/pzpp316-workspace-session-repair-20261017T075717Z/mygithub12-pre-repair.sqlite (deleted)`。
运行约 47 分钟，物理写入 228,518,629,376 字节，逻辑写入约 795 GB，
目标仅约 3.6 GB。删除目录项没有终止持有文件描述符的备份。
当时磁盘利用率约 99%，写等待最高 430ms；停止该子进程后恢复。

生命周期缺陷可在本机 AgentDock 源码中核实：
`internal/tool/command/session/shell_unix.go` 使用 `exec.CommandContext`，
`runner.go` 的停止操作调用 `cmd.Process.Kill()`。
这不会把 Docker daemon 创建的容器 exec 进程一起取消。
执行日志可见同期调用超时；命令会话结束不代表容器内工作结束。
本次没有修改 AgentDock 或 Laya 文件。

原始 stdin Python 脚本和完整参数未被审计留存，因此不能把某个具体
`backup(pages=...)` 参数认定为原脚本事实。隔离测试已经确定一种与写入
放大一致的机制：没有固定读事务时，分批 online backup 遇到源 WAL 提交
会重新复制；每步都提交写入，可令剩余页数长期不减少。
相同写入条件下，固定读快照可以正常完成。此证据区分了已观测的故障、
可复现的 SQLite 机制和无法回溯的原脚本细节。

## 支持的备份入口

部署文件：

- `services/github-action-service/scripts/sqlite_backup.py`
- `services/github-action-service/deploy/mygithub-sqlite-backup@.service`

在 Controller 宿主机安装，先确认 `/data` 对应的物理设备确实是
`/dev/nvme0n1`（否则修改 unit 中两个带宽设备路径），再执行：

```sh
sudo install -d -m 700 /opt/mygithub-maintenance /var/backups/mygithub12
sudo install -m 755 services/github-action-service/scripts/sqlite_backup.py /opt/mygithub-maintenance/sqlite_backup.py
sudo install -m 644 services/github-action-service/deploy/mygithub-sqlite-backup@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start --no-block mygithub-sqlite-backup@repair-20261017T090000Z.service
sudo systemctl status mygithub-sqlite-backup@repair-20261017T090000Z.service
sudo journalctl -u mygithub-sqlite-backup@repair-20261017T090000Z.service
```

每次使用唯一实例 ID。没有 timer，不会自动启动或自动重试生产全库备份。
输出为 `/var/backups/mygithub12/mygithub12-<ID>.sqlite`，权限 0600。
只有日志 JSON `status=passed` 且 unit 成功退出才能用于后续修复。
文件存在时拒绝覆盖；同一源库在共享锁目录中只允许一个备份。

## 保护机制

1. 源库以 `mode=ro` 打开，`BEGIN` 后真实读取固定 WAL 快照。
   不使用 `immutable=1`，不跳过 WAL，不锁住业务 Writer。
   unit 对主数据库文件强制只读，源目录允许 SQLite 管理 WAL/SHM 侧文件；
   WAL 模式在侧文件暂时不存在时也需要此目录权限。不会修改源库逻辑数据。
2. 剩余页数回退、快照页数改变、临时目标删除/替换立即失败。
3. 默认逻辑复制上限 16 MiB/s，CLI 最大 32 MiB/s。2026-12-03 源库
   已增长至约 5.76 GB，原固定 600 秒总预算导致两次官方备份超时。
   默认 CLI 总预算仍为 600 秒，允许明确指定最大 1800 秒总预算。
   固定读快照的复制子进程独立限制在最多 600 秒；该进程退出、释放源库
   快照后，另一个受控子进程仅使用总预算剩余时间完成 quick_check/fsync。
   两个阶段都有 supervisor 硬超时、worker alarm、parent-death signal。
   失败记录区分 copy 和 verify；成功结果记录两个阶段耗时。
4. systemd 保留原读 32 MB/s、写 16 MB/s、内存 256 MB、CPU 50% 限制，
   明确指定 1800 秒总预算、1830 秒停止整个进程组，5 秒后强制清理。
   服务保留至少 8 GiB 可用空间；复制前及复制中按剩余页数检查目的盘，
   源盘若不同也检查预留空间。任何不足都失败，不发布备份。
5. 私有 `.partial` 输出完成 quick_check、fsync 后原子发布，禁止覆盖。
   失败不发布文件；正常失败会清理自己的 partial。SIGKILL/断电可能留下
   partial，绝不可把它当作备份。固定快照仍最多持有 600 秒。

如果复制阶段 600 秒或完整流程 1800 秒内无法完成，应安排受控维护窗口
或更快的隔离备份介质。不得改为无限时限、取消资源限制、反复自动重试，
或跳过完整性校验。控制面没有新增自动修复、业务状态写入或 CI 结果改写。

## 监控、异常处理及边界

检查 `journalctl -u 'mygithub-sqlite-backup@*'` 的失败状态；备份失败必须
阻止依赖该备份的运维修复继续。`systemctl show <unit> -p Result -p ControlGroup`
和 cgroup 的 `cgroup.procs` 可核对是否已退出。
如需取消，使用 `systemctl stop <unit>`，不要只杀外层 `docker exec`，
不要先删输出。进程退出后才能处理遗留 partial。

这是宿主机维护组件，不需要重启 Controller/Worker，也不改变公网能力版本。
任意持有 root/Docker 权限的脚本仍可绕过该入口；本修复没有宣称能阻止
所有特权命令。仓库 `AGENTS.md` 强制后续本仓库运维使用这个受控入口。

回滚：确认没有活动备份后，移除模板及 `/opt/mygithub-maintenance/sqlite_backup.py`
并 `systemctl daemon-reload`。保留已验证备份。回滚不应恢复无时限的 ad hoc
备份方式；Controller 容器、数据库和 de Nginx 都无需回滚。
