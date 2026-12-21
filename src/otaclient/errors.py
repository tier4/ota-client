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
"""OTA error code definition"""

from __future__ import annotations

import contextlib
import re
import shlex
import subprocess
from enum import Enum, unique
from typing import ClassVar, Generator

from otaclient._types import FailureType
from otaclient._utils import get_traceback
from otaclient_common._typing import StrEnum

MAX_FAILURE_REASON_LEN = 300
"""Max length of the whole failure_reason.

The failure_reason is what the operator reads (FMS console, status API), so it is
    kept short: the description and the action of an error are fixed and short,
    and a cause that does not fit is shortened in its middle.

NOTE: the whole otaclient status(including failure_reason and failure_traceback)
      is pickled into a fixed-size shared memory.
"""

MAX_FIXED_REASON_LEN = 130
"""Max length of what an error class itself puts into the failure_reason(the
error code, its description and its action, with the separators): the rest of
<MAX_FAILURE_REASON_LEN> is left for the cause of the failure."""

_ELLIPSIS = " ... "

# the exceptions of these packages are raised with a message written to be read
_OWN_PACKAGES = ("otaclient", "otaclient_common", "ota_metadata", "ota_proxy")


def _one_line(text: str) -> str:
    return " ".join(text.split())


def shorten_middle(text: str, limit: int) -> str:
    """Shorten <text> to at most <limit> chars by dropping its middle.

    The head tells what was being done and the tail tells why it failed, so both
        ends are kept.
    """
    if len(text) <= limit:
        return text
    _keep = max(limit - len(_ELLIPSIS), 0)
    _head = (_keep + 1) // 2
    _tail = _keep - _head
    return f"{text[:_head]}{_ELLIPSIS}{text[len(text) - _tail :]}"[:limit]


_MAX_WRAPPED_DEPTH = 8
_AT_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+>")
_URL_QUERY = re.compile(r"(\w+://[^\s?'\")]+)\?[^\s'\")]*")


def _wrapped_exc(exc: BaseException) -> BaseException:
    """The failure that <exc> only wraps, or <exc> itself.

    requests and urllib3 nest what went wrong (as `reason` or as one of the args)
        into errors that repeat it with the pool, the retries and the URL around
        it: the innermost one says it shortest.
    """
    for _ in range(_MAX_WRAPPED_DEPTH):
        _inner = getattr(exc, "reason", None)
        if not isinstance(_inner, BaseException):
            _inner = next(
                (_a for _a in exc.args if isinstance(_a, BaseException)), None
            )
        if _inner is None:
            break
        exc = _inner
    return exc


def _message_of(exc: BaseException) -> str:
    # an object passed along with the message (urllib3 passes the connection) would
    #   put its memory address into the message
    _args = [_a for _a in exc.args if not _AT_ADDRESS.search(repr(_a))]
    _msg = str(exc) if len(_args) == len(exc.args) else ": ".join(map(str, _args))
    # NOTE: a query of an URL says nothing of the failure, and may carry credentials.
    return _one_line(_URL_QUERY.sub(r"\1", _msg))


def describe_exc(exc: BaseException) -> str:
    """Describe <exc> in one line, as the cause of a failure.

    Use this instead of `repr(exc)` for a failure_reason: no quoting and no nested
        class names, only what the exception says.

    - OTAError: `E<code>: <description>[: <cause>]`.
    - a failed command: the command line, its exit code and the last line it
        wrote to stderr.
    - the exceptions of otaclient's own packages: the message.
    - any other exception: `<class name>: <message>`, the message being the one of
        the failure it wraps if it only wraps another one.
    """
    if isinstance(exc, OTAError):
        _desc = f"{exc.failure_errcode_str}: {exc.failure_description}"
        return f"{_desc}: {_detail}" if (_detail := exc.failure_detail) else _desc

    if isinstance(exc, subprocess.CalledProcessError):
        _cmd = exc.cmd
        if isinstance(_cmd, bytes):
            _cmd = _cmd.decode(errors="replace")
        elif not isinstance(_cmd, str):
            _cmd = shlex.join(str(_arg) for _arg in _cmd)
        _stderr = exc.stderr or b""
        if isinstance(_stderr, bytes):
            _stderr = _stderr.decode(errors="replace")
        _last_line = next(
            (_l.strip() for _l in reversed(_stderr.splitlines()) if _l.strip()), ""
        )
        _desc = f"`{_cmd}` exited with {exc.returncode}"
        return f"{_desc}: {_one_line(_last_line)}" if _last_line else _desc

    if type(exc).__module__.partition(".")[0] in _OWN_PACKAGES:
        return _one_line(str(exc)) or type(exc).__name__

    _name, _msg = type(exc).__name__, _message_of(_wrapped_exc(exc))
    return f"{_name}: {_msg}" if _msg else _name


