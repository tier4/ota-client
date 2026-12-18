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
"""Tests for OTA error code definitions."""

from __future__ import annotations

import pickle
import subprocess
from typing import Iterator

import pytest
from requests import exceptions as requests_exc
from urllib3.connection import HTTPConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

from otaclient import errors as ota_errors
from otaclient._types import (
    OTAClientStatus,
    OTAStatus,
    UpdateMeta,
    UpdateProgress,
    UpdateTiming,
    VersionDetail,
)
from otaclient.errors import FailureCategory, OTAError, OTAErrorCode
from otaclient.main import MAX_TRACEBACK_SIZE, STATUS_SHM_SIZE
from otaclient_common._shm import MPSharedMemoryWriter


def _iter_all_ota_errors(_cls: type[OTAError] = OTAError) -> Iterator[type[OTAError]]:
    for _sub in _cls.__subclasses__():
        yield _sub
        yield from _iter_all_ota_errors(_sub)


ALL_OTA_ERRORS = sorted(set(_iter_all_ota_errors()), key=lambda c: c.__name__)


class TestErrorCodeDefinition:
    def test_each_error_has_its_own_errcode(self):
        _errcode_mapping: dict[OTAErrorCode, type[OTAError]] = {}
        for _err_cls in ALL_OTA_ERRORS:
            _errcode = _err_cls.failure_errcode
            assert _errcode not in _errcode_mapping, (
                f"{_err_cls} and {_errcode_mapping[_errcode]} share {_errcode}"
            )
            _errcode_mapping[_errcode] = _err_cls

    @pytest.mark.parametrize("err_cls", ALL_OTA_ERRORS, ids=lambda c: c.__name__)
    def test_errcode_in_http_like_range(self, err_cls: type[OTAError]):
        """All errors use 4xx(USER) or 5xx(SYSTEM), legacy 1xx/2xx/3xx MUST NOT be used."""
        assert 400 <= err_cls.failure_errcode.value < 600

    @pytest.mark.parametrize(
        "errcode, expected",
        [
            (OTAErrorCode.E_INVALID_OTAUPDATE_REQUEST, FailureCategory.USER),
            (OTAErrorCode.E_OTA_ABORTED, FailureCategory.USER),
            (OTAErrorCode.E_OTA_ERR_UNRECOVERABLE, FailureCategory.SYSTEM),
            (OTAErrorCode.E_BOOTCONTROL_POSTROLLBACK_FAILED, FailureCategory.SYSTEM),
            (OTAErrorCode.E_UNSPECIFIC, FailureCategory.SYSTEM),
        ],
    )
    def test_category_by_errcode_range(
        self, errcode: OTAErrorCode, expected: FailureCategory
    ):
        assert errcode.category == expected

    def test_user_side_errors(self):
        """Lock the USER side errors, any change to this list is an API change."""
        _user_errors = {
            _err_cls.__name__
            for _err_cls in ALL_OTA_ERRORS
            if _err_cls.failure_errcode.category == FailureCategory.USER
        }
        assert _user_errors == {
            "InvalidUpdateRequest",
            "UpdateRequestCookieInvalid",
            "OTAImageNotFound",
            "OTABusy",
            "InvalidStatusForOTARollback",
            "OTAImageInvalid",
            "OTAImageNoPayloadForECU",
            "DeltaNotApplicable",
            "MetadataJWTVerficationFailed",
            "MetadataJWTInvalid",
            "BootControlBSPVersionCompatibilityFailed",
            "OverlayNotApplicable",
            "ClientUpdateSameVersions",
            "OTAAbortSignal",
        }

    def test_failure_category_of_instance(self):
        assert (
            ota_errors.OTAImageNotFound(module=__name__).failure_category
            == FailureCategory.USER
        )
        # NOTE: sub-class of a USER side error can still be a SYSTEM side error
        assert (
            ota_errors.CACertNotInstalled(module=__name__).failure_category
            == FailureCategory.SYSTEM
        )


