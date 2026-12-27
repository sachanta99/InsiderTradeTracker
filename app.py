"""Insider Trade Tracker: explore SEC Form 4 and 5 filings. Run: streamlit run app.py"""

import re
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from sec_data import DB_PATH

BUY_COLOR, SELL_COLOR = "#257de0", "#ec4647"
MAX_ROWS = 5_000
CODES = {
    "P": "Buy", "S": "Sale", "A": "Grant or award", "M": "Option exercise", "F": "Withheld for tax",
    "G": "Gift", "C": "Conversion", "D": "Sold back to company", "J": "Other", "L": "Small purchase",
    "X": "Option exercise", "O": "Option exercise", "I": "Discretionary plan", "U": "Tender offer",
    "W": "Inheritance", "Z": "Voting trust", "K": "Equity swap", "E": "Option expired", "H": "Option expired", "V": "Reported early",
}
PERIODS = {"Last 7 days": 7, "Last 30 days": 30, "Last 90 days": 90, "Last 12 months": 365, "All history": None}
ROLES = ["Officer", "Director", "10% owner", "Other"]
MONEY = st.column_config.NumberColumn(format="$%,.0f")

TRADE_COLUMNS = ["filing_date", "ticker", "company", "insider", "title", "type", "instrument", "value", "shares", "price",
                 "trade_date", "exercise_price", "expiration_date", "underlying_shares", "security", "role", "shares_after",
                 "ownership", "planned", "other_filers"]
NUMBER_COLUMNS = ["value", "shares", "price", "exercise_price", "underlying_shares", "shares_after"]
LABELS = {"filing_date": "Filed", "trade_date": "Traded", "shares_after": "Owned after", "ownership": "Held",
          "expiration_date": "Expires", "planned": "10b5-1 plan", "other_filers": "Joint filers"}
DATE_COLUMNS = {"filing_date", "trade_date", "first_trade", "last_trade", "last_filed", "expiration_date"}
CHOICE_COLUMNS = {"type", "instrument", "role", "ownership", "planned"}

st.set_page_config(page_title="Insider Trade Tracker", layout="wide")


@st.cache_data(ttl=600, show_spinner="Loading trades …")
def load_trades(since: str, kinds: tuple[str, ...], tickers: tuple[str, ...], version: str) -> pd.DataFrame:
    codes = [c for c, name in CODES.items() if name in kinds]
    only = f"AND ticker IN ({','.join('?' * len(tickers))}) " if tickers else ""
    with sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True) as db:
        df = pd.read_sql(
            f"SELECT * FROM trades WHERE filing_date >= ? AND code IN ({','.join('?' * len(codes))}) {only}"
            "ORDER BY filing_date DESC, value DESC", db, params=[since, *codes, *tickers])
    df["type"] = df["code"].map(CODES)
    df["issue"] = df["issue"].fillna("")
    for col in ("filing_date", "trade_date", "expiration_date"):
        df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
    for col in NUMBER_COLUMNS:
        df[col] = pd.to_numeric(df[col])
    df["planned"] = df["planned"].map({1: "Yes", 0: ""})
    df["link"] = ("https://www.sec.gov/Archives/edgar/data/" + df["issuer_cik"].astype(str) + "/"
                  + df["accession"].str.replace("-", "") + "/" + df["accession"] + "-index.htm")
    return df


def database_status() -> tuple[int, str, str]:
    if not DB_PATH.exists():
        return 0, "", ""
    with sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True) as db:
        n, newest, oldest = db.execute("SELECT COUNT(*), MAX(filing_date), MIN(filing_date) FROM filings").fetchone()
    return n, newest or "", oldest or ""


def missing_dates(since: str) -> str:
    """Describe any dates from `since` on that are still loading, between the quarterly history and the newest filings."""
    with sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True) as db:
        quarter, = db.execute("SELECT MAX(quarter) FROM datasets").fetchone()
        first, = db.execute("SELECT MIN(day) FROM index_days").fetchone()
    if not quarter:
        return ""
    end = pd.Period(quarter.upper(), freq="Q").end_time.date()
    start = date.fromisoformat(first) if first else date.today()
    return f"{end + timedelta(days=1)} to {start - timedelta(days=1)}" if (start - end).days > 5 and since < start.isoformat() else ""


def update_data() -> None:
    with st.spinner("Checking the SEC for new filings …"):
        run = subprocess.run([sys.executable, str(Path(__file__).with_name("sec_data.py"))],
                             capture_output=True, text=True)
    lines = (run.stderr or run.stdout).strip().splitlines()
    if run.returncode:
        st.error(lines[-1] if lines else "The update failed.")
    else:
        st.cache_data.clear()
        st.rerun()