class FailureCategory(StrEnum):
    """Who is responsible for resolving the failure, implied by the error code range.

    USER(4xx): caused by the OTA request or the OTA image(invalid request/cookies/image,
        image not matching the ECU, request at wrong timing, etc.).
        The requester side can resolve it by fixing the request or the OTA image.
    SYSTEM(5xx): caused by the ECU, otaclient itself or the environment(network,
        boot control, storage, etc.). Requires investigation on the ECU side.
    """

    USER = "USER"
    SYSTEM = "SYSTEM"


@unique
class OTAErrorCode(int, Enum):
    """OTA error codes, follow the HTTP status code convention.

    4xx: USER side failure, 5xx: SYSTEM side failure.
    The well-known HTTP status code is used when the meaning matches,
        for example, 401(unauthorized), 404(not found), 409(conflict),
        507(insufficient storage).

    NOTE: the error code is exposed via status API, and is used by the upper layer.
          Once released, an error code number MUST NOT be re-assigned to another
          meaning. When an error code is deprecated/moved, mark it as RESERVED_<num>.
    NOTE: codes below 400(1xx/2xx/3xx) are the legacy error codes used by
          previous otaclient versions, they MUST NOT be used anymore.
    NOTE: failure_type(recoverable or not) is NOT implied by the code range,
          it is reported separately via the status API.
    """

    E_UNSPECIFIC = 0

    #
    # ------ 4xx: USER side errors ------
    #
    E_INVALID_OTAUPDATE_REQUEST = 400  # bad request
    E_UPDATE_REQUEST_COOKIE_INVALID = 401  # unauthorized
    E_OTA_IMAGE_NOT_FOUND = 404  # not found
    E_OTA_BUSY = 409  # conflict
    E_INVALID_STATUS_FOR_OTAROLLBACK = 412  # precondition failed
    E_OTA_IMAGE_INVALID = 422  # unprocessable content
    # OTA image verification and compatibility
    E_METADATAJWT_CERT_VERIFICATION_FAILED = 460
    E_METADATAJWT_INVALID = 461
    E_BOOTCONTROL_BSP_VERSION_COMPATIBILITY_FAILED = 462
    E_OVERLAY_NOT_APPLICABLE = 463
    E_OTA_IMAGE_NO_PAYLOAD_FOR_ECU = 464
    E_DELTA_NOT_APPLICABLE = 465
    # client update
    E_CLIENT_UPDATE_SAME_VERSIONS = 470
    # aborted by the requester(client closed request)
    E_OTA_ABORTED = 499

    #
    # ------ 5xx: SYSTEM side errors ------
    #
    E_OTA_ERR_UNRECOVERABLE = 500  # internal error
    E_BOOTCONTROL_PLATFORM_UNSUPPORTED = 501  # not implemented
    E_NETWORK = 502  # bad gateway
    E_OTA_ERR_RECOVERABLE = 503  # service unavailable
    E_DOWNLOAD_STALLED = 504  # gateway timeout
    E_STANDBY_SLOT_INSUFFICIENT_SPACE = 507  # insufficient storage
    # network and downloading
    E_OTAMETA_DOWNLOAD_FAILED = 520
    E_OTA_RESOURCE_DOWNLOAD_FAILED = 521
    E_OTACLIENT_PACKAGE_DOWNLOAD_FAILED = 522
    E_UPPER_OTAPROXY_UNREACHABLE = 523
    # otaclient runtime
    E_OTACLIENT_STARTUP_FAILED = 530
    E_OTAPROXY_FAILED_TO_START = 531
    E_CA_CERT_NOT_INSTALLED = 532
    E_CLIENT_UPDATE_FAILED = 533
    # OTA update flow(otaclient side)
    E_PREUPDATE_FAILED = 540
    E_UPDATEDELTA_GENERATION_FAILED = 541
    E_APPLY_OTAUPDATE_FAILED = 542
    E_POSTUPDATE_FAILED = 543
    E_OVERLAY_APPLY_FAILED = 544
    E_OVERLAY_RESTORE_FAILED = 545
    E_PARTITION_INSTALL_FAILED = 546
    # boot control
    E_BOOTCONTROL_STARTUP_ERR = 550
    E_BOOTCONTROL_PREUPDATE_FAILED = 551
    E_BOOTCONTROL_STANDBY_SLOT_PREPARE_FAILED = 552
    E_BOOTCONTROL_SLOT_MOUNT_FAILED = 553
    E_BOOTCONTROL_POSTUPDATE_FAILED = 554
    E_BOOTCONTROL_BOOT_CONFIG_UPDATE_FAILED = 555
    E_BOOTCONTROL_FIRMWARE_UPDATE_FAILED = 556
    E_BOOTCONTROL_SWITCH_BOOT_FAILED = 557
    E_BOOTCONTROL_PREROLLBACK_FAILED = 558
    E_BOOTCONTROL_POSTROLLBACK_FAILED = 559
    E_BOOTCONTROL_SWITCH_BOOT_REVERTED = 560

    @property
    def category(self) -> FailureCategory:
        if 400 <= self.value < 500:
            return FailureCategory.USER
        return FailureCategory.SYSTEM

    def to_errcode_str(self) -> str:
        return f"{self.value:0>3}"


