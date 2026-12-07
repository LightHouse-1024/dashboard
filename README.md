# SVN 代码统计看板

基于 Flask + Chart.js + SQLite 的多仓库 SVN 统计看板。通过 `svn log` 采集提交元数据，通过 `svn diff` 统计增删行，支持按仓库、月份、时间范围、作者、分支、目录查看提交与代码量。

- 访问方式：浏览器打开 `http://<服务器IP>:8090`
- 数据存储：`data/svn_stats.db`（SQLite，自动生成）
- 采集方式：后台定时增量采集，首次全量回填增删行，可中断续跑

---

## 1. 功能一览

- 多 SVN 仓库统一配置、统一看板
- 总提交数、新增行、删除行、变更文件数、参与作者数
- 按日 / 周 / 月趋势图
- 按作者排行、按分支分布、按目录活跃度 Top15
- 月份选择与快捷时间范围（今日 / 本周 / 本月 / 最近30天 / 最近90天 / 今年 / 全部 / 自定义）
- 作者工作量统计表：每位作者的总提交数、新增行、删除行、影响行数、变更文件、活跃天数、最近提交
- 多项目对比：每个选中项目单独显示提交数、新增行、删除行，并给出合计
- 提交明细：分页、搜索作者/备注/版本号
- 手动刷新采集、采集进度与增删行覆盖率展示
- 只读的「仓库属性」页面：查看各仓库/目录的 `svn:ignore`、`svn:global-ignores` 等属性，支持搜索和复制
- 前端「仓库配置」页面：新增、编辑、测试连接、停用仓库，停用后可选择清理历史数据
- 一键扫描并同步本机 SVN 工作副本和 Git 仓库，确认后批量导入
- GitHub 风格「提交活跃度」热力图：按年切换，颜色深浅表示每天提交数
- 支持 SVN 与 GitHub 仓库混合统计：GitHub 使用本地 bare clone + `git log` 采集，默认分支、公开仓库

---

## 2. 目录结构

```
dashboard/
├─ app.py                  Flask 页面、API、后台调度
├─ collector.py            SVN 采集器（元数据 + 增删行）
├─ deploy.ps1              Windows 一键部署脚本
├─ start.bat               Windows 一键启动脚本
├─ config.example.yml      配置模板
├─ config.yml              本地配置（由模板生成，不提交）
├─ requirements.txt        Python 依赖
├─ templates/index.html    看板页面
├─ static/app.js           前端交互与图表
├─ static/style.css        样式
├─ static/chart.umd.min.js Chart.js（本地文件，无需联网）
├─ data/svn_stats.db       采集数据（自动生成，注意备份）
├─ Dockerfile
├─ docker-compose.yml
└─ .dockerignore
```

---

## 3. 环境要求

| 项目 | 要求 |
|---|---|
| Python | 3.10 及以上（当前使用 3.13） |
| SVN 客户端 | 需要 `svn` 命令可用（SlikSVN / TortoiseSVN 命令行组件） |
| Git（可选） | 统计 GitHub 仓库时需要 `git` 命令可用 |
| 网络 | 能访问 SVN / GitHub 服务器 |
| 浏览器 | Chrome / Edge 等现代浏览器 |
| Docker（可选） | 仅使用 Docker 部署时需要 |

验证环境：

```powershell
python --version
svn --version --quiet
git --version
```

---

## 4. 本机快速启动（Windows）

### 4.1 一键部署（推荐）

仓库自带 `deploy.ps1`，会自动检查 Python、创建虚拟环境、安装依赖、生成 `config.yml` 并启动服务：

```powershell
git clone https://github.com/LightHouse-1024/dashboard.git
cd dashboard
.\deploy.ps1
```

首次运行会生成 `config.yml` 并退出，修改仓库地址后再次执行即可启动。常用参数：