class TestFailureReason:
    """failure_reason is what the operator reads: what happened, why, what to do."""

    def test_without_detail(self):
        _err = ota_errors.ApplyOTAUpdateFailed(module=__name__)
        assert _err.get_failure_reason() == (
            "E542: failed to apply the update to the standby slot; "
            "action: contact technical support with the otaclient log"
        )

    def test_with_detail(self):
        _err = ota_errors.DownloadStalled("no progress for 300s", module=__name__)
        assert _err.get_failure_reason() == (
            "E504: download stalled; cause: no progress for 300s; "
            "action: check the network to the OTA image server or the upper "
            "otaproxy, then retry"
        )

    def test_without_action(self):
        """An error the operator has nothing to do about names no action."""
        _err = ota_errors.ClientUpdateSameVersions(module=__name__)
        assert _err.get_failure_reason() == (
            "E470: otaclient is already at this version, client update skipped"
        )

    def test_detail_is_one_line(self):
        _err = ota_errors.NetworkError("line 1\n  line 2\tend", module=__name__)
        assert _err.failure_detail == "line 1 line 2 end"

    def test_detail_ends_without_punctuation(self):
        """The cause is followed by `; action: ...`, a sentence's end is dropped."""
        _err = ota_errors.NetworkError("can't read superblock.\n", module=__name__)
        assert _err.failure_detail == "can't read superblock"

    @pytest.mark.parametrize("err_cls", ALL_OTA_ERRORS, ids=lambda c: c.__name__)
    def test_a_long_detail_is_cut_in_its_middle(self, err_cls: type[OTAError]):
        """The reason never exceeds its limit, and what is cut is the middle of the
        cause: the description, the head and the tail of the cause(the root cause
        is usually at its end) and the action are all kept."""
        _err = err_cls(f"head {'x' * 10_000} tail", module=__name__)
        _reason = _err.get_failure_reason()

        assert len(_reason) == ota_errors.MAX_FAILURE_REASON_LEN
        assert _reason.startswith(
            f"{_err.failure_errcode_str}: {_err.failure_description}; cause: head xxx"
        )
        assert " ... " in _reason
        _tail = "xxx tail"
        if _err.failure_action:
            _tail = f"{_tail}; action: {_err.failure_action}"
        assert _reason.endswith(_tail)

    def test_the_reported_failure_is_read_to_its_end(self):
        """The failure this format was made for: an installer's refusal for lack of
        room, which used to be cut off before it said what was lacking."""
        _dpi_reason = (
            "staging pa-ad1-20261209051000-86d6d1a8a and unpacking its dupkg takes "
            "38906920960 bytes, but /opt/data/ota/dupkg has 39933657088 free and "
            "1073741824 must stay free; refusing"
        )
        _reason = ota_errors.PartitionInstallFailed(
            _dpi_reason, module=__name__
        ).get_failure_reason()

        assert _reason == (
            "E546: update not installed, the ECU keeps its current slot; "
            f"cause: {_dpi_reason}; "
            "action: fix what the cause names, then retry"
        )
        assert len(_reason) <= ota_errors.MAX_FAILURE_REASON_LEN

    @pytest.mark.parametrize("err_cls", ALL_OTA_ERRORS, ids=lambda c: c.__name__)
    def test_what_an_error_says_by_itself_is_short(self, err_cls: type[OTAError]):
        """The code, the description and the action leave most of the reason to
        the cause. A new error has to say what happened in a few words too."""
        assert err_cls.failure_description
        assert not err_cls.failure_description.endswith(".")
        _fixed = len(err_cls("x", module=__name__).get_failure_reason()) - len("x")
        assert _fixed <= ota_errors.MAX_FIXED_REASON_LEN

    def test_status_with_max_failure_info_fits_in_shm(self):
        """The whole status is pickled into a fixed size shm, ensure that the
        failure_reason with detail message doesn't make the status exceed the shm size."""
        _longest_desc_err = max(
            ALL_OTA_ERRORS,
            key=lambda c: len(c.failure_description) + len(c.failure_action),
        )
        _err = _longest_desc_err("x" * 10_000, module=__name__)
        _status = OTAClientStatus(
            firmware_version="v" * 64,
            version_detail=VersionDetail(
                release_name="r" * 64, release_id="i" * 64, image_id="m" * 64
            ),
            ota_status=OTAStatus.FAILURE,
            update_meta=UpdateMeta(),
            update_progress=UpdateProgress(),
            update_timing=UpdateTiming(),
            failure_type=_err.failure_type,
            failure_reason=_err.get_failure_reason(),
            failure_traceback="t" * MAX_TRACEBACK_SIZE,
        )
        assert (
            len(pickle.dumps(_status))
            <= STATUS_SHM_SIZE - MPSharedMemoryWriter.MIN_ENCAP_MSG_LEN
        )


class TestShortenMiddle:
    def test_short_text_is_kept(self):
        assert ota_errors.shorten_middle("as it is", 8) == "as it is"

    @pytest.mark.parametrize("limit", [6, 7, 20, 21, 99])
    def test_both_ends_are_kept(self, limit: int):
        _text = "".join(chr(ord("a") + i % 26) for i in range(100))
        _short = ota_errors.shorten_middle(_text, limit)

        assert len(_short) == limit
        _head, _, _tail = _short.partition(" ... ")
        assert _text.startswith(_head) and _text.endswith(_tail)
        assert len(_head) - len(_tail) in (0, 1)


class _OwnError(Exception):
    """An exception of otaclient's own packages: its message is written to be read."""

    __module__ = "otaclient.boot_control._somewhere"


