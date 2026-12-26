# Stock Market Portfolio Management

A self-hosted personal investing terminal for US stocks: your portfolio and risk, a stock screener, market regime and sector rotation, a news and filings radar with optional Telegram alerts, and a backtest lab that rejects strategies by default.

It runs on your own machine. Your trades, keys and database never leave it. The web UI is available in **English and Turkish**: switch with the **TR | EN** links in the top bar (see [Language](#language)). The code, the CLI help and this README are in English. Feature-by-feature docs (Turkish): [docs/OZELLIKLER.md](docs/OZELLIKLER.md).

> **Not investment advice.** Everything here is measurement and research tooling. Lists, scores and backtests are rule outputs, not recommendations.

**Türkçe özet:** Kendi bilgisayarında çalışan kişisel yatırım terminali. İşlem geçmişini CSV ile yükle; portföy, risk, hisse tarayıcı, piyasa rejimi, sektör rotasyonu, haber radarı ve strateji laboratuvarı hazır. Arayüz Türkçe ve İngilizce; üst çubuktaki **TR | EN** bağlantısıyla dil değiştirilir. Kurulum aşağıda; Claude Code kullanıyorsan repoyu klonlayıp Claude'a "kur ve işlem geçmişimi içe aktar" demen yeterli (bkz. [CLAUDE.md](CLAUDE.md)).

## What it does

| Area | Pages / commands |
|---|---|
| **Portfolio** | Ledger with sub-portfolios, average cost, realized P/L, time-weighted return vs S&P 500 / Nasdaq (`/portfolio`, `borsa-radar portfolio`) |
| **Import** | Revolut statements or a broker-neutral CSV (`borsa-radar import auto file.csv`, or upload on `/portfolio/trades`) |
| **Risk** | Beta, correlation clusters, VaR, stress tests (2024 yen unwind, 2025 tariff shock …), concentration warnings (`/risk`) |
| **Pre-trade check** | Position size from your risk budget, concentration, regime cap, thesis check (`borsa-radar kontrol buy NVDA --amount 1500`) |
| **Thesis notebook & alerts** | Why you hold it and what would prove you wrong; price alerts (`/tez`, `/alarmlar`) |
| **Signals** | One table of what crossed a threshold and what changed since the last read (`borsa-radar signals --since last --json --mark-read`), fed by the reports below; JSON first, for an agent to read |
| **Deep report** | 20 quarters from SEC XBRL, segments, guidance record, 10-year valuation band, reverse DCF, scenarios, a separate red-team pass, watch board; numbers in LLM text are checked against the data (`/h/SYM/derin`, `borsa-radar report SYM --json`) |
| **Protection, exits, macro, fair value** | Hedge cost with QQQ/SPY options (`protect`, `/portfolio/koruma`), rule-based exit levels per position (`exits`), 8 macro panels with surprises and scenarios (`macro`, `/macro`), valuation and trend quadrants week by week (`fairvalue`, `/portfolio/adil-deger`); all with `--json` |
| **Position plan** | Your own stop, target and largest weight per position, next to the exit rule's price: distance to the stop, P/L at the stop, signals when a line is crossed (`plan [--json]`, `plan set NVDA --stop 100 --max-weight 10`, `plan rm NVDA`); price rules of the thesis fill what the plan leaves open |
| **Weekly digest** | The past and the coming week as text and as data (`borsa-radar haftalik --json`) |
| **Daily brief** | Every block of the morning in one JSON, stored per day: portfolio against S&P 500 and Nasdaq 100, trades, regime, signals, news, setups, calendar (`borsa-radar brief --json [--date 2026-12-20]`, archive and HTML download on `/gunluk-rapor`) |
| **Volatility, COT, 13F** | VIX term structure, VVIX and index IV Rank (`vol`), CFTC positions of large speculators with a 3-year COT Index (`cot`), quarterly moves of 30 large funds in your stocks (`funds [SYM]`, first run with `--fetch`); all with `--json` |
| **Themes, AI chain** | 26 hand-kept baskets with returns, share above the 200-day average, quadrant and your exposure (`themes`), eight links of the AI supply chain with a score (`ai-chain`), both on `/piyasa/temalar`; edit `src/borsa_radar/themes.yaml` |
| **Health, journal, news record** | Portfolio health 0-100 with history (`health`, `/portfolio/saglik`), a decision journal judged after 30 trading days (`karar-gunluk add NVDA aldım "why"`, `/tez/gunluk`), the day's position news and how often its labels were right against the base rate (`haber-ozet`, `/akis/haber`) |
| **Scoreboard** | Main and virtual portfolios, lab strategies and setups next to SPY and to their own tests: trades, win rate, drawdown, split by market regime; a signal when the live win rate is below the test's (`skor [--json]`) |
| **Speaker scorecard** | What happened 5 and 20 trading days after a followed YouTube channel was positive or negative on a stock, against SPY; no ranking under 20 results (`yt karne [--json]`) |
| **Prediction markets** | Kalshi odds for the Fed, inflation, jobs, GDP and recession, now, 24 hours and 7 days ago (`odds [--json]`) |
| **LEAP filter** | Calls 12+ months out by delta, open interest, spread and IV percentile; educational (`leap [SYM]`, `/setups/leap`) |
| **Ask YouTube** | Full-text search over the followed channels: quotes checked word for word, or a clearly labelled inference (`borsa-radar yt ask "question" [--channel NAME] [--mode cikarim] --json`, `yt mentions NVDA`, `/akis/youtube`) |
| **Stock screener** | ~4,000 US stocks, 30+ fields incl. beta and correlation with *your* portfolio, presets, saved screens, CSV (`/tarayici`, `borsa-radar tara`) |
| **Stock hub & scorecard** | Numbers, news, analysts, insiders, options map, fair value (`/h/NVDA`, `/h/NVDA/karne`) |
| **Market** | Regime, breadth, sector rotation, factors, macro calendar, Fed odds (`/piyasa`, `/calendar`) |
| **Idea lists** | Rule-based screens on SEC data (first profit, nearing profit …) with their measured historical edge (`/fikirler`) |
| **Research list** | Symbols you only look at, apart from the watchlist: nightly scorecard, fair value, trend and the week's important events, no alerts or signals (`borsa-radar arastirma ekle MSFT`, `borsa-radar context --symbol MSFT --json`) |
| **Strategy lab** | 20-year backtests, out-of-sample test, fee sweep, every-start-date test, random baselines; reject by default (`/setups/strateji`, `borsa-radar lab`) |
| **News radar** | Company news, analyst actions, SEC filings, macro releases; optional LLM summaries and Telegram alerts (`/`, `/feed`) |
| **Behavior & tax** | Trading-habit review, German capital-gains estimate (FIFO, EUR) (`/davranis`, `/vergi`) |

## Data sources

Every number shows its source and date in the UI. Free sources unless noted; keys go in your local secrets file (see [.env.example](.env.example)).

| Source | Used for | Key |
|---|---|---|
| [Yahoo Finance](https://finance.yahoo.com) via [yfinance](https://github.com/ranaroussi/yfinance) | Daily prices, quarterly statements, options chains, analyst estimates, news RSS | none |
| [SEC EDGAR](https://www.sec.gov/edgar) (XBRL frames, submissions, filings) | Fundamentals for ~5,000 companies, 8-K / 10-Q / Form 4 / 13D-G | none, but set `SEC_USER_AGENT` (name + e-mail) as SEC requires |
| [Finnhub](https://finnhub.io) | Company news, earnings calendar | free key |
| [Financial Modeling Prep](https://financialmodelingprep.com) | Company profiles, peers, ratings | free key (daily limit) |
| [Nasdaq Data Link / Sharadar](https://data.nasdaq.com/databases/SFA) | Free `tickers` table: listed and delisted US stocks, sectors (screener universe, survivorship-free backtests) | free key |
| [FRED](https://fred.stlouisfed.org) | US macro release calendar | free key |
| [Marketaux](https://www.marketaux.com) | Extra news feed | free key |
| [Kalshi](https://kalshi.com) | Prediction-market odds (Fed decisions, macro) | none |
| [CFTC](https://publicreporting.cftc.gov) open data | Commitments of Traders (weekly) | none |
| SEC EDGAR 13F-HR and fails-to-deliver files | Fund holdings (quarterly), CUSIP to ticker | none (`SEC_USER_AGENT`) |
| [FINRA](https://www.finra.org) | Short interest | none |
| [ApeWisdom](https://apewisdom.io) | Reddit mention counts | none |
| [USAspending](https://www.usaspending.gov) | Federal contracts by company | none |
| Fed, BLS, ECB, Federal Register, CNBC, Dow Jones RSS, Google News | Macro releases, central-bank statements, headlines | none |
| Wikipedia S&P 500/400/600 lists, [fja05680/sp500](https://github.com/fja05680/sp500) | Index members today and historically (point-in-time) | none |
| [Telegram Bot API](https://core.telegram.org/bots/api) | Optional alerts and digests | your bot token |
| LLM (optional) via an agent CLI | Short summaries of news and digests; numbers are always computed by the server | your own agent / API key |

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/aliakay/stock-market-portfolio-management.git
cd stock-market-portfolio-management
uv sync
mkdir -p ~/.config/borsa-radar
cp .env.example ~/.config/borsa-radar/secrets.env
chmod 600 ~/.config/borsa-radar/secrets.env      # then edit it: at least SEC_USER_AGENT
uv run borsa-radar status                        # creates data/radar.db
```

Start the web app (and the scheduled jobs) and open http://localhost:8500:

```bash
uv run borsa-radar serve
```

To keep it running, see [deploy/stock-market-portfolio-management.service.example](deploy/stock-market-portfolio-management.service.example). The CLI command keeps its original name, `borsa-radar`.

## Import your trading history

**Revolut:** app → Invest → ··· → Documents → Brokerage account → Account statement → Excel/CSV.

**Any other broker:** put your trades in a CSV with this header ([example](examples/trades_template.csv)):

```csv
date,type,symbol,quantity,price,fees,amount,currency
2025-01-02,DEPOSIT,,,,,5000,USD
2025-01-15,BUY,AAPL,10,185.20,1.00,,USD
2025-02-03,SELL,AAPL,4,192.10,1.00,,USD
2025-02-14,DIVIDEND,MSFT,,,,3.75,USD
```

- `type`: BUY, SELL, DEPOSIT, WITHDRAWAL, DIVIDEND, INTEREST, FEE.
- BUY / SELL need `symbol`, `quantity` and `price` (`fees` optional). Cash rows need `amount`; its sign does not matter.
- Symbols are Yahoo symbols (`BRK.B` becomes `BRK-B`). Dates: `2025-01-15`, `2025-01-15 15:30`, ISO, `15.01.2025`.
- Common header names from broker exports are recognised (`Trade Date`, `Action`, `Ticker`, `Shares`, `Commission` …).

Then:

```bash
uv run borsa-radar import auto my_trades.csv --dry-run   # check first, nothing is saved
uv run borsa-radar import auto my_trades.csv
uv run borsa-radar portfolio
```

Or upload the file on **Portfolio → Trades** (**Portföy → İşlemler** in Turkish, `/portfolio/trades`). Importing the same file again is safe: rows already imported are skipped.

**From a screenshot:** upload a picture of your broker's order list on the same page (or `borsa-radar screenshot orders.png`). Your local Claude CLI reads it, the rows appear in a table to check and correct, and nothing is saved until you confirm. The picture is sent to your Claude account.

## Separate and virtual portfolios

Sub-portfolios (P1, P2 …) are parts of your real total. A *separate* portfolio is not: it keeps its own journal, and nothing in it reaches your real total, return, risk, tax, behavior page, watchlist, thesis notebook or alerts. It is either `real` or `virtual` (paper money, always labelled). Pick or add one at the top of the Portfolio page, or:

```bash
uv run borsa-radar portfolios add CLAUDE "Claude (sanal)"        # --kind real, --currency EUR, --cash 1000
uv run borsa-radar portfolios import journal.jsonl               # or: ... import - < journal.jsonl ; --dry-run checks only
uv run borsa-radar portfolios trade CLAUDE buy MSFT 0.5 400 --price-source "Yahoo" --reason "…" --horizon "6 months" --invalidation "…" --confidence medium
uv run borsa-radar portfolios show CLAUDE --json                 # also: list, archive
```

These commands only record trades. The app has no broker connection and sends no orders.

The journal is JSONL, one object per line. Every line has `id`, `ts` (ISO date and time, UTC), `type` and `portfolio`:

| type | other fields |
|---|---|
| `deposit` | `amount`, `currency` |
| `buy`, `sell` | `symbol` (Yahoo), `qty`, `price`, `fee`, `currency`, `price_source`, `reason`, `sources`, `horizon`, `invalidation`, `confidence` (`low`, `medium`, `high`). The last four are optional on a `sell` |
| `benchmark` | `symbol` (`SPY`), `qty`, `price`, `fee`, `price_source`: what the same money bought of SPY. Without such a line, each deposit is put into SPY at that day's close |
| `postmortem` | `ref` (id of a trade), `verdict` (`decision`, `market`, `luck`), `note` |
| `correction` | `ref`, `note` and the corrected fields; the original line stays visible (`id`, `ts` and `type` cannot be corrected) |

An `id` already stored is skipped; the same `id` with different content is rejected, as is any line that is incomplete, spends more cash than there is or sells more than is held. Rejected lines are listed with the reason (exit code 2) and the other lines still go in. If the journal has its own `deposit` line, create the portfolio without `--cash`.

## Language

The web UI speaks English and Turkish. Turkish is the default; click **EN** (or **TR**) at the right end of the top bar to switch. The choice is kept in a `lang` cookie for a year, and every page follows it: labels, explanations, generated sentences (regime summaries, setup reasons, scorecards, feed headlines …), number formats (`1,234.50` / `1.234,50`) and dates (`4 Nov` / `4 Kas`).

- Rule boxes accept keywords in both languages: thesis rules such as `target 250`, `below 180`, `scorecard 40`, `date 2027-03-31 …` work like `hedef 250`, `altı 180` (or `stop 180`), `karne 40`, `tarih …`; price alerts accept `close`, `below`, `above`, `move`.
- Results computed in the background are stored language-neutral and shown in the viewer's language, so switching never needs a recalculation. Feed items saved by older versions as finished Turkish sentences are recognised and shown in English too.
- Still Turkish: Telegram messages, the CLI output, and the optional LLM commentary (news summaries, digests). Text you write yourself (thesis notes) is shown as you wrote it.

**For contributors.** Write UI text in Turkish and wrap it: `_tr("…")` in Python (`N_("…")` for module-level labels that are translated where they are shown), `{{ _('…') }}` in templates, with `{0}` placeholders for values. Add the English text to [`src/borsa_radar/locales/en.json`](src/borsa_radar/locales/en.json), keyed by the Turkish source. Use `i18n.fmt_num` / `fmt_pct` / `fmt_money` / `fmt_day` for numbers and dates. `tests/test_i18n.py` fails if any wrapped text has no English entry or its placeholders differ. Background jobs build text deferred and pages render it, so do not slice, lowercase or compare translated text before it is shown (use `i18n.text_op`, or the `|tr` filter in templates first). The design notes are at the top of [`src/borsa_radar/i18n.py`](src/borsa_radar/i18n.py).

## Using it with Claude Code

Clone the repo, open it in [Claude Code](https://claude.com/claude-code) and ask, for example:

- "Set this up and import my trades from `~/Downloads/trades.csv`."
- "Convert my broker's export to the CSV format in the README, then import it."
- "What is my portfolio's beta and which holdings move together?" (`borsa-radar risk`)
- "Check a 1,500 $ buy of MSFT against my risk rules." (`borsa-radar kontrol buy MSFT --amount 1500`)

[CLAUDE.md](CLAUDE.md) tells Claude how the project is laid out and how to keep your data private. `borsa-radar context --json` gives an agent the whole picture (portfolio, risk, regime, alerts) in one call.

## Tests

```bash
uv run pytest -q
```

## Privacy

Your database (`data/`), reports, backups and secrets file are ignored by git. Nothing is sent anywhere except the data-source requests above (symbols only) and, if you enable them, Telegram messages to your own bot and LLM prompts to your own agent.

## License

MIT. Some features re-implement ideas from MIT-licensed projects such as [tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) and [staskh/trading_skills](https://github.com/staskh/trading_skills).
