"""Private Actions producer for one latest SnowyOwl chip-concentration date.

Install SnowyOwlStrategy only in the private GitHub Actions job. This program
keeps one matrix in memory at a time and writes only the latest row per
provider symbol; it never prints concentration values or credentials.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import date, datetime
import gc
import json
import logging
import math
import os
from pathlib import Path
import sys
import time
from zoneinfo import ZoneInfo

SCHEMA = "snowyowl_chip_snapshot_v1"
DATA_CLASS = "PROVIDER_SNAPSHOT"
TABLE = "其他_籌碼集中"
FIELDS = (
    ("concentration_1d", "籌碼集中度_1日"),
    ("concentration_3d", "籌碼集中度_3日"),
    ("concentration_5d", "籌碼集中度_5日"),
)
TPE = ZoneInfo("Asia/Taipei")


class ProducerError(RuntimeError):
    def __init__(self, stage: str, error_type: str):
        super().__init__(stage, error_type)
        self.stage = stage
        self.error_type = error_type


class NoCurrentTradeDate(ProducerError):
    pass


def _day(value) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "date"):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _finite(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("invalid numeric cell")
    number = float(value)
    return number if math.isfinite(number) else None


def _login():
    import snowyowl

    account = os.environ.get("SNOWYOWL_ACCOUNT", "")
    password = os.environ.get("SNOWYOWL_PASSWORD", "")
    if not account or not password:
        raise ProducerError("SECRETS", "MissingSecret")
    disabled = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                api = snowyowl.login(account, password)
    except Exception as exc:
        raise ProducerError("LOGIN", type(exc).__name__) from None
    finally:
        logging.disable(disabled)
    if api is None or not hasattr(api, "MSMP"):
        raise ProducerError("LOGIN", "InvalidSession")
    return api


def _latest_matrix_row(matrix, expected_day: str, expected_symbols=None):
    try:
        index = list(matrix.index)
        columns = [str(value).strip() for value in matrix.columns]
        shape = tuple(int(value) for value in matrix.shape)
    except Exception as exc:
        raise ProducerError("MATRIX_SHAPE", type(exc).__name__) from None
    if len(shape) != 2 or not shape[0] or not shape[1] or shape != (len(index), len(columns)):
        raise ProducerError("MATRIX_SHAPE", "InvalidMatrix")
    if not all(columns) or len(set(columns)) != len(columns):
        raise ProducerError("MATRIX_COLUMNS", "DuplicateOrEmptySymbol")
    dates = [_day(value) for value in index]
    latest = max(dates)
    if latest > expected_day:
        raise ProducerError("MATRIX_DATE", "FutureDate")
    if latest != expected_day:
        raise NoCurrentTradeDate("MATRIX_DATE", "NoCurrentTradeDate")
    positions = [index for index, value in enumerate(dates) if value == latest]
    if len(positions) != 1:
        raise ProducerError("MATRIX_DATE", "DuplicateLatestDate")
    if expected_symbols is not None and set(columns) != expected_symbols:
        raise ProducerError("MATRIX_SYMBOLS", "MatrixUniverseMismatch")
    position = positions[0]
    values = []
    for column_position in range(len(columns)):
        try:
            values.append(_finite(matrix.iloc[position, column_position]))
        except Exception as exc:
            raise ProducerError("MATRIX_CELL", type(exc).__name__) from None
    return latest, columns, values


def build_latest_payload(api, expected_day: str) -> dict:
    source_symbols = None
    output: dict[str, dict] = {}
    for field, provider_field in FIELDS:
        matrix = None
        try:
            with open(os.devnull, "w", encoding="utf-8") as sink:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    matrix = api.MSMP.get(TABLE, provider_field)
            day, symbols, values = _latest_matrix_row(matrix, expected_day, source_symbols)
            if source_symbols is None:
                source_symbols = set(symbols)
                for sid in symbols:
                    output[sid] = {"stock_id": sid, "trade_date": day}
            for sid, value in zip(symbols, values):
                output[sid][field] = value
        except ProducerError:
            raise
        except Exception as exc:
            raise ProducerError("MSMP_READ", type(exc).__name__) from None
        finally:
            del matrix
            gc.collect()
    if not output:
        raise ProducerError("MATRIX", "EmptyProviderUniverse")
    rows = [
        {"stock_id": sid, "trade_date": expected_day,
         **{field: output[sid].get(field) for field, _ in FIELDS}}
        for sid in sorted(output)
    ]
    return {"schema": SCHEMA, "data_class": DATA_CLASS,
            "trade_date": expected_day, "source_symbol_count": len(rows), "rows": rows}


def produce(output: str | Path, attempts: int = 3, retry_seconds: int = 300,
            now=None, login=_login, sleep=time.sleep) -> int:
    if not 1 <= attempts <= 3 or not 0 <= retry_seconds <= 600:
        print("PRODUCER_STATUS=FAIL STAGE=CONFIG")
        return 2
    target = Path(output)
    try:
        target.unlink(missing_ok=True)
        target.with_suffix(target.suffix + ".pending").unlink(missing_ok=True)
    except OSError:
        print("PRODUCER_STATUS=FAIL STAGE=OUTPUT_CLEAN")
        return 2
    expected_day = (now or datetime.now(TPE)).astimezone(TPE).date().isoformat()
    for attempt in range(1, attempts + 1):
        api = None
        try:
            api = login()
            payload = build_latest_payload(api, expected_day)
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_suffix(target.suffix + ".pending")
            temp.write_bytes(raw)
            temp.replace(target)
            print(f"PRODUCER_STATUS=READY TRADE_DATE={expected_day} "
                  f"SYMBOLS={len(payload['rows'])} ATTEMPT={attempt}")
            return 0
        except NoCurrentTradeDate:
            if attempt < attempts:
                sleep(retry_seconds)
                continue
            print("PRODUCER_STATUS=NO_CURRENT_TRADE_DATE ARTIFACT=NOT_PUBLISHED")
            return 0
        except ProducerError as exc:
            print(f"PRODUCER_STATUS=RETRY STAGE={exc.stage} ERROR_TYPE={exc.error_type} "
                  f"ATTEMPT={attempt}")
        except Exception as exc:
            print(f"PRODUCER_STATUS=RETRY STAGE=UNEXPECTED ERROR_TYPE={type(exc).__name__} "
                  f"ATTEMPT={attempt}")
        finally:
            del api
            gc.collect()
        if attempt < attempts:
            sleep(retry_seconds)
    print("PRODUCER_STATUS=FAIL RETRIES_EXHAUSTED ARTIFACT=NOT_PUBLISHED")
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--retry-seconds", type=int, default=300)
    args = parser.parse_args(argv)
    return produce(args.output, args.attempts, args.retry_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
