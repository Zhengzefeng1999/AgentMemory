@echo off
rem AgentMemory daemon autostart launcher (for scheduled task)
rem v2 (2026-10-16): logging + pythonw (no console window) + idempotent guard
rem Safe to run repeatedly: skips when port 8123 is already listening.
cd /d D:\AgentMemory
set LOG=D:\AgentMemory\daemon.log
netstat -ano | findstr ":8123" | findstr "LISTENING" > nul
if %errorlevel%==0 (
    echo [%date% %time%] daemon already running, skip >> "%LOG%"
    exit /b 0
)
echo [%date% %time%] starting daemon >> "%LOG%"
where pythonw > nul 2>&1
if %errorlevel%==0 (
    start "" /min cmd /c "pythonw scripts\daemon.py --once-preload >> daemon-output.log 2>&1"
) else (
    echo [%date% %time%] pythonw not on PATH, fallback to Anaconda >> "%LOG%"
    start "" /min cmd /c "F:\Anaconda3\pythonw.exe scripts\daemon.py --once-preload >> daemon-output.log 2>&1"
)
exit /b 0
