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

import atexit
import logging
import multiprocessing.queues as mp_queue
import os
import shutil
import signal
import threading
import time
from functools import partial
from hashlib import sha256
from pathlib import Path
from queue import Empty, Queue
from typing import Callable, NoReturn, Optional

from ota_image_libs.v1.image_manifest.schema import ImageIdentifier, OTAReleaseKey

from ota_metadata.utils.cert_store import (
    CACertStoreInvalid,
    load_ca_cert_chains,
    load_ca_store,
)
from ota_metadata.utils.detect_ota_image_ver import (
    check_if_ota_image_v1,
    has_overlay_for,
)
from otaclient import errors as ota_errors
from otaclient._status_monitor import (
    OTAClientStatusCollector,
    OTAStatusChangeReport,
    SetOTAClientMetaReport,
    SetStandbyImageIdReport,
    StatusReport,
)
from otaclient._types import (
    AbortRequestV2,
    AbortState,
    ClientUpdateControlFlags,
    ClientUpdateRequestV2,
    FailureType,
    IPCRequest,
    IPCResEnum,
    IPCResponse,
    MultipleECUStatusFlags,
    OTAStatus,
    UpdateRequestV2,
)
from otaclient._utils import (
    SharedOTAClientMetricsReader,
    SharedOTAClientStatusWriter,
    get_traceback,
    wait_and_log,
)
from otaclient.boot_control import get_boot_controller
from otaclient.boot_control._image_version_file import IMAGE_ID_RE, running_image_id
from otaclient.boot_control.protocol import (
    OverlayBootControllerProtocol,
    PartitionLayoutBootControllerProtocol,
)
from otaclient.configs._cfg_consts import StorageDeviceType
from otaclient.configs.cfg import cfg, ecu_info, proxy_info
from otaclient.metrics import OTAImageFormat, OTAMetricsData
from otaclient.ota_core._common import create_downloader_pool
from otaclient.ota_core._overlay import OTAUpdaterForOverlay
from otaclient.ota_core._partition_image import OTAUpdaterForPartitionImage
from otaclient.ota_core._updater import (
    OTAUpdaterForLegacyOTAImage,
    OTAUpdaterForOTAImageV1,
)
from otaclient.ota_core._updater_base import OTAUpdateInterfaceArgs
from otaclient.overlay import OverlayStore
from otaclient_common import _env
from otaclient_common._shm import RWBusy
from otaclient_common.cmdhelper import (
    detect_storage_device_type,
    ensure_mount,
    ensure_umount,
    mount_tmpfs,
)

from ._abort_handler import (
    ABORT_SIGNAL,
    AbortHandler,
    _abort_signal_handler,
)
from ._client_updater import OTAClientUpdater
from ._common import handle_upper_proxy

logger = logging.getLogger(__name__)


OP_CHECK_INTERVAL = 1  # second
HOLD_REQ_HANDLING_ON_ACK_REQUEST = 16  # seconds
HOLD_REQ_HANDLING_ON_ACK_CLIENT_UPDATE_REQUEST = 4  # seconds
WAIT_FOR_OTAPROXY_ONLINE = 3 * 60  # 3mins
WAIT_BEFORE_DYNAMIC_CLIENT_EXIT = 6  # seconds
# NOTE(20261026): how long the ABORTED status loaded at startup is reported before
#                 it is replaced by INITIALIZED. The upper layer needs to observe
#                 ABORTED once to finish the abort, while a main ECU running
#                 otaclient < v3.14.0 cannot parse ABORTED at all and drops this ECU
#                 from its status API response for as long as ABORTED is reported.
#                 edge-core waits at most 300s for otaclient to come back after the
#                 abort (WebAutoAutowareAdapter edge-core domain/ota/ota_client.py,
#                 OtaClient.OTA_CLIENT_RPC_MAX_RETRY_DURATION), so the same duration
#                 covers every case it is still waiting.
ABORTED_STATUS_REPORT_DURATION = 5 * 60  # seconds