```powershell
# 安装依赖、首次采集元数据，然后启动
.\deploy.ps1 -Init

# 只安装依赖和生成配置，不启动
.\deploy.ps1 -InstallOnly

# 不使用虚拟环境，直接用系统 Python
.\deploy.ps1 -NoVenv
```

如果提示脚本被系统禁止运行，可用：

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy.ps1
```

脚本只负责本机安装与启动；作为 Windows 服务常驻、Linux 和 Docker 部署见第 7 节。

首次部署完成后，日常启动直接双击 `start.bat`，或执行：

```powershell
.\start.bat

# 不自动打开浏览器（服务器、计划任务等场景）
.\start.bat -NoBrowser
```

`start.bat` 会自动使用 `.venv`（如果存在）、读取 `config.yml` 中的端口，并在检测到服务已运行时直接打开页面，不会重复启动。

### 4.2 手动安装依赖

```powershell
cd dashboard
python -m pip install -r requirements.txt
```

### 4.3 修改配置

先复制配置模板：

```powershell
Copy-Item config.example.yml config.yml
```

编辑 `config.yml`，至少确认：

- `repos` 中的仓库名称和 URL
- `web.port`（默认 8090）
- 如果 SVN 需要账号，填写 `svn.username` / `svn.password`，或使用环境变量 `SVN_USERNAME` / `SVN_PASSWORD`

### 4.4 首次采集元数据

```powershell
python collector.py --init
```

该命令只采集提交记录、作者、时间、变更文件，速度快（数千个提交约几十秒）。

### 4.5 启动看板

```powershell
python app.py
```

浏览器访问：`http://127.0.0.1:8090`

启动后后台会自动继续：

1. 每 60 分钟做一次增量采集；
2. 对尚未统计的提交逐个执行 `svn diff`，补齐新增/删除行，页面顶部显示进度。

### 4.6 可选命令

```powershell
# 只回填增删行（可限制本次处理数量，适合先试跑）
python collector.py --lines --limit 20

# 元数据 + 增删行一起跑
python collector.py

# 修改忽略属性后，重置全部增删行统计，启动 app.py 后自动重算
python collector.py --reset-lines
```

---

## 5. 配置说明（config.yml）

| 配置项 | 说明 | 默认 |
|---|---|---|
| `timezone` | 统计时区 | `Asia/Shanghai` |
| `svn.binary` | svn 可执行文件 | `svn` |
| `svn.username` / `svn.password` | SVN 账号，留空使用本机缓存凭据 | 空 |
| `svn.timeout_seconds` | 单次 svn 命令超时 | 600 |
| `git.binary` | git 可执行文件 | `git` |
| `git.timeout_seconds` | GitHub clone / fetch 超时 | 1800 |
| `collect.interval_minutes` | 增量采集间隔（分钟） | 60 |
| `collect.metadata` | 是否采集提交元数据 | true |
| `collect.line_stats.enabled` | 是否统计增删行 | true |
| `collect.line_stats.use_svn_ignores` | 自动读取各仓库的 `svn:ignore` / `svn:global-ignores` 作为忽略规则 | true |
| `collect.line_stats.ignore_cache_minutes` | 忽略属性缓存时间（分钟），修改属性后最多延迟这么久生效 | 60 |
| `collect.line_stats.concurrency` | diff 并发数，服务端压力大时调小 | 4 |
| `collect.line_stats.max_retries` | 单版本失败重试次数 | 3 |
| `collect.line_stats.exclude_paths` | 跳过路径（包含匹配，不区分大小写） | target、node_modules、dist 等 |
| `collect.line_stats.exclude_extensions` | 跳过后缀（图片、压缩包、二进制等） | 见 config.yml |
| `web.host` | 监听地址，局域网访问需 `0.0.0.0` | `0.0.0.0` |
| `web.port` | 页面端口 | 8090 |
| `web.page_size` | 提交明细分页大小 | 20 |
| `web.properties_cache_minutes` | 仓库属性页面缓存时间（分钟） | 60 |
| `repos` | 仓库列表：`name` + `url`，`provider`（svn/github），GitHub 可选 `branch`；SVN 可选 `working_copy` | 按配置 |
| `discover.roots` | 「同步本地仓库」扫描的目录；留空时使用已配置仓库的上级目录 | 空 |
| `discover.max_depth` | 扫描最大目录深度 | 3 |

