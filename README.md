# Amazon Invoice Downloader

Automates the slow part of collecting many Amazon invoices:

1. Opens Amazon Orders in a real Chromium browser.
2. Lets you sign in normally, including MFA.
3. Scans order-history pages for each order's Invoice menu.
4. Saves every document in that menu, including Printable Order Summary, Invoice 1 / Invoice 2, and Warranty / Pslip.

This project uses Python and Playwright. It does not bypass Amazon security; the first run should be done with `--headful` so you can log in manually.

## Run on a Mac mini

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
python amazon_invoice_downloader.py --headful --months 3
```

After the browser opens, sign in to Amazon and complete MFA. When the Orders page is visible, return to the terminal and press Enter.

Later runs can reuse the saved `.amazon-profile` session:

```bash
source .venv/bin/activate
python amazon_invoice_downloader.py --months 3
```

PDFs are written to `invoices/`.

Each run also writes a timestamped log file to `logs/`, for example:

```text
logs/amazon-invoice-downloader-20260610-143022.log
```

Output filenames use:

```text
<order-date>-<order-id>-<type>.pdf
```

For example:

```text
31-june-2026-405-1234567-1234567-invoice-1.pdf
31-june-2026-405-1234567-1234567-printable-order-summary.pdf
31-june-2026-405-1234567-1234567-warranty-pslip.pdf
```

## Docker

Build the image:

```bash
docker build -t amazon-invoices .
```

Run it headful on macOS by sharing the host display is awkward, so the recommended Docker flow is:

1. Run once locally on macOS with `--headful` to create `.amazon-profile`.
2. Reuse that profile in Docker for the download pass.

```bash
docker run --rm \
  -v "$PWD/.amazon-profile:/app/.amazon-profile" \
  -v "$PWD/invoices:/app/invoices" \
  amazon-invoices --months 3
```

## Useful options

```bash
python amazon_invoice_downloader.py --help
python amazon_invoice_downloader.py --marketplace amazon.in --months 3 --headful
python amazon_invoice_downloader.py --start-url "https://www.amazon.com/gp/css/order-history?orderFilter=months-3"
python amazon_invoice_downloader.py --dry-run --months 3
python amazon_invoice_downloader.py --marketplace amazon.in --months 3 --log-dir run-logs
```

## Notes

- Amazon changes its Orders UI often. This script treats Amazon India's Invoice button as a document menu, then follows the links inside it.
- Use `--dry-run` first if you want to verify which documents will be collected before writing PDFs.
- For hundreds of orders, start with a small `--max-pages` value to verify the PDFs look correct, then run the full job.
- Playwright is the primary engine here. Selenium can also automate the clicks, but Playwright's persistent profiles and built-in PDF generation make this workflow simpler on macOS and in Docker.
