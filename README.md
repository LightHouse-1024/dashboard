# SVN 代码统计看板

基于 Flask + SQLite + Chart.js 的多仓库提交统计看板。通过 `svn log` / `svn diff` 和 `git log` 采集提交与增删行，适合在局域网内查看 SVN、Git 仓库的提交活跃度和代码量。

## 功能

- 多仓库统一看板，支持 SVN 与 Git 混合统计
- 提交次数、新增/删除行、变更文件、参与作者
- 按日 / 周 / 月趋势，作者排行，分支与目录分布
- 多项目对比、提交明细搜索与分页
- GitHub 风格提交热力图
- 前端仓库配置，可扫描本机 SVN 工作副本和 Git 仓库后批量导入
- 只读查看各仓库的 `svn:ignore` / `svn:global-ignores` 属性
- 后台定时增量采集，增删行回填可断点续跑

## 技术栈

Python 3.10+、Flask、SQLite、Chart.js（本地文件，无需联网）。

## 快速开始

### Windows

需要 Python 3.10+ 和 SVN 命令行；统计 Git 仓库时还需要 Git。

```powershell
git clone https://github.com/LightHouse-1024/svn-git-dashboard.git
cd svn-git-dashboard
.\deploy.ps1
```

首次运行会生成 `config.yml` 并退出，修改仓库地址后再次执行即可。日常启动：

```powershell
.\start.bat
```

也可以手动启动：

```powershell
python -m pip install -r requirements.txt
Copy-Item config.example.yml config.yml
python app.py
```

浏览器打开 `http://127.0.0.1:8090`。

### Docker

先参考 `config.example.yml` 准备 `config.yml`，然后：

```bash
docker compose up -d --build
```

## 配置

`config.yml` 只在首次启动时导入仓库，之后统一在前端「仓库配置」页面维护。完整示例见 [config.example.yml](config.example.yml)，常用项：

| 配置项 | 说明 |
|---|---|
| `svn.username` / `svn.password` | SVN 账号，留空使用本机缓存凭据 |
| `web.host` / `web.port` | 监听地址与端口，局域网访问需 `0.0.0.0` |
| `collect.interval_minutes` | 增量采集间隔，默认 60 分钟 |
| `collect.line_stats` | 增删行统计、并发数与忽略规则 |
| `discover.roots` | 「同步本地仓库」的初始扫描目录；也可在页面中修改，页面设置优先 |
| `discover.max_depth` | 扫描深度默认值（0-6，0 表示只扫描所选目录本身）；页面设置优先 |
| `repos` | 初始仓库列表，支持 `provider: svn` / `github` |

SVN 账号也可以通过环境变量 `SVN_USERNAME` / `SVN_PASSWORD` 提供。

## 使用

- 看板顶部按平台、仓库、时间、作者、分支、目录筛选
- 「仓库配置」页面新增、编辑、测试、停用仓库
- 点击「同步本地仓库」扫描本机 SVN / Git 仓库，可在页面选择或编辑扫描目录、配置扫描深度后保存，确认后批量导入；扫描识别到 `.svn` / `.git` 仓库根后会停止，不会进入仓库内部
- 选择工作副本或扫描目录时，会弹出运行看板的本机系统目录窗口；系统窗口不可用（如无图形界面或远程访问）时自动回退到网页目录选择器
- 「仓库属性」页面只读查看 SVN 忽略规则等属性
- 提交明细和作者统计支持导出 Excel，列宽自适应并跟随当前筛选条件
- 首次采集和增删行回填在后台执行，页面顶部显示进度

## 部署

- 局域网直接运行 `python app.py`，或使用 `deploy.ps1` / `start.bat`
- 生产环境建议用 Waitress（Windows）或 Gunicorn（Linux）替代 Flask 开发服务器，并放在 Nginx 后面
- 数据保存在 `data/svn_stats.db`，备份该文件即可迁移

## 已知限制

- 增删行只统计文本文件，二进制文件和忽略路径不计入
- GitHub 远程仓库目前只支持公开仓库和默认分支，排除 merge 提交
- 页面没有登录鉴权，建议仅在内网使用
- Flask 开发服务器并发能力有限，多人使用请按上面的部署建议改造

## License

[Apache License 2.0](LICENSE)
