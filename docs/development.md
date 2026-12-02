# 开发指南

`dashboard/` 是 FastAPI 面板。页面在 `dashboard/app/web/templates/`，原生脚本和 CSS 在 `dashboard/app/web/static/`，路由在 `dashboard/app/web/routes/`。SQLite、OneBot、采集、媒体和投递分别位于 `dashboard/app/` 的对应子目录。

`worker/` 是独立摘要任务。主要入口为 `qq_summary.py`，`adapters.py` 调用 OneBot 或模型接口，`codex_model.py` 运行受限 Codex，`state.py` 保存摘要账本，`cloud_bridge.py` 处理面板和摘要任务之间的本机接口。`ops/` 和 `config/` 分别存放部署脚本和公开示例。

## 跑测试

从 Git 的 Linux 工作树根目录启动。需要 Python 3.11 或更新版本。建议用 Ubuntu 24.04 的 Python 3.12。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r dashboard/requirements.txt -r dashboard/requirements-dev.txt
(cd dashboard && python -m pytest -q)
python -m unittest discover -s worker -p test_trial.py
bash -n ops/install.sh
sh -n ops/with-proxy
```

测试使用模拟 QQ 和模型数据。把自己测试生成的数据库、配置和真实凭据留在 Git 工作树之外。涉及发送、删除、QQ 重启的改动请在自己的隔离群和测试账号做验证。

## 导出给另一台机器

维护者若使用 Git，可以导出纯源码压缩包：

```bash
git archive --format=tar.gz --prefix=QQSummarizer/ -o QQSummarizer-linux.tar.gz main
```

将生成的压缩包传到 Ubuntu 主机，解压后按[安装指南](install.md)配置。
