# MyGithut12 AI 工作入口

所有 AI 开发、排障和评审前，必须先阅读[避免过度开发](docs/ai/开发必读-避免过度开发.md)和[最小开发 Skill](.agents/skills/lean-development/SKILL.md)。无需用户点名。遵守 [SECURITY.md](SECURITY.md) 以及现有审查、私有 CI 和发布门禁。

SXT 正式发布基础设施的唯一代码入口：[固定发布执行器](services/private-ci-deploy-executor/sxt_production_release/README.md)。以 `frankichen/github_mcp` 准确 `main` 为唯一版本来源，所有 AI 必须通过私有 CI 安装后统一使用固定命令 `sxt-production-release`，禁止临时编写脚本代替正式发布工具或借测试发布接口绕过正式门禁；私有 CI 通过不等于获得正式发布授权；正式发布后必须验证七节点实际运行版本及服务健康。