class OTAClient:
    """The adapter between OTAClient gRPC interface and the OTA implementation."""

    def __init__(
        self,
        *,
        ecu_status_flags: MultipleECUStatusFlags,
        proxy: Optional[str] = None,
        status_report_queue: Queue[StatusReport],
        client_update_control_flags: ClientUpdateControlFlags,
        shm_metrics_reader: SharedOTAClientMetricsReader,
    ) -> None:
        self.my_ecu_id = ecu_info.ecu_id
        self.proxy = proxy
        self.ecu_status_flags = ecu_status_flags

        self._status_report_queue = status_report_queue
        self._client_update_control_flags = client_update_control_flags

        self._shm_metrics_reader = shm_metrics_reader
        self._abort_handler = AbortHandler(ota_client=self)
        atexit.register(shm_metrics_reader.atexit)

        self._live_ota_status = OTAStatus.INITIALIZED
        # when the ABORTED status loaded at startup should be replaced by INITIALIZED
        self._aborted_status_report_deadline: Optional[float] = None
        self.started = False

        self._runtime_dir = _runtime_dir = Path(cfg.RUN_DIR)
        _runtime_dir.mkdir(exist_ok=True, parents=True, mode=0o700)
        self._update_session_dir = _update_session_dir = Path(cfg.RUNTIME_OTA_SESSION)

        # NOTE: for each otaclient instance lifecycle, only one tmpfs will be mounted.
        #       If otaclient terminates by signal, umounting will be handled by _on_shutdown.
        #       If otaclient exits on successful OTA, no need to umount it manually as we will reboot soon.
        ensure_umount(_update_session_dir, ignore_error=True)
        _update_session_dir.mkdir(exist_ok=True, parents=True)
        try:
            ensure_mount(
                "tmpfs",
                _update_session_dir,
                mount_func=partial(
                    mount_tmpfs, size_in_mb=cfg.SESSION_WD_TMPFS_SIZE_IN_MB
                ),
                raise_exception=True,
            )
        except Exception as e:
            logger.warning(f"failed to mount tmpfs for OTA runtime use: {e!r}")
            logger.warning("will directly use /run tmpfs for OTA runtime!")

        self._metrics = OTAMetricsData()
        self._metrics.ecu_id = self.my_ecu_id
        self._metrics.enable_local_ota_proxy_cache = (
            proxy_info.enable_local_ota_proxy_cache
        )

        try:
            _boot_controller_type = get_boot_controller(ecu_info.bootloader)
        except Exception as e:
            _ota_err = ota_errors.BootControlPlatformUnsupported(
                f"bootloader {ecu_info.bootloader.value}: {ota_errors.describe_exc(e)}",
                module=__name__,
            )
            self._on_failure(
                e,
                ota_status=OTAStatus.FAILURE,
                failure_type=_ota_err.failure_type,
                failure_reason=_ota_err.get_failure_reason(),
            )
            return

        try:
            self.boot_controller = _boot_controller_type()
        except Exception as e:
            _ota_err = (
                e
                if isinstance(e, ota_errors.OTAError)
                else ota_errors.BootControlStartupFailed(
                    ota_errors.describe_exc(e), module=__name__
                )
            )
            self._on_failure(
                e,
                ota_status=OTAStatus.FAILURE,
                failure_type=_ota_err.failure_type,
                failure_reason=_ota_err.get_failure_reason(),
            )
            return
        self._metrics.bootloader_type = self.boot_controller.bootloader_type

        cpu_count = os.cpu_count() or 4
        try:
            # Dynamically determine how much download threads we need based on the rootfs dev type.
            _storage_rank = StorageDeviceType(
                detect_storage_device_type(self.boot_controller.get_standby_slot_dev())
            )
            self._download_threads = _storage_rank.map_to_download_threads(cpu_count)
            logger.info(
                f"dynamically configure the download threads to {self._download_threads}(storage rank: {_storage_rank})"
            )
        except Exception as e:
            logger.exception(
                f"failed on dynamically determine the download_threads setting: {e!r}"
            )

            self._download_threads = StorageDeviceType.L3.map_to_download_threads(
                cpu_count
            )
            logger.warning(
                f"assume L3 rank, set download_threads to {self._download_threads}"
            )

        # load and report booted OTA status
        _boot_ctrl_loaded_ota_status = self.boot_controller.get_booted_ota_status()
        self._base_committed = _base_committed(_boot_ctrl_loaded_ota_status)
        self._live_ota_status = _boot_ctrl_loaded_ota_status
        if _boot_ctrl_loaded_ota_status == OTAStatus.ABORTED:
            self._aborted_status_report_deadline = (
                time.monotonic() + ABORTED_STATUS_REPORT_DURATION
            )
            logger.info(
                "previous OTA was aborted, report ABORTED for "
                f"{ABORTED_STATUS_REPORT_DURATION}s before reporting INITIALIZED"
            )
        # an overlay was mounted at boot by the boot-time unit: it is checked
        #   here, once the boot controller concluded the boot, and dropped (the slot
        #   reports its base again) if it does not hold
        if isinstance(self.boot_controller, OverlayBootControllerProtocol):
            _check_overlay_at_startup(
                self.boot_controller, base_committed=self._base_committed
            )
        self._reload_and_report_current_version()
        self._report_standby_image_id()
        # NOTE: restore the failure info of the previous failed OTA, as otaclient
        #       might be restarted or the ECU might be rebooted after the OTA failure.
        _failure_type, _failure_reason = FailureType.NO_FAILURE, ""
        try:
            if _booted_failure_info := self.boot_controller.get_booted_failure_info():
                _failure_type, _failure_reason = _booted_failure_info
                logger.info(
                    f"restore failure info from previous OTA: {_failure_reason}"
                )
        except Exception as e:
            logger.warning(f"failed to load failure info from previous OTA: {e!r}")
            _failure_type, _failure_reason = FailureType.NO_FAILURE, ""

        status_report_queue.put_nowait(
            StatusReport(
                payload=OTAStatusChangeReport(
                    new_ota_status=_boot_ctrl_loaded_ota_status,
                    failure_type=_failure_type,
                    failure_reason=_failure_reason,
                ),
            )
        )
        self._metrics.current_firmware_version = self.current_version

        self.ca_chains_store = None
        try:
            self.ca_chains_store = load_ca_cert_chains(cfg.CERT_DPATH)
        except CACertStoreInvalid as e:
            _err_msg = (
                f"failed to import ca_chains_store: {e!r}, "
                "OTA with legacy OTA image will NOT occur on no CA chains installed!!!"
            )
            logger.error(_err_msg)

        self.ca_store = None
        try:
            self.ca_store = load_ca_store(cfg.CERT_DPATH)
        except CACertStoreInvalid as e:
            _err_msg = (
                f"failed to import ca_store: {e!r}, "
                "OTA with OTA image v1 will NOT occur on no CA store installed!!!"
            )
            logger.error(_err_msg)

        self.started = True
        logger.info("otaclient started")

    def _on_failure(
        self,
        exc: Exception,
        *,
        ota_status: OTAStatus,
        failure_reason: str,
        failure_type: FailureType,
    ) -> None:
        try:
            _traceback = get_traceback(exc)

            logger.error(failure_reason)
            logger.error(f"last error traceback: \n{_traceback}")

            self._status_report_queue.put_nowait(
                StatusReport(
                    payload=OTAStatusChangeReport(
                        new_ota_status=ota_status,
                        failure_type=failure_type,
                        failure_reason=failure_reason,
                        failure_traceback=_traceback,
                    ),
                )
            )
            self._metrics.failure_type = failure_type
            self._metrics.failure_reason = failure_reason
            self._metrics.failed_status = ota_status
        finally:
            del exc  # prevent ref cycle

    def _exit_from_dynamic_client(self) -> None:
        """Exit from dynamic client."""
        if not _env.is_dynamic_client_running():
            # dynamic client is not running, no need to exit
            return

        time.sleep(WAIT_BEFORE_DYNAMIC_CLIENT_EXIT)
        logger.info("exit from dynamic client...")
        self._client_update_control_flags.request_shutdown_event.set()

    def _expire_aborted_status_report(self, now: float) -> None:
        """Replace the ABORTED status loaded at startup with INITIALIZED once
        ABORTED_STATUS_REPORT_DURATION has passed.

        NOTE: only called from the request dispatching loop, which is also the
            only place that starts an OTA, and which clears
            _aborted_status_report_deadline when it accepts an update or a client
            update, so the live status of a running OTA is never overwritten here.
        """
        _deadline = self._aborted_status_report_deadline
        if _deadline is None or now < _deadline:
            return

        self._aborted_status_report_deadline = None
        if self._live_ota_status != OTAStatus.ABORTED:
            return

        logger.info(
            f"ABORTED has been reported for {ABORTED_STATUS_REPORT_DURATION}s, "
            "report INITIALIZED from now on"
        )
        self._live_ota_status = OTAStatus.INITIALIZED
        self._status_report_queue.put_nowait(
            StatusReport(
                payload=OTAStatusChangeReport(
                    new_ota_status=OTAStatus.INITIALIZED,
                ),
            )
        )

    # API

    @property
    def live_ota_status(self) -> OTAStatus:
        return self._live_ota_status

    @property
    def is_busy(self) -> bool:
        return self._live_ota_status in [
            OTAStatus.UPDATING,
            OTAStatus.ROLLBACKING,
            OTAStatus.CLIENT_UPDATING,
            OTAStatus.ABORTING,
        ]

    def report_status(self, report: StatusReport) -> None:
        """Submit a status report to the status report queue."""
        self._status_report_queue.put_nowait(report)

    def _reload_and_report_current_version(self) -> None:
        """Load the current slot's version and version detail, and report them."""
        self.current_version = self.boot_controller.load_version()
        self.current_version_detail = self.boot_controller.load_version_detail()
        self._status_report_queue.put_nowait(
            StatusReport(
                payload=SetOTAClientMetaReport(
                    firmware_version=self.current_version,
                    version_detail=self.current_version_detail,
                ),
            )
        )

    def _report_standby_image_id(self) -> None:
        """Report the image the standby slot holds, as otaclient recorded it: on a
        partition-based layout, what a delta inside a vendor package (the platform's
        updater's own) is applied on; a `package_delta` is applied on the committed
        slot instead. Let through as the version file's image ID is (`IMAGE_ID_RE`):
        the record names what a request named, and it goes into the logs and the
        status API as it is."""
        try:
            _image_id = self.boot_controller.load_standby_image_id()
            if _image_id and not IMAGE_ID_RE.fullmatch(_image_id):
                logger.warning(
                    "the standby slot's image is recorded as no image ID: "
                    f"{_image_id!r:.80}"
                )
                _image_id = ""
        except Exception as e:  # never let it stop otaclient from starting
            logger.warning(f"failed to load the standby slot's image ID: {e!r}")
            return
        logger.info(f"the standby slot holds image {_image_id or '(unknown)'}")
        self._status_report_queue.put_nowait(
            StatusReport(payload=SetStandbyImageIdReport(standby_image_id=_image_id))
        )

    def _on_overlay_applied(self, request: UpdateRequestV2, *, session_id: str) -> None:
        """An overlay is in place: the update ends here at SUCCESS (and the ECU
        reboots after this when a changed slot's apply is `reboot`), and the slot now
        reports the overlay's release."""
        self._reload_and_report_current_version()
        self._metrics.current_firmware_version = self.current_version
        self._live_ota_status = OTAStatus.SUCCESS
        self._status_report_queue.put_nowait(
            StatusReport(
                payload=OTAStatusChangeReport(new_ota_status=OTAStatus.SUCCESS),
                session_id=session_id,
            )
        )
        logger.info(
            f"overlay of release {request.release_name or request.version} is in place"
        )

    def update(self, request: UpdateRequestV2) -> None:
        """
        NOTE that update API will not raise any exceptions. The failure information
            is available via status API.
        """
        request_id = request.request_id
        new_session_id = request.session_id
        logger.info(
            f"start new OTA update request:{request_id}, session: {new_session_id=}"
        )

        session_wd = self._update_session_dir / new_session_id

        # Configure abort handler before setting UPDATING status so that
        # session fields are populated before the abort handler would
        # accept any requests (it checks live_ota_status == UPDATING).
        self._abort_handler.set_session(session_id=new_session_id)

        # NOTE(20250916): set OTA update status before ensuring upper otaproxy
        #                 as local otaproxy needs OTA update status to start.
        self._live_ota_status = OTAStatus.UPDATING
        self._status_report_queue.put_nowait(
            StatusReport(
                payload=OTAStatusChangeReport(
                    new_ota_status=OTAStatus.UPDATING,
                ),
                session_id=new_session_id,
            )
        )

        self._metrics.request_id = request_id
        self._metrics.session_id = new_session_id
        url_base = request.url_base
        _overlay_in_place = False

        try:
            if self.proxy:
                handle_upper_proxy(self.proxy)

            download_pool = create_downloader_pool(
                request.cookies_json,
                self.proxy,
                download_threads=self._download_threads,
                hash_func=sha256,
                chunk_size=cfg.CHUNK_SIZE,
            )

            logger.info("[update] entering local update...")
            _common_args = OTAUpdateInterfaceArgs(
                version=request.version,
                raw_url_base=request.url_base,
                session_wd=session_wd,
                downloader_pool=download_pool,
                ecu_status_flags=self.ecu_status_flags,
                status_report_queue=self._status_report_queue,
                session_id=new_session_id,
                metrics=self._metrics,
                shm_metrics_reader=self._shm_metrics_reader,
                release_name=request.release_name,
                release_id=request.release_id,
                image_id=request.image_id,
            )

            _no_ca_err = f"no valid CA certificate under {cfg.CERT_DPATH}"
            _is_v1 = check_if_ota_image_v1(url_base, downloader_pool=download_pool)
            if _is_v1 is None:
                # Not a verdict on the image: the server was not reached (or kept
                #   failing), so the update is retried later, not refused as legacy.
                raise ota_errors.OTAMetaDownloadFailed(
                    "the OTA image server could not be reached", module=__name__
                )
            if _is_v1:
                logger.info(f"{url_base} hosts new OTA image version1")
                self._metrics.ota_image_format = OTAImageFormat.V1
                if not self.ca_store:
                    raise ota_errors.CACertNotInstalled(_no_ca_err, module=__name__)

                # NOTE(20251009): currently the update API still doesn't support specify
                #                 the image varient, provide a default value here.
                image_id = ImageIdentifier(
                    ecu_id=ecu_info.ecu_id,
                    release_key=OTAReleaseKey.dev,
                )
                logger.info(f"selecting image payload {image_id} from OTA image")

                _kind = has_overlay_for(
                    url_base, image_id, downloader_pool=download_pool
                )
                if _kind is None:
                    raise ota_errors.OTAMetaDownloadFailed(
                        "the image index could not be read", module=__name__
                    )
                if _kind:
                    # an overlay image: the payload is laid over the running base,
                    #   the standby slot is not touched and, unless a changed slot's
                    #   apply is `reboot`, nothing reboots
                    if not isinstance(
                        self.boot_controller, OverlayBootControllerProtocol
                    ):
                        # every boot controller provides it: not reached but by one
                        #   that does not keep the slot's records for an overlay
                        raise ota_errors.OverlayNotApplicable(
                            "the payload is an overlay, whose release this "
                            "ECU's boot controller cannot record",
                            module=__name__,
                        )
                    _updater = OTAUpdaterForOverlay(
                        ca_store=self.ca_store,
                        abort_handler=self._abort_handler,
                        boot_controller=self.boot_controller,
                        base_committed=self._base_committed,
                        image_identifier=image_id,
                        **_common_args,
                    )
                    _reboot = _updater.execute()
                    self._on_overlay_applied(request, session_id=new_session_id)
                    _overlay_in_place = True
                    if _reboot:
                        _updater.reboot_for_apply()
                elif isinstance(
                    self.boot_controller, PartitionLayoutBootControllerProtocol
                ):
                    # The slots of this layout are read-only dm-verity images, written
                    # as bytes and never rebuilt from files: the payload this device
                    # applies is the partition-based one, through the installer its
                    # boot control provides.
                    OTAUpdaterForPartitionImage(
                        ca_store=self.ca_store,
                        abort_handler=self._abort_handler,
                        boot_controller=self.boot_controller,
                        image_identifier=image_id,
                        installer=self.boot_controller.partition_installer,
                        staging_dir=self.boot_controller.payload_staging_dir,
                        **_common_args,
                    ).execute()
                else:
                    OTAUpdaterForOTAImageV1(
                        ca_store=self.ca_store,
                        abort_handler=self._abort_handler,
                        boot_controller=self.boot_controller,
                        image_identifier=image_id,
                        **_common_args,
                    ).execute()
            else:
                logger.info(f"{url_base} hosts legacy OTA image")
                self._metrics.ota_image_format = OTAImageFormat.LEGACY
                if not self.ca_chains_store:
                    raise ota_errors.CACertNotInstalled(_no_ca_err, module=__name__)
                if isinstance(
                    self.boot_controller, PartitionLayoutBootControllerProtocol
                ):
                    # A legacy image is applied file by file into a mounted standby
                    # slot, which this layout does not have: refused here, before
                    # any status record is written for an update that cannot run.
                    raise ota_errors.OTAImageInvalid(
                        "a legacy OTA image; this ECU takes the partition-based "
                        "payload of a v1 OTA image",
                        module=__name__,
                    )
                OTAUpdaterForLegacyOTAImage(
                    ca_chains_store=self.ca_chains_store,
                    abort_handler=self._abort_handler,
                    boot_controller=self.boot_controller,
                    **_common_args,
                ).execute()
        except ota_errors.OTAAbortSignal:
            self._live_ota_status = OTAStatus.ABORTED
            self._status_report_queue.put_nowait(
                StatusReport(
                    payload=OTAStatusChangeReport(
                        new_ota_status=OTAStatus.ABORTED,
                    ),
                    session_id=new_session_id,
                )
            )
            logger.info("OTA update aborted by abort handler")
        except Exception as e:
            # NOTE: any exception escaped from here will terminate the update thread
            #       with the OTA status stuck at UPDATING, so also capture the
            #       unexpected exceptions here.
            _ota_err = (
                e
                if isinstance(e, ota_errors.OTAError)
                else ota_errors.OTAErrorUnrecoverable(
                    ota_errors.describe_exc(e), module=__name__
                )
            )
            if self._abort_handler.state in (
                AbortState.ABORTING,
                AbortState.ABORTED,
            ):
                self._live_ota_status = OTAStatus.ABORTED
                self._status_report_queue.put_nowait(
                    StatusReport(
                        payload=OTAStatusChangeReport(
                            new_ota_status=OTAStatus.ABORTED,
                        ),
                        session_id=new_session_id,
                    )
                )
                logger.info(f"OTA update aborted (error during shutdown: {e!r})")
            else:
                self._live_ota_status = OTAStatus.FAILURE
                _failure_reason = _ota_err.get_failure_reason()
                self._on_failure(
                    e,
                    ota_status=OTAStatus.FAILURE,
                    failure_reason=_failure_reason,
                    failure_type=_ota_err.failure_type,
                )
                # NOTE: persist the failure, so that the failure is still reported
                #       after otaclient restarts or the ECU reboots.
                try:
                    self.boot_controller.store_failure_info(
                        failure_type=_ota_err.failure_type,
                        failure_reason=_failure_reason,
                    )
                except Exception as _persist_e:
                    logger.warning(f"failed to persist failure info: {_persist_e!r}")
        finally:
            shutil.rmtree(session_wd, ignore_errors=True)
            try:
                if self._shm_metrics_reader:
                    _shm_metrics = self._shm_metrics_reader.sync_msg()
                    self._metrics.shm_merge(_shm_metrics)
            except RWBusy as e:
                # only the local ota_proxy's cache writes these metrics, so there is
                # nothing to merge when it is disabled or has not written yet
                logger.info(f"no ota_proxy metrics to merge: {e!r}")
            except Exception as e:
                logger.warning(f"failed to merge metrics: {e!r}")
            self._metrics.publish()

            if _overlay_in_place and not _env.is_running_as_downloaded_dynamic_app():
                # an overlay in place ends the update at SUCCESS without a reboot: the
                #   app image goes on serving the status API and its otaproxy, which the
                #   sub ECUs may be downloading through
                logger.info("overlay in place: otaclient keeps running")
            else:
                if _overlay_in_place:
                    # the downloaded client steps back for the installed one: not
                    #   before the sub ECUs, which may use this ECU's otaproxy
                    self._wait_for_sub_ecus()
                self._exit_from_dynamic_client()

    def _wait_for_sub_ecus(self) -> None:
        if proxy_info.enable_local_ota_proxy:
            wait_and_log(
                check_flag=self.ecu_status_flags.any_child_ecu_in_update.is_set,
                check_for=False,
                message="permit exit flag",
                log_func=logger.info,
            )

    def client_update(self, request: ClientUpdateRequestV2) -> None:
        """
        NOTE that client update API will not raise any exceptions. The failure information
            is available via status API.
        """
        if _env.is_running_as_downloaded_dynamic_app():
            # Duplicates client update should not be allowed.
            # TODO(airkei) [2025-06-19]: should return the dedicated error code for "client update"
            logger.warning(
                "duplicated dynamic otaclient update is not allowed, ignored"
            )
            return

        request_id = request.request_id
        new_session_id = request.session_id
        logger.info(
            f"start new OTA client update request: {request_id}, session: {new_session_id=}"
        )

        # NOTE(20250916): set OTA update status before ensuring upper otaproxy
        #                 as local otaproxy needs OTA update status to start.
        self._live_ota_status = OTAStatus.CLIENT_UPDATING
        self._status_report_queue.put_nowait(
            StatusReport(
                payload=OTAStatusChangeReport(
                    new_ota_status=OTAStatus.CLIENT_UPDATING,
                ),
                session_id=new_session_id,
            )
        )

        if self.proxy:
            handle_upper_proxy(self.proxy)

        download_pool = create_downloader_pool(
            request.cookies_json,
            self.proxy,
            download_threads=self._download_threads,
            hash_func=sha256,
            chunk_size=cfg.CHUNK_SIZE,
        )
        session_wd = self._update_session_dir / new_session_id
        try:
            logger.info("[client update] entering local update...")
            if not self.ca_chains_store:
                raise ota_errors.CACertNotInstalled(
                    f"no valid CA certificate under {cfg.CERT_DPATH}",
                    module=__name__,
                )

            OTAClientUpdater(
                version=request.version,
                raw_url_base=request.url_base,
                session_wd=session_wd,
                standby_slot_dev=self.boot_controller.standby_slot_dev,
                ca_chains_store=self.ca_chains_store,
                ecu_status_flags=self.ecu_status_flags,
                status_report_queue=self._status_report_queue,
                downloader_pool=download_pool,
                session_id=new_session_id,
                client_update_control_flags=self._client_update_control_flags,
                metrics=self._metrics,
                shm_metrics_reader=self._shm_metrics_reader,
                release_name=request.release_name,
                release_id=request.release_id,
                image_id=request.image_id,
            ).execute()
        except ota_errors.OTAError as e:
            logger.warning(f"client update failed: {e!r}")
            # TODO(airkei) [2025-06-19]: should return the dedicated error code for "client update"
            # As temporary workaround, we set the status to SUCCESS here when current process is dynamic client.
            self._live_ota_status = OTAStatus.SUCCESS
            self._status_report_queue.put_nowait(
                StatusReport(
                    payload=OTAStatusChangeReport(
                        new_ota_status=OTAStatus.SUCCESS,
                    ),
                    session_id=new_session_id,
                )
            )
        except Exception as e:
            logger.error(
                f"Exception occurred while doing client update! Begin Shutdown process. Error: {e!r}"
            )
            self._client_update_control_flags.request_shutdown_event.set()
        finally:
            shutil.rmtree(session_wd, ignore_errors=True)

    def main(
        self,
        *,
        req_queue: mp_queue.Queue[IPCRequest],
        resp_queue: mp_queue.Queue[IPCResponse],
    ) -> NoReturn:
        """Main loop of ota_core process."""
        self._abort_handler.start()

        # NOTE(20261214): a request accepted holds off the next one for a while, as
        #                 its executor thread has not published its busy status yet.
        #                 Once that thread has ended, its final status alone tells
        #                 whether this ECU is busy, and the hold ends there. A main
        #                 ECU passes a request to its sub ECUs before taking it
        #                 itself, so without this a sub ECU refused the update that
        #                 follows a client update that failed at once (an image
        #                 without a client package).
        _allow_request_after = 0.0
        _executor: threading.Thread | None = None
        while True:
            self._expire_aborted_status_report(time.monotonic())
            try:
                request = req_queue.get(timeout=OP_CHECK_INTERVAL)
            except Empty:
                continue
            # read when the request has arrived, not before the wait for it
            _now = time.monotonic()
            if _executor is not None and not _executor.is_alive():
                _allow_request_after, _executor = 0.0, None

            if isinstance(request, AbortRequestV2):
                self._abort_handler.submit(request)
                _resp = self._abort_handler.get_response()
                if _resp is None:
                    _resp = IPCResponse(
                        res=IPCResEnum.REJECT_ABORT,
                        msg="abort handler did not respond in time",
                        session_id=request.session_id,
                    )
                resp_queue.put_nowait(_resp)
                continue

            if _now < _allow_request_after or self.is_busy:
                _held = max(_allow_request_after - _now, 0.0)
                _err_msg = (
                    f"otaclient is busy at {self._live_ota_status} or "
                    f"request too quickly (held for {_held:.1f}s more), "
                    f"reject {request}"
                )
                logger.warning(_err_msg)
                resp_queue.put_nowait(
                    IPCResponse(
                        res=IPCResEnum.REJECT_BUSY,
                        msg=_err_msg,
                        session_id=request.session_id,
                    )
                )

            elif isinstance(request, UpdateRequestV2):
                _executor = threading.Thread(
                    target=self.update,
                    args=[request],
                    daemon=True,
                    name="ota_update_executor",
                )
                _executor.start()

                resp_queue.put_nowait(
                    IPCResponse(
                        res=IPCResEnum.ACCEPT,
                        session_id=request.session_id,
                    )
                )
                _allow_request_after = _now + HOLD_REQ_HANDLING_ON_ACK_REQUEST
                # the OTA takes over the live status from here
                self._aborted_status_report_deadline = None

            elif isinstance(request, ClientUpdateRequestV2):
                _executor = threading.Thread(
                    target=self.client_update,
                    args=[request],
                    daemon=True,
                    name="ota_client_update_executor",
                )
                _executor.start()

                resp_queue.put_nowait(
                    IPCResponse(
                        res=IPCResEnum.ACCEPT,
                        session_id=request.session_id,
                    )
                )
                _allow_request_after = (
                    _now + HOLD_REQ_HANDLING_ON_ACK_CLIENT_UPDATE_REQUEST
                )
                # the client update takes over the live status from here
                self._aborted_status_report_deadline = None

            else:
                _err_msg = f"request is invalid: {request=}, {self._live_ota_status=}"
                logger.error(_err_msg)
                resp_queue.put_nowait(
                    IPCResponse(
                        res=IPCResEnum.REJECT_OTHER,
                        msg=_err_msg,
                        session_id=request.session_id,
                    )
                )


