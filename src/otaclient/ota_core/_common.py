# Copyright 2022 TIER IV, INC. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import errno
import hashlib
import json
import logging
from concurrent.futures import Future
from http import HTTPStatus
from typing import Any

import requests.exceptions as requests_exc
from requests import Response

from otaclient import errors as ota_errors
from otaclient_common._logging import get_burst_suppressed_logger
from otaclient_common.common import ensure_otaproxy_start
from otaclient_common.downloader import DownloadCancelled, DownloaderPool

logger = logging.getLogger(__name__)
burst_suppressed_logger = get_burst_suppressed_logger(
    f"{__name__}.burst_suppressed_logger"
)
WAIT_FOR_OTAPROXY_ONLINE = 3 * 60  # 3mins


class OTAClientError(Exception): ...


def download_exception_handler(_fut: Future[Any]) -> bool:
    """Parse the exception raised by a downloading task.

    This handler will raise OTA Error on exceptions that cannot(should not) be
        handled by us. For handled exceptions, just let upper caller do the
        retry for us.

    Raises:
        UpdateRequestCookieInvalid on HTTP error 401 or 403,
        OTAImageNotFound(a sub-class of OTAImageInvalid) on HTTP error 404,
        StandbySlotInsufficientSpace on disk space not enough,
        OTAAbortSignal when the downloads were cancelled (an abort is ending the core).

    Returns:
        True on succeeded downloading, False on handled exceptions.
    """
    if not (exc := _fut.exception()):
        return True

    try:
        # a cancelled download is not retried: the pool would otherwise re-submit it
        #   until the interpreter shuts down, and stopping the iteration over its
        #   futures here shuts the pool down now
        if isinstance(exc, DownloadCancelled):
            raise ota_errors.OTAAbortSignal(
                f"downloads are cancelled: {exc!r}", module=__name__
            )

        # exceptions that cannot be handled by us
        if isinstance(exc, requests_exc.HTTPError):
            _response = exc.response
            # NOTE(20241129): if somehow HTTPError doesn't contain response,
            #       don't do anything but let upper retry.
            # NOTE: bool(Response) is False when status_code != 200.
            if not isinstance(_response, Response):
                return False

            http_errcode = _response.status_code
            # NOTE: only the path of the URL is reported, a query may carry credentials.
            _url = (_response.url or "").partition("?")[0]
            _err_msg = f"HTTP {http_errcode}" + (f" for {_url}" if _url else "")
            if http_errcode in [HTTPStatus.FORBIDDEN, HTTPStatus.UNAUTHORIZED]:
                burst_suppressed_logger.error(
                    f"download failed with critical HTTP error: {exc!r}", exc_info=exc
                )
                raise ota_errors.UpdateRequestCookieInvalid(_err_msg, module=__name__)

            if http_errcode == HTTPStatus.NOT_FOUND:
                burst_suppressed_logger.error(
                    f"download failed with 404 on some file(s): {exc!r}", exc_info=exc
                )
                raise ota_errors.OTAImageNotFound(_err_msg, module=__name__)

        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            burst_suppressed_logger.error(
                f"download failed due to space insufficient: {exc!r}", exc_info=exc
            )
            raise ota_errors.StandbySlotInsufficientSpace(
                f"no space left while downloading to {exc.filename}"
                if exc.filename
                else "no space left while downloading",
                module=__name__,
            )

        # handled exceptions, let the upper caller do the retry
        return False
    finally:
        del exc, _fut  # drop ref to exc instance


def is_caused_by_enospc(exc: BaseException, *, max_depth: int = 8) -> bool:
    """Check whether <exc> is caused by ENOSPC, by walking through the exception chain."""
    _exc: BaseException | None = exc
    for _ in range(max_depth):
        if _exc is None:
            return False
        if isinstance(_exc, OSError) and _exc.errno == errno.ENOSPC:
            return True
        _exc = _exc.__cause__ or _exc.__context__
    return False


def handle_upper_proxy(_upper_proxy: str) -> None:
    """Ensure the upper proxy is online before starting the local OTA update."""
    logger.info(
        f"use {_upper_proxy} for local OTA update, "
        f"wait for otaproxy@{_upper_proxy} online..."
    )

    try:
        ensure_otaproxy_start(
            _upper_proxy,
            probing_timeout=WAIT_FOR_OTAPROXY_ONLINE,
        )
    except ConnectionError as e:
        _err_msg = f"no response from {_upper_proxy} within {WAIT_FOR_OTAPROXY_ONLINE}s"
        logger.error(_err_msg)
        raise ota_errors.UpperOTAProxyUnreachable(_err_msg, module=__name__) from e


def prepare_cookies(cookies_json: str) -> dict[str, str]:
    # NOTE: cookies carry the credentials for accessing the OTA image,
    #       never include the cookies_json in the logs or error messages.
    try:
        cookies = json.loads(cookies_json)
    except ValueError as e:
        _err_msg = "the cookies are not valid JSON"
        logger.error(_err_msg)
        raise ota_errors.InvalidUpdateRequest(_err_msg, module=__name__) from e

    if not isinstance(cookies, dict):
        _err_msg = f"the cookies must be a JSON object, not {type(cookies).__name__}"
        logger.error(_err_msg)
        raise ota_errors.InvalidUpdateRequest(_err_msg, module=__name__)
    return cookies


def create_downloader_pool(
    raw_cookies_json: str,
    proxy_url: str | None = None,
    *,
    download_threads: int,
    chunk_size: int,
    hash_func=hashlib.sha256,
) -> DownloaderPool:
    cookies = prepare_cookies(raw_cookies_json)
    return DownloaderPool(
        instance_num=download_threads,
        hash_func=hash_func,
        chunk_size=chunk_size,
        cookies=cookies,
        # NOTE(20221013): check requests document for how to set proxy,
        #                 we only support using http proxy here.
        proxies={"http": proxy_url} if proxy_url else None,
    )
