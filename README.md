# pennywise

Least-invasive personal finance tracker: upload monthly bank statements, parse transactions, auto-categorize spending, and visualize patterns across accounts.

## What this MVP does

- Upload multiple statement files (`.csv` preferred, `.pdf` supported)
- Parse and normalize transactions into one table
- Auto-categorize transactions using keyword rules
- Customize category rules directly in-app
- Show spend/income/net summary
- Visualize spend by category, monthly trend, account distribution, top merchants, and monthly category mix
- Export normalized transactions and monthly category summary as CSV

## Quick start

1. Install dependencies:

```bash
uv sync
```

2. Launch the app:

```bash
uv run streamlit run src/app.py
```

3. Open the local URL shown by Streamlit and upload statements.

## Statement format expectations

### CSV parser

The CSV parser looks for column names similar to:

- Date: `date`, `transaction date`, `posted date`, `booking date`
- Description: `description`, `details`, `merchant`, `memo`
- Amount: `amount` (or debit/credit pair)
- Type (optional): `type`, `transaction type`, `dr/cr`, `direction`

If your bank uses different names, rename columns before upload.
Delimiter auto-detection is enabled for common CSV variants.

### PDF parser

PDF parsing uses a layered approach:

- Table extraction first
- Plain-text line parsing second
- OCR fallback for image-based statements when Tesseract is installed

Text parsing works when transaction lines resemble:

```text
dd/mm/yyyy Merchant Name -12.34
```

If a PDF is not parsed correctly, export CSV from the bank portal for better accuracy.

### OCR support

OCR is optional but recommended for scanned or consolidated statements that do not expose selectable text.

- Python dependencies are installed through `uv sync`
- You also need the Tesseract executable installed on your machine and available on `PATH`
- If Tesseract is missing, the app will still try normal PDF extraction and show a clear error if OCR is needed

## Notes

- Outflows are treated as spending when `amount < 0`.
- Built-in keyword categories are in `src/core.py` and can be tuned from the UI rules editor.
- Uncategorized count is shown so you can iteratively improve rules.

## uv notes

- `pyproject.toml` now holds the dependency list.
- Run `uv sync` again after changing dependencies to refresh the environment.

## Build Windows exe (Nuitka)

Use the provided PowerShell build script:

```powershell
./scripts/build_exe.ps1
```

The output is created under `dist/pennywise.exe` with required runtime files.
Then run the exe from the `dist` folder.

Notes:

- First build may take longer because Nuitka sets up compiler tooling.
- If you do not already have Visual Studio C++ Build Tools installed, Nuitka prompts to install required components.