def filter_columns(df: pd.DataFrame, columns: list[str], key: str, label: str) -> pd.DataFrame:
    """Show a filter for each column the user picks, and return the matching rows."""
    def name(col):
        return LABELS.get(col, col.replace("_", " ").capitalize())

    source = df  # offer the same choices however the other column filters are set
    picked = st.multiselect(label, columns, format_func=name, key=f"{key}_columns", placeholder="Choose columns, e.g. Company, Price")
    boxes = st.columns(3) if picked else []
    for i, col in enumerate(picked):
        widget = f"{key}_{col}"
        with boxes[i % 3]:
            if col in DATE_COLUMNS or pd.api.types.is_numeric_dtype(source[col]):
                left, right = st.columns(2)
                if col in DATE_COLUMNS:
                    low = left.date_input(f"{name(col)} from", value=None, key=f"{widget}_low")
                    high = right.date_input(f"{name(col)} to", value=None, key=f"{widget}_high")
                else:
                    low = left.number_input(f"{name(col)} at least", value=None, key=f"{widget}_low")
                    high = right.number_input(f"{name(col)} at most", value=None, key=f"{widget}_high")
                if low is not None:
                    df = df[df[col].notna()]
                    df = df[df[col] >= low]
                if high is not None:
                    df = df[df[col].notna()]
                    df = df[df[col] <= high]
            elif col in CHOICE_COLUMNS:
                chosen = st.multiselect(f"{name(col)} is", sorted(source[col].dropna().unique()), key=widget,
                                        format_func=lambda v: v or "(blank)")
                if chosen:
                    df = df[df[col].isin(chosen)]
            elif col == "ticker":
                wanted = parse_tickers(st.text_input("Ticker is", key=widget, placeholder="e.g. JPM, AAPL"))
                if wanted:
                    df = df[df[col].isin(wanted)]
            else:
                text = st.text_input(f"{name(col)} contains", key=widget).strip()
                if text:
                    df = df[df[col].str.contains(text, case=False, regex=False, na=False)]
    if picked:
        st.caption(f"{len(df):,} of {len(source):,} rows match the column filters")
    return df


def parse_tickers(text: str) -> set[str]:
    return set(re.split(r"[\s,;]+", text.strip().upper())) - {""}


def show_trades(df: pd.DataFrame, key: str) -> None:
    columns = [*TRADE_COLUMNS, "link"]
    if len(df) > MAX_ROWS:
        st.caption(f"Showing the first {MAX_ROWS:,} of {len(df):,}. The download has all of them.")
    st.dataframe(
        df[columns].head(MAX_ROWS), hide_index=True, width="stretch", key=key,
        column_config={
            "filing_date": "Filed", "trade_date": "Traded", "ticker": "Ticker", "company": "Company",
            "insider": "Insider", "role": "Role", "title": "Title", "type": "Type",
            "instrument": st.column_config.TextColumn("Instrument", help="Stock, or the kind of option or other derivative"),
            "exercise_price": st.column_config.NumberColumn("Exercise price", format="$%,.2f"), "expiration_date": "Expires",
            "underlying_shares": st.column_config.NumberColumn("Underlying shares", format="%,.0f"), "security": "Security",
            "shares": st.column_config.NumberColumn("Shares", format="%,.0f"),
            "price": st.column_config.NumberColumn("Price", format="$%,.2f"),
            "value": st.column_config.NumberColumn("Value", format="$%,.0f"),
            "shares_after": st.column_config.NumberColumn("Owned after", format="%,.0f"),
            "ownership": "Held", "other_filers": st.column_config.NumberColumn("Joint filers", help="Others who reported this same trade"),
            "planned": st.column_config.TextColumn("10b5-1 plan", help="Scheduled in advance under a 10b5-1 trading plan"),
            "link": st.column_config.LinkColumn("Filing", display_text="Open"),
        })