修改 `config.yml` 后需要重启服务。采集进度保存在数据库里，重启不会丢失。

### 5.0 仓库配置以数据库为准

`config.yml` 中的 `repos` 只在**首次启动**时导入 SQLite，用于初始化。之后新增、编辑、停用仓库统一在前端「仓库配置」页面操作，数据库是唯一数据源；后续再改 `config.yml` 不会覆盖前端修改。

如果需要重新用 `config.yml` 覆盖，可删除数据库中的 `repo_config_seeded` 记录后重启，但会重新导入配置中的仓库（不会自动删除数据库中已有的其他仓库）。

### 5.1 忽略规则来源

增删行统计会合并以下三类规则：

1. 各仓库自身的 `svn:ignore`：只作用于该属性所在目录的直接子项；
2. 各仓库自身的 `svn:global-ignores`：作用于该属性所在目录下的所有层级；
3. `config.yml` 的 `exclude_paths` / `exclude_extensions`：作为兜底规则。

忽略属性会按仓库缓存（默认 60 分钟），并持久化到数据库，重启不会重复全量读取。属性修改后可立即刷新：

```powershell
python collector.py --refresh-ignores
# 然后重启 app.py
```

在项目根目录设置递归忽略规则（示例）：

```powershell
svn propset svn:global-ignores "target
node_modules
dist
*.log" .
svn commit -m "添加统计忽略规则"
```

说明：仓库配置好 `svn:ignore`（部分仓库还配置了 `svn:global-ignores`）后，只需在 SVN 中维护属性，不需要再为每个项目单独改配置。

如果希望在修改属性后让历史数据也按新规则统计：

```powershell
python collector.py --reset-lines
# 然后启动 app.py，后台会重新计算所有提交的增删行
```

---

## 6. 页面操作说明

### 6.1 筛选栏

- **仓库**：先选择平台（全部 / SVN / Git），再在下方胶囊中多选仓库；胶囊单行横向滚动，统计范围取所选仓库
- **时间**：快捷范围（今日、本周、本月、最近30天、最近90天、今年、全部、自定义）
- **月份**：选择某一个自然月，自动切换为整月统计；与时间快捷项互斥
- **作者 / 分支 / 目录**：下拉单选过滤
- **粒度**：趋势图按日、周、月聚合
- **刷新数据**：立即触发一次增量采集

### 6.2 指标卡

提交次数、新增行数、删除行数、变更文件、参与作者。增删行按“已完成统计的提交”汇总，回填未完成时会持续增长。

### 6.3 作者工作量统计

- 多项目选中时，每个项目下显示「提交 / 新增 / 删除」三列，右侧为合计
- 只选一个仓库时自动隐藏项目列
- 点击任意表头可升序/降序排序，项目子列也可独立排序
- 未统计行的项目显示「—」

### 6.4 提交明细

- 按提交时间倒序
- 支持搜索作者、备注、版本号、仓库名
- 分页浏览，展示增删行与行数统计状态

### 6.5 采集进度

页面顶部显示「增删行统计：已完成 X / Y 个提交（Z%）」。首次全量回填耗时取决于 SVN 服务器响应速度和历史提交数量，当前实现按最新提交优先。重算期间进度条会变成橙色，并提示「当前为部分数据」。

### 6.6 仓库属性页面

点击看板右上角「仓库属性」进入只读属性页面：

