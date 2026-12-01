@echo off
python "%~dp0batch_annotate.py" --config "%~dp0batch-api.json" --output-dir "D:\codes\collage-recreate-v11-output\sft-v4-analysis-3" --ask-api-key --render-previews %*
set "batch_exit=%errorlevel%"
if "%~1"=="" pause
exit /b %batch_exit%
