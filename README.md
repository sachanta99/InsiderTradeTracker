# Insider Trade Tracker

See what company officers, directors and 10% owners are buying and selling, using SEC Forms 4 and 5.
Runs on your own Windows computer. The data is free and needs no account.

- Filter the whole page by ticker, company, insider, role, value, date or any other column
- See stock trades, plus options, warrants, stock units and other derivatives
- Find companies where several insiders are buying
- Hide sales that were scheduled in advance (10b5-1 plans)
- Open the original SEC filing for any trade, or download the trades as CSV

## Screenshots

**Trades filed in the last 12 months**

![Totals, a chart of insiders buying and selling, and the trades table, with filters on the left](docs/images/overview.png)

**Companies where at least three insiders bought, over 7 days**

![Table of companies with the number of insiders buying, the amount bought and their names](docs/images/several-insiders-buying.png)

## Set up

Needs Windows and Python 3.11 or later. In PowerShell, from this folder:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
setx SEC_CONTACT_EMAIL "you@example.com"
```

The SEC requires automated tools to give a contact email. Use one you read. It is sent only to sec.gov.

Open a **new** PowerShell window so the setting takes effect, then download the data:

```powershell
.venv\Scripts\python.exe sec_data.py
```

This loads two years of history in a few minutes, then newer filings one at a time, which can take over an
hour. You can use the app meanwhile, and stop and restart the download at any time.

## Use

Double-click `run.bat`, then open http://localhost:8502.

| To | Do this |
|---|---|
| Get new filings | Click **Get new filings** in the sidebar, or run `sec_data.py` again |
| Load more history | `.venv\Scripts\python.exe sec_data.py --quarters 20` |
| Start over | Delete `%LOCALAPPDATA%\InsiderTradeTracker\insider.db` and download again |

## Problems

| Message | Fix |
|---|---|
| Set a contact email first | Run the `setx` line above, then open a new window |
| SEC refused the request | Wait 10 minutes and run it again; it continues where it stopped |
| Another update is already running | Wait for it to finish |
| Filings from … are not loaded yet | Let the download finish, or click **Get new filings** |

The [guide](docs/GUIDE.md) has the [architecture diagram](docs/GUIDE.md#architecture), and covers the tabs, where
the data comes from, how mistakes are handled, and the limits.

For research only, not investment advice.