class OTAError(Exception):
    """Errors that happen during otaclient code executing.

    This exception class should be the base module level exception for each module.
    It should always be captured by the OTAError at otaclient.py.

    Each error tells the operator three things via the failure_reason:
        failure_description: what happened(and what state the ECU is left in when
            it matters), fixed for the error.
        cause: why it happened, the message passed in when raising the error.
        failure_action: what to do about it, fixed for the error.
    Keep all of them short: see <MAX_FIXED_REASON_LEN> and <MAX_FAILURE_REASON_LEN>.
    """

    ERROR_PREFIX: ClassVar[str] = "E"

    failure_type: FailureType = FailureType.RECOVERABLE
    failure_errcode: OTAErrorCode = OTAErrorCode.E_UNSPECIFIC
    failure_description: str = "OTA failed"
    failure_action: str = ""

    def __init__(self, *args: object, module: str) -> None:
        self.module = module
        super().__init__(*args)

    @property
    def failure_category(self) -> FailureCategory:
        return self.failure_errcode.category

    @property
    def failure_errcode_str(self) -> str:
        return f"{self.ERROR_PREFIX}{self.failure_errcode.to_errcode_str()}"

    get_failure_traceback = get_traceback

    @property
    def failure_detail(self) -> str:
        """The cause of this failure: the message passed in when raising this
        error, in one line and without the punctuation at its end."""
        if not self.args:
            return ""
        _detail = str(self.args[0]) if len(self.args) == 1 else str(self.args)
        return _one_line(_detail).rstrip(" .;,:")

    def get_failure_reason(self) -> str:
        """Return failure_reason str, at most <MAX_FAILURE_REASON_LEN> chars.

        Format: `E<code>: <description>[; cause: <cause>][; action: <action>]`

        The description and the action are always kept as they are, a cause that
            does not fit is shortened in its middle.
        """
        _reason = f"{self.failure_errcode_str}: {self.failure_description}"
        _action = f"; action: {self.failure_action}" if self.failure_action else ""
        if _detail := self.failure_detail:
            _cause = "; cause: "
            _budget = MAX_FAILURE_REASON_LEN - len(_reason) - len(_cause) - len(_action)
            if _budget > len(_ELLIPSIS):
                _reason = f"{_reason}{_cause}{shorten_middle(_detail, _budget)}"
        return f"{_reason}{_action}"

    def get_error_report(self, title: str = "") -> str:
        """The detailed failure report for debug use."""
        return (
            f"\n{title}\n"
            f"@module: {self.module}"
            "\n------ failure_reason ------\n"
            f"{self.get_failure_reason()}"
            "\n------ end of failure_reason ------\n"
            "\n------ exception informaton ------\n"
            f"{self!r}"
            "\n------ end of exception informaton ------\n"
            "\n------ exception traceback ------\n"
            f"{self.get_failure_traceback()}"
            "\n------ end of exception traceback ------\n"
        )


_ACTION_RETRY_AFTER_FIX = "fix what the cause names, then retry"
_ACTION_CHECK_NETWORK = "check the ECU's network connection, then retry"
_ACTION_CONTACT_SUPPORT = "contact technical support with the otaclient log"

#
# ------ Network related error ------
#


class NetworkError(OTAError):
    """Generic network error"""

    failure_type = FailureType.RECOVERABLE
    failure_errcode = OTAErrorCode.E_NETWORK
    failure_description = "network error during OTA"
    failure_action = _ACTION_CHECK_NETWORK


