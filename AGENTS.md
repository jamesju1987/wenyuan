# 文渊

- 当前版本为 1.10.0。先读《开发指南.md》《升级说明.md》和 docs/代码索引.md。原始发行版在 Git 标签 v1.6.4，原版行为见 docs/功能地图.md 和 docs/问题与优化建议.md。
- 使用 .venv/bin/python scripts/dev.py 验证页面。正式入口会接管旧数据，临时验证使用样例数据，避免改动用户真实文件、监听设置和启动项。
- 运行 .venv/bin/python tests/run.py Flow Risks Release Optional Gemini CRM 做完整回归。涉及前端时运行 node --check static/app.js。性能测试独立运行 .venv/bin/python tests/run.py Benchmark。
- 变更接口、归档逻辑或数据模型后同步更新对应文档。发行包用 scripts/release.py 生成，用 tests/upgrade.py 验证。排除 data、.dev、.venv、测试与本机配置。
