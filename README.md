# Flipkart Invoice Bulk Downloader

A web app that bulk-downloads invoice PDFs for your delivered Flipkart orders. Supports multiple Flipkart accounts, date range filtering, and downloads everything as a single ZIP file. Works from any device -- phone, tablet, or PC.

## Features

- **Multi-account support** -- add multiple Flipkart accounts via OTP login
- **Date range filtering** -- download invoices only for a specific period
- **Bulk ZIP download** -- all invoice PDFs packaged into one file
- **Real-time progress** -- live progress bar while invoices are being fetched
- **Works on any device** -- responsive web UI, access from anywhere
- **No passwords stored** -- login uses Flipkart's own OTP flow

## Quick Start (Local)

```bash
# Clone / navigate to the project
cd flipkart-invoice-downloader

# Install Python dependencies
pip install -r requirements.txt

# Install browser engine (one-time)
playwright install chromium

# Start the web app
python app.py
```

Open **http://localhost:5000** in your browser.

## Usage

1. **Add Account** -- enter your Flipkart phone number, click "Send OTP", enter the OTP received on your phone.
2. **Select Account** -- choose which account to download invoices from.
3. **Pick Date Range** -- set the From and To dates.
4. **Click "Download All Invoices"** -- wait for the progress bar to complete.
5. **Download ZIP** -- click the button to save the ZIP file with all invoice PDFs.

## Cloud Deployment

### Docker

```bash
docker build -t flipkart-invoices .
docker run -p 5000:5000 flipkart-invoices
```

### Render / Railway

1. Push the code to a GitHub repo.
2. Create a new Web Service on [Render](https://render.com) or [Railway](https://railway.app).
3. Set the build command:
   ```
   pip install -r requirements.txt && playwright install chromium --with-deps
   ```
4. Set the start command:
   ```
   python app.py
   ```
5. The app will be available at the provided URL.

### Any VPS

```bash
# Install dependencies
pip install -r requirements.txt
playwright install --with-deps chromium

# Run with a production server
pip install gunicorn
gunicorn -w 2 --threads 4 -b 0.0.0.0:5000 app:app
```

## Project Structure

```
flipkart-invoice-downloader/
  app.py               Flask web server with API routes
  downloader.py         Playwright engine: login, scrape, download
  templates/
    index.html          Single-page responsive web UI
  sessions/             Saved login sessions per account (gitignored)
  downloads/            Temporary invoice ZIPs (gitignored)
  requirements.txt      Python dependencies
  Dockerfile            Container deployment
  .gitignore
```

## Troubleshooting

**OTP not being sent**
Make sure you entered the correct 10-digit phone number. Flipkart may rate-limit OTP requests -- wait a minute and try again.

**"Session expired" error**
Your saved login has expired. Remove the account and add it again with a fresh OTP.

**No invoices found**
Not all Flipkart orders have downloadable invoices (depends on the seller). Only delivered orders are included.

**App crashes on cloud**
Playwright needs Chromium system dependencies. Use the provided Dockerfile, or run `playwright install --with-deps chromium` on your server.