class OTAMetaDownloadFailed(NetworkError):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTAMETA_DOWNLOAD_FAILED
    failure_description: str = "failed to download the OTA image metadata"
    failure_action: str = "check the network and the OTA image URL, then retry"


class OTAClientPackageDownloadFailed(NetworkError):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTACLIENT_PACKAGE_DOWNLOAD_FAILED
    failure_description: str = "failed to download the otaclient package"


class OTAResourceDownloadFailed(NetworkError):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_RESOURCE_DOWNLOAD_FAILED
    failure_description: str = "OTA image download was interrupted"


class DownloadStalled(NetworkError):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_DOWNLOAD_STALLED
    failure_description: str = "download stalled"
    failure_action: str = (
        "check the network to the OTA image server or the upper otaproxy, then retry"
    )


class UpperOTAProxyUnreachable(NetworkError):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_UPPER_OTAPROXY_UNREACHABLE
    failure_description: str = "upper otaproxy is not reachable"
    failure_action: str = (
        "check the main ECU's otaproxy and the in-vehicle network, then retry"
    )


#
# ------ recoverable error ------
#


class OTAErrorRecoverable(OTAError):
    failure_type = FailureType.RECOVERABLE
    failure_errcode = OTAErrorCode.E_OTA_ERR_RECOVERABLE
    failure_description = "OTA failed"
    failure_action = "restart otaclient or reboot the ECU, then retry"