def ota_core_process(
    *,
    shm_writer_factory: Callable[[], SharedOTAClientStatusWriter],
    shm_metrics_reader_factory: Callable[[], SharedOTAClientMetricsReader],
    ecu_status_flags: MultipleECUStatusFlags,
    op_queue: mp_queue.Queue[IPCRequest],
    resp_queue: mp_queue.Queue[IPCResponse],
    max_traceback_size: int,  # in bytes
    client_update_control_flags: ClientUpdateControlFlags,
):
    from otaclient._logging import configure_logging
    from otaclient.configs.cfg import proxy_info

    configure_logging()

    # Register signal handler for abort-triggered process termination.
    # SIGUSR1 handler calls sys.exit(EXIT_CODE_OTA_ABORTED) which propagates
    # cleanly as SystemExit in the main thread; daemon threads die automatically.
    signal.signal(ABORT_SIGNAL, _abort_signal_handler)

    shm_writer = shm_writer_factory()
    shm_metrics_reader = shm_metrics_reader_factory()

    _local_status_report_queue = Queue()
    _status_monitor = OTAClientStatusCollector(
        msg_queue=_local_status_report_queue,
        shm_status=shm_writer,
        max_traceback_size=max_traceback_size,
    )
    _status_monitor.start()
    _status_monitor.start_log_thread()

    _ota_core = OTAClient(
        ecu_status_flags=ecu_status_flags,
        proxy=proxy_info.get_proxy_for_local_ota(),
        status_report_queue=_local_status_report_queue,
        client_update_control_flags=client_update_control_flags,
        shm_metrics_reader=shm_metrics_reader,
    )
    _ota_core.main(
        req_queue=op_queue,
        resp_queue=resp_queue,
    )


