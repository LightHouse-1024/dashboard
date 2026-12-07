<#
.SYNOPSIS
    SVN 代码统计看板一键部署脚本（Windows）

.DESCRIPTION
    自动完成：环境检查 -> 创建虚拟环境 -> 安装依赖 -> 生成配置 -> 可选首次采集 -> 启动服务。

.EXAMPLE
    .\deploy.ps1
    首次运行会生成 config.yml 并退出；修改配置后再次执行即可启动。

.EXAMPLE
    .\deploy.ps1 -Init
    安装依赖、首次采集元数据，然后启动看板。

.EXAMPLE
    .\deploy.ps1 -InstallOnly
    只安装依赖和生成配置，不启动服务。

.EXAMPLE
    .\deploy.ps1 -NoVenv
    不创建虚拟环境，直接使用系统 Python。
#>
param(
    [switch]$Init,
    [switch]$InstallOnly,
    [switch]$NoVenv
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok([string]$Message) {
    Write-Host "[完成] $Message" -ForegroundColor Green
}

function Write-Warn([string]$Message) {
    Write-Host "[警告] $Message" -ForegroundColor Yellow
}

function Get-PythonCommand {
    foreach ($name in @('python', 'py')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

Write-Step '检查运行环境'

$python = Get-PythonCommand
if (-not $python) {
    throw '未找到 Python，请先安装 Python 3.10+ 并加入 PATH。'
}

$version = (& $python -c "import sys; print('.'.join(map(str, sys.version_info[:3])))").Trim()
if ($LASTEXITCODE -ne 0 -or -not $version) {
    throw 'Python 无法正常运行，请检查安装。'
}
$parts = $version.Split('.')
if ([int]$parts[0] -lt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -lt 10)) {
    throw "Python 版本过低（当前 $version），需要 3.10 及以上。"
}
Write-Ok "Python $version"

if (-not (Get-Command svn -ErrorAction SilentlyContinue)) {
    Write-Warn '未找到 svn 命令，SVN 仓库将无法采集。请安装 SlikSVN 或 TortoiseSVN 命令行组件并加入 PATH。'
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Warn '未找到 git 命令，Git/GitHub 仓库统计不可用（只用 SVN 可忽略）。'
}

if ($NoVenv) {
    $runPython = $python
    Write-Step '跳过虚拟环境，使用系统 Python'
} else {
    $venvPath = Join-Path $Root '.venv'
    $venvPython = Join-Path $venvPath 'Scripts\python.exe'
    if (-not (Test-Path $venvPython)) {
        Write-Step '创建虚拟环境 .venv'
        & $python -m venv $venvPath
        if ($LASTEXITCODE -ne 0) {
            throw '创建虚拟环境失败，请确认 Python 安装包含 venv 模块。'
        }
    }
    $runPython = $venvPython
    Write-Ok '虚拟环境就绪'
}

Write-Step '安装依赖'
& $runPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    Write-Warn 'pip 升级失败，继续安装依赖。'
}
& $runPython -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    throw '依赖安装失败，请检查网络或 pip 源。'
}
Write-Ok '依赖安装完成'

$configPath = Join-Path $Root 'config.yml'
$createdConfig = $false
if (-not (Test-Path $configPath)) {
    Copy-Item (Join-Path $Root 'config.example.yml') $configPath
    $createdConfig = $true
    Write-Warn '已生成 config.yml，请先填写仓库地址和账号。'
    Write-Host '    notepad config.yml'
} else {
    Write-Ok '已存在 config.yml'
}

if ($InstallOnly) {
    Write-Ok '安装完成（-InstallOnly），未启动服务。'
    exit 0
}

if ($createdConfig) {
    Write-Host 'config.yml 是新建的，已停止启动。修改配置后重新执行本脚本（首次采集可加 -Init）即可。' -ForegroundColor Yellow
    exit 0
}

if ($Init) {
    Write-Step '首次采集提交元数据（仓库较多时需要几分钟）'
    & $runPython collector.py --init
    if ($LASTEXITCODE -ne 0) {
        throw '初始化采集失败，请检查 config.yml 中的仓库地址和网络。'
    }
    Write-Ok '元数据采集完成'
}

Write-Step '启动看板服务'
Write-Host '按 Ctrl+C 停止服务。' -ForegroundColor DarkGray
& $runPython app.py
