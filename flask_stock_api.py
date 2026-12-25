"""Flask stock API — assignment submission (single Python file).

Four JSON endpoints backed by Yahoo Finance (via yfinance):
  GET  /api/company?symbol=AAPL          or GET /api/company/AAPL
  GET  /api/quote?symbol=AAPL            or GET /api/quote/AAPL
  POST /api/history                      JSON: symbol, start_date, end_date
  POST /api/insights                     JSON: history series, or symbol + dates

Install and run:
  python3 -m pip install -r requirements.txt
  python3 flask_stock_api.py

The app listens on http://127.0.0.1:5000 with no authentication.
Dates use YYYY-MM-DD. Invalid or missing input returns JSON and a 4xx status.
Yahoo Finance failures return JSON and HTTP 502.

Examples:
  curl "http://127.0.0.1:5000/api/company?symbol=AAPL"
  curl "http://127.0.0.1:5000/api/quote/AAPL"
  curl -X POST http://127.0.0.1:5000/api/history \\
    -H "Content-Type: application/json" \\
    -d '{"symbol":"AAPL","start_date":"2024-01-02","end_date":"2024-01-31"}'
  curl -X POST http://127.0.0.1:5000/api/insights \\
    -H "Content-Type: application/json" \\
    -d '{"symbol":"AAPL","start_date":"2024-01-02","end_date":"2024-01-31"}'
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any

import yfinance as yf
from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MiB

SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,20}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_INSIGHT_ROWS = 5000
MAX_DATE_SPAN_DAYS = 3660
logger = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, message: str, status: int, details: Any = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details


def error_response(message: str, status: int, details: Any = None):
    body: dict[str, Any] = {"error": message}
    if details is not None:
        body["details"] = details
    return jsonify(body), status


@app.errorhandler(ApiError)
def handle_api_error(exc: ApiError):
    return error_response(exc.message, exc.status, exc.details)


@app.errorhandler(404)
def handle_not_found(_exc):
    return error_response("Not found", 404)


@app.errorhandler(405)
def handle_method_not_allowed(_exc):
    return error_response("Method not allowed", 405)


@app.errorhandler(413)
def handle_request_too_large(_exc):
    return error_response("Request body is too large", 413)


@app.errorhandler(Exception)
def handle_unexpected(exc: Exception):
    if isinstance(exc, ApiError):
        return handle_api_error(exc)
    if isinstance(exc, HTTPException):
        return error_response(exc.description or exc.name, exc.code or 500)
    return error_response("Internal server error", 500)


def json_safe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if hasattr(value, "item") and not isinstance(value, (bytes, str)):
        try:
            return json_safe(value.item())
        except (ValueError, AttributeError):
            pass
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def require_symbol(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ApiError("Missing company symbol", 400)
    if not isinstance(raw, str):
        raise ApiError("Company symbol must be a string", 400)
    symbol = raw.strip().upper()
    if not SYMBOL_RE.match(symbol):
        raise ApiError("Invalid company symbol", 400)
    return symbol


def parse_date(raw: Any, field: str) -> datetime:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ApiError(f"Missing {field}", 400)
    if not isinstance(raw, str) or not DATE_RE.match(raw.strip()):
        raise ApiError(f"{field} must be YYYY-MM-DD", 400)
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d")
    except ValueError as exc:
        raise ApiError(f"{field} is not a valid date", 400) from exc


def require_date_range(payload: dict[str, Any]) -> tuple[str, str, datetime, datetime]:
    start = parse_date(payload.get("start_date"), "start_date")
    end = parse_date(payload.get("end_date"), "end_date")
    if start > end:
        raise ApiError("start_date must be on or before end_date", 400)
    if (end - start).days > MAX_DATE_SPAN_DAYS:
        raise ApiError("Date range is too large", 400)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), start, end


def read_json_object() -> dict[str, Any]:
    if not request.is_json:
        raise ApiError("Request body must be JSON", 400)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ApiError("JSON body must be an object", 400)
    return payload


def symbol_from_request(path_symbol: str | None) -> str:
    query_symbol = request.args.get("symbol")
    if path_symbol and query_symbol and path_symbol.strip().upper() != query_symbol.strip().upper():
        raise ApiError("Path symbol and query symbol do not match", 400)
    return require_symbol(path_symbol or query_symbol)


def yahoo_failure(exc: Exception) -> ApiError:
    logger.exception("Yahoo Finance request failed")
    return ApiError("Yahoo Finance request failed", 502)


def yahoo_ticker(symbol: str) -> yf.Ticker:
    try:
        return yf.Ticker(symbol)
    except Exception as exc:
        raise yahoo_failure(exc) from exc


def yahoo_info(symbol: str) -> dict[str, Any]:
    ticker = yahoo_ticker(symbol)
    try:
        info = ticker.info or {}
    except Exception as exc:
        raise yahoo_failure(exc) from exc
    if not isinstance(info, dict):
        raise ApiError("Yahoo Finance request failed", 502)
    return info


def symbol_looks_known(info: dict[str, Any]) -> bool:
    markers = (
        info.get("longName"),
        info.get("shortName"),
        info.get("quoteType"),
        info.get("regularMarketPrice"),
        info.get("currentPrice"),
        info.get("symbol"),
    )
    return any(value not in (None, "", []) for value in markers)


def require_known_symbol(symbol: str, info: dict[str, Any] | None = None) -> dict[str, Any]:
    data = info if info is not None else yahoo_info(symbol)
    if not symbol_looks_known(data):
        raise ApiError("Unknown or invalid company symbol", 404, {"symbol": symbol})
    return data


def officers_from_info(info: dict[str, Any]) -> list[dict[str, str | None]]:
    officers = []
    for officer in info.get("companyOfficers") or []:
        if not isinstance(officer, dict):
            continue
        name = officer.get("name")
        title = officer.get("title")
        if name or title:
            officers.append({"name": name, "title": title})
    return officers


def fetch_history_rows(symbol: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    ticker = yahoo_ticker(symbol)
    # yfinance treats `end` as exclusive, so add one day to include end_date.
    exclusive_end = (end + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        frame = ticker.history(
            start=start.strftime("%Y-%m-%d"),
            end=exclusive_end,
            auto_adjust=False,
        )
    except Exception as exc:
        raise yahoo_failure(exc) from exc

    if frame is None or frame.empty:
        info = yahoo_info(symbol)
        if not symbol_looks_known(info):
            raise ApiError("Unknown or invalid company symbol", 404, {"symbol": symbol})
        raise ApiError(
            "No historical market data for the given symbol and date range",
            404,
            {"symbol": symbol, "start_date": start.strftime("%Y-%m-%d"), "end_date": end.strftime("%Y-%m-%d")},
        )

    rows = []
    for index, row in frame.iterrows():
        date_value = index.date().isoformat() if hasattr(index, "date") else str(index)[:10]
        rows.append(
            {
                "date": date_value,
                "open": json_safe(row.get("Open")),
                "high": json_safe(row.get("High")),
                "low": json_safe(row.get("Low")),
                "close": json_safe(row.get("Close")),
                "adj_close": json_safe(row.get("Adj Close")),
                "volume": json_safe(row.get("Volume")),
            }
        )
    return rows


def _as_float(value: Any, field: str, index: int) -> float:
    if value is None:
        raise ApiError(f"Historical row {index} is missing {field}", 400)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(f"Historical row {index} has a non-numeric {field}", 400) from exc
    if math.isnan(number) or math.isinf(number):
        raise ApiError(f"Historical row {index} has a non-numeric {field}", 400)
    return number


def normalize_history_series(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict) and "rows" in raw:
        raw = raw["rows"]
    if not isinstance(raw, list) or not raw:
        raise ApiError("Historical series must be a non-empty list", 400)
    if len(raw) > MAX_INSIGHT_ROWS:
        raise ApiError("Historical series is too long", 400)

    rows = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ApiError(f"Historical row {index} must be an object", 400)
        close = item.get("close", item.get("Close"))
        high = item.get("high", item.get("High", close))
        low = item.get("low", item.get("Low", close))
        date_value = item.get("date", item.get("Date"))
        normalized_date = None
        if date_value is not None:
            if not isinstance(date_value, str):
                raise ApiError(f"Historical row {index} date must be YYYY-MM-DD", 400)
            normalized_date = parse_date(date_value.strip()[:10], f"Historical row {index} date").strftime("%Y-%m-%d")
        rows.append(
            {
                "date": normalized_date,
                "close": _as_float(close, "close", index),
                "high": _as_float(high, "high", index),
                "low": _as_float(low, "low", index),
            }
        )
    return rows


def compute_insights(rows: list[dict[str, Any]], symbol: str | None, start_date: str | None, end_date: str | None):
    closes = [row["close"] for row in rows]
    highs = [row["high"] for row in rows]
    lows = [row["low"] for row in rows]
    first_close = closes[0]
    last_close = closes[-1]
    if first_close == 0:
        raise ApiError("Cannot compute period return from a zero starting close", 400)

    period_return = (last_close - first_close) / first_close
    daily_returns = []
    for previous, current in zip(closes, closes[1:]):
        if previous == 0:
            continue
        daily_returns.append((current - previous) / previous)

    if daily_returns:
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) / len(daily_returns)
        volatility = math.sqrt(variance)
    else:
        volatility = 0.0

    period_high = max(highs)
    period_low = min(lows)
    average_close = sum(closes) / len(closes)

    if period_return > 0.02:
        direction = "upward"
    elif period_return < -0.02:
        direction = "downward"
    else:
        direction = "sideways"

    summary = (
        f"{symbol or 'The series'} closed {direction} over {len(rows)} sessions, "
        f"with a period return of {period_return * 100:.2f}%. "
        f"The close ranged from {period_low:.2f} to {period_high:.2f}, "
        f"averaged {average_close:.2f}, and daily-return volatility was {volatility * 100:.2f}%."
    )

    return {
        "symbol": symbol,
        "start_date": start_date or rows[0].get("date"),
        "end_date": end_date or rows[-1].get("date"),
        "observations": len(rows),
        "period_return": period_return,
        "period_return_percent": period_return * 100,
        "high": period_high,
        "low": period_low,
        "average_close": average_close,
        "volatility": volatility,
        "trend": direction,
        "trend_summary": summary,
        "first_close": first_close,
        "last_close": last_close,
    }


@app.get("/")
def index():
    return jsonify(
        {
            "service": "Flask stock API",
            "endpoints": {
                "company": ["GET /api/company?symbol=AAPL", "GET /api/company/AAPL"],
                "quote": ["GET /api/quote?symbol=AAPL", "GET /api/quote/AAPL"],
                "history": "POST /api/history",
                "insights": "POST /api/insights",
            },
        }
    )


@app.get("/api/company")
@app.get("/api/company/<symbol>")
def company_information(symbol: str | None = None):
    ticker_symbol = symbol_from_request(symbol)
    info = require_known_symbol(ticker_symbol)
    name = info.get("longName") or info.get("shortName")
    return jsonify(
        {
            "symbol": ticker_symbol,
            "company_name": name,
            "business_summary": info.get("longBusinessSummary"),
            "industry": info.get("industry"),
            "sector": info.get("sector"),
            "officers": officers_from_info(info),
            "source": "Yahoo Finance",
        }
    )


@app.get("/api/quote")
@app.get("/api/quote/<symbol>")
def stock_market_data(symbol: str | None = None):
    ticker_symbol = symbol_from_request(symbol)
    info = require_known_symbol(ticker_symbol)
    current_price = info.get("regularMarketPrice")
    if current_price is None:
        current_price = info.get("currentPrice")
    previous_close = info.get("regularMarketPreviousClose") or info.get("previousClose")
    price_change = info.get("regularMarketChange")
    percentage_change = info.get("regularMarketChangePercent")
    if price_change is None and current_price is not None and previous_close not in (None, 0):
        price_change = current_price - previous_close
    if percentage_change is None and price_change is not None and previous_close not in (None, 0):
        percentage_change = (price_change / previous_close) * 100

    return jsonify(
        json_safe(
            {
                "symbol": ticker_symbol,
                "market_state": info.get("marketState"),
                "current_price": current_price,
                "price_change": price_change,
                "percentage_change": percentage_change,
                "currency": info.get("currency"),
                "previous_close": previous_close,
                "open": info.get("regularMarketOpen") or info.get("open"),
                "day_high": info.get("regularMarketDayHigh") or info.get("dayHigh"),
                "day_low": info.get("regularMarketDayLow") or info.get("dayLow"),
                "volume": info.get("regularMarketVolume") or info.get("volume"),
                "fifty_two_week_high": info.get("fiftyTwoWeekHigh"),
                "fifty_two_week_low": info.get("fiftyTwoWeekLow"),
                "bid": info.get("bid"),
                "ask": info.get("ask"),
                "exchange": info.get("exchange"),
                "source": "Yahoo Finance",
            }
        )
    )


@app.post("/api/history")
def historical_market_data():
    payload = read_json_object()
    symbol = require_symbol(payload.get("symbol"))
    start_date, end_date, start, end = require_date_range(payload)
    rows = fetch_history_rows(symbol, start, end)
    return jsonify(
        {
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
            "interval": "1d",
            "count": len(rows),
            "rows": rows,
            "source": "Yahoo Finance",
        }
    )


@app.post("/api/insights")
def analytical_insights():
    payload = read_json_object()
    series = payload.get("history", payload.get("historical_data", payload.get("rows")))
    symbol = payload.get("symbol")
    start_date = payload.get("start_date")
    end_date = payload.get("end_date")

    if series is not None:
        rows = normalize_history_series(series)
        resolved_symbol = require_symbol(symbol) if symbol else None
        resolved_start = start_date.strip() if isinstance(start_date, str) and start_date.strip() else None
        resolved_end = end_date.strip() if isinstance(end_date, str) and end_date.strip() else None
        start_parsed = parse_date(resolved_start, "start_date") if resolved_start else None
        end_parsed = parse_date(resolved_end, "end_date") if resolved_end else None
        if start_parsed and end_parsed:
            if start_parsed > end_parsed:
                raise ApiError("start_date must be on or before end_date", 400)
            if (end_parsed - start_parsed).days > MAX_DATE_SPAN_DAYS:
                raise ApiError("Date range is too large", 400)
    else:
        resolved_symbol = require_symbol(symbol)
        resolved_start, resolved_end, start, end = require_date_range(payload)
        fetched = fetch_history_rows(resolved_symbol, start, end)
        rows = normalize_history_series(fetched)

    insights = compute_insights(rows, resolved_symbol, resolved_start, resolved_end)
    insights["source"] = "provided historical data" if series is not None else "Yahoo Finance"
    return jsonify(json_safe(insights))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