def weekly_chart(df: pd.DataFrame) -> None:
    """Distinct insiders buying (up) and selling (down) by week filed."""
    week = pd.to_datetime(df["filing_date"]).dt.to_period("W").dt.start_time
    weekly = (df.assign(week=week).groupby(["week", "type"], as_index=False)
              .agg(insiders=("insider_cik", "nunique"), value=("value", "sum")))
    weekly["signed"] = weekly["insiders"].where(weekly["type"] == "Buy", -weekly["insiders"])
    weeks = sorted(weekly["week"].unique())
    ticks = [alt.DateTime(year=w.year, month=w.month, date=w.day) for w in weeks[::len(weeks) // 12 + 1]]
    chart = alt.Chart(weekly).mark_bar(cornerRadiusEnd=4, size=max(3, min(24, 600 // max(1, weekly["week"].nunique())))).encode(
        x=alt.X("week:T", title="Week filed", axis=alt.Axis(grid=False, values=ticks, format="%b %d, %Y")),
        y=alt.Y("signed:Q", title="Insiders", axis=alt.Axis(labelExpr="format(abs(datum.value), ',')")),
        color=alt.Color("type:N", title=None, scale=alt.Scale(domain=["Buy", "Sale"], range=[BUY_COLOR, SELL_COLOR]),
                        legend=alt.Legend(orient="top")),
        tooltip=[alt.Tooltip("week:T", title="Week of"), alt.Tooltip("type:N", title="Type"),
                 alt.Tooltip("insiders:Q", title="Insiders", format=","), alt.Tooltip("value:Q", title="Value", format="$,.0f")],
    ).properties(height=260)
    st.altair_chart(chart, width="stretch")


def by_group(df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    stock = df["instrument"] == "Stock"
    buy, sale = stock & (df["type"] == "Buy"), stock & (df["type"] == "Sale")
    out = (df.assign(bought=df["value"].where(buy, 0.0), sold=df["value"].where(sale, 0.0),
                     buys=buy.astype(int), sales=sale.astype(int), derivatives=(~stock).astype(int))
           .groupby(keys, as_index=False)
           .agg(insiders=("insider_cik", "nunique"), companies=("issuer_cik", "nunique"), buys=("buys", "sum"),
                sales=("sales", "sum"), bought=("bought", "sum"), sold=("sold", "sum"),
                derivatives=("derivatives", "sum"), last_filed=("filing_date", "max")))
    return out.sort_values(["bought", "sold"], ascending=False)


def main() -> None:
    st.title("Insider Trade Tracker")
    st.caption("Trades by company officers, directors and 10% owners, from SEC Forms 4 and 5. For research, not investment advice.")
    count, newest, oldest = database_status()

    with st.sidebar:
        st.header("Filters")
        tickers = parse_tickers(st.text_input("Ticker", placeholder="e.g. JPM, AAPL"))
        company = st.text_input("Company or insider name contains").strip()
        period = st.selectbox("Filed", list(PERIODS), index=1)
        kinds = st.multiselect("Trade type", list(dict.fromkeys(CODES.values())), default=["Buy", "Sale"],
                               help="Buys and sales are at a market or agreed price. The other types are mostly pay, "
                                    "taxes and transfers, and say little about an insider's view.")
        assets = st.multiselect("Instrument", ["Stock", "Options and derivatives"], default=["Stock", "Options and derivatives"],
                                help="Totals, the chart and 'Several insiders buying' count stock only: buying a put, for "
                                     "example, is a bet that the price will fall.")
        roles = st.multiselect("Insider's role", ROLES, placeholder="Any role")
        minimum = st.number_input("Minimum value ($)", min_value=0, value=0, step=10_000)
        unplanned = st.checkbox("Hide 10b5-1 plan trades", help="These were scheduled in advance, so they say less about the insider's current view.")
        st.divider()
        if count:
            st.caption(f"{count:,} filings, {oldest} to {newest}")
        if st.button("Get new filings"):
            update_data()

    if not count:
        st.info("No data yet. Run `python sec_data.py`, or click **Get new filings** (the first download takes over an hour).")
        return
    if not kinds:
        st.info("Choose at least one trade type.")
        return

    days = PERIODS[period]
    since = (date.today() - timedelta(days=days)).isoformat() if days else ""
    gap = missing_dates(since)
    if gap:
        st.warning(f"Filings from {gap} are not loaded yet, so totals for that time are too low. "
                   "If no download is running, click **Get new filings** to continue.")
    df = load_trades(since, tuple(kinds), tuple(sorted(tickers)), f"{count}-{newest}")

    if tickers:
        missing = tickers - set(df["ticker"])
        if missing:
            st.warning(f"No matching trades filed in this period for: {', '.join(sorted(missing))}")
    if company:
        df = df[df["company"].str.contains(company, case=False, regex=False) | df["insider"].str.contains(company, case=False, regex=False)]
    if len(assets) == 1:
        df = df[(df["instrument"] == "Stock") == (assets[0] == "Stock")]
    if roles:
        df = df[df["role"].str.contains("|".join(map(re.escape, roles)))]
    if minimum:
        df = df[df["value"] >= minimum]
    if unplanned:
        df = df[df["planned"] == ""]
    df = filter_columns(df, TRADE_COLUMNS, "page", "Filter by column (applies to the whole page)")
    set_aside, df = df[df["issue"] != ""], df[df["issue"] == ""]

    stock = df[df["instrument"] == "Stock"]
    buys, sales = stock[stock["type"] == "Buy"], stock[stock["type"] == "Sale"]
    for box, (label, value) in zip(st.columns(6), [
            ("Stock buys", f"{len(buys):,}"), ("Bought", money(buys["value"].sum())), ("Stock sales", f"{len(sales):,}"),
            ("Sold", money(sales["value"].sum())),
            ("Derivative trades", f"{len(df) - len(stock):,}"), ("Companies", f"{df['issuer_cik'].nunique():,}")]):
        box.metric(label, value)

    if df.empty:
        st.info("No trades match these filters.")
    if len(buys) or len(sales):
        st.subheader("Insiders buying and selling stock")
        weekly_chart(stock[stock["type"].isin(["Buy", "Sale"])])

    latest, clusters, companies, insiders, problems = st.tabs(
        ["Trades", "Several insiders buying", "By company", "By insider", f"Set aside ({len(set_aside):,})"])
    with latest:
        order = st.radio("Order", ["Newest first", "Largest first"], horizontal=True, label_visibility="collapsed")
        ordered = df.sort_values("value", ascending=False) if order == "Largest first" else df
        show_trades(ordered, "trades")
        st.download_button("Download CSV", lambda: ordered.to_csv(index=False).encode("utf-8"), "insider_trades.csv", "text/csv")
    with clusters:
        least = st.slider("At least this many insiders bought", 2, 10, 3)
        groups = (buys.groupby("issuer_cik", as_index=False)
                  .agg(ticker=("ticker", "first"), company=("company", "first"), insiders=("insider_cik", "nunique"),
                       bought=("value", "sum"), shares=("shares", "sum"), first_trade=("trade_date", "min"),
                       last_trade=("trade_date", "max"), names=("insider", lambda s: ", ".join(dict.fromkeys(s))))
                  .assign(average_price=lambda g: g["bought"] / g["shares"])
                  .query("insiders >= @least").sort_values(["insiders", "bought"], ascending=False))
        st.caption(f"Companies where {least} or more insiders reported buying in this period: {len(groups):,}. "
                   "Buying together can also mean a share offering, so check the filings.")
        groups = groups.drop(columns=["issuer_cik", "shares"])
        groups = filter_columns(groups, list(groups.columns), "clusters", "Filter this table by column")
        st.dataframe(tidy(groups), hide_index=True, width="stretch", column_config={
            "Bought": MONEY, "Average price": st.column_config.NumberColumn(format="$%,.2f")})
    with companies:
        totals = by_group(df, ["ticker", "company"]).drop(columns="companies")
        totals = filter_columns(totals, list(totals.columns), "companies", "Filter this table by column")
        st.dataframe(tidy(totals), hide_index=True, width="stretch",
                     column_config={"Bought": MONEY, "Sold": MONEY})
    with insiders:
        totals = by_group(df, ["insider_cik", "insider"]).drop(columns=["insider_cik", "insiders"])
        totals = filter_columns(totals, list(totals.columns), "insiders", "Filter this table by column")
        st.dataframe(tidy(totals), hide_index=True,
                     width="stretch", column_config={"Bought": MONEY, "Sold": MONEY})
    with problems:
        st.caption("These rows are left out of everything above because they are repeats or contain filing mistakes.")
        st.dataframe(tidy(set_aside[["issue", "filing_date", "ticker", "company", "insider", "type", "instrument", "shares", "price", "value", "link"]].head(MAX_ROWS)),
                     hide_index=True, width="stretch", column_config={
                         "Value": MONEY, "Price": st.column_config.NumberColumn(format="$%,.2f"),
                         "Link": st.column_config.LinkColumn("Filing", display_text="Open")})


def tidy(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns=lambda c: c.replace("_", " ").capitalize())


def money(value: float) -> str:
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= size:
            return f"${value / size:,.1f}{unit}"
    return f"${value:,.0f}"


if __name__ == "__main__":
    main()
