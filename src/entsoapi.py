import os
import re
import entsoe.exceptions
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from entsoe import EntsoePandasClient
from src.general_functions import check_previous_data
import streamlit as st

HELSINKI_TZ = 'Europe/Helsinki'
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504, 527, 599)


def _create_entsoe_client(token: str) -> EntsoePandasClient:
    session = requests.Session()
    retry = Retry(
        total=5,
        connect=5,
        read=5,
        status=5,
        backoff_factor=1.5,
        status_forcelist=RETRYABLE_STATUS_CODES,
        allowed_methods=frozenset(['GET']),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    return EntsoePandasClient(api_key=token, session=session, timeout=60)


def _to_helsinki_timestamp(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize(HELSINKI_TZ)
    return ts.tz_convert(HELSINKI_TZ)


def _sanitize_error(err: Exception) -> str:
    return re.sub(r'(securityToken=)[^&\s]+', r'\1***', str(err))


def _query_prices_resilient(
    client: EntsoePandasClient,
    country_code: str,
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    min_chunk: pd.Timedelta = pd.Timedelta(days=14),
) -> list[pd.Series]:
    try:
        series = client.query_day_ahead_prices(country_code, start=start_ts, end=end_ts)
        return [series]
    except entsoe.exceptions.NoMatchingDataError:
        return []
    except requests.HTTPError as err:
        status_code = err.response.status_code if err.response is not None else None
        span = end_ts - start_ts
        if status_code in RETRYABLE_STATUS_CODES and span > min_chunk:
            mid = start_ts + span / 2
            return (
                _query_prices_resilient(client, country_code, start_ts, mid, min_chunk)
                + _query_prices_resilient(client, country_code, mid, end_ts, min_chunk)
            )
        raise requests.HTTPError(_sanitize_error(err), response=err.response) from None


@st.cache_data(show_spinner=False, max_entries=200, persist=True)
def get_finnish_price_data(start, end):
    old_df = pd.read_csv('./data/old_finnish_price_data.csv')
    old_df['Aikaleima'] = pd.to_datetime(old_df['Aikaleima'], utc=True).dt.tz_convert(HELSINKI_TZ)
    old_df = old_df.set_index(['Aikaleima']).sort_index()

    start_ts = _to_helsinki_timestamp(start)
    end_ts = _to_helsinki_timestamp(end) + pd.Timedelta(days=1)

    new_start_time = _to_helsinki_timestamp(check_previous_data(old_df, start))
    if new_start_time < end_ts:
        token = os.environ['ENTSO_TOKEN']
        client = _create_entsoe_client(token)
        country_code = 'FI'

        chunk_size = pd.Timedelta(days=60)
        chunk_start = new_start_time
        fetched_series: list[pd.Series] = []
        fetch_error: Exception | None = None

        while chunk_start < end_ts:
            chunk_end = min(chunk_start + chunk_size, end_ts)
            try:
                fetched_series.extend(
                    _query_prices_resilient(client, country_code, chunk_start, chunk_end)
                )
            except Exception as err:
                fetch_error = err
                break
            chunk_start = chunk_end

        if fetched_series:
            new_prices = pd.concat(fetched_series).sort_index()
            new_prices = new_prices[~new_prices.index.duplicated(keep='last')]
            new_prices = new_prices.tz_convert(HELSINKI_TZ).resample('h').mean()
            new_prices.name = 'FI'
            new_prices.index.name = 'Aikaleima'
            df = pd.concat([old_df, new_prices.to_frame()])
            df = df[~df.index.duplicated(keep='last')].sort_index()
            df['FI'].to_csv('./data/old_finnish_price_data.csv')
        else:
            df = old_df

        if fetch_error is not None:
            raise fetch_error
    else:
        df = old_df

    return df['FI'].loc[start_ts:end_ts].round(1)


@st.cache_data(show_spinner=False, max_entries=200)
def get_area_price_data(start, end, area, _daterange=None):
    token = os.environ['ENTSO_TOKEN']
    client = _create_entsoe_client(token)
    if _daterange is None:
        start_ts = _to_helsinki_timestamp(start)
        end_ts = _to_helsinki_timestamp(end)
    else:
        start_ts = _daterange[0]
        end_ts = _daterange[-1]
    df = client.query_day_ahead_prices(area, start=start_ts, end=end_ts)
    df.name = area
    return df
