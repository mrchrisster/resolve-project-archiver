# Run archive_and_transcode.py from the folder this launcher sits in
$scriptPath = Join-Path $PSScriptRoot "archive_and_transcode.py"

# Prefer the Python 3.9 install; fall back to whatever python is on PATH
$pythonPath = "C:\Python39\python.exe"
if (-not (Test-Path $pythonPath)) { $pythonPath = "python" }

# Run the script, passing through any arguments (e.g. -s <source> -d <dest>)
& $pythonPath $scriptPath @args
