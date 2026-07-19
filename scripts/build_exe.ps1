$ErrorActionPreference = "Stop"

Set-Location (Resolve-Path "$PSScriptRoot/..")

uv run --extra build python -m nuitka `
  --standalone `
  --assume-yes-for-downloads `
  --output-dir=dist `
  --output-filename=pennywise `
  --include-package=streamlit `
  --include-package=pandas `
  --include-package=plotly `
  --include-data-files=src/app.py=app.py `
  --include-data-files=src/core.py=core.py `
  --include-data-dir=data=data `
  src/exe_entry.py
