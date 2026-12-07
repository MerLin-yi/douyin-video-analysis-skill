param(
    [string]$PythonExe = "python",
    [switch]$SkipVenv,
    [string[]]$SkillTargets
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SkillSource = Join-Path $ProjectDir "skills\douyin-video-analysis"
$RequirementsFile = Join-Path $ProjectDir "requirements.txt"

if (-not (Test-Path $SkillSource)) {
    throw "未找到 Skill 目录: $SkillSource"
}

Write-Host "=== 1. 安装 Python 运行环境与依赖 ===" -ForegroundColor Cyan
if (-not $SkipVenv) {
    $VenvDir = Join-Path $ProjectDir ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        Write-Host "正在创建虚拟环境 .venv ..."
        & $PythonExe -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) { throw "创建虚拟环境失败，请确认已安装 Python 3.12+。" }
    } else {
        Write-Host "已检测到 .venv，跳过创建。"
    }
    Write-Host "正在安装依赖 ($RequirementsFile) ..."
    & $VenvPython -m pip install -r $RequirementsFile
    if ($LASTEXITCODE -ne 0) { throw "依赖安装失败。" }
} else {
    Write-Host "已跳过虚拟环境创建与依赖安装 (-SkipVenv)。"
}

Write-Host "`n=== 2. 安装 douyin-video-analysis Skill ===" -ForegroundColor Cyan
if (-not $SkillTargets -or $SkillTargets.Count -eq 0) {
    $HomeDir = $env:USERPROFILE
    $Candidates = @(
        (Join-Path $HomeDir ".agents\skills"),
        (Join-Path $HomeDir ".codex\skills"),
        (Join-Path $HomeDir ".claude\skills")
    )
    $SkillTargets = @($Candidates | Where-Object { Test-Path $_ })
    if ($SkillTargets.Count -eq 0) {
        $SkillTargets = @((Join-Path $HomeDir ".agents\skills"))
    }
}

foreach ($TargetRoot in $SkillTargets) {
    if (-not (Test-Path $TargetRoot)) {
        New-Item -ItemType Directory -Force -Path $TargetRoot | Out-Null
    }
    $DestDir = Join-Path $TargetRoot "douyin-video-analysis"
    if (Test-Path $DestDir) {
        Remove-Item -Path $DestDir -Recurse -Force
    }
    Copy-Item -Path $SkillSource -Destination $DestDir -Recurse -Force
    Write-Host "已安装 Skill 到: $DestDir" -ForegroundColor Green
}

Write-Host "`n=== 3. 下一步：启动服务与配置 MCP ===" -ForegroundColor Cyan
Write-Host "启动本地服务（前台）：  .\.venv\Scripts\python.exe server.py"
Write-Host "启动本地服务（后台）：  双击 start.vbs"
Write-Host "验证服务握手：          .\.venv\Scripts\python.exe scripts\check_mcp.py"
Write-Host "`n在你的 AI 客户端 MCP 配置中添加："
Write-Host '[mcp_servers.douyin-video-service]'
Write-Host 'url = "http://127.0.0.1:8002/mcp"'
