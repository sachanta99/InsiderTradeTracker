"""
Downloads insider trades, including derivatives, from SEC Forms 4 and 5 into a local
SQLite database.

History comes from the SEC's quarterly insider transaction data sets. Filings
made since the last quarterly file are read one by one, newest first, using the
SEC's daily index. An interrupted run picks up where it stopped.

The SEC requires automated tools to give a contact email. Set it once with:
    setx SEC_CONTACT_EMAIL "you@example.com"

Usage:
    python sec_data.py                # 8 quarters of history, plus everything since
    python sec_data.py --quarters 20  # more history
"""

import argparse
import csv
import io
import logging
import msvcrt
import os
import re
import sqlite3
import sys
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from itertools import chain
from pathlib import Path

import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger(__name__)

SEC = "https://www.sec.gov"
DATASETS_PAGE = f"{SEC}/data-research/sec-markets-data/insider-transactions-data-sets"
DAILY_INDEX = f"{SEC}/Archives/edgar/daily-index"
# Kept outside OneDrive: syncing a database while it is being written can corrupt it.
DB_PATH = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "InsiderTradeTracker" / "insider.db"
REQUESTS_PER_SECOND = 7  # the SEC allows 10
FORMS = ("4", "4/A", "5", "5/A")
# Shares that really do trade above $5,000: Berkshire Hathaway, NVR, Seaboard, Booking.
HIGH_PRICED_CIKS = (1067983, 906163, 88121, 1075531)
# Checked by hand: these report the price of an ADS (thousands of shares) as the price of one share.
ADS_PRICED_CIKS = (1894693,)  # SaverOne 2014
# Checked by hand: the filing says its share count is only an estimate.
ESTIMATED_FILINGS = ("0001839544-24-000045",)  # John Hancock GA Senior Loan Trust

COLUMNS = ("accession", "filing_date", "trade_date", "form", "issuer_cik", "company", "ticker",
           "insider_cik", "insider", "other_filers", "role", "title", "security", "code",
           "acquired", "shares", "price", "value", "shares_after", "ownership", "planned",
           "instrument", "exercise_price", "expiration_date", "underlying_shares")