class TestDescribeExc:
    @pytest.mark.parametrize(
        "exc, expected",
        [
            (ValueError("bad value"), "ValueError: bad value"),
            (KeyError("slot"), "KeyError: 'slot'"),
            (AssertionError(), "AssertionError"),
            (
                OSError(28, "No space left on device", "/a/file"),
                "OSError: [Errno 28] No space left on device: '/a/file'",
            ),
            (RuntimeError("line 1\n  line 2"), "RuntimeError: line 1 line 2"),
            (_OwnError("the standby slot is missing"), "the standby slot is missing"),
            (_OwnError(), "_OwnError"),
        ],
    )
    def test_says_what_the_exception_says(self, exc: Exception, expected: str):
        assert ota_errors.describe_exc(exc) == expected

    @pytest.mark.parametrize(
        "exc, expected",
        [
            (
                subprocess.CalledProcessError(
                    32,
                    ["mount", "-o", "rw", "/dev/sda3", "/mnt/standby slot"],
                    stderr=b"mount: warning\nmount: /dev/sda3: can't read superblock.\n",
                ),
                "`mount -o rw /dev/sda3 '/mnt/standby slot'` exited with 32: "
                "mount: /dev/sda3: can't read superblock.",
            ),
            (
                subprocess.CalledProcessError(1, "grub-reboot 2", stderr="oops\n"),
                "`grub-reboot 2` exited with 1: oops",
            ),
            (
                subprocess.CalledProcessError(1, ["findmnt", "/"]),
                "`findmnt /` exited with 1",
            ),
        ],
    )
    def test_a_failed_command_names_its_last_stderr_line(
        self, exc: Exception, expected: str
    ):
        assert ota_errors.describe_exc(exc) == expected

    def test_a_network_error_says_the_failure_it_wraps(self):
        """requests wraps urllib3's errors, which repeat the failure with the pool,
        the retries and the URL around it."""
        _conn = HTTPConnection("ota.example", 80)
        _pool = HTTPConnectionPool("ota.example", 80)
        _refused = requests_exc.ConnectionError(
            MaxRetryError(
                _pool,
                "/images/x2/index.jwt?Signature=abc",
                NewConnectionError(
                    _conn,
                    "Failed to establish a new connection: [Errno 111] Connection refused",
                ),
            )
        )
        assert "Max retries exceeded with url" in str(_refused)
        assert ota_errors.describe_exc(_refused) == (
            "ConnectionError: HTTPConnection(host='ota.example', port=80): "
            "Failed to establish a new connection: [Errno 111] Connection refused"
        )

        # the connection is passed along with the message: no memory address of it
        _timeout = requests_exc.ConnectTimeout(
            MaxRetryError(
                _pool,
                "/images/x2/index.jwt",
                ConnectTimeoutError(
                    _conn, "Connection to ota.example timed out. (connect timeout=10)"
                ),
            )
        )
        assert " at 0x" in str(_timeout)
        assert ota_errors.describe_exc(_timeout) == (
            "ConnectTimeout: Connection to ota.example timed out. (connect timeout=10)"
        )

    def test_the_query_of_an_url_is_left_out(self):
        _exc = requests_exc.HTTPError(
            "503 Server Error: Service Unavailable for url: "
            "https://ota.example/data/7f/aa?Signature=abc&Key-Pair-Id=K1"
        )
        assert ota_errors.describe_exc(_exc) == (
            "HTTPError: 503 Server Error: Service Unavailable for url: "
            "https://ota.example/data/7f/aa"
        )

    def test_an_ota_error_keeps_its_code(self):
        _err = ota_errors.OTAImageNotFound("HTTP 404 for http://x/y", module=__name__)
        assert ota_errors.describe_exc(_err) == (
            "E404: OTA image file not found (HTTP 404): HTTP 404 for http://x/y"
        )
        assert ota_errors.describe_exc(ota_errors.OTABusy(module=__name__)) == (
            "E409: another OTA is in progress, this request is ignored"
        )


class TestRaiseAsOTAError:
    def test_convert_non_ota_error(self):
        _cause = OSError("mount failed")
        with pytest.raises(ota_errors.BootControlSlotMountFailed) as exc_info:
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlSlotMountFailed, module=__name__
            ):
                raise _cause

        _err = exc_info.value
        assert _err.__cause__ is _cause
        assert _err.module == __name__
        # the description of the error tells what failed, the cause tells why
        assert _err.failure_detail == "OSError: mount failed"

    def test_convert_with_what_was_being_done(self):
        with pytest.raises(ota_errors.BootControlBootConfigUpdateFailed) as exc_info:
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlBootConfigUpdateFailed,
                "updating extlinux.conf",
                module=__name__,
            ):
                raise ValueError("no LABEL primary")
        assert exc_info.value.failure_detail == (
            "updating extlinux.conf: ValueError: no LABEL primary"
        )

    def test_ota_error_passthrough(self):
        _inner = ota_errors.StandbySlotInsufficientSpace("ENOSPC", module=__name__)
        with pytest.raises(ota_errors.StandbySlotInsufficientSpace) as exc_info:
            with ota_errors.raise_as_ota_error(
                ota_errors.PostUpdateFailed, module=__name__
            ):
                raise _inner
        assert exc_info.value is _inner

    def test_no_exception(self):
        with ota_errors.raise_as_ota_error(
            ota_errors.PostUpdateFailed, module=__name__
        ):
            pass