class OTABusy(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_BUSY
    failure_description: str = "another OTA is in progress, this request is ignored"
    failure_action: str = "wait for it to finish, then retry"


class InvalidStatusForOTARollback(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_INVALID_STATUS_FOR_OTAROLLBACK
    failure_description: str = "rollback rejected, the last OTA did not succeed"
    failure_action: str = "change the version with an OTA update instead"


class OTAImageInvalid(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_IMAGE_INVALID
    failure_description: str = "OTA image is broken or cannot be used on this ECU"
    failure_action: str = "check or rebuild the OTA image, then retry"


class OTAImageNotFound(OTAImageInvalid):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_IMAGE_NOT_FOUND
    failure_description: str = "OTA image file not found (HTTP 404)"
    failure_action: str = "check the OTA image URL and that the image is fully uploaded"


class OTAImageNoPayloadForECU(OTAImageInvalid):
    """The OTA image is valid but lists no payload for this ECU: no payload of
    any kind for its ECU ID with its OTA release key."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_IMAGE_NO_PAYLOAD_FOR_ECU
    failure_description: str = "OTA image has no payload for this ECU"
    failure_action: str = "use an image built for this ECU's ID and OTA release key"


class DeltaNotApplicable(OTAImageInvalid):
    """The OTA image ships a delta (of a partition, a data image or the vendor
    package) that this ECU is not seen to hold the source of: the bytes the delta
    names are not what the ECU holds, or the ECU cannot tell. Refused before any of
    the payload's blobs is downloaded, so nothing is changed and the same update as
    a full image can follow: a full image does not depend on what the ECU holds."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_DELTA_NOT_APPLICABLE
    failure_description: str = "delta does not fit this ECU, nothing is changed"
    failure_action: str = "use the full image or a delta from the running image"


class UpdateRequestCookieInvalid(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_UPDATE_REQUEST_COOKIE_INVALID
    failure_description: str = "OTA image server refused the cookies (HTTP 401/403)"
    failure_action: str = "request the update again to get new cookies"


class ClientUpdateSameVersions(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_CLIENT_UPDATE_SAME_VERSIONS
    failure_description: str = (
        "otaclient is already at this version, client update skipped"
    )
    failure_action: str = ""  # nothing to do


class ClientUpdateFailed(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_CLIENT_UPDATE_FAILED
    failure_description: str = "otaclient self-update failed"
    failure_action: str = f"retry, or {_ACTION_CONTACT_SUPPORT}"


class OTAAbortSignal(OTAErrorRecoverable):
    """Control-flow signal for abort stack unwinding.

    Raised by AbortHandler zone transition methods (enter_critical_zone,
    exit_critical_zone, enter_final_phase) when abort is in progress.
    Caught by execute() to avoid calling on_operation_failure().
    """

    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTA_ABORTED
    failure_description: str = "OTA aborted by request"
    failure_action: str = ""  # nothing to do


class BootControlBSPVersionCompatibilityFailed(OTAErrorRecoverable):
    failure_errcode: OTAErrorCode = (
        OTAErrorCode.E_BOOTCONTROL_BSP_VERSION_COMPATIBILITY_FAILED
    )
    failure_description: str = (
        "OTA image's BSP version does not match this ECU's firmware"
    )
    failure_action: str = "use an image built for this ECU's BSP version"


class OverlayNotApplicable(OTAErrorRecoverable):
    """An overlay the image this ECU runs has no room for (an `apply` of the
    image it names is missing there or is in what otaclient or the platform uses for
    itself, a slot's path is a file there or cannot be made there, a slot is over
    what otaclient or the platform uses for itself, or something else is mounted at
    a slot), or one this ECU cannot keep now (the store is not root's alone, the
    slots share it and the image has no ID to tell its base by, it holds the overlay
    of a base the ECU may still fall back to, the boot-time unit is not enabled, or an
    update staged in this boot may have armed the standby slot): the image is fine,
    it does not fit this ECU as it runs. Nothing is changed."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_OVERLAY_NOT_APPLICABLE
    failure_description: str = "overlay does not fit this ECU, nothing is changed"
    failure_action: str = _ACTION_RETRY_AFTER_FIX


class OverlayApplyFailed(OTAErrorRecoverable):
    """An overlay could not be put in place, and the ECU was left with what it
    had before the update: the overlay (or none) and the release it reports."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_OVERLAY_APPLY_FAILED
    failure_description: str = "overlay failed, the ECU keeps its previous state"
    failure_action: str = _ACTION_RETRY_AFTER_FIX


#
# ------ unrecoverable error ------
#


class OTAErrorUnrecoverable(OTAError):
    failure_type = FailureType.UNRECOVERABLE
    failure_errcode = OTAErrorCode.E_OTA_ERR_UNRECOVERABLE
    failure_description = "unexpected OTA error"
    failure_action = _ACTION_CONTACT_SUPPORT


class BootControlPlatformUnsupported(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_PLATFORM_UNSUPPORTED
    failure_description: str = "otaclient does not support this ECU's bootloader"
    failure_action: str = "check `bootloader` in ecu_info.yaml of this ECU"


class BootControlStartupFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_STARTUP_ERR
    failure_description: str = "boot control failed to start, OTA is not available"


class BootControlPreUpdateFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_PREUPDATE_FAILED
    failure_description: str = "boot control failed to prepare for the update"


class BootControlPostUpdateFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_POSTUPDATE_FAILED
    failure_description: str = "boot control failed to finish the update"


class BootControlPreRollbackFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_PREROLLBACK_FAILED
    failure_description: str = "boot control failed to prepare for the rollback"


class BootControlPostRollbackFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_POSTROLLBACK_FAILED
    failure_description: str = "boot control failed to finish the rollback"


class StandbySlotInsufficientSpace(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_STANDBY_SLOT_INSUFFICIENT_SPACE
    failure_description: str = "not enough disk space for the update"
    failure_action: str = (
        "free up space on the ECU or use a smaller OTA image, then retry"
    )


class InvalidUpdateRequest(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_INVALID_OTAUPDATE_REQUEST
    failure_description: str = "OTA update request is invalid"
    failure_action: str = "fix the update request, then retry"


class MetadataJWTInvalid(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_METADATAJWT_INVALID
    failure_description: str = "OTA image metadata(metadata.jwt) is invalid"
    failure_action: str = "rebuild the OTA image, then retry"


class MetadataJWTVerficationFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_METADATAJWT_CERT_VERIFICATION_FAILED
    failure_description: str = "OTA image signature is not trusted by this ECU"
    failure_action: str = "use an image signed by a valid certificate of this ECU's CA"


class CACertNotInstalled(MetadataJWTVerficationFailed):
    """No CA cert is installed on this ECU, OTA image cannot be verified."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_CA_CERT_NOT_INSTALLED
    failure_description: str = "no CA certificate on this ECU to verify the OTA image"
    failure_action: str = "install the OTA CA certificates on this ECU"


class OTAProxyFailedToStart(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTAPROXY_FAILED_TO_START
    failure_description: str = (
        "otaproxy failed to start, the sub ECUs cannot be updated"
    )


class UpdateDeltaGenerationFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_UPDATEDELTA_GENERATION_FAILED
    failure_description: str = "failed to calculate the update delta"


class ApplyOTAUpdateFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_APPLY_OTAUPDATE_FAILED
    failure_description: str = "failed to apply the update to the standby slot"


class PartitionInstallFailed(ApplyOTAUpdateFailed):
    """The installer of a partition-based layout (the DPI) refused the payload or
    failed the write itself, with its reason, before any reboot: its failure
    handling has run (it arms the trial boot last, after everything that can fail;
    on DriveOS it aborts and releases DRIVE Update's deployment), the ECU runs the
    slot it ran before the update, and the next update writes the standby slot
    again: recoverable. An installer that could not be run, overran its time or was
    killed left what it was doing unknown: E542, as before."""

    failure_type = FailureType.RECOVERABLE
    failure_errcode: OTAErrorCode = OTAErrorCode.E_PARTITION_INSTALL_FAILED
    failure_description: str = "update not installed, the ECU keeps its current slot"
    failure_action: str = _ACTION_RETRY_AFTER_FIX


class OTAClientStartupFailed(OTAErrorUnrecoverable):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_OTACLIENT_STARTUP_FAILED
    failure_description: str = "otaclient failed to start"


class PreUpdateFailed(OTAErrorUnrecoverable):
    """otaclient side pre-update failure, boot control failures are not included."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_PREUPDATE_FAILED
    failure_description: str = "failed to prepare the standby slot for the update"


class PostUpdateFailed(OTAErrorUnrecoverable):
    """otaclient side post-update failure, boot control failures are not included."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_POSTUPDATE_FAILED
    failure_description: str = "failed to finish the update on the standby slot"


class OverlayRestoreFailed(OTAErrorUnrecoverable):
    """An overlay could not be put in place, and what the ECU had before the
    update could not be put back either: its slots or its records may be neither."""

    failure_errcode: OTAErrorCode = OTAErrorCode.E_OVERLAY_RESTORE_FAILED
    failure_description: str = "overlay failed and the previous state was not restored"


#
# ------ sub-categories of boot control pre_update/post_update failure ------
#
# NOTE: these errors are the sub-classes of BootControlPreUpdateFailed and
#       BootControlPostUpdateFailed, so the existing exception handlings still apply.


class BootControlStandbySlotPrepareFailed(BootControlPreUpdateFailed):
    failure_errcode: OTAErrorCode = (
        OTAErrorCode.E_BOOTCONTROL_STANDBY_SLOT_PREPARE_FAILED
    )
    failure_description: str = "failed to format the standby slot"


class BootControlSlotMountFailed(BootControlPreUpdateFailed):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_SLOT_MOUNT_FAILED
    failure_description: str = "failed to mount the active or the standby slot"


class BootControlBootConfigUpdateFailed(BootControlPostUpdateFailed):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_BOOT_CONFIG_UPDATE_FAILED
    failure_description: str = "failed to update the boot config of the standby slot"


class BootControlFirmwareUpdateFailed(BootControlPostUpdateFailed):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_FIRMWARE_UPDATE_FAILED
    failure_description: str = "failed to update the firmware"


class BootControlSwitchBootFailed(BootControlPostUpdateFailed):
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_SWITCH_BOOT_FAILED
    failure_description: str = "failed to switch boot to the updated slot"


class BootControlSwitchBootReverted(BootControlSwitchBootFailed):
    """The staged slot was not committed, the ECU is back on the slot it ran before
    the update (the trial boot did not take, or was never reached), and the
    installer's resume said so itself: recoverable, the next update writes the
    standby slot again. A resume that could not be run or overran its time, or an
    ECU still on the staged slot, is E557, as before."""

    failure_type = FailureType.RECOVERABLE
    failure_errcode: OTAErrorCode = OTAErrorCode.E_BOOTCONTROL_SWITCH_BOOT_REVERTED
    failure_description: str = (
        "update not committed, the ECU is back on its previous slot"
    )
    failure_action: str = _ACTION_RETRY_AFTER_FIX


#
# ------ helpers ------
#


@contextlib.contextmanager
def raise_as_ota_error(
    error_cls: type[OTAError], doing: str = "", *, module: str
) -> Generator[None]:
    """Convert any non-OTAError exception raised within this context into <error_cls>.

    OTAError(including OTAAbortSignal) raised within this context is re-raised as is,
        so the more specific error code from the inner code path will be kept.

    Args:
        doing: what was being done when the exception was raised, like
            "updating extlinux.conf". Leave it empty when the description of
            <error_cls> already tells it.
    """
    try:
        yield
    except OTAError:
        raise
    except Exception as e:
        _cause = describe_exc(e)
        raise error_cls(f"{doing}: {_cause}" if doing else _cause, module=module) from e
