# 启动前检查后端端口（start.bat 调用）。
# 退出码：0 = 端口空闲，可以启动；2 = 已有进程占用，用户选择保留（不再启动第二个后端）；3 = 无法释放端口（中止）。
param([int]$Port = 8765, [switch]$Yes)
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'

function Get-Listener([int]$p) {
  try { Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction Stop | Select-Object -First 1 } catch { $null }
}

$conn = Get-Listener $Port
if (-not $conn) { exit 0 }

$procId = [int]$conn.OwningProcess
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
Write-Host ''
Write-Host "端口 $Port 已被占用（旧后端仍在运行，或其他程序占用了该端口）。" -ForegroundColor Yellow
Write-Host "  PID      : $procId"
if ($proc) {
  Write-Host "  进程     : $($proc.Name)"
  Write-Host "  启动时间 : $($proc.CreationDate.ToString('yyyy-MM-dd HH:mm:ss'))"
  Write-Host "  命令行   : $($proc.CommandLine)"
} else {
  Write-Host '  （读不到进程详情，可能需要管理员权限）'
}

# 盘中提醒：重启会中断采集
$et = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'Eastern Standard Time')
$mins = $et.Hour * 60 + $et.Minute
if ($et.DayOfWeek -ne 'Saturday' -and $et.DayOfWeek -ne 'Sunday' -and $mins -ge 570 -and $mins -lt 960) {
  Write-Host "  注意：现在是美股交易时段（美东 $($et.ToString('HH:mm'))），重启会短暂中断盘中采集。" -ForegroundColor Red
}
Write-Host ''
if ($Yes) { $ans = 'Y'; Write-Host '已指定 /y：自动停掉旧进程。' }
else {
  do {
    try { $raw = Read-Host '停掉旧进程并启动新后端？(Y/N)' } catch { $raw = $null }
    # 无控制台/非交互时 Read-Host 抛错或返回 $null：按 N 处理，避免死循环或异常
    if ($null -eq $raw) { $ans = 'N'; break }
    $ans = $raw.Trim().ToUpper()
  } while ($ans -ne 'Y' -and $ans -ne 'N')
}
if ($ans -eq 'N') {
  Write-Host '保留正在运行的进程，不再启动第二个后端。'
  exit 2
}

# 1) 先请 Ignition 后端优雅退出（排空写队列 + TRUNCATE checkpoint，只接受 127.0.0.1）
try {
  Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://127.0.0.1:$Port/api/admin/shutdown" -TimeoutSec 3 | Out-Null
  Write-Host '已请求后端优雅关闭，等待写队列排空 ...'
  for ($i = 0; $i -lt 30 -and (Get-Listener $Port); $i++) { Start-Sleep -Milliseconds 500 }
} catch {
  Write-Host '该进程不接受优雅关闭（可能不是 Ignition 后端）。'
}

# 2) 仍在占用：强制结束
if (Get-Listener $Port) {
  Write-Host "强制结束 PID $procId ..."
  try { Stop-Process -Id $procId -Force -ErrorAction Stop } catch { Write-Host "结束失败：$($_.Exception.Message)" -ForegroundColor Red }
  for ($i = 0; $i -lt 20 -and (Get-Listener $Port); $i++) { Start-Sleep -Milliseconds 250 }
}

if (Get-Listener $Port) {
  Write-Host "端口 $Port 仍被占用，无法启动。" -ForegroundColor Red
  exit 3
}
Write-Host "端口 $Port 已释放。"
exit 0