def _base_committed(booted_ota_status: OTAStatus) -> bool:
    """Whether the running base is committed, as the boot controller concluded this
    boot: booted at SUCCESS or INITIALIZED. At any other status (a trial boot the
    boot controller did not commit, say) the platform may still go back to the base
    an overlay in a store the slots share was applied on.

    The downloaded dynamic client's booted status is set to SUCCESS whatever it was:
    it never takes the base as committed, the installed otaclient decided at its
    start in this boot."""
    return (
        booted_ota_status in (OTAStatus.SUCCESS, OTAStatus.INITIALIZED)
        and not _env.is_running_as_downloaded_dynamic_app()
    )


def _check_overlay_at_startup(
    boot_controller: OverlayBootControllerProtocol,
    *,
    base_committed: bool,
) -> None:
    """Check the applied overlay, if any; a dropped one gives the slot its
    base's version records back. An overlay of another base is dropped only once
    the running base is committed (`_base_committed`); until then it is kept, and the
    base it was applied on lays it again when the platform falls back to it. Never
    raises: otaclient starts either way."""
    try:
        _store = OverlayStore()
        if not any(
            _d.exists()
            for _d in (_store.applied_dir, _store.previous_dir, _store.discard_dir)
        ):
            return
        _store.check_at_startup(
            running_image_id(),
            slot_records=boot_controller,
            base_committed=base_committed,
        )
    except Exception as e:
        logger.warning(f"failed to check the overlay: {e!r}")
