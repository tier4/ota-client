# Copyright 2026 TIER IV, INC. All rights reserved.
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
"""Boot control for a layout whose slots are written as partition images.

Three things make this different from the other boot controllers, and all three come
from the same place -- the rootfs is a read-only dm-verity image, so nothing on the
standby slot can be edited:

- **Nothing is mounted.** The standby slot is written as bytes by the DPI, so there
  is no mount point, no fstab to rewrite and no boot files to copy into it.
- **The status files live outside the slots**, because a slot has no writable space
  at all: on the shared boot partition (grub) or on the partition the platform
  installer mounts for persistent state (L4T, DriveOS). One directory per slot keeps
  the per-slot meaning that `OTAStatusFilesControl` expects.
- **The boot switch is armed by the DPI during the write**, not here. The boot files
  carry the verity root hash of the rootfs image they were built with, so the pair
  is written together or not at all; arming afterwards from otaclient would be a
  second place that decides what may boot. The reboot into it is the DPI's too:
  which reboot boots the armed slot is the platform's to know.

What is left for this controller is the part otaclient owns: the OTA status state
machine, and turning "we booted into the slot we staged" into a committed update --
which it asks the DPI to decide, because the commit is gated on the health check.
It is the `PartitionLayoutBootControllerProtocol` the partition-image updater runs
on: the DPI is its installer, and the staging directory is on the persistent storage
of the device side the DPI reports.

It is also the `OverlayBootControllerProtocol` an overlay is laid over the
running slot with, as on every layout: the overlay itself lives on /opt/data, outside
both slots; this controller keeps the current slot's version records, and reboots the
same slot through the DPI when an overlay asks for a reboot.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, NoReturn

from otaclient import errors as ota_errors
from otaclient._types import FailureType, OTAStatus, VersionDetail
from otaclient.configs import BootloaderType
from otaclient.configs.cfg import cfg
from otaclient_common import cmdhelper
from otaclient_common._io import (
    ensure_private_dir,
    remove_file,
    write_str_to_file_atomic,
)

from ._dpi import DPIError, DPIProtocol, DPIVerdict, dpi_from_ecu_info
from ._image_version_file import resolve_active_slot_version_detail, slot_image_id
from ._ota_status_control import OTAStatusFilesControl
from ._platform_paths import OTA_STATUS_DNAME, STAGING_DPATH, STATE_DPATHS

if TYPE_CHECKING:
    from ._ota_config_files import OTAConfigFiles

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Platform:
    """Where otaclient keeps its own things on one device side of the contract."""

    bootloader: BootloaderType
    state_dir: str
    """Where status files that must survive the reboot go: the grub layout has a
    shared boot partition and uses it; a Jetson has no such thing -- its boot chain
    is in flash and both rootfs slots are overwritten -- so the state goes on the
    optdata partition the platform installer mounts outside both slots. DriveOS has
    none either: an update replaces the whole inactive boot chain, /boot with the
    root filesystem it is in; so optdata again, the vendor's opt-data partition at
    /opt/data, which belongs to neither chain."""
    staging_dir: str
    """Where a payload is staged until the DPI has consumed it. optdata on every
    side: outside the slots, gigabytes of room (15 GiB on the Jetson layout, where
    the DPI's own download and data image directories are too; on DriveOS the DPI
    stages the vendor package from it on optdata and owns its own copy), mounted at
    /opt/data by the platform, root-owned and not world-writable -- a payload must
    not be staged where another user can place the directory first, nor on the
    scratch, which is remade on every update."""


PLATFORMS = {
    "grub": _Platform(
        bootloader=BootloaderType.GRUB_VERITY,
        state_dir=STATE_DPATHS["grub"],
        staging_dir=STAGING_DPATH,
    ),
    "l4t": _Platform(
        bootloader=BootloaderType.JETSON_DPI,
        state_dir=STATE_DPATHS["l4t"],
        staging_dir=STAGING_DPATH,
    ),
    "driveos": _Platform(
        bootloader=BootloaderType.DRIVEOS_DPI,
        state_dir=STATE_DPATHS["driveos"],
        staging_dir=STAGING_DPATH,
    ),
}
"""The device sides the DPI may report. Getting the state directory wrong writes
the standby slot's status into the slot that is about to be overwritten, so an
unknown platform is refused rather than defaulted."""

BOOT_ID_FPATH = "/proc/sys/kernel/random/boot_id"
STAGED_IN_BOOT_FNAME = "staged-in-boot"
"""Written beside the status directories when an update starts, holding the boot id
of the boot it started in. The DPI's `resume` concludes "the reboot after a staging"
and consumes its record either way; it must not be asked by an otaclient that merely
restarted before that reboot, while the staged slot is still armed."""


def _current_boot_id() -> str:
    return Path(BOOT_ID_FPATH).read_text().strip()


class PartitionImageBootController:
    """Boot control for the partition-based layout, driving the DPI.

    Implements `BootControllerProtocol`, `PartitionLayoutBootControllerProtocol` and
    `OverlayBootControllerProtocol`.
    The slot facts come from the DPI rather than from probing here: on grub and L4T
    a slot is a PARTLABEL behind a device-mapper target, on DriveOS a boot chain the
    guest has no device of, and getting that wrong means writing the wrong slot,
    which is unrecoverable.
    """

    def __init__(
        self,
        *,
        dpi: DPIProtocol | None = None,
        state_dir: str | Path | None = None,
        staging_dir: str | Path | None = None,
    ) -> None:
        try:
            self._dpi = dpi if dpi is not None else dpi_from_ecu_info()
            self._layout = self._dpi.layout()
            logger.info(
                f"partition-image boot control: active={self._layout.active_slot} "
                f"({self._layout.active_dev}), standby={self._layout.standby_slot} "
                f"({self._layout.standby_dev}), platform={self._layout.platform}"
            )
            _platform = PLATFORMS.get(self._layout.platform)
            if _platform is None:
                raise DPIError(
                    f"the DPI reports platform {self._layout.platform!r}, and there "
                    "is no place on it where status about the standby slot is known "
                    "to survive a reboot"
                )
            self._bootloader_type = _platform.bootloader
            self._staging_dir = Path(
                staging_dir if staging_dir is not None else _platform.staging_dir
            )
            self._status_root = (
                Path(state_dir if state_dir is not None else _platform.state_dir)
                / OTA_STATUS_DNAME
            )
            self._check_that_the_state_is_ours()

            self._switch_concluded = False
            self._not_committed: str | None = None
            # a boot after the staging that is no switching boot: the ECU is on the
            #   slot it ran the update from
            self._back_on_the_slot_it_ran = False
            # the DPI's resume ended by itself with why it did not commit, rather than
            #   not running or overrunning its time
            self._not_committed_by_the_dpi = False
            self._ota_status_control = OTAStatusFilesControl(
                active_slot=self._layout.active_slot,
                standby_slot=self._layout.standby_slot,
                current_ota_status_dir=self._status_root / self._layout.active_slot,
                standby_ota_status_dir=self._status_root / self._layout.standby_slot,
                finalize_switching_boot=self._finalize_switching_boot,
            )
            if self._switch_concluded:
                self._forget_the_staging_boot()
            elif self._a_reboot_followed_the_staging():
                self._back_on_the_slot_it_ran = True
                self._conclude_a_boot_that_did_not_switch()
                self._forget_the_staging_boot()
            self._record_why_the_trial_was_not_committed()
        except ota_errors.OTAError:
            raise
        except Exception as e:
            _layout = getattr(self, "_layout", None)
            _err_msg = (
                f"{ota_errors.describe_exc(e)} (platform "
                f"{_layout.platform if _layout else 'unknown'}, state under "
                f"{getattr(self, '_status_root', 'an undecided directory')})"
            )
            logger.error(f"partition-image boot control failed to start: {_err_msg}")
            raise ota_errors.BootControlStartupFailed(_err_msg, module=__name__) from e

    # ------ where the state is kept ------ #

    def _check_that_the_state_is_ours(self) -> None:
        """Before anything is made, read or written there.

        otaclient writes its status records as root, and stages and prunes payloads
        as root. A directory on the way to either that another user owns or can
        write, or a symlink placed there, would let that user point those writes and
        removals at any file on the system. Both are on storage the platform mounts
        (optdata at /opt/data, and the boot partition on grub), and who owns it is
        the platform's to set; it is checked here, not assumed: from the mount point
        down, every directory has to be root's, not a symlink, and not writable by
        group or others, or otaclient does not start.

        This slot's status directory is made here, with an explicit mode. The
        standby's is checked if it is there, and made the same way when an update
        is staged. The staging directory is checked as far as it exists; the updater
        checks it again and makes the rest before it stages anything.
        """
        ensure_private_dir(self._status_root / self._layout.active_slot, mode=0o755)
        ensure_private_dir(self._status_root / self._layout.standby_slot, create=False)
        ensure_private_dir(self._staging_dir, create=False)

    # ------ the boot an update was staged in ------ #

    @property
    def _staged_in_boot_fpath(self) -> Path:
        return self._status_root / STAGED_IN_BOOT_FNAME

    def _remember_the_staging_boot(self) -> None:
        """Before the DPI is asked to stage anything: which boot it happens in. The
        standby's status directory, written next, is made here, checked as this
        slot's was at the start."""
        ensure_private_dir(self._status_root / self._layout.standby_slot, mode=0o755)
        write_str_to_file_atomic(self._staged_in_boot_fpath, _current_boot_id())

    def _forget_the_staging_boot(self) -> None:
        remove_file(self._staged_in_boot_fpath)

    def _a_reboot_followed_the_staging(self) -> bool:
        """Did otaclient stage an update in an earlier boot than this one?

        True means the DPI has something to conclude (or to report as not taken).
        False means either nothing was staged by otaclient, or it was staged in
        this very boot and the reboot has not happened yet: the slot is armed, the
        DPI's record is live, and asking `resume` now would consume both.
        """
        try:
            _staged_in = self._staged_in_boot_fpath.read_text().strip()
        except FileNotFoundError:
            return False
        try:
            return _staged_in != _current_boot_id()
        except Exception as e:  # pragma: no cover
            logger.warning(f"cannot read this boot's id, assuming a reboot: {e!r}")
            return True

    def _conclude_a_boot_that_did_not_switch(self) -> None:
        """Let the DPI close a staged update this boot is not the trial boot of.

        A trial boot that did not come up healthy is rebooted back to the committed
        slot by the platform; from the status files that is not a switching boot, so
        the DPI is asked once (it is idempotent) to close its record.
        """
        self._resume()

    # ------ what the DPI decides ------ #

    def _resume(self) -> bool:
        """Let the DPI conclude whatever it staged before this boot: commit if the
        health check passed, else close the record with the reason."""
        try:
            _version = self._dpi.resume()
        except DPIError as e:
            logger.error(f"the staged update was not committed: {e!r}")
            self._not_committed = str(e)
            self._not_committed_by_the_dpi = isinstance(e, DPIVerdict)
            return False
        logger.info(f"the DPI concluded: now running {_version}")
        return True

    def _record_why_the_trial_was_not_committed(self) -> None:
        """A trial boot the DPI did not commit leaves this boot at FAILURE; its reason
        is persisted so that it is reported, not only a bare FAILURE.

        Stored once the status file is settled: the failure info is bound to the
        status file written with it, and the status control rewrites that file
        while it concludes the boot. A reason otaclient already recorded for this
        FAILURE (an update that failed before its reboot) is kept.

        Back on the slot the update ran from, with the DPI's own verdict that the
        staged slot was not committed, the ECU is where it was before the update
        and takes the next one: recoverable (E560). On the staged slot itself,
        which the DPI did not commit, the platform has yet to take the ECU back;
        and a resume that could not be run or overran its time left what it was
        doing unknown: both as before (E557).
        """
        if self._not_committed is None or (
            self._ota_status_control.booted_ota_status
            not in (OTAStatus.FAILURE, OTAStatus.ROLLBACK_FAILURE)
        ):
            return
        if self._ota_status_control.load_booted_failure_info() is not None:
            return
        _err_cls = (
            ota_errors.BootControlSwitchBootReverted
            if self._back_on_the_slot_it_ran and self._not_committed_by_the_dpi
            else ota_errors.BootControlSwitchBootFailed
        )
        _err = _err_cls(
            f"the trial boot was not committed: {self._not_committed}",
            module=__name__,
        )
        try:
            self._ota_status_control.store_failure_info(
                failure_type=_err.failure_type,
                failure_reason=_err.get_failure_reason(),
            )
        except Exception as e:  # never let bookkeeping stop otaclient from starting
            logger.warning(f"failed to record why the trial boot failed: {e!r}")

    def _finalize_switching_boot(self) -> bool:
        """Being on the slot we staged is necessary and not sufficient: the DPI
        commits only once the health check has passed, and `resume` waits for that
        verdict. False is a failed switch; the reboot back is the platform's own
        backstop."""
        self._switch_concluded = True
        return self._resume()

    # ------ PartitionLayoutBootControllerProtocol ------ #

    @property
    def partition_installer(self) -> DPIProtocol:
        """The DPI writes the payload: it is the installer of this layout."""
        return self._dpi

    @property
    def payload_staging_dir(self) -> Path:
        return self._staging_dir

    # ------ properties ------ #

    @property
    def bootloader_type(self) -> BootloaderType:
        return self._bootloader_type

    @property
    def standby_slot_dev(self) -> Path:
        return Path(self._layout.standby_dev)

    def get_standby_slot_dev(self) -> str:
        return self._layout.standby_dev

    def get_standby_slot_path(self) -> Path:
        """Not available on this layout, and not silently either.

        A caller asking for it is a caller about to write files into the standby
        slot, which here holds an image that is verified against a root hash. An
        empty path or a stale mount point would let that write land somewhere else.
        """
        raise NotImplementedError(
            "the standby slot of a partition-based layout is not mounted: it is "
            "written as an image, so there is no path to write files into"
        )

    # ------ versions and status ------ #

    def load_version(self) -> str:
        """What is running: the version otaclient recorded, else the one the image
        itself carries (a device installed by the factory installer or updated by
        another client has no record)."""
        _recorded = self._ota_status_control.load_active_slot_version()
        if _recorded and _recorded != cfg.DEFAULT_VERSION_STR:
            return _recorded
        _from_image = self.load_active_slot_image_version()
        if _from_image:
            logger.info(
                f"no version recorded for {self._layout.active_slot}; the running "
                f"image says {_from_image}"
            )
            return _from_image
        return _recorded

    def load_version_detail(self) -> VersionDetail | None:
        """The image ID from the running image's version file, the release from the
        slot's record."""
        return resolve_active_slot_version_detail(self._ota_status_control)

    def load_standby_slot_version(self) -> str:
        return self._ota_status_control.load_standby_slot_version()

    def load_standby_image_id(self) -> str:
        """The image ID of what the standby slot holds; "" when it is not known.

        As on a file-based layout, the update that switched to this slot recorded the
        image of the slot it ran from (`slot_image_id`: the image's own ID, not the
        release of an overlay applied over it), which is the standby now, as the
        update left it. Without that record (an otaclient older than it switched to
        this slot, or an update started from this slot since: a trial boot of the
        slot it wrote that was not committed, say), the standby slot's own record of
        the write that made it (`_image_id_the_standby_was_written_with`).
        """
        if _recorded := self._ota_status_control.load_recorded_standby_image_id():
            return _recorded
        return self._image_id_the_standby_was_written_with()

    def _image_id_the_standby_was_written_with(self) -> str:
        """The image ID the standby slot's version detail names, the image the request
        that wrote it named: "" when there is none, when its write did not finish
        (pre_update records the standby's version as not defined before the DPI
        writes the slot, and only post_update, after the write, records a version
        again), and when the detail is not of the write that recorded the version (an
        older otaclient left the detail of the image a write replaced, when the
        request named no release)."""
        _detail = self._ota_status_control.load_standby_slot_version_detail()
        if _detail is None or not _detail.image_id:
            return ""
        _standby = self._layout.standby_slot
        if (
            self._ota_status_control.load_standby_slot_version()
            == cfg.DEFAULT_VERSION_STR
        ):
            logger.info(
                f"{_standby} records image {_detail.image_id!r:.80}, but a write of "
                "that slot started since and did not finish: its image is not known"
            )
            return ""
        if not self._ota_status_control.standby_version_detail_written_with_version():
            logger.info(
                f"{_standby} records image {_detail.image_id!r:.80}, but not from the "
                "write that recorded its version: its image is not known"
            )
            return ""
        return _detail.image_id

    def get_booted_ota_status(self) -> OTAStatus:
        return self._ota_status_control.booted_ota_status

    def load_active_slot_image_version(self) -> str:
        """The version the running image itself carries, as the DPI reports it."""
        try:
            return self._dpi.get_version()
        except DPIError as e:
            logger.warning(f"cannot read the running image's version: {e!r}")
            return ""

    # ------ failure paths ------ #

    def on_operation_failure(self) -> None:
        """Nothing to unmount; the record is the whole cleanup. A standby slot the DPI
        already armed is left armed: its one trial boot is health-checked or rolled
        back by the platform, and otaclient does not disarm what it did not arm. The
        standby's status record, written before the DPI was asked, makes that trial
        boot a switching boot, so it is concluded and reported like any other."""
        logger.warning("on failure: recording it; the standby slot is left as it is")
        self._ota_status_control.on_failure()

    def on_abort(self) -> None:
        logger.info("on abort: persisting ABORTED status to disk")
        self._ota_status_control.on_abort()

    def store_failure_info(
        self, *, failure_type: FailureType, failure_reason: str
    ) -> None:
        """Persist the failure of the OTA operation to the current slot."""
        self._ota_status_control.store_failure_info(
            failure_type=failure_type, failure_reason=failure_reason
        )

    def get_booted_failure_info(self) -> tuple[FailureType, str] | None:
        """Get the persisted failure info if the booted ota_status is FAILURE."""
        return self._ota_status_control.load_booted_failure_info()

    # ------ OverlayBootControllerProtocol ------ #

    def load_recorded_version(self) -> tuple[str, VersionDetail | None]:
        """The version and version detail the current slot recorded, as recorded:
        not the running image's own version `load_version` falls back to."""
        return (
            self._ota_status_control.load_active_slot_version(),
            self._ota_status_control.load_active_slot_version_detail(),
        )

    def on_overlay_applied(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """An overlay is in place on the current slot (no slot switch, the DPI
        not asked): record its release as the slot's, with the status SUCCESS."""
        self._ota_status_control.on_overlay_applied(
            version=version, version_detail=version_detail
        )

    def restore_recorded_version(
        self, *, version: str, version_detail: VersionDetail | None
    ) -> None:
        """Record `version` and `version_detail` as the current slot's again: the
        base's, when its overlay is dropped."""
        self._ota_status_control.store_current_version(
            version=version, version_detail=version_detail
        )

    def standby_armed_in_this_boot(self) -> bool:
        """Whether an update was staged in this boot: the DPI arms the standby slot
        for one trial boot as it writes it, and a failure after that (or an abort)
        leaves it armed, so that the next reboot, whoever asks for it, boots the
        trial. Staged in an earlier boot, the reboot since concluded it."""
        try:
            return self._staged_in_boot_fpath.read_text().strip() == _current_boot_id()
        except FileNotFoundError:
            return False

    def reboot_current_slot(self) -> NoReturn:
        """Reboot into the slot that runs now, through the DPI, as every reboot on
        this layout: a plain reboot of the guest does not come back on DriveOS. No
        slot is armed (an overlay stages nothing), so the DPI's reboot boots the
        committed slot again.

        As `finalizing_update`: synced first, exit 1 when the DPI does not get the
        reboot under way, else waited out until the shutdown terminates this
        process. No failure is recorded: the overlay is in place and its SUCCESS
        recorded, it takes effect at whichever reboot comes next.
        """
        logger.info("rebooting the running slot, through the DPI...")
        self._reboot_through_the_dpi()

    # ------ the update ------ #

    def pre_update(self, *, standby_as_ref: bool, erase_standby: bool) -> None:
        """Only records move here, and all of them before the DPI touches the slot.

        The standby slot is not prepared, mounted or erased: the image the DPI writes
        covers every byte of it, and the scratch that goes with it is made fresh by
        the same write. What is written is (1) which boot this staging happens in,
        (2) the current slot's "an update is in flight to the standby", and (3) the
        standby's own UPDATING record -- the last one here rather than after the
        write, because the DPI arms the trial boot as part of writing: an abort or a
        power cut after that must still find the staged slot recorded as the one
        being updated, so that its trial boot is concluded instead of booting as
        nothing in particular. The records of what the standby holds go with it (the
        current slot's record of it, and the standby's version detail): the image
        they name is not what the slot holds once the write has started, and
        post_update records the image that replaced it.
        """
        del standby_as_ref, erase_standby  # nothing on this layout is built in place
        try:
            logger.info(f"{self.bootloader_type}: pre-update setup...")
            self._remember_the_staging_boot()
            self._ota_status_control.pre_update_current()
            self._ota_status_control.remove_recorded_standby_image_id()
            self._ota_status_control.remove_standby_version_detail()
            self._ota_status_control.post_update_standby(
                version=cfg.DEFAULT_VERSION_STR
            )
        except Exception as e:
            logger.error(f"failed on pre_update: {e!r}")
            raise ota_errors.BootControlPreUpdateFailed(
                ota_errors.describe_exc(e), module=__name__
            ) from e

    def post_update(
        self,
        update_version: str,
        *,
        version_detail: VersionDetail | None = None,
        ota_config_files: OTAConfigFiles | None = None,
    ) -> None:
        """Record what was written. The boot switch is already armed by then.

        The OTA config files of the image are not installed on this layout: the
        standby slot is never mounted, and what the image ships for /boot/ota is the
        image build's to place.
        """
        if ota_config_files is not None:
            logger.info(
                "the OTA image's ecu_info.yaml / proxy_info.yaml are not installed "
                "on a partition-based layout"
            )
        try:
            logger.info(f"{self.bootloader_type}: post-update setup...")
            self._ota_status_control.post_update_standby(
                version=update_version, version_detail=version_detail
            )
            # this slot is the standby once the written slot runs, as it is now
            self._ota_status_control.record_current_image_on_standby(
                slot_image_id(self)
            )
            logger.info("post update finished, wait for reboot...")
        except Exception as e:
            logger.error(f"failed on post_update: {e!r}")
            raise ota_errors.BootControlPostUpdateFailed(
                ota_errors.describe_exc(e), module=__name__
            ) from e

    def finalizing_update(self, *, chroot: str | None = None) -> NoReturn:
        """Reboot into the slot the DPI armed for one trial boot, through the DPI.

        The reboot is the DPI's on every platform, as the arming is: which reboot
        boots the armed slot is the platform's to know, a systemd reboot on grub and
        L4T, on DriveOS the reset of the platform's own updater, the only one that
        boots the staged chain. For the same reason nothing falls back to a reboot
        of otaclient's own
        when the DPI does not reboot. Its reason is kept as this slot's failure
        info, so that the status API reports why the update stopped here, and then
        otaclient exits 1.

        The filesystems are synced first: the records post_update just made are
        renamed into place without a sync of their directory, and a platform's
        reboot may be a reset with no shutdown to write them back.

        The rest is `cmdhelper.reboot`'s contract: a reboot that cannot be requested
        is exit 1 now, a requested one is waited out until the shutdown terminates
        this process, and exit 1 if it does not within `WAIT_FOR_REBOOT_TIMEOUT`.
        `chroot` is not used: the DPI client runs the DPI in the host's root by
        itself, by the same rule.
        """
        del chroot
        logger.info("rebooting into the staged slot, through the DPI...")
        self._reboot_through_the_dpi(
            on_failure=self._record_why_the_reboot_did_not_happen
        )

    def _reboot_through_the_dpi(
        self, *, on_failure: Callable[[Exception], None] | None = None
    ) -> NoReturn:
        """Sync, ask the DPI for the reboot and wait to be terminated by it; exit 1,
        after `on_failure`, when the DPI does not get it under way."""
        os.sync()
        logger.warning("system will reboot now!")
        try:
            self._dpi.reboot()
        except DPIError as e:
            logger.error(f"the DPI did not reboot the device: {e!r}, exit now")
            if on_failure is not None:
                on_failure(e)
            sys.exit(1)
        except Exception as e:
            logger.exception(f"failed to ask the DPI for the reboot: {e!r}, exit now")
            if on_failure is not None:
                on_failure(e)
            sys.exit(1)
        cmdhelper.wait_for_reboot()

    def _record_why_the_reboot_did_not_happen(self, error: Exception) -> None:
        """This slot has been at FAILURE since pre_update; its reason goes with it.

        A failure to record it is logged and nothing more: the exit that follows is
        the contract, and the reason is in the log either way.
        """
        _err = ota_errors.BootControlSwitchBootFailed(
            "the reboot into the updated slot did not happen: "
            f"{ota_errors.describe_exc(error)}",
            module=__name__,
        )
        try:
            self._ota_status_control.store_failure_info(
                failure_type=_err.failure_type,
                failure_reason=_err.get_failure_reason(),
            )
        except Exception as e:
            logger.warning(f"failed to record why the reboot did not happen: {e!r}")
