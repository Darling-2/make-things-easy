@echo off
rem agent-stack Windows native launcher (cmd.exe).
rem Picks the py launcher when available, otherwise python, and delegates to
rem bin\agent-stack.py. All paths are quoted so spaces are handled.
rem This file is intentionally a straight-line script (no labels/parenthesized
rem blocks) so it also works with LF line endings.
setlocal
set "STACK_PY=%~dp0agent-stack.py"
set "PYCMD=python"
where py >nul 2>nul && set "PYCMD=py -3"
%PYCMD% "%STACK_PY%" %*
exit /b %errorlevel%