- 按仓库切换，展示仓库内所有目录/文件的非技术属性
- 支持按路径、属性名、属性值搜索
- 每个属性值可一键复制
- 默认隐藏 `svn:mime-type`、`svn:mergeinfo` 等技术属性，避免页面数据量过大
- 首次读取一个仓库约需 20~30 秒，之后按 `web.properties_cache_minutes` 缓存；点击「重新读取」可强制刷新
- 如果 `config.yml` 中配置了 `working_copy` 且路径存在，页面优先从本地工作副本读取属性，通常 1~3 秒完成，并在页面标注「本地工作副本」；未配置或路径不存在时回退到 SVN 服务器
- 本地工作副本可能落后于仓库最新版本，查看前建议先对工作副本执行 `svn update`
- 页面只读，不提供增删改；修改属性请在 TortoiseSVN 或命令行完成

### 6.7 仓库配置页面

点击看板右上角「仓库配置」进入：

- 新增仓库：名称、类型（SVN / GitHub）、仓库地址、默认分支（GitHub）、可选工作副本路径（SVN）、是否启用
- **同步本地仓库**：点击后扫描本机目录，自动列出发现的 SVN 工作副本和 Git 仓库，已存在的仓库会标记并跳过，勾选后一次导入
- 扫描目录优先使用 `config.yml` 的 `discover.roots`；留空时自动使用已配置仓库的上级目录，例如 SVN 工作副本目录和本地 Git 仓库目录
- 支持「测试连接」，SVN 读取最新版本号，GitHub 读取默认分支和最新提交
- 编辑仓库名称、类型、地址、分支、工作副本、启用状态
- 仓库已有统计数据时不能直接修改地址、类型或分支，需要新建仓库或先清理数据
- 停用仓库：停止采集，历史统计保留，看板仍可查询
- 清理数据：仅停用后提供，会删除该仓库全部提交与行数统计，不可恢复
- 保存后会触发一次采集

注意：该页面没有登录鉴权，请仅在内网使用，或通过 Nginx Basic Auth 限制访问。「同步本地仓库」会读取服务器本机目录，不要在公网暴露此页面。

### 6.8 提交活跃度热力图

位于图表下方，按年展示每天的提交次数：

- 支持切换年份（数据中存在提交的年份）
- 颜色越深表示当天提交越多；鼠标悬停显示日期和提交数
- 跟随仓库、作者、分支、目录筛选
- 按整年统计，不受上方月份和时间范围影响
- 右上角显示该年总提交数；右侧展示活跃天数、日均提交、单日最高、最长连续提交

### 6.9 GitHub 仓库统计

在仓库配置里把类型选为 Git / GitHub，填写 Git clone 地址或本地仓库路径即可：

- 远程地址支持 `https://github.com/owner/repo.git` 或 `git@github.com:owner/repo.git`
- 也可以直接填写本机 Git 仓库路径，例如 `C:/work/my-repo`，会直接读取本地仓库，不再复制一份 clone
- 默认分支可留空，自动读取仓库 HEAD 分支
- 远程仓库首次采集会在 `data/git/<仓库ID>.git` 执行 bare clone，之后用 `git fetch` 增量更新
- 使用 `git log --numstat` 统计提交、作者、文件、增删行，排除 merge 提交
- 提交明细的版本列显示短 SHA，而不是 SVN 的 `r123`
- Git 仓库不适用 SVN 属性页面
- 当前只支持公开远程仓库；私有仓库 Token 在后续版本支持

---

## 7. 部署给其他人使用

### 7.1 内网直接部署（最简单）

1. 将整个项目目录复制到服务器（建议不复制 `data/`，首次启动重新采集；如需保留历史数据则一并复制）。
2. 安装 Python 3.10+ 和 SVN 客户端；在项目目录执行 `.\deploy.ps1` 自动安装依赖并启动（也可手动 `python -m pip install -r requirements.txt`）。
3. 修改 `config.yml` 的端口等全局配置；仓库可用 `config.yml` 预置，也可启动后在前端「仓库配置」页面维护。
4. 首次部署可执行 `.\deploy.ps1 -Init` 完成安装、首次采集和启动（或手动 `python collector.py --init` 后 `python app.py`）。
5. 服务器防火墙放行 8090 端口（或自定义端口），其他同事访问 `http://<服务器IP>:8090`。

