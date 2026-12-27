# Guide

## Using the app

### Filters

| Where | What it changes |
|---|---|
| Sidebar | The whole page |
| **Filter by column**, above the totals | The whole page |
| **Filter this table by column**, in the summary tabs | Only that table |

Press Enter after typing in a box. The ticker boxes accept several tickers, such as `JPM, AAPL`.

### Tabs

| Tab | Shows |
|---|---|
| Trades | Every matching trade, with a link to its SEC filing. The table shows 5,000 rows; the CSV has all of them. |
| Several insiders buying | Companies where at least the chosen number of insiders bought |
| By company, By insider | Number and value of buys and sales |
| Set aside | Buys and sales left out of the totals, and why |

### Trade types

Only buys and sales are shown at first. The other types are mostly pay, taxes and transfers.

| SEC code | Shown as |
|---|---|
| P | Buy |
| S | Sale |
| A | Grant or award |
| M, X, O | Option exercise |
| F | Withheld for tax |
| D | Sold back to company |
| G | Gift |
| C | Conversion |
| J | Other |

Less common codes are listed in `CODES` in `app.py`.

### Options and other derivatives

**Instrument** says whether a trade is in stock or in a derivative: a call or put option, stock option, stock
unit (such as RSUs), warrant, convertible, forward or swap, or depositary shares. It is worked out from the
title in the filing, so a few may be in the wrong group; the **Security** column has the original title.

- **Totals, the chart and "Several insiders buying" count stock only.** Buying a put or selling a call is not
  the same as buying or selling shares. Derivatives are counted separately.
- Most derivative trades are pay, not bets. To see them, add types such as **Grant or award** and
  **Option exercise**. For market trades, keep **Buy** and **Sale** and filter Instrument by **Call option** or
  **Put option**.
- An option exercise often appears twice: once as the option used up, once as the stock received.
- **Value** is what was paid or received for the derivative, not the value of the underlying shares.

**10b5-1 plan** means the filing says the trade was scheduled in advance. Older filings had no box for this,
so a blank does not prove that a trade was unplanned.

## Where the data comes from

1. **History:** the SEC's [quarterly insider transaction data sets](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets).
2. **Since the last quarterly file:** each Form 4 and 5 listed in EDGAR's daily index, newest day first.

Insiders must normally report a trade within two business days. The daily index is published after each
filing day, so today's filings appear later.

### Updating

`sec_data.py` can be stopped at any time. It saves after each filing day and continues from there. Only one
update can run at once. A yellow banner in the app shows any dates that are still missing.

The SEC allows 10 requests a second, and this program makes at most 7. That limit is why the first download
takes over an hour. Later updates only fetch new days.

## How trades are cleaned

- **Joint filings:** several people reporting one trade in one filing count as one trade. The most senior
  person is named, and **Joint filers** shows how many others there are.
- **Tickers:** tidied from what the company typed, such as `NYSE: KRC` to `KRC`. If a company lists several,
  the first is used. Some funds have no ticker.

A buy or sale is **set aside** when:

| Reason | Rule |
|---|---|
| Replaced by an amendment | A later 4/A or 5/A covers the same insider, company, date, type and security |
| Same trade reported in another filing | Same company, date, type, shares and price, worth $100,000 or more. Round share counts must be worth $5 million or more, as they can match by chance. |
| Price per share looks wrong | Above $5,000 (except companies that really trade there), or over 25 times the company's median price on a trade worth $100,000 or more. SaverOne 2014 trades above $0.01 are always set aside, because it reports the price of a bundle of shares. |
| Share count is an estimate | One filing, checked by hand |
| Debt, not shares | The security is a note, bond or debenture |
| Trade date is after the filing date | |
| Reported more than 2 years late | |
| Marked as both a buy and a sale | The type and the acquired/disposed box disagree |

The price, debt and buy-or-sale rules apply to stock only. For derivatives, a price above $1,000 is taken to
be the total for the trade if it is over 20 times the exercise price, or would make the trade worth over $1 billion.
**Value** is then set to that price.

These rules are judgment calls. They can miss a mistake or set aside a genuine trade. To change them, edit
`flag_issues` in `sec_data.py`; they are applied again on every update.

## Limits

- Derivatives that are only held, not traded, are not included.
- Form 3 (first-time holdings) and Form 144 (planned sales) are not included.
- Large buys can be share offerings or company deals, not open-market purchases.
- Filings can contain mistakes that no rule catches. Check the original before relying on a trade.

## Architecture

![SEC data flows into sec_data.py, then insider.db, then app.py](architecture.svg)

The app never contacts the SEC itself. It only reads the database, so it keeps working during a download.

## For developers

| File | Purpose |
|---|---|
| `sec_data.py` | Downloads, cleans and stores the data |
| `app.py` | The Streamlit page |
| `.streamlit/config.toml` | Port and display settings |

The database is SQLite, with four tables:

| Table | Contents |
|---|---|
| `trades` | One row per transaction. `issue` is empty unless the trade is set aside. |
| `filings` | Filings already read |
| `datasets` | Quarterly files already loaded |
| `index_days` | Filing days fully loaded |

### Why SQLite and not DuckDB

Measured on about 600,000 transactions:

| Task | SQLite | DuckDB |
|---|---|---|
| Load all buys and sales | 3.2 s | 0.8 s |
| Totals by company | 0.63 s | 0.05 s |
| Look up one ticker | 0.003 s | 0.017 s |

DuckDB would save a few seconds when "All history" first loads. It would not speed up the download, which is
held back by the SEC's limit. SQLite also lets the app read while an update is writing; DuckDB does not allow
that between two separate programs.