DB_VERSION = 2  # raise this when stored data must be downloaded again
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS filings (accession TEXT PRIMARY KEY, filing_date TEXT);
CREATE TABLE IF NOT EXISTS datasets (quarter TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS index_days (day TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS trades ({", ".join(COLUMNS)}, issue TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS trades_code_date ON trades (code, filing_date);
CREATE INDEX IF NOT EXISTS trades_ticker ON trades (ticker);
CREATE INDEX IF NOT EXISTS trades_match ON trades (issuer_cik, insider_cik, trade_date, code);
"""


# Derivatives are grouped by their title, using the first pattern that matches.
INSTRUMENTS = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in (
    ("Put option", r"\bputs?\b"),
    ("Call option", r"\bcalls?\b"),
    ("Warrant", r"warrants?\b"),
    ("Stock option", r"\boptions?\b|right to (?:buy|purchase|acquire)|appreciation|\bSARs?\b"),
    ("Stock unit", r"restricted|\b[RPD]SUs?\b|phantom|deferred|performance|dividend equivalent|(?:share|stock) (?:units?|equivalents?)\b"),
    ("Forward or swap", r"forward|swap|futures?\b"),
    ("Depositary shares", r"depositary|\bAD[SR]s?\b"),
    ("Convertible", r"convertible|preferred|\bnotes?\b|debenture|exchangeable|\bclass \W*[a-z]\b|\bunits?\b"),
)]


class SecClient:
    """Downloads from sec.gov within its rate limit."""

    def __init__(self):
        email = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
        if not email:
            sys.exit('Set a contact email first:  setx SEC_CONTACT_EMAIL "you@example.com"  '
                     "then open a new terminal.")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": f"InsiderTradeTracker/1.0 {email}",
                                     "Accept-Encoding": "gzip, deflate"})
        self.lock, self.next_slot = threading.Lock(), 0.0

    def get(self, url: str) -> requests.Response:
        for attempt in range(3):
            with self.lock:
                slot = max(time.monotonic(), self.next_slot)
                self.next_slot = slot + 1 / REQUESTS_PER_SECOND
            time.sleep(max(0.0, slot - time.monotonic()))
            try:
                r = self.session.get(url, timeout=60)
                if r.status_code in (403, 429):
                    raise PermissionError(f"SEC refused the request (HTTP {r.status_code}): {url}")
                r.raise_for_status()
                return r
            except requests.RequestException:
                if attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))


# ── Cleaning ──────────────────────────────────────────────────────────────────

def clean_ticker(raw: str) -> str:
    """'NYSE: KRC' -> 'KRC', '(SIRI)' -> 'SIRI', 'LEN, LEN.B' -> 'LEN'."""
    text = re.sub(r"^\W*(NYSE|NASDAQ|AMEX|OTC\w*|ASX|TSX|NYSE ?AMERICAN)\s*[:/]\s*", "", (raw or "").strip().upper())
    m = re.search(r"[A-Z0-9]+(?:[.-][A-Z]{1,2}\b)?", text)
    ticker = m.group(0) if m else ""
    return "" if ticker in ("NONE", "N", "NA", "NULL") and text.strip("[]() ") in ("NONE", "N/A", "NA", "NULL", "") else ticker


def number(raw) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def instrument_type(title: str) -> str:
    return next((name for name, pattern in INSTRUMENTS if pattern.search(title)), "Other derivative")


def is_true(raw: str) -> int:
    return int((raw or "").strip().lower() in ("1", "true"))


def make_trade(filing: dict, owners: list[dict], tx: dict) -> tuple:
    """Build one row; joint filers share a row, so a trade is counted once."""
    # Name the most senior filer: an officer, then a director, before any fund.
    owners = sorted(owners, key=lambda o: ("Officer" not in o["roles"], "Director" not in o["roles"], o["cik"]))
    owner = owners[0] if owners else {"cik": 0, "name": "Unknown", "roles": [], "title": ""}
    roles = [r for r in ("Officer", "Director", "10% owner", "Other") if any(r in o["roles"] for o in owners)]
    title = next((o["title"] for o in owners if o["title"]), "")
    shares, price = number(tx["shares"]), number(tx["price"])
    value = shares * price if shares is not None and price else number(tx.get("total")) or None
    derivative = "underlying_shares" in tx
    return (filing["accession"], filing["filing_date"], tx["trade_date"], filing["form"], filing["issuer_cik"],
            filing["company"], clean_ticker(filing["ticker"]), owner["cik"], owner["name"], max(0, len(owners) - 1),
            ", ".join(roles), title, tx["security"], tx["code"], tx["acquired"], shares, price or None, value,
            number(tx["shares_after"]), {"D": "Direct", "I": "Indirect"}.get(tx["ownership"], ""), filing["planned"],
            instrument_type(tx["security"]) if derivative else "Stock", number(tx.get("exercise_price")),
            tx.get("expiration_date", ""), number(tx.get("underlying_shares")))


# ── Quarterly data sets ───────────────────────────────────────────────────────

def unquote(raw: str) -> str:
    raw = raw.strip()
    return raw[1:-1].replace('""', '"') if len(raw) > 1 and raw[0] == raw[-1] == '"' else raw


def iso(raw: str) -> str:
    try:
        return datetime.strptime(raw, "%d-%b-%Y").date().isoformat()
    except ValueError:
        return ""


def parse_dataset(content: bytes) -> tuple[list[tuple], list[tuple]]:
    """Return (filings, trades) from a quarterly zip."""
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        def rows(name):
            with z.open(name) as f:
                yield from csv.DictReader(io.TextIOWrapper(f, "utf-8", errors="replace"), delimiter="\t",
                                          quoting=csv.QUOTE_NONE)
        filings, owners = {}, {}
        for r in rows("SUBMISSION.tsv"):
            if r["DOCUMENT_TYPE"] in FORMS:
                filings[r["ACCESSION_NUMBER"]] = {
                    "accession": r["ACCESSION_NUMBER"], "filing_date": iso(r["FILING_DATE"]), "form": r["DOCUMENT_TYPE"],
                    "issuer_cik": int(r["ISSUERCIK"] or 0), "company": unquote(r["ISSUERNAME"]),
                    "ticker": r["ISSUERTRADINGSYMBOL"], "planned": is_true(r.get("AFF10B5ONE", ""))}
        for r in rows("REPORTINGOWNER.tsv"):
            roles = r["RPTOWNER_RELATIONSHIP"].replace("TenPercentOwner", "10% owner").split(",")
            owners.setdefault(r["ACCESSION_NUMBER"], []).append(
                {"cik": int(r["RPTOWNERCIK"] or 0), "name": unquote(r["RPTOWNERNAME"]), "roles": roles,
                 "title": unquote(r["RPTOWNER_TITLE"])})
        trades = []
        for r in chain(rows("NONDERIV_TRANS.tsv"), rows("DERIV_TRANS.tsv")):
            filing = filings.get(r["ACCESSION_NUMBER"])
            extra = {"total": r["TRANS_TOTAL_VALUE"], "exercise_price": r["CONV_EXERCISE_PRICE"],
                     "expiration_date": iso(r["EXPIRATION_DATE"]),
                     "underlying_shares": r["UNDLYNG_SEC_SHARES"]} if "DERIV_TRANS_SK" in r else {}
            if filing and r["TRANS_CODE"]:
                trades.append(make_trade(filing, owners.get(filing["accession"], []), {
                    "trade_date": iso(r["TRANS_DATE"]), "security": unquote(r["SECURITY_TITLE"]), "code": r["TRANS_CODE"],
                    "acquired": r["TRANS_ACQUIRED_DISP_CD"], "shares": r["TRANS_SHARES"],
                    "price": r["TRANS_PRICEPERSHARE"], "shares_after": r["SHRS_OWND_FOLWNG_TRANS"],
                    "ownership": r["DIRECT_INDIRECT_OWNERSHIP"], **extra}))
    return [(f["accession"], f["filing_date"]) for f in filings.values()], trades


def load_datasets(db: sqlite3.Connection, sec: SecClient, quarters: int) -> str:
    """Load the newest quarterly files; return the latest quarter available, e.g. '2026q3'."""
    page = sec.get(DATASETS_PAGE).text
    links = {q: path for path, q in re.findall(r'href="([^"]+/(\d{4}q[1-4])_form345\.zip)"', page)}
    if not links:
        raise RuntimeError("found no quarterly files on the SEC data sets page")
    done = {q for q, in db.execute("SELECT quarter FROM datasets")}
    for quarter in sorted(links, reverse=True)[:quarters]:
        if quarter in done:
            continue
        url = links[quarter] if links[quarter].startswith("http") else SEC + links[quarter]
        filings, trades = parse_dataset(sec.get(url).content)
        known = {a for a, in db.execute("SELECT accession FROM filings")}
        with db:
            db.executemany("INSERT OR IGNORE INTO filings VALUES (?, ?)", filings)
            insert_trades(db, [t for t in trades if t[0] not in known])
            db.execute("INSERT INTO datasets VALUES (?)", (quarter,))
        log.info("%s: %d filings, %d transactions", quarter, len(filings), len(trades))
    return max(links)


def insert_trades(db: sqlite3.Connection, trades: list[tuple]) -> None:
    db.executemany(f"INSERT INTO trades ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})", trades)


# ── Individual filings ────────────────────────────────────────────────────────

def parse_filing(text: str, accession: str, filing_date: str) -> list[tuple]:
    """Return the trades in one Form 4 or 5 filing."""
    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", text, re.DOTALL)
    if not m:
        raise ValueError("no ownership document")
    root = ET.fromstring(m.group(0))

    def get(node, path):
        return (node.findtext(path) or "").strip()

    filing = {"accession": accession, "filing_date": filing_date, "form": get(root, "documentType"),
              "issuer_cik": int(get(root, "issuer/issuerCik") or 0), "company": get(root, "issuer/issuerName"),
              "ticker": get(root, "issuer/issuerTradingSymbol"), "planned": is_true(get(root, "aff10b5One"))}
    owners = []
    for o in root.findall("reportingOwner"):
        rel = "reportingOwnerRelationship/"
        roles = [label for tag, label in (("isDirector", "Director"), ("isOfficer", "Officer"),
                                          ("isTenPercentOwner", "10% owner"), ("isOther", "Other")) if is_true(get(o, rel + tag))]
        owners.append({"cik": int(get(o, "reportingOwnerId/rptOwnerCik") or 0),
                       "name": get(o, "reportingOwnerId/rptOwnerName"), "roles": roles, "title": get(o, rel + "officerTitle")})
    trades = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction") + root.findall("derivativeTable/derivativeTransaction"):
        extra = {"total": get(t, "transactionAmounts/transactionTotalValue/value"),
                 "exercise_price": get(t, "conversionOrExercisePrice/value"),
                 "expiration_date": get(t, "expirationDate/value")[:10],
                 "underlying_shares": get(t, "underlyingSecurity/underlyingSecurityShares/value"),
                 } if t.tag == "derivativeTransaction" else {}
        code = get(t, "transactionCoding/transactionCode")
        if code:
            amounts = "transactionAmounts/"
            trades.append(make_trade(filing, owners, {
                "trade_date": get(t, "transactionDate/value")[:10], "security": get(t, "securityTitle/value"), "code": code,
                "acquired": get(t, amounts + "transactionAcquiredDisposedCode/value"),
                "shares": get(t, amounts + "transactionShares/value"),
                "price": get(t, amounts + "transactionPricePerShare/value"),
                "shares_after": get(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value"),
                "ownership": get(t, "ownershipNature/directOrIndirectOwnership/value"), **extra}))
    return trades


def index_days_after(sec: SecClient, quarter: str) -> list[tuple[str, str]]:
    """Return (day, index URL) for each filing day after a quarter, newest first."""
    year, q = int(quarter[:4]), int(quarter[-1])
    this_year, this_q = date.today().year, (date.today().month - 1) // 3 + 1
    days = []
    while (year, q) < (this_year, this_q):
        year, q = (year + 1, 1) if q == 4 else (year, q + 1)
        url = f"{DAILY_INDEX}/{year}/QTR{q}/"
        for name, day in set(re.findall(r'"(form\.(\d{8})\.idx)"', sec.get(url).text)):
            days.append((f"{day[:4]}-{day[4:6]}-{day[6:]}", url + name))
    return sorted(days, reverse=True)


def load_recent(db: sqlite3.Connection, sec: SecClient, after_quarter: str) -> None:
    done = {d for d, in db.execute("SELECT day FROM index_days")}
    known = {a for a, in db.execute("SELECT accession FROM filings")}
    days = [d for d in index_days_after(sec, after_quarter) if d[0] not in done]
    log.info("%d filing days to read", len(days))

    def fetch(item):
        accession, path, day = item
        try:
            return accession, day, parse_filing(sec.get(f"{SEC}/Archives/{path}").text, accession, day)
        except (requests.RequestException, ValueError, ET.ParseError) as e:
            if getattr(getattr(e, "response", None), "status_code", None) == 404:
                log.info("The SEC no longer has %s", path)
                return accession, day, []  # nothing to retry
            log.warning("Skipped %s: %s", path, e)
            return accession, day, None

    with ThreadPoolExecutor(max_workers=5) as pool:
        for n, (day, url) in enumerate(days, 1):
            paths = {}
            for line in sec.get(url).text.splitlines():
                m = re.match(r"(4|4/A|5|5/A)\s.*\s(edgar/data/\S+/([\d-]+)\.txt)\s*$", line)
                if m and m.group(3) not in known:
                    paths[m.group(3)] = m.group(2)  # listed under both company and insider
            results = list(pool.map(fetch, [(a, p, day) for a, p in paths.items()]))
            good = [r for r in results if r[2] is not None]
            with db:
                db.executemany("INSERT OR IGNORE INTO filings VALUES (?, ?)", [(a, d) for a, d, _ in good])
                insert_trades(db, [t for _, _, trades in good for t in trades])
                if len(good) == len(results):  # otherwise retry the rest next time
                    db.execute("INSERT INTO index_days VALUES (?)", (day,))
            known.update(a for a, _, _ in good)
            log.info("%s: %d filings (%d of %d days)", day, len(good), n, len(days))


# ── Data problems ─────────────────────────────────────────────────────────────

def flag_issues(db: sqlite3.Connection) -> None:
    """Mark buys and sells that should not be counted, saying why."""
    with db:  # some filers enter the total paid for a derivative as its price per share
        db.execute("UPDATE trades SET value = price WHERE instrument <> 'Stock' AND shares > 1 AND price > 1000 "
                   f"AND issuer_cik NOT IN {HIGH_PRICED_CIKS} "
                   "AND ((exercise_price > 0 AND price > 20 * exercise_price) OR value > 1e9)")
    df = pd.read_sql("SELECT rowid AS id, * FROM trades WHERE code IN ('P', 'S')", db)
    if df.empty:
        return
    issue = pd.Series("", index=df.index)

    def mark(mask, reason):
        issue[mask & (issue == "")] = reason

    amended = df["form"].str.endswith("/A")
    stock = df["instrument"] == "Stock"
    key = ["issuer_cik", "insider_cik", "trade_date", "code", "instrument", "security"]
    latest = df[amended].groupby(key)["filing_date"].max().rename("amended_on").reset_index()
    amended_on = df[key].merge(latest, on=key, how="left")["amended_on"].fillna("")
    mark((~amended & (amended_on >= df["filing_date"])) | (amended & (amended_on > df["filing_date"])), "replaced by an amendment")

    # Related funds often report one trade in separate filings.
    same = ["issuer_cik", "trade_date", "code", "instrument", "shares", "price"]
    first = df[issue == ""].groupby(same)["accession"].transform("min").reindex(df.index)
    mark(first.notna() & (first != df["accession"]) & (df["value"] >= 100_000) & ((df["shares"] % 100 != 0) | (df["value"] >= 5_000_000)),
         "same trade reported in another filing")

    prices = df["price"].where(stock).groupby(df["issuer_cik"])
    median, count = prices.transform("median"), prices.transform("count")
    mark(stock & (df["price"] > 5_000) & ~df["issuer_cik"].isin(HIGH_PRICED_CIKS), "price per share looks wrong")
    mark(stock & (count >= 5) & (df["price"] > 25 * median) & (df["value"] >= 100_000), "price per share looks wrong")
    mark(stock & df["issuer_cik"].isin(ADS_PRICED_CIKS) & (df["price"] > 0.01), "price per share looks wrong")
    mark(df["accession"].isin(ESTIMATED_FILINGS), "share count is an estimate")
    mark(stock & df["security"].str.contains(r"\b(?:notes?|bonds?|debentures?)\b(?!.*\bfund\b)", case=False, na=False), "debt, not shares")
    mark(df["trade_date"] > df["filing_date"], "trade date is after the filing date")
    filed = pd.to_datetime(df["filing_date"], errors="coerce")
    mark((filed - pd.to_datetime(df["trade_date"], errors="coerce")).dt.days > 730, "reported more than 2 years late")
    mark(stock & (((df["code"] == "P") & (df["acquired"] == "D")) | ((df["code"] == "S") & (df["acquired"] == "A"))),
         "marked as both a buy and a sale")

    changed = issue != df["issue"].fillna("")
    with db:
        db.executemany("UPDATE trades SET issue = ? WHERE rowid = ?",
                       [(i, int(r)) for i, r in zip(issue[changed], df["id"][changed])])
    log.info("Set aside %d of %d buys and sells: %s", (issue != "").sum(), len(df), issue[issue != ""].value_counts().to_dict())


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=60)
    db.execute("PRAGMA journal_mode = WAL")  # lets the app read during an update
    version, = db.execute("PRAGMA user_version").fetchone()
    if version < DB_VERSION and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'trades'").fetchone():
        log.info("The database format has changed, so the data will be downloaded again")
        db.executescript("DROP TABLE trades; DROP TABLE filings; DROP TABLE datasets; DROP TABLE index_days;")
    db.executescript(SCHEMA)
    db.execute(f"PRAGMA user_version = {DB_VERSION}")
    return db


def main() -> None:
    parser = argparse.ArgumentParser(description="Download SEC insider trades")
    parser.add_argument("--quarters", type=int, default=8, help="quarters of history to keep (default 8)")
    args = parser.parse_args()
    sec, db = SecClient(), connect()
    lock = open(DB_PATH.with_suffix(".lock"), "w")  # held until this process ends
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        sys.exit("Another update is already running.")
    try:
        latest = load_datasets(db, sec, args.quarters)
        flag_issues(db)
        load_recent(db, sec, latest)
    except PermissionError as e:
        log.error("%s. Stopping; run again later to continue.", e)
        sys.exit(1)
    finally:
        flag_issues(db)
        n, newest = db.execute("SELECT COUNT(*), MAX(filing_date) FROM filings").fetchone()
        log.info("Database has %d filings, newest %s: %s", n, newest, DB_PATH)
        db.close()


if __name__ == "__main__":
    main()