Windows 防火墙示例（管理员 PowerShell）：

```powershell
New-NetFirewallRule -DisplayName "SVN Dashboard 8090" -Direction Inbound -Protocol TCP -LocalPort 8090 -Action Allow
```

### 7.2 作为 Windows 服务常驻（可选）

可使用 NSSM 将 `python app.py` 注册为服务，避免关闭命令行后停止：

```powershell
nssm install svn-dashboard "C:\Python313\python.exe" "C:\svn-dashboard\app.py"
nssm set svn-dashboard AppDirectory "C:\svn-dashboard"
nssm set svn-dashboard Start SERVICE_AUTO_START
nssm start svn-dashboard
```

### 7.3 Linux systemd（可选）

```ini
[Unit]
Description=SVN Dashboard
After=network.target

[Service]
WorkingDirectory=/opt/svn-dashboard
ExecStart=/usr/bin/python3 /opt/svn-dashboard/app.py
Restart=always

[Install]
WantedBy=multi-user.target
```

保存为 `/etc/systemd/system/svn-dashboard.service`，然后：

```bash
systemctl daemon-reload
systemctl enable --now svn-dashboard
```

### 7.4 Docker 部署

服务器安装 Docker 后，在项目目录执行：

```bash
docker compose up -d --build
docker compose logs -f
```

说明：

- 容器内端口 8090，映射到宿主机 8090
- `./data` 挂载到容器 `/app/data`，数据库持久化
- `./config.yml` 只读挂载，修改配置后重启容器：`docker compose restart`
- 如需 SVN 账号，取消 `docker-compose.yml` 中 `SVN_USERNAME` / `SVN_PASSWORD` 的注释

### 7.5 反向代理与访问控制

看板本身没有登录功能，建议只在内网使用。需要域名或统一入口时，用 Nginx 反向代理到 `127.0.0.1:8090`：

