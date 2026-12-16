param([int]$Port = 8765, [int]$TimeoutSec = 30)
# Polls /api/health until the backend answers, then opens the page once in the default browser.
# If the backend never comes up within $TimeoutSec, exits quietly without opening anything.
$health = "http://127.0.0.1:$Port/api/health"
$page = "http://127.0.0.1:$Port/"
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {
  try {
    $r = Invoke-WebRequest -Uri $health -UseBasicParsing -TimeoutSec 2
    if ($r.StatusCode -eq 200) { Start-Process $page; exit 0 }
  } catch { }
  Start-Sleep -Milliseconds 500
}
exit 1
