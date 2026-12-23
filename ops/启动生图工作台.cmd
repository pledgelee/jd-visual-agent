@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo 请先按 docs 中的模型接入说明安装项目依赖。
  pause
  exit /b 1
)
echo 工作台地址 http://127.0.0.1:8765/generation
echo 服务就绪后将自动打开工作台。
echo 关闭本窗口会停止服务。生成中的任务请等待完成后再关闭。
".venv\Scripts\python.exe" -X utf8 -B "ops\start_generation.py" --open-browser
pause