```nginx
server {
    listen 80;
    server_name svn-dashboard.example.com;

    auth_basic "SVN Dashboard";
    auth_basic_user_file /etc/nginx/.htpasswd;

    location / {
        proxy_pass http://127.0.0.1:8090;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

注意：当前前端使用绝对路径 `/api`、`/static`，暂不支持部署在子路径（如 `/svn-dashboard/`）下，建议使用独立域名或独立端口。

### 7.6 数据备份与迁移

数据库为单文件 SQLite，备份 `data/svn_stats.db` 即可。服务停止时直接复制：

```powershell
Copy-Item data\svn_stats.db D:\backup\svn_stats_20261202.db
```

服务运行中建议用 SQLite 在线备份：

```powershell
python -c "import sqlite3; s=sqlite3.connect('data/svn_stats.db'); d=sqlite3.connect('D:/backup/svn_stats.db'); s.backup(d); d.close(); s.close()"
```

迁移到新服务器：复制代码 + `config.yml` + `data/svn_stats.db`，安装依赖后直接启动即可。

### 7.7 升级代码

1. 备份 `data/` 和 `config.yml`；
2. 替换 `app.py`、`collector.py`、`templates/`、`static/` 等代码文件；
3. 重启服务。数据库表使用 `CREATE TABLE IF NOT EXISTS`，已有数据不会被清空。

### 7.8 上传 SVN / 交接给同事

- 建议提交：`app.py`、`collector.py`、`config.yml`、`requirements.txt`、`templates/`、`static/`、`Dockerfile`、`docker-compose.yml`、`.dockerignore`、`README.md`
- 不要提交：`data/`（数据库）、`__pycache__/`、`*.pyc`
- 上传前检查 `config.yml` 是否包含明文密码；更推荐留空，让使用者通过环境变量 `SVN_USERNAME` / `SVN_PASSWORD` 提供
- 如果希望同事下载后直接有数据，可以连同 `data/svn_stats.db` 一起打包；否则对方首次启动后自动采集
- 对方环境若无法直连 SVN 服务器，需要先配置网络或代理，再执行采集

```powershell
# 在 SVN 工作副本中新增项目目录时，注意排除运行数据
# 下面的 svn-dashboard 按实际目录名修改（从 GitHub 克隆时通常为 dashboard）
svn add svn-dashboard
svn propset svn:ignore "data`n__pycache__" svn-dashboard
```

### 7.9 发布到 GitHub（可选）

- 仓库已配置 `.gitignore`，默认不会提交 `config.yml`、`data/`、`*.db`、日志和压缩包
- 建议提交：`app.py`、`collector.py`、`config.example.yml`、`requirements.txt`、`templates/`、`static/`、`deploy.ps1`、`Dockerfile`、`docker-compose.yml`、`README.md`、`LICENSE`
- 不要提交：`config.yml`（含内网 SVN 地址、工作副本路径、可能的账号密码）、`data/svn_stats.db`（含提交人、提交备注等项目信息）
- 新建 GitHub 仓库时不要勾选自动生成 README / .gitignore / LICENSE；内部工具建议使用私有仓库
- 推送前先自查：`git status`、`git diff --cached`，确认没有上述敏感文件
- 推送命令：

```powershell
git add -A
git commit -m "feat: update dashboard"
git branch -M main
git remote add origin git@github.com:LightHouse-1024/dashboard.git
git push -u origin main
```

其他人克隆后按第 4 节部署，使用自己的 `config.yml`，不会拿到你的采集数据和账号。

---

## 8. 常见问题

| 问题 | 处理方式 |
|---|---|
| 提示找不到 `svn` 命令 | 安装 SlikSVN 或 TortoiseSVN 命令行组件，并把 `svn.exe` 加入 PATH |
| 采集报认证失败 | 在 `config.yml` 填写账号密码，或先用命令行 `svn log <url>` 登录一次缓存凭据 |
| 端口被占用 | 修改 `config.yml` 的 `web.port`；本机 8088 已被 nginx 占用，因此默认使用 8090 |
| 页面数据为空 | 等待元数据采集完成，或点「刷新数据」；查看页面顶部采集状态 |
| 新增/删除行一直是 0 或增长很慢 | 增删行需要逐版本执行 `svn diff`，首次回填耗时较长，看顶部覆盖率 |
| 修改页面文案后没生效 | Flask 非调试模式会缓存模板，重启服务即可 |
| 图表空白 | 确认 `static/chart.umd.min.js` 存在；查看浏览器控制台是否有 JS 报错 |
| 某个仓库没有数据 | 检查 `config.yml` 的 URL 是否可匿名/凭据访问，执行 `svn info <url>` 验证 |
| 局域网其他电脑打不开 | 确认 `web.host` 为 `0.0.0.0`，服务器防火墙已放行端口 |

---

## 9. 优化方向（按优先级）

### P0：优先处理

1. **访问认证与权限**
   - 当前无登录，仅适合内网。建议增加登录页或接入企业统一登录，区分管理员/普通用户。
2. **行数回填提速**
   - 当前逐版本 `svn diff`，历史提交多时耗时较长。可评估批量 `svn log --diff`、按仓库并行、限制回填时间窗口、离线缓存等方案。
3. **统计口径治理**
   - 已支持读取各仓库的 `svn:ignore` / `svn:global-ignores`，当前仓库也已配置。大 SQL、生成文件、压缩后的 JS 仍容易造成单个提交几十万行的增删，可进一步按文件类型/文件大小做“只统计代码”过滤，并在页面标注口径。
4. **采集可观测性**
   - 增加采集日志、失败版本列表、失败原因查看与一键重试，避免失败版本长期停留在待统计状态。

### P1：使用体验

5. **导出与下钻**
   - 作者/项目/月份数据导出 Excel/CSV；点击作者查看其提交明细与项目分布。
6. **对比分析**
   - 项目之间、月份之间、作者之间的环比/同比；支持选择两个月份对比。
7. **作者别名合并**
   - 同一人多个 SVN 账号合并展示（如 `weiwei.shi` 与 `shiweiwei`）。
8. **分支统计完善**
   - 如果仓库为扁平结构（没有 trunk/branches），统一显示“主干”。有 trunk/branches 结构后需验证分支识别与跨分支统计。
9. **定时报告与推送**
   - 每周/每月自动生成统计摘要，推送飞书/企业微信/邮件。

### P2：工程化

10. **生产级 Web 服务**
    - 用 Waitress（Windows）或 Gunicorn（Linux）替代 Flask 开发服务器，配合 Nginx。
11. **查询性能**
    - 数据量继续增长后，增加按日/作者/仓库的汇总表或缓存，避免大范围实时聚合。
12. **数据库与部署**
    - 数据量很大时可切换 PostgreSQL/MySQL；增加健康检查、日志轮转、容器资源限制。
13. **子路径部署**
    - 前端接口路径改为相对路径，支持 Nginx 子路径访问。
14. **更多仓库**
    - 其他仓库如果还不是 SVN 工作副本，拿到仓库地址后加入 `config.yml` 或前端「仓库配置」即可。

---

## 10. 已知限制

- 增删行只统计文本文件，二进制文件和排除规则命中的路径不计入
- 忽略规则来自各仓库的 `svn:ignore` / `svn:global-ignores` 加 `config.yml` 兜底规则；修改属性后需等待缓存过期或执行 `--refresh-ignores`
- 单个提交涉及多个模块/分支时，目录与分支归属取变更路径中的多数项
- 首次全量回填耗时依赖 SVN 服务器性能，期间看板可正常使用，行数会逐步增长
- GitHub 仓库当前只统计公开仓库、默认分支，排除 merge 提交；作者名未与 SVN 账号合并
- GitHub 首次 clone 需要 Git 和额外磁盘空间，大仓库会比较慢
- 无用户认证，默认面向内网
- Flask 开发服务器并发能力有限，正式多人使用建议按第 9 节工程化改造

---

## 11. 许可证

本项目采用 [Apache License 2.0](LICENSE)。

---

## 11. API 一览

| 接口 | 说明 |
|---|---|
| `GET /api/filters` | 仓库、作者、分支、目录、月份可选项 |
| `GET /api/summary` | 汇总指标与行数覆盖率 |
| `GET /api/trend` | 趋势数据，支持 `granularity=day/week/month` |
| `GET /api/heatmap` | 按年返回每日提交数，参数 `year=YYYY`，支持与趋势相同的仓库/作者/分支/目录筛选 |
| `GET /api/authors` | 作者统计，含各项目提交/新增/删除 |
| `GET /api/branches` | 分支分布 |
| `GET /api/dirs` | 目录活跃度 |
| `GET /api/commits` | 提交明细，支持分页与搜索 |
| `GET /api/status` | 采集状态、覆盖率、各仓库最后采集版本 |
| `GET /api/repos` | 仓库列表（含提交数、启用状态、最后采集版本） |
| `POST /api/repos` | 新增仓库 |
| `PUT /api/repos/<id>` | 编辑仓库 |
| `POST /api/repos/<id>/toggle` | 启用/停用仓库 |
| `DELETE /api/repos/<id>?purge=1` | 停用仓库；`purge=1` 时清理全部统计数据 |
| `POST /api/repos/<id>/test` | 测试已保存仓库的连接 |
| `POST /api/repos/test` | 按 URL 测试连接（无需先保存） |
| `GET /api/repo-properties` | 只读查询仓库属性，参数 `repo=仓库名`，`refresh=1` 强制刷新缓存 |
| `POST /api/collect` | 立即触发一次采集 |

通用筛选参数：`repo`（可重复）、`range`（today/week/month/30d/90d/quarter/year/all/custom）、`month=YYYY-MM`、`start`、`end`、`author`、`branch`、`dir`、`q`。
