"""
Single source of truth for the watchlist instrument universe.

IMPORTANT: This is the ONLY place SEED_INSTRUMENTS should be defined.
scripts/init_db.py and scripts/full_backfill.py both import from here.
Do NOT copy this list into other files.

To add a ticker: add it here. Both scripts pick it up automatically.
"""

# fmt: off
SEED_INSTRUMENTS: list[tuple[str, str, str, str]] = [
    # (ticker, name, gics_sector, gics_industry)

    # ── Mega-cap Tech ──
    ("AAPL",  "Apple Inc.",                    "Information Technology",  "Technology Hardware"),
    ("MSFT",  "Microsoft Corp.",               "Information Technology",  "Systems Software"),
    ("AMZN",  "Amazon.com Inc.",               "Consumer Discretionary",  "Internet & Direct Marketing"),
    ("NVDA",  "NVIDIA Corp.",                  "Information Technology",  "Semiconductors"),
    ("GOOG",  "Alphabet Inc. Class C",         "Communication Services",  "Interactive Media"),
    ("GOOGL", "Alphabet Inc. Class A",         "Communication Services",  "Interactive Media"),
    ("META",  "Meta Platforms Inc.",           "Communication Services",  "Interactive Media"),
    ("TSLA",  "Tesla Inc.",                    "Consumer Discretionary",  "Automobile Manufacturers"),
    ("AMD",   "Advanced Micro Devices",        "Information Technology",  "Semiconductors"),
    ("NFLX",  "Netflix Inc.",                  "Communication Services",  "Movies & Entertainment"),

    # ── ETFs ──
    ("SPY",   "SPDR S&P 500 ETF",             "ETF",                     "ETF"),
    ("QQQ",   "Invesco QQQ Trust",             "ETF",                     "ETF"),
    ("IWM",   "iShares Russell 2000 ETF",      "ETF",                     "ETF"),

    # ── Financials ──
    ("JPM",   "JPMorgan Chase & Co.",          "Financials",              "Diversified Banks"),
    ("BAC",   "Bank of America Corp.",         "Financials",              "Diversified Banks"),
    ("GS",    "Goldman Sachs Group",           "Financials",              "Investment Banking"),
    ("V",     "Visa Inc.",                     "Financials",              "Transaction Processing"),
    ("MA",    "Mastercard Inc.",               "Financials",              "Transaction Processing"),
    ("PYPL",  "PayPal Holdings",               "Financials",              "Transaction Processing"),
    ("XYZ",   "Block Inc.",                    "Financials",              "Transaction Processing"),
    ("COIN",  "Coinbase Global",               "Financials",              "Financial Exchanges"),

    # ── Communication Services ──
    ("DIS",   "Walt Disney Co.",               "Communication Services",  "Movies & Entertainment"),

    # ── Software & Cloud ──
    ("CRM",   "Salesforce Inc.",               "Information Technology",  "Application Software"),
    ("ADBE",  "Adobe Inc.",                    "Information Technology",  "Application Software"),
    ("SHOP",  "Shopify Inc.",                  "Information Technology",  "Application Software"),
    ("MSTR",  "Strategy Inc.",                 "Information Technology",  "Application Software"),
    ("ORCL",  "Oracle Corp.",                  "Information Technology",  "Application Software"),
    ("PLTR",  "Palantir Technologies Inc.",    "Information Technology",  "Application Software"),

    # ── Semiconductors ──
    ("INTC",  "Intel Corp.",                   "Information Technology",  "Semiconductors"),
    ("MU",    "Micron Technology",             "Information Technology",  "Semiconductors"),
    ("AVGO",  "Broadcom Inc.",                 "Information Technology",  "Semiconductors"),
    ("QCOM",  "QUALCOMM Inc.",                 "Information Technology",  "Semiconductors"),
    ("ARM",   "Arm Holdings",                  "Information Technology",  "Semiconductors"),
    ("ASML",  "ASML Holding N.V.",             "Information Technology",  "Semiconductor Equipment"),

    # ── Transportation & Gig ──
    ("UBER",  "Uber Technologies",             "Industrials",             "Ground Transportation"),

    # ── Energy ──
    ("XOM",   "Exxon Mobil Corp.",             "Energy",                  "Integrated Oil & Gas"),
    ("CVX",   "Chevron Corp.",                 "Energy",                  "Integrated Oil & Gas"),

    # ── Health Care ──
    ("LLY",   "Eli Lilly and Co.",             "Health Care",             "Pharmaceuticals"),
    ("UNH",   "UnitedHealth Group",            "Health Care",             "Managed Health Care"),
    ("JNJ",   "Johnson & Johnson",             "Health Care",             "Pharmaceuticals"),
    ("PFE",   "Pfizer Inc.",                   "Health Care",             "Pharmaceuticals"),
    ("MRNA",  "Moderna Inc.",                  "Health Care",             "Biotechnology"),

    # ── Consumer Discretionary ──
    ("HD",    "Home Depot Inc.",               "Consumer Discretionary",  "Home Improvement Retail"),
    ("LOW",   "Lowe's Cos.",                   "Consumer Discretionary",  "Home Improvement Retail"),
    ("MCD",   "McDonald's Corp.",              "Consumer Discretionary",  "Restaurants"),
    ("SBUX",  "Starbucks Corp.",               "Consumer Discretionary",  "Restaurants"),

    # ── Consumer Staples ──
    ("COST",  "Costco Wholesale",              "Consumer Staples",        "Hypermarkets"),
    ("WMT",   "Walmart Inc.",                  "Consumer Staples",        "Hypermarkets"),
    ("KO",    "Coca-Cola Co.",                 "Consumer Staples",        "Soft Drinks"),
    ("PEP",   "PepsiCo Inc.",                  "Consumer Staples",        "Soft Drinks"),

    # ── Industrials ──
    ("BA",    "Boeing Co.",                    "Industrials",             "Aerospace & Defense"),
    ("CAT",   "Caterpillar Inc.",              "Industrials",             "Construction Machinery"),
    ("DE",    "Deere & Co.",                   "Industrials",             "Agricultural Machinery"),
    ("GE",    "GE Aerospace",                  "Industrials",             "Aerospace & Defense"),
    ("RTX",   "RTX Corp.",                     "Industrials",             "Aerospace & Defense"),

    # ── Leveraged ETFs ──
    ("AGQ",   "ProShares Ultra Silver",        "ETF",                     "Leveraged ETF"),
    ("UGL",   "ProShares Ultra Gold",          "ETF",                     "Leveraged ETF"),
]
# fmt: on
