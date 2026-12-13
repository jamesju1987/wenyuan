# 文渊

- 从《开发指南.md》与 docs/功能地图.md 开始。原始发行版在 Git 标签 v1.6.4，已知问题及单项测试见 docs/问题与优化建议.md。
- 使用 .venv/bin/python scripts/dev.py 验证页面。正式入口会接管旧数据，临时验证使用样例数据，避免改动用户真实文件、监听设置和启动项。
- 运行 .venv/bin/python tests/run.py Flow Optional 检查常规流程。Risks 组专门验证已知问题，修复后让对应测试通过。涉及前端时运行 node --check static/app.js。
- 变更接口、归档逻辑或数据模型后同步更新对应文档。打包发行版时排除 data、.dev、.venv、测试与本机配置。
