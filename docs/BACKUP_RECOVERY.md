# 备份和恢复

backup create 在统一 writer 锁内创建副本，SQLite 使用 online backup API；配置和数据首次复制，相同内容只在相邻备份之间硬链接复用，生产源文件与备份不共享 inode。manifest.json 记录 SHA256，完成后将临时目录原子发布。

backup verify 检查每个文件和 SQLite integrity_check。backup restore 备份目录 新目录 先校验，再复制到不存在的目录，拒绝覆盖现有数据。密钥不包含在备份中，需由用户单独保存或重新生成。

灾难演练步骤：停止服务；校验备份；恢复到全新目录；用项目新配置的 DOROTHY_STORAGE 指向该副本的 storage，在隔离环境查询并审计；确认无误后人工切换配置及重启。不要在正在运行的 SQLite 上用普通文件复制替换数据库。

默认保留目标7份，但当前不自动删除旧文件（用户要求删除前确认）；超过目标时仅报告需清理，`backup prune` 可预览待裁剪文件；只有用户显式执行 `backup prune --confirm-delete` 才永久删除经过校验的旧备份。后台不会执行该删除操作。临时文件清理也只报告，不静默删除。备份和数据同盘只能用于临时恢复，不是灾难恢复；可用 DOROTHY_BACKUPS 指向已挂载的外置加密盘。异地加密备份尚未配置，不宣称完成。
