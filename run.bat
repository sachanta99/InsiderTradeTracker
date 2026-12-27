@echo off
rem Starts the app at http://localhost:8502
cd /d "%~dp0"
.venv\Scripts\streamlit.exe run app.py
