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

import contextlib
import functools
import itertools
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from typing import Callable, Generator, Literal, NoReturn

from _otaclient_version import version as _running_otaclient_version
from packaging.version import InvalidVersion, Version
from typing_extensions import Self

from otaclient import errors as ota_errors
from otaclient._types import OTAStatus
from otaclient.boot_control._base import BootControllerBase
from otaclient.boot_control._ota_config_files import (
    OTAConfigFiles,
    backup_ota_config_files,
    install_ota_config_files,
    restore_ota_config_files,
)
from otaclient.boot_control._ota_status_control import OTAStatusFilesControl
from otaclient.boot_control._slot_mnt_helper import SlotMountHelper
from otaclient.configs.cfg import cfg
from otaclient_common import _env, cmdhelper, replace_root
from otaclient_common._io import (
    copyfile_atomic,
    read_str_from_file,
    remove_file,
    symlink_atomic,
    write_str_to_file_atomic,
)
from otaclient_common._typing import StrEnum
from otaclient_common.linux import subprocess_run_wrapper

from ._grub_common import (
    OTA_MANAGED_CFG_HEADER,
    ABPartition,
    BootFiles,
    GrubBootControllerError,
    OTAManagedCfg,
    OTASlotBootID,
    PartitionInfo,
    SlotInfo,
    read_fstab_dict,
)
from .configs import grub_new_cfg as boot_cfg

logger = logging.getLogger(__name__)

VMLINUZ_PREFIX = "vmlinuz-"
INITRD_PREFIX = "initrd.img-"

GRUB_DEFAULT_OPTIONS = {
    "GRUB_TIMEOUT_STYLE": "menu",
    "GRUB_TIMEOUT": "0",
    "GRUB_DISABLE_SUBMENU": "y",
    "GRUB_DISABLE_OS_PROBER": "true",
    "GRUB_DISABLE_RECOVERY": "true",
    "GRUB_DEFAULT": "saved",
}
"""The required grub options for OTA grub boot control."""
GRUB_BLACKLIST_OPTIONS = ["GRUB_SAVEDEFAULT"]
"""The grub options that MUST be stripped away.

GRUB_SAVEDEFAULT: will make our boot control invalid.
"""

MENUENTRY_HEAD_PA = re.compile(r"^\s*menuentry\s", re.MULTILINE)
LINUX_PA_MULTILINE = re.compile(r"^\s*linux\s*(?P<linux_fpath>[^\s]+)", re.MULTILINE)
LINUX_RECOVERY_PA = re.compile(r"\brecovery\b")
"""Match `recovery` as a boot argument word."""
LINUX_VERSION_PA = re.compile(r"vmlinuz-(?P<ver>[\.\w-]+)$")
INITRD_PA_MULTILINE = re.compile(r"^\s*initrd\s*(?P<initrd_fpath>[^\s]+)", re.MULTILINE)
MENUENTRY_TITLE_PA = re.compile(
    r"""^\s*menuentry\s+(?P<entry_title>(?:"[^"]*"|'[^']*'|[^\s]+))"""
)
MENUENTRY_ID_PA = re.compile(
    r"""^\s*menuentry.*?\$menuentry_id_option\s+(?P<entry_id>(?:"[^"]*"|'[^']*'|[^\s]+))"""
)

DEV_PATH_PA = re.compile(r"^/dev/(?P<dev_name>\w*[a-z])(?P<partition_id>\d+)$")
EFI_PARTTYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"

#
# ------------ old grub boot controller backward compatibility ------------ #
#
# Based on the git history for the old grub boot control, we can divide two supported
# groups for the otaclient version:
#
# 1. GROUP A: otaclient >= 3.8, < 3.10
# 2. GROUP B: otaclient >= 3.10, < 3.14
#
# GROUP A and B are divided since https://github.com/tier4/ota-client/pull/601.
#
# The backward compatibility is designed as follow:
#
# 1. **Group B no-bootstrap (otaclient >= 3.10.x).** A Group B old controller
#    running on new grub boot control managed system must NOT trip its bootstrap
#    predicate, while old otaclient can still do the OTA on the system without problem,
#    and smoothly fallback to old grub boot control after OTA.
# 2. **Group A bootstrap-success (otaclient < 3.10.x).** Group A's bootstrap
#    predicate always trips on new grub boot control managed system (because pre-3.10
#    otaclient applies very strict check to ensure the system is managed by old grub
#    control), re-setup the system to using old grub boot control.


class _GrubBootControlSetupCase(StrEnum):
    """Detected layout state of `/boot/grub/grub.cfg` at controller startup."""

    FRESH = "FRESH"
    """grub.cfg is missing/unreadable, or a regular file without OTA-managed footer."""
    MIGRATE_FROM_OLD = "MIGRATE_FROM_OLD"
    """grub.cfg is a symlink → old grub controller maintained it."""
    ALREADY_NEW = "ALREADY_NEW"
    """grub.cfg is a regular file with a valid OTA-managed footer."""
    GRUB_REGENERATE_REQUESTED = "GRUB_REGENERATE_REQUESTED"
    """grub.cfg is a valid managed cfg, but was generated by an otaclient older
    than `boot_cfg.GRUB_CFG_MIN_REQUIRED_OTACLIENT_VERSION` (release-only compare).
    Triggers `_bootstrap_boot_control` to rewrite the boot artifacts; OTA
    status files are NOT reset."""


def _release_tuple(version_str: str) -> tuple[int, ...] | None:
    """Parse a PEP 440 version string into its release tuple.

    Returns the `(major, minor, patch, ...)` release tuple ignoring any
    pre/post/dev/local suffix, or None if the string is not parseable as
    a PEP 440 version.
    """
    try:
        return Version(version_str).release
    except InvalidVersion:
        return None


def _detect_boot_control_setup_case() -> _GrubBootControlSetupCase:
    _grub_cfg_fpath = Path(boot_cfg.GRUB_CFG_FPATH)

    # Symlink-check first: only old grub maintains grub.cfg as a symlink
    # → ../ota-partition/grub.cfg (true for both Group A and Group B).
    if _grub_cfg_fpath.is_symlink():
        return _GrubBootControlSetupCase.MIGRATE_FROM_OLD
    if not _grub_cfg_fpath.exists():
        return _GrubBootControlSetupCase.FRESH

    try:
        _grub_cfg_text = _grub_cfg_fpath.read_text()
    except OSError as e:
        logger.warning(f"failed to read {_grub_cfg_fpath}: {e!r}, re-setup required")
        return _GrubBootControlSetupCase.FRESH

    _managed = OTAManagedCfg.validate_managed_config(_grub_cfg_text)
    if not _managed:
        logger.warning(
            "failed to validate the /boot/grub/grub.cfg file, re-setup required"
        )
        return _GrubBootControlSetupCase.FRESH

    _cfg_release = _release_tuple(_managed.otaclient_version)
    if not _cfg_release:
        logger.warning(
            f"recorded otaclient_version {_managed.otaclient_version!r} in grub.cfg "
            "is unparseable, treating as corrupt managed cfg and triggering full re-setup"
        )
        return _GrubBootControlSetupCase.FRESH

    _min_release = _release_tuple(boot_cfg.GRUB_CFG_MIN_REQUIRED_OTACLIENT_VERSION)
    # _min_release should always parse; guard for safety.
    if not _min_release or _cfg_release >= _min_release:
        return _GrubBootControlSetupCase.ALREADY_NEW

    _running_release = _release_tuple(_running_otaclient_version)
    if _running_release and _running_release < _min_release:
        logger.warning(
            f"running otaclient version {_running_otaclient_version!r} is below the "
            f"required minimum {boot_cfg.GRUB_CFG_MIN_REQUIRED_OTACLIENT_VERSION!r}."
        )
        return _GrubBootControlSetupCase.ALREADY_NEW

    logger.warning(
        f"grub.cfg was generated by otaclient {_managed.otaclient_version!r} "
        f"(release {_cfg_release}), which is below the required minimum "
        f"{boot_cfg.GRUB_CFG_MIN_REQUIRED_OTACLIENT_VERSION!r}; "
        "grub.cfg will be regenerated (OTA status preserved)"
    )
    return _GrubBootControlSetupCase.GRUB_REGENERATE_REQUESTED


@contextlib.contextmanager
def prepare_chroot_env(target_slot_mp: Path, *, boot_source: str):
    mounts: dict[Path, str] = {
        target_slot_mp / "proc": "/proc",
        target_slot_mp / "sys": "/sys",
        target_slot_mp / "dev": "/dev",
        target_slot_mp / "boot": boot_source,
    }
    try:
        for _mp, _src in mounts.items():
            cmdhelper.mount(_src, _mp, options=["bind"])
        yield
        # NOTE: passthrough the mount failure to caller
    finally:
        for _mp in mounts:
            cmdhelper.umount(_mp, raise_exception=False)


def iter_menuentries(_in: str) -> Generator[str]:
    """Extract all menuentry blocks from grub-mkconfig output.

    Uses brace-depth counting to correctly handle nested {} blocks
    (e.g. if/fi statements with braces) within menuentry bodies.

    Raises:
        ValueError: If a menuentry has no opening brace or unclosed braces.
    """
    for ma in MENUENTRY_HEAD_PA.finditer(_in):
        # find the opening brace after "menuentry ..."
        _brace_start = _in.find("{", ma.start())
        if _brace_start < 0:
            raise ValueError(f"menuentry at offset {ma.start()} has no opening brace")

        _depth = 0
        for i in range(_brace_start, len(_in)):
            if _in[i] == "{":
                _depth += 1
            elif _in[i] == "}":
                _depth -= 1
                if _depth == 0:
                    yield _in[ma.start() : i + 1]
                    break
        else:
            raise ValueError(f"menuentry at offset {ma.start()} has unclosed braces")


@dataclass
class _BootMenuEntry:
    raw_entry: str
    slot_boot_id: OTASlotBootID
    kernel_ver: str

    @classmethod
    def _find_menuentry(cls, _in: str, *, kernel_ver: str) -> str:
        """Find a raw menuentry block from the input with matching kernel version.

        Iterates all menuentry blocks in the grub-mkconfig output, skipping
        recovery entries and entries without a valid linux directive, and
        returns the first entry whose kernel version matches.

        Args:
            _in (str): The full grub-mkconfig output string.
            kernel_ver (str): The kernel version to match (e.g. "5.19.0-50-generic").

        Returns:
            str: The raw menuentry block string.

        Raises:
            ValueError: If no matching non-recovery menuentry is found.
        """
        for _found in iter_menuentries(_in):
            _linux_dir_ma = LINUX_PA_MULTILINE.search(_found)
            if not _linux_dir_ma:
                continue  # not a linux boot menuentry

            _boot_args = _found[_linux_dir_ma.end() :].split("\n", 1)[0]
            if LINUX_RECOVERY_PA.search(_boot_args):
                continue  # skip recovery entry

            _linux_ver_ma = LINUX_VERSION_PA.search(_linux_dir_ma.group())
            if not _linux_ver_ma:
                continue  # invalid linux entry

            if _linux_ver_ma.group("ver") != kernel_ver:
                continue  # not the entry we are looking for
            return _found

        raise ValueError(f"failed to find menuentry for kernel version {kernel_ver!r}")

    @staticmethod
    def _replace_group(
        ma: re.Match, group_name: str, replacement: str | Callable[[str], str]
    ) -> str:
        """Replace a named capture group within a match by position, not substring search."""
        if callable(replacement):
            replacement = replacement(ma.group(group_name))

        s = ma.group()
        start = ma.start(group_name) - ma.start()
        end = ma.end(group_name) - ma.start()
        return s[:start] + replacement + s[end:]

    @staticmethod
    def _fixup_fpath(_matched_str: str, *, slot_id: OTASlotBootID) -> str:
        """Fix up the boot files fpath when it doesn't prefix with slot_id."""
        if _matched_str.startswith(f"/{slot_id}"):
            return _matched_str
        return f"/{slot_id}/{_matched_str.lstrip('/')}"

    @classmethod
    def _fixup_menuentry(cls, _entry: str, *, slot_boot_id: OTASlotBootID) -> str:
        """Fix up a raw menuentry block for OTA slot boot.

        Performs the following rewrites on the menuentry block:
            1. Replaces the menuentry title and id with `slot_boot_id`.
            2. Prefixes the linux and initrd file paths with `/<slot_boot_id>/`.

        Args:
            _entry (str): The raw menuentry block string to fix up.
            slot_boot_id (OTASlotBootID): The OTA slot boot identifier to apply.

        Returns:
            str: The rewritten menuentry block string.
        """
        _entry = MENUENTRY_TITLE_PA.sub(
            lambda ma: cls._replace_group(ma, "entry_title", f"'{slot_boot_id}'"),
            _entry,
        )
        _entry = MENUENTRY_ID_PA.sub(
            lambda ma: cls._replace_group(ma, "entry_id", f"'{slot_boot_id}'"), _entry
        )

        _fixup_fpath = functools.partial(cls._fixup_fpath, slot_id=slot_boot_id)
        _entry = LINUX_PA_MULTILINE.sub(
            lambda ma: cls._replace_group(ma, "linux_fpath", _fixup_fpath), _entry
        )
        _entry = INITRD_PA_MULTILINE.sub(
            lambda ma: cls._replace_group(ma, "initrd_fpath", _fixup_fpath), _entry
        )

        # inject a hint to indicate this boot entry is managed by OTA
        _entry = _entry.rstrip().rstrip("}")
        return "\n".join([_entry, f"\techo 'Booting from {slot_boot_id} ...'", "}\n"])

    @classmethod
    def generate_menuentry(
        cls, _in: str, *, slot_boot_id: OTASlotBootID, kernel_ver: str
    ) -> Self:
        """Generate an OTA-ready menuentry from grub-mkconfig output.

        Finds the menuentry block matching `kernel_ver`, then rewrites its
        title, id, and file paths for the given `slot_boot_id`.

        Args:
            _in (str): The full grub-mkconfig output string.
            slot_boot_id (OTASlotBootID): The OTA slot boot identifier to apply.
            kernel_ver (str): The kernel version to match (e.g. "5.19.0-50-generic").

        Returns:
            _BootMenuEntry: A `_BootMenuEntry` instance with the fixed-up menuentry.

        Raises:
            ValueError: If no matching non-recovery menuentry is found.
        """
        # NOTE: for specific kernel version, we should have exactly one
        #       boot entry(non-recovery entry) for it.
        return cls(
            raw_entry=cls._fixup_menuentry(
                cls._find_menuentry(_in, kernel_ver=kernel_ver),
                slot_boot_id=slot_boot_id,
            ),
            slot_boot_id=slot_boot_id,
            kernel_ver=kernel_ver,
        )


class ABPartitionDetector:
    """Detected A/B partition layout for OTA grub boot control.

    Supported partition layouts:

        UEFI (first partition is vfat):
            /dev/<disk>
                - p1: EFI system partition (vfat)
                - p2: /boot (ext4)
                - p3: ota-slot_a
                - p4: ota-slot_b

        Legacy BIOS (first partition is ext4):
            /dev/<disk>
                - p1: /boot (ext4)
                - p2: ota-slot_a
                - p3: ota-slot_b
    """

    @staticmethod
    def _detect_rootfs_dev() -> tuple[str, str]:
        try:
            _dev_path = cmdhelper.get_current_rootfs_dev(
                active_root=cfg.CANONICAL_ROOT,
                chroot=_env.get_dynamic_client_chroot_path(),
            )
            assert _dev_path
        except Exception as e:
            _err_msg = (
                f"failed to detect current rootfs dev: {ota_errors.describe_exc(e)}"
            )
            logger.error(_err_msg)
            raise GrubBootControllerError(_err_msg) from e

        if not (_ma := DEV_PATH_PA.match(_dev_path)):
            raise GrubBootControllerError(f"unexpected rootfs dev: {_dev_path}")
        return _dev_path, _ma.group("partition_id")

    @staticmethod
    def _list_partitions(rootfs_dev: str) -> dict[str, PartitionInfo]:
        _parts: dict[str, PartitionInfo] = {}
        _lsblk_cmd = ["lsblk", "--json", "-po", "NAME,FSTYPE,UUID,PARTTYPE"]
        try:
            _parent_dev = cmdhelper.get_parent_dev(rootfs_dev)
            _output = cmdhelper.subprocess_check_output(
                [*_lsblk_cmd, _parent_dev], raise_exception=True
            )
            _parsed = json.loads(_output)

            # lsblk --json returns {"blockdevices": [{...parent..., "children": [...]}]}
            # Examples:
            # ```
            # {
            #    "blockdevices": [
            #       {
            #          "name": "/dev/nvme0n1",
            #          "fstype": null,
            #          "uuid": null,
            #          "parttype": null,
            #          "children": [
            #             {
            #                "name": "/dev/nvme0n1p1",
            #                "fstype": "vfat",
            #                "uuid": "CB4C-72D3",
            #                "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
            #             },{
            #                "name": "/dev/nvme0n1p2",
            #                "fstype": "ext4",
            #                "uuid": "d9a87440-5dcf-4fa1-994a-e84f8a9ae9df",
            #                "parttype": "0fc63daf-8483-4772-8e79-3d69d8477de4"
            #             },{
            #                "name": "/dev/nvme0n1p3",
            #                "fstype": "ext4",
            #                "uuid": "5f563e84-6422-4844-aa82-f912cf8561b8",
            #                "parttype": "0fc63daf-8483-4772-8e79-3d69d8477de4"
            #             },{
            #                "name": "/dev/nvme0n1p4",
            #                "fstype": "ext4",
            #                "uuid": "cb7519f4-924b-4f2c-ac30-9318e31cf64e",
            #                "parttype": "0fc63daf-8483-4772-8e79-3d69d8477de4"
            #             }
            #          ]
            #       }
            #    ]
            # }
            # ```
            #
            # `null` in json will be converted to `None` by python.
            _devices = _parsed.get("blockdevices", [])
            if not _devices:
                raise GrubBootControllerError(
                    f"no block devices found for {_parent_dev}"
                )
            _children = _devices[0].get("children", [])

            for _entry in _children:
                _dev_name = _entry["name"]
                _dev_path_ma = DEV_PATH_PA.search(_dev_name)
                if not _dev_path_ma:
                    raise GrubBootControllerError(
                        f"unexpected device path format: {_dev_name}"
                    )
                _part_id = _dev_path_ma.group("partition_id")

                _parts[_part_id] = PartitionInfo(
                    dev=_dev_name,
                    uuid=_entry.get("uuid") or "",
                    parttype=_entry.get("parttype") or "",
                )
            return _parts
        except GrubBootControllerError:
            raise
        except Exception as e:
            _err_msg = f"failed to detect boot device family tree: {ota_errors.describe_exc(e)}"
            logger.error(_err_msg)
            raise GrubBootControllerError(_err_msg) from e

    @classmethod
    def _detect_boot_slots_uefi(
        cls, _partitions: dict[str, PartitionInfo], _active_partid: str
    ):
        if not all(str(_pid) in _partitions for _pid in range(1, 5)):
            raise GrubBootControllerError(
                f"unexpected layout for UEFI booted system: {_partitions=}"
            )

        if _active_partid not in ["3", "4"]:
            raise GrubBootControllerError(
                f"booted from unexpected partition: {_active_partid=}"
            )

        # fmt: off
        return ABPartition(
            is_uefi=True,
            efi_partition=SlotInfo.from_partinfo(_partitions["1"]),
            boot_partition=SlotInfo.from_partinfo(_partitions["2"]),
            slot_a=SlotInfo.from_partinfo(_partitions["3"], OTASlotBootID.slot_a),
            slot_b=SlotInfo.from_partinfo(_partitions["4"], OTASlotBootID.slot_b),
            current_slot=OTASlotBootID.slot_a if _active_partid == "3" else OTASlotBootID.slot_b,
            standby_slot=OTASlotBootID.slot_a if _active_partid == "4" else OTASlotBootID.slot_b,
            old_slot_id_mapping={
                OTASlotBootID.slot_a: f"{boot_cfg.LEGACY_SLOT_ID_PREFIX}3",
                OTASlotBootID.slot_b: f"{boot_cfg.LEGACY_SLOT_ID_PREFIX}4",
            }
        )
        # fmt: on

    @classmethod
    def _detect_boot_slots_bios(
        cls, _partitions: dict[str, PartitionInfo], _active_partid: str
    ):
        if not all(str(_pid) in _partitions for _pid in range(1, 4)):
            raise GrubBootControllerError(
                f"unexpected layout for legacy BIOS booted system: {_partitions}"
            )

        if _active_partid not in ["2", "3"]:
            raise GrubBootControllerError(
                f"booted from unexpected partition: {_active_partid=}"
            )

        # fmt: off
        return ABPartition(
            is_uefi=False,
            boot_partition=SlotInfo.from_partinfo(_partitions["1"]),
            slot_a=SlotInfo.from_partinfo(_partitions["2"], OTASlotBootID.slot_a),
            slot_b=SlotInfo.from_partinfo(_partitions["3"], OTASlotBootID.slot_b),
            current_slot=OTASlotBootID.slot_a if _active_partid == "2" else OTASlotBootID.slot_b,
            standby_slot=OTASlotBootID.slot_a if _active_partid == "3" else OTASlotBootID.slot_b,
            old_slot_id_mapping={
                OTASlotBootID.slot_a: f"{boot_cfg.LEGACY_SLOT_ID_PREFIX}2",
                OTASlotBootID.slot_b: f"{boot_cfg.LEGACY_SLOT_ID_PREFIX}3",
            }
        )
        # fmt: on

    @classmethod
    def detect_boot_slots(cls) -> ABPartition:
        _rootfs_dev, _active_partid = cls._detect_rootfs_dev()
        _partitions = cls._list_partitions(_rootfs_dev)

        if "1" not in _partitions:
            raise GrubBootControllerError(f"missing first partition: {_partitions=}")

        if _partitions["1"].parttype.lower() == EFI_PARTTYPE:  # UEFI
            return cls._detect_boot_slots_uefi(_partitions, _active_partid)
        # legacy BIOS
        return cls._detect_boot_slots_bios(_partitions, _active_partid)


class _GrubBootHelperFuncs:
    @staticmethod
    def _detect_grub_version(_slot_mp: Path) -> str:
        """Detect the installed grub version from `_slot_mp`."""
        _res = subprocess_run_wrapper(
            ["grub-mkconfig", "--version"],
            check=False,
            check_output=True,
            chroot=_slot_mp,
        )

        if _res.returncode != 0 or not (_stdout := _res.stdout.decode()):
            logger.warning(
                f"failed to detect grub installation version: {_res.stderr.decode()=}"
            )
            return "unknown_grub_version"

        # e.g. "grub-mkconfig (GRUB) 2.12-1ubuntu7.3"
        if _ma := re.search(r"\(GRUB\)\s+(?P<ver>[\w.\-]+)", _stdout):
            return _ma.group("ver")

        logger.warning(f"irregular grub version string: {_stdout=}")
        return _stdout

    @staticmethod
    def _grub_mkconfig_on_mp(_slot_mp: Path, _boot_source: str) -> str:
        with prepare_chroot_env(_slot_mp, boot_source=_boot_source):
            try:
                _res = subprocess_run_wrapper(
                    ["grub-mkconfig"], check=True, check_output=True, chroot=_slot_mp
                )

                return _res.stdout.decode()
            except CalledProcessError as e:
                logger.exception(
                    f"grub-mkconfig on {_slot_mp=} failed: {e!r}\nstderr: {e.stderr.decode()}\nstdout: {e.stdout.decode()}"
                )
                raise GrubBootControllerError(
                    f"grub-mkconfig on {_slot_mp=} failed"
                ) from e

    @staticmethod
    def _update_grub_default(_in: str) -> str:
        """Read in grub_default str and return updated one.

        Update rules:
        1. predefined default_kvp has the highest priority, and overrides any
           presented options in the original grub_default,
        2. option that specified multiple times will be merged into one,
           and the latest specified value will be used, or predefined default value will
           be used if such value defined.
        """
        res_kvp: dict[str, str] = {}
        for option_line in _in.splitlines():
            option_line = option_line.strip()
            # NOTE: skip empty or commented lines
            if not option_line or option_line.startswith("#"):
                continue

            # NOTE(20230619): skip illegal option that is not in key=value form
            _raw_split = option_line.strip().split("=", maxsplit=1)
            if len(_raw_split) == 2:
                option_name, option_value = _raw_split[0].strip(), _raw_split[1].strip()
                res_kvp[option_name] = option_value

        # merge pre-set default value into the result
        # NOTE(20230830): pre-set default has the highest priority over
        #                 any already set options
        res_kvp.update(GRUB_DEFAULT_OPTIONS)
        for _blacklist_option in GRUB_BLACKLIST_OPTIONS:
            res_kvp.pop(_blacklist_option, None)

        res = []
        res.extend(f"{k}={v}" for k, v in res_kvp.items())
        res.append("")  # add a new line at the end of the file
        return f"{OTA_MANAGED_CFG_HEADER}" + "\n".join(res)

    @staticmethod
    def _write_grubenv_atomic(_options: list[str]) -> None:
        """Update the /boot/grub/grubenv by atomic operation."""
        _tmp_grubenv = Path(boot_cfg.GRUB_DIR) / f".grubenv_ota_{os.urandom(4).hex()}"
        try:
            # fmt: off
            subprocess_run_wrapper(
                ["grub-editenv", str(_tmp_grubenv),
                    "set", *_options,
                ],
                check=True,
                check_output=False,
                chroot=_env.get_dynamic_client_chroot_path(),
            )
            # fmt: on

            # Verify the temp file content before the atomic replace.
            _options_set = set(_options)
            _res = subprocess_run_wrapper(
                ["grub-editenv", str(_tmp_grubenv), "list"],
                check=True,
                check_output=True,
                chroot=_env.get_dynamic_client_chroot_path(),
            )
            _read_options_set = {
                i.strip() for i in _res.stdout.decode().splitlines() if i.strip()
            }
            if _read_options_set != _options_set:
                raise ValueError(f"{_read_options_set} != {_options_set}")

            # os.replace ensures atomic when src and dst are within the same fs!
            os.replace(_tmp_grubenv, boot_cfg.GRUBENV_FPATH)
        finally:
            _tmp_grubenv.unlink(missing_ok=True)

        # sync the whole boot partition
        # sync command is also available at the otaclient app image, no need to chroot
        subprocess_run_wrapper(
            ["sync", "-f", boot_cfg.GRUBENV_FPATH], check=False, check_output=False
        )

    @classmethod
    def _grub_set_default_atomic(cls, slot_id: OTASlotBootID) -> None:
        """Configure default boot entries by atomically.

        This command should be called when finalizing the slot switch,
            or when the system just bootstraps OTA boot control.
        """
        try:
            cls._write_grubenv_atomic([f"saved_entry={slot_id}"])
        except Exception as e:
            _err_msg = (
                f"failed to configure default boot slot: {ota_errors.describe_exc(e)}"
            )
            logger.exception(_err_msg)
            raise GrubBootControllerError(_err_msg) from e

    @classmethod
    def _grub_reboot(cls, next_slot: OTASlotBootID, *, current_slot: OTASlotBootID):
        """Configure the one-time boot entry atomically.

        This command is for temporarily switching boot slot for OTA update.
        NOTE: as _write_grubenv_atomic will completely override the old file,
              also need to set the current default slot.
        """
        try:
            cls._write_grubenv_atomic(
                [f"saved_entry={current_slot}", f"next_entry={next_slot}"]
            )
        except Exception as e:
            _err_msg = (
                f"failed to configure default boot slot: {ota_errors.describe_exc(e)}"
            )
            logger.exception(_err_msg)
            raise GrubBootControllerError(_err_msg) from e

    @staticmethod
    def _parse_kernel_ver_key(ver: str) -> tuple:
        """Parse a kernel version string into a comparable tuple.

        Splits on ``'.'`` and ``'-'``, converting numeric segments to ints
        so that version comparison works correctly
        (e.g. ``"6.11.0-29-generic"`` → ``(6, 11, 0, 29, "generic")``).
        """
        parts: list[int | str] = []
        for segment in re.split(r"[.\-]", ver):
            try:
                parts.append(int(segment))
            except ValueError:
                parts.append(segment)
        return tuple(parts)

    @classmethod
    def detect_slot_kernel_ver(cls, _slot_mp: Path) -> str:
        """Detect the kernel version from the slot's ``/boot`` directory.

        Scans ``<_slot_mp>/boot`` for vmlinuz-* files that have a matching
        initrd.img-* companion. When multiple valid kernel installations are
        found, the highest version (by parsed version string comparison) is
        selected so that the most recently installed kernel is used for OTA
        boot.

        Args:
            _slot_mp: Mount point of the slot whose kernel version to detect.

        Returns:
            The kernel version string (e.g. ``"6.11.0-29-generic"``).

        Raises:
            GrubBootControllerError: If no valid kernel installation is found.
        """
        _slot_boot = _slot_mp / "boot"
        _candidates: list[str] = []
        for _vmlinuz in _slot_boot.glob(f"{VMLINUZ_PREFIX}*"):
            _kernel_ver = _vmlinuz.name.replace(VMLINUZ_PREFIX, "", 1)

            if (_slot_boot / f"{INITRD_PREFIX}{_kernel_ver}").is_file():
                _candidates.append(_kernel_ver)

        if _candidates:
            _candidates.sort(key=cls._parse_kernel_ver_key, reverse=True)
            _selected = _candidates[0]
            if len(_candidates) > 1:
                logger.warning(
                    f"multiple kernel installations found, "
                    f"selecting highest version: {_selected!r}, "
                    f"ignoring: {_candidates[1:]}"
                )
            return _selected
        raise GrubBootControllerError(f"no kernel installation found from {_slot_mp}!")


class _GrubBootControl(_GrubBootHelperFuncs):
    """Low-level boot control implementation for grub boot control."""

    def __init__(self) -> None:
        self.boot_slots = boot_slots = ABPartitionDetector.detect_boot_slots()
        logger.info(f"A/B partition detect finished: {boot_slots=}")

        if boot_slots.is_uefi:
            Path(cfg.EFI_DPATH).mkdir(exist_ok=True)

        self._setup_case = case = _detect_boot_control_setup_case()
        # Only FRESH should trigger fresh-defaults overwrite of status files;
        # MIGRATE_FROM_OLD migrates them in-place, ALREADY_NEW leaves them,
        # GRUB_REGENERATE_REQUESTED regenerates grub artifacts but preserves
        # OTA status files.
        self.resetup_requested = case == _GrubBootControlSetupCase.FRESH

        if case == _GrubBootControlSetupCase.MIGRATE_FROM_OLD:
            logger.warning(
                "detect old-grub-managed system, migrating with all OTA status files preserved ..."
            )
            self._migrate_from_old_grub_control()
            self._bootstrap_boot_control()
            return

        if case == _GrubBootControlSetupCase.GRUB_REGENERATE_REQUESTED:
            logger.warning(
                f"detect grub.cfg generated by an otaclient older than "
                f"{boot_cfg.GRUB_CFG_MIN_REQUIRED_OTACLIENT_VERSION!r}, "
                "regenerating grub.cfg in place; OTA status files preserved ..."
            )
            self._bootstrap_boot_control()
            return

        if case == _GrubBootControlSetupCase.FRESH:
            logger.warning(
                "detect OTA boot control unmanaged system, bootstrap boot control now!"
            )
            self._bootstrap_boot_control()

    def _bootstrap_retrieve_booted_kernel_initramfs(self) -> BootFiles:
        """Detect the current booted kernel and initramfs.

        We first detect the booted kernel version by uname, and the try to find the corresponding
        kernel files from the following locations:

        1. /boot folder: newly USB installer setup system.
        2. /boot/ota-slot_<current_slot>: broken previously setup system.
        3. /boot/ota-partition.<current_slot_id>: system setup with old grub boot control.

        We assume that the initramfs lives under the same folder of kernel.
        """
        _cur_slot = self.boot_slots.current_slot

        _kernel_ver = cmdhelper.get_kernel_version_via_uname()
        if not _kernel_ver:
            raise GrubBootControllerError(
                "failed to detect booted kernel version by uname!"
            )
        logger.info(f"system is booted with {_kernel_ver=}")

        _kernel_fname, _initrd_fname = (
            f"{VMLINUZ_PREFIX}{_kernel_ver}",
            f"{INITRD_PREFIX}{_kernel_ver}",
        )
        for _location in [
            Path(boot_cfg.BOOT_DPATH),
            self.get_boot_slot_dir(_cur_slot),
            Path(boot_cfg.BOOT_DPATH) / self.boot_slots.old_slot_id_mapping[_cur_slot],
        ]:
            _boot_image, _initrd_image = (
                _location / _kernel_fname,
                _location / _initrd_fname,
            )
            if _boot_image.is_file() and _initrd_image.is_file():
                logger.info(f"kernel {_kernel_ver} found at {_location}")
                return BootFiles(_kernel_ver, _boot_image, _initrd_image)
        raise GrubBootControllerError(
            "failed to find booted linux image and/or initrd image!"
        )

    def _bootstrap_setup_boot_slot_dir(self, _boot_files: BootFiles) -> None:
        """Setup the boot slot dir for the target slot."""
        _slot_boot_dir = self.get_boot_slot_dir(self.boot_slots.current_slot)
        # NOTE(20260312): `grub` under boot slot dir is for grub-mkconfig to run properly!
        (_slot_boot_dir / "grub").mkdir(parents=True, exist_ok=True)

        _kernel, _initrd = _boot_files.kernel, _boot_files.initrd
        _slot_kernel = _slot_boot_dir / _kernel.name
        _slot_initrd = _slot_boot_dir / _initrd.name
        # in case of bootstrap triggers by damaged already setup system
        if _kernel != _slot_kernel:
            copyfile_atomic(_kernel, _slot_kernel)
        if _initrd != _slot_initrd:
            copyfile_atomic(_initrd, _slot_initrd)

        # NOTE(20260311): For backward compatibility, also expose the boot
        #                 files at the root of /boot via hardlink from the
        #                 slot dir. This is for old grub boot control to
        #                 bootstrap itself.
        _boot_dir = Path(boot_cfg.BOOT_DPATH)
        for _src in (_slot_kernel, _slot_initrd):
            _dst = _boot_dir / _src.name
            remove_file(_dst)
            os.link(_src, _dst)

    def _bootstrap_setup_rootfs_for_ota_boot(self, slot_mp: Path) -> None:
        _current_slot_info = self.get_slot_info(self.boot_slots.current_slot)
        # NOTE: for bootstrapping, we don't refer to another slot for fstab!
        # NOTE(22060508): when doing bootstrap, the active slot's fstab itself is the
        #                 source of truth!
        _fstab_fpath = replace_root(
            boot_cfg.FSTAB_FILE_PATH, cfg.CANONICAL_ROOT, slot_mp
        )
        self.setup_slot_rootfs_for_ota_boot(
            slot_fsuuid=_current_slot_info.uuid,
            slot_mp=slot_mp,
            reference_fstab=read_str_from_file(_fstab_fpath),
        )

    def _bootstrap_setup_boot_cfg(self, _boot_files: BootFiles, slot_mp: Path) -> None:
        """Generate and write the boot cfg for current slot."""
        self.setup_ota_boot_cfg_for_slot(
            _boot_files.kernel_ver,
            slot_id=self.boot_slots.current_slot,
            slot_mp=slot_mp,
        )

    def _bootstrap_manage_boot_control(self, slot_mp: Path) -> None:
        """Switch the system to use OTA managed boot.

        Must be called AFTER all other bootstrap functions called!
        """
        _current_slot_id = self.boot_slots.current_slot
        with TemporaryDirectory(
            dir=boot_cfg.BOOT_DPATH, prefix="._ota_bootstrap"
        ) as _boot_source:
            # NOTE: also need to add a `grub` folder, otherwise grub-mkconfig will fail!
            (Path(_boot_source) / "grub").mkdir(exist_ok=True)

            # with boot_source an empty folder at the boot partition,
            #   and grub OTA hooks installed by _bootstrap_setup_rootfs_for_ota_boot,
            #   grub-mkconfig will generate grub.cfg that only contains OTA boot entries.
            _raw_grub_mkconfig = self._grub_mkconfig_on_mp(
                slot_mp, _boot_source
            ).strip()

            _managed_grub_cfg = OTAManagedCfg(
                raw_contents=_raw_grub_mkconfig,
                grub_version=self._detect_grub_version(slot_mp),
            )
            self._grub_set_default_atomic(_current_slot_id)
            write_str_to_file_atomic(
                boot_cfg.GRUB_CFG_FPATH,
                _managed_grub_cfg.export(),
                follow_symlink=False,
            )

    def _bootstrap_boot_control(self) -> None:
        """Bootstrap OTA boot control on a system not yet managed by OTA.

        1. Detecting the running kernel and initramfs.
        2. Copying them into the current slot's boot dir (/boot/ota-slot_<current>/).
        3. Bind-mounting the current rootfs to a temp dir and preparing it for
           OTA boot:
           - Rewriting /etc/fstab with the current slot's UUID.
           - Rewriting /etc/default/grub with required OTA grub options.
           - Injecting the /etc/grub.d/30_ota hook that sources per-slot configs.
        4. Generating the per-slot boot config (/boot/grub/ota-slot_<current>.cfg)
           via grub-mkconfig with chroot to current slot mount point.
        5. Generating the OTA-managed master /boot/grub/grub.cfg with integrity
           metadata with chroot to current slot mount point, officially switching
           the system to OTA-managed boot.
        """
        _slot_id = self.boot_slots.current_slot
        logger.info(f"bootstrap OTA boot control for active slot({_slot_id=}) ...")

        _boot_files = self._bootstrap_retrieve_booted_kernel_initramfs()
        logger.info(f"system booted with {_boot_files=}")

        Path(cfg.MOUNT_SPACE).mkdir(exist_ok=True, parents=True)
        self._bootstrap_setup_boot_slot_dir(_boot_files)
        with TemporaryDirectory(
            dir=cfg.MOUNT_SPACE, prefix=".ota_bootstrap_mnt"
        ) as slot_mp:
            _current_root_mp = _env.get_dynamic_client_chroot_path() or "/"
            cmdhelper.bind_mount_rw(_current_root_mp, slot_mp)
            try:
                slot_mp = Path(slot_mp)
                logger.info(f"setup {_slot_id} rootfs for OTA boot ...")
                self._bootstrap_setup_rootfs_for_ota_boot(slot_mp)
                logger.info(f"setup boot cfg for {_slot_id} at /boot/grub ...")
                self._bootstrap_setup_boot_cfg(_boot_files, slot_mp)

                # with base grub.cfg written, officially switch to OTA managed boot control
                logger.info("write /boot/grub.cfg and finish up bootstrapping ...")
                self._bootstrap_manage_boot_control(slot_mp)
            finally:
                cmdhelper.ensure_umount(slot_mp, ignore_error=True)

        # NOTE(20260511): now that new grub owns the system, drop the
        #                 top-level old-grub symlinks (/boot/vmlinuz-ota*,
        #                 /boot/initrd.img-ota*, /boot/ota-partition) that a
        #                 prior old-grub install may have left behind. New
        #                 grub does not consume them, old grub controller will
        #                 simply re-create all of them when re-bootstrap/OTA.
        self._cleanup_old_grub_top_level_artifacts()

    # ---------- backward-compat helpers ---------- #

    def _legacy_compat_dir_for_slot(self, slot_id: OTASlotBootID) -> Path:
        """`/boot/ota-partition.sda<pid>/` for the given slot."""
        return Path(boot_cfg.BOOT_DPATH) / self.boot_slots.old_slot_id_mapping[slot_id]

    def _migrate_from_old_grub_control(self) -> None:
        """Carry old-grub OTA status files into the new active slot folder.

        Used in MIGRATE_FROM_OLD only, BEFORE `_bootstrap_boot_control` rewrites
        the boot layout:

        - `status`, `version` and `version_detail` are hardlinked.
        - `slot_in_use` is translated old→new (`"sda3"` → `"ota-slot_a"`).
        """
        _active_slot = self.boot_slots.current_slot
        _src_dir = self._legacy_compat_dir_for_slot(_active_slot)
        _dst_dir = self.get_boot_slot_dir(_active_slot)
        _dst_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"migrating old-grub OTA status files: {_src_dir} → {_dst_dir} ...")

        for _fname in (
            cfg.OTA_STATUS_FNAME,
            cfg.OTA_VERSION_FNAME,
            cfg.OTA_VERSION_DETAIL_FNAME,
        ):
            _src = _src_dir / _fname
            _dst = _dst_dir / _fname
            if _src.is_file() and not _src.is_symlink():
                remove_file(_dst)
                os.link(_src, _dst)
            # NOTE: OTAStatusFilesControl will handle the case when `status` file is missing.

        _slot_in_use_src = _src_dir / cfg.SLOT_IN_USE_FNAME
        _old_value = read_str_from_file(_slot_in_use_src, _default="").strip()
        if not _old_value:
            logger.info(
                f"old slot_in_use is empty or missing at {_slot_in_use_src}, skipping"
            )
            return

        _new_value = OTASlotBootID.from_old_slot_id(
            _old_value,
            old_slot_id_mapping=self.boot_slots.old_slot_id_mapping,
            fallback=_active_slot,
        )
        write_str_to_file_atomic(_dst_dir / cfg.SLOT_IN_USE_FNAME, _new_value)
        logger.info(f"migrated slot_in_use: {_new_value.value}")

    def _mirror_legacy_compat_for_slot(self, slot_id: OTASlotBootID) -> None:
        """Mirror `/boot/ota-slot_<id>/` → `/boot/ota-partition.sda<pid>/`.

        To make the mirrored folder synced with the new boot slot folder,
        regular files are hardlinked to the mirrored legacy folder.
        For `slot_in_use`, instead of hardlink, we do a translation from new
        style to old style slot_id.
        """
        _src = self.get_boot_slot_dir(slot_id)
        _dst = self._legacy_compat_dir_for_slot(slot_id)

        _dst.mkdir(parents=True, exist_ok=True)
        logger.info(
            f"mirror new boot slot folder → legacy compat folder: {_src} → {_dst}"
        )

        _seen_names: set[str] = set()
        for _src_entry in _src.iterdir():
            _name = _src_entry.name
            _seen_names.add(_name)
            _dst_entry = _dst / _name

            if _name == cfg.SLOT_IN_USE_FNAME:
                # slot_in_use needs new→old format translation; cannot hardlink.
                _new_value = read_str_from_file(_src_entry, _default="").strip()
                if not _new_value:
                    continue

                _old_value = OTASlotBootID.to_old_slot_id(
                    _new_value,
                    old_slot_id_mapping=self.boot_slots.old_slot_id_mapping,
                    fallback=self.boot_slots.current_slot,
                )
                remove_file(_dst_entry)
                write_str_to_file_atomic(_dst_entry, _old_value)
            elif _src_entry.is_symlink():
                # symlink_atomic doesn't unconditionally clobber a directory dst
                remove_file(_dst_entry)
                symlink_atomic(_dst_entry, os.readlink(_src_entry))
            elif _src_entry.is_dir():
                # NOTE: there is no subdir in old boot slot folder
                continue
            elif _src_entry.is_file():  # real file, use hardlink
                remove_file(_dst_entry)
                os.link(_src_entry, _dst_entry)

        # prune anything in legacy whose name is not in source
        for _dst_entry in _dst.iterdir():
            if _dst_entry.name in _seen_names:
                continue
            logger.info(f"pruning stale legacy entry at {_dst}: {_dst_entry}")
            remove_file(_dst_entry)

    def _wipe_legacy_compat_for_slot(self, slot_id: OTASlotBootID) -> None:
        """Recursively remove `/boot/ota-partition.sda<pid>/` for `slot_id`."""
        _legacy_dir = self._legacy_compat_dir_for_slot(slot_id)
        logger.info(f"wiping legacy compat folder for {slot_id}: {_legacy_dir}")
        remove_file(_legacy_dir)

    def _ensure_legacy_compat_for_current_slot(self) -> None:
        """Mirror the legacy compat folder for the active slot if it is absent.

        No need to worry about out-of-sync with new boot slot folder after OTA,
        as we will always cleanup the legacy compat boot slot folder at post OTA phase.
        """
        _active = self.boot_slots.current_slot
        if not self._legacy_compat_dir_for_slot(_active).exists():
            self._mirror_legacy_compat_for_slot(_active)

    def _cleanup_old_grub_top_level_artifacts(self) -> None:
        """Remove symlinks used by old grub boot control.

        See old grub boot control source code for the symlink names.
        """
        _boot_dir = Path(boot_cfg.BOOT_DPATH)
        for _name in (
            "vmlinuz-ota",
            "initrd.img-ota",
            "vmlinuz-ota.standby",
            "initrd.img-ota.standby",
            boot_cfg.LEGACY_OTA_PARTITION_FNAME,
        ):
            remove_file(_boot_dir / _name)

    # ------------ end of backward compat helpers ------------ #

    def _generate_fstab(
        self, *, base_fstab: str, reference_fstab: str | None = None, slot_fsuuid: str
    ) -> str:
        """Rebuild standby fstab using valid mount entries only.

        - Keep only valid mount entries (skip comments, invalid or broken lines)
        - Always include '/', '/boot', and '/boot/efi' from active slot
        - Replace root ('/') UUID with standby slot UUID
        - Drop all other comments or extra metadata lines
        """
        slot_uuid_str = f"UUID={slot_fsuuid}"

        # active_dict
        reference_dict = read_fstab_dict(reference_fstab) if reference_fstab else None
        # standby_dict
        base_dict = read_fstab_dict(base_fstab)

        merged: list[str] = []

        # These special base mount points(/, /boot, /boot/efi) are created by USB Installer and not in project settings,
        # so we need to preserve them from active slot's fstab.
        # Reference: https://tier4.atlassian.net/browse/T4DEV-39187

        # Always include root ("/")
        if reference_dict and cfg.CANONICAL_ROOT in reference_dict:
            ma = reference_dict[cfg.CANONICAL_ROOT]
            merged.append("\t".join([slot_uuid_str] + list(ma.groups())[1:]))
        else:
            logger.warning("no root entry in reference fstab, falling back to ext4")
            merged.append(f"{slot_uuid_str}\t/\text4\terrors=remount-ro\t0\t1")

        # Add /boot and /boot/efi from active if available
        # NOTE: order matters! /boot MUST be mounted before /boot/efi mounted!
        if reference_dict and (_boot_mp := cfg.BOOT_DPATH) in reference_dict:
            merged.append("\t".join(reference_dict[_boot_mp].groups()))
        else:
            boot_part_uuid_str = f"UUID={self.boot_slots.boot_partition.uuid}"
            merged.append(f"{boot_part_uuid_str}\t/boot\text4\tdefaults\t0\t1")

        # no need to add EFI mount for non-UEFI system
        if self.boot_slots.efi_partition:
            if reference_dict and (_boot_efi_mp := cfg.EFI_DPATH) in reference_dict:
                merged.append("\t".join(reference_dict[_boot_efi_mp].groups()))
            else:
                efi_part_uuid_str = f"UUID={self.boot_slots.efi_partition.uuid}"
                merged.append(f"{efi_part_uuid_str}\t/boot/efi\tvfat\tdefaults\t0\t1")

        # Append all remaining valid entries from standby (except /, /boot, /boot/efi)
        for mp, ma in base_dict.items():
            if mp not in (cfg.CANONICAL_ROOT, cfg.BOOT_DPATH, cfg.EFI_DPATH):
                merged.append("\t".join(ma.groups()))

        merged.append("")  # add a new line at the end of file
        return "\n".join(merged)

    # API

    def get_slot_info(self, slot_id: OTASlotBootID) -> SlotInfo:
        return (
            self.boot_slots.slot_a
            if slot_id == OTASlotBootID.slot_a
            else self.boot_slots.slot_b
        )

    def get_boot_cfg_fpath(self, slot_id: OTASlotBootID) -> Path:
        """`/boot/grub/ota-slot_<a/b>.cfg`"""
        return Path(boot_cfg.GRUB_DIR) / f"{slot_id}{boot_cfg.SLOT_BOOT_CFG_SUFFIX}"

    def get_boot_slot_dir(self, slot_id: OTASlotBootID) -> Path:
        """`/boot/ota-slot_<a/b>`"""
        return Path(boot_cfg.BOOT_DPATH) / slot_id

    def setup_boot_slot_dir(
        self, _kernel_ver: str, *, slot_id: OTASlotBootID, slot_mp: Path
    ) -> None:
        """Copy the boot files from slot rootfs to boot slot dir.

        NOTE(20260310): For backward compatibility, also expose the boot
                        files at the root of /boot via hardlink from the
                        slot dir. This is for old grub boot control to
                        bootstrap itself.
        """
        _boot_slot_dir = self.get_boot_slot_dir(slot_id)
        _boot_dir = Path(boot_cfg.BOOT_DPATH)
        _slot_boot = slot_mp / "boot"

        for f in itertools.chain(
            _slot_boot.glob(f"{VMLINUZ_PREFIX}{_kernel_ver}"),
            _slot_boot.glob(f"{INITRD_PREFIX}{_kernel_ver}"),
        ):
            if f.is_file() and not f.is_symlink():
                _slot_dst = _boot_slot_dir / f.name
                copyfile_atomic(f, _slot_dst)

                _boot_root_dst = _boot_dir / f.name
                remove_file(_boot_root_dst)
                os.link(_slot_dst, _boot_root_dst)

    def cleanup_old_boot_root_files(
        self, *, active_kernel_ver: str, standby_kernel_ver: str
    ) -> None:
        """Remove old kernel/initrd files from /boot root.

        For backward compatibility, kernel/initrd files are copied to /boot root.
        Over time this accumulates stale files from previous updates. This method
        removes any vmlinuz-* and initrd.img-* files whose version matches neither
        the active slot's kernel nor the updated standby slot's kernel.
        """
        _boot_dir = Path(boot_cfg.BOOT_DPATH)
        _keep_versions = {active_kernel_ver, standby_kernel_ver}
        logger.info(f"will remove kernels whose version not in {_keep_versions} ...")

        for _f in itertools.chain(
            _boot_dir.glob(f"{VMLINUZ_PREFIX}*"), _boot_dir.glob(f"{INITRD_PREFIX}*")
        ):
            if not _f.is_file() or _f.is_symlink():
                continue

            _fname = _f.name
            if _fname.startswith(VMLINUZ_PREFIX):
                _ver = _fname[len(VMLINUZ_PREFIX) :]
            else:
                _ver = _fname[len(INITRD_PREFIX) :]

            if _ver not in _keep_versions:
                logger.info(f"removing old boot file: {_f}")
                remove_file(_f)

    def _disable_uefi_firmware_grub_hook(self, slot_mp: Path) -> None:
        """Replace /etc/grub.d/30_uefi-firmware on `slot_mp` with a
        non-executable stub.

        This is for backward compatibility from ubuntu 24.04 back to ubuntu 22.04.
        Anyway we also don't use it, so it is safe to disable it.
        """
        _hook_dpath = replace_root(boot_cfg.GRUB_HOOKS_DPATH, "/", slot_mp)
        _hook_fpath = Path(_hook_dpath) / boot_cfg.UEFI_FIRMWARE_GRUB_HOOK_FNAME
        if not _hook_fpath.is_symlink() and not _hook_fpath.exists():
            return  # this hook doesn't exist, just skip

        remove_file(_hook_fpath)  # unconditionally cleanup the file
        write_str_to_file_atomic(
            _hook_fpath,
            boot_cfg.UEFI_FIRMWARE_GRUB_HOOK_DISABLED,
            follow_symlink=False,
        )
        os.chmod(_hook_fpath, 0o640)  # no execute bit
        logger.info(f"replaced UEFI firmware grub hook with stub at {_hook_fpath}")

    def setup_slot_rootfs_for_ota_boot(
        self, *, slot_fsuuid: str, slot_mp: Path, reference_fstab: str | None = None
    ) -> None:
        """Prepare the slot for OTA boot at `slot_mp`.

        Things to do:
        1. update fstab at the slot rootfs.
        2. update /etc/default/grub at the slot rootfs.
        3. inject /etc/grub.d/30_ota hook at the slot rootfs.
        4. replace /etc/grub.d/30_uefi-firmware to a dummy stub.
        """
        # update the fstab, base_fstab will be the slot we update,
        #   reference_fstab will be from the sibling slot.
        # e.g., base_fstab(standby_slot), reference_fstab(active_slot) when doing OTA.
        _fstab_fpath = replace_root(
            boot_cfg.FSTAB_FILE_PATH, cfg.CANONICAL_ROOT, slot_mp
        )
        write_str_to_file_atomic(
            _fstab_fpath,
            self._generate_fstab(
                base_fstab=read_str_from_file(_fstab_fpath),
                reference_fstab=reference_fstab,
                slot_fsuuid=slot_fsuuid,
            ),
            follow_symlink=False,
        )

        # update the /etc/default/grub
        _grub_default_fpath = replace_root(
            boot_cfg.DEFAULT_GRUB_PATH, cfg.CANONICAL_ROOT, slot_mp
        )
        write_str_to_file_atomic(
            _grub_default_fpath,
            self._update_grub_default(read_str_from_file(_grub_default_fpath)),
            follow_symlink=False,
        )

        # inject the /etc/grub.d/30_ota hook and set it as executable
        _hook_dpath = replace_root(
            boot_cfg.GRUB_HOOKS_DPATH, cfg.CANONICAL_ROOT, slot_mp
        )
        _hook_fpath = Path(_hook_dpath) / boot_cfg.OTA_GRUB_HOOK_FNAME
        write_str_to_file_atomic(
            _hook_fpath, boot_cfg.OTA_GRUB_HOOK, follow_symlink=False
        )
        os.chmod(_hook_fpath, 0o750)
        self._disable_uefi_firmware_grub_hook(slot_mp)

    def setup_ota_boot_cfg_for_slot(
        self, _kernel_ver: str, *, slot_id: OTASlotBootID, slot_mp: Path
    ) -> None:
        """Generate boot cfg for `slot_mp` with `slot_id` and write to `boot_cfg_fpath`.

        This method should be called AFTER `setup_boot_slot_dir` and `setup_slot_rootfs_for_ota_boot`.
        """
        _slot_boot_dir = self.get_boot_slot_dir(slot_id)
        _raw_grub_mkconfig = self._grub_mkconfig_on_mp(slot_mp, str(_slot_boot_dir))
        _boot_cfg = _BootMenuEntry.generate_menuentry(
            _raw_grub_mkconfig, slot_boot_id=slot_id, kernel_ver=_kernel_ver
        )
        write_str_to_file_atomic(
            self.get_boot_cfg_fpath(slot_id), _boot_cfg.raw_entry, follow_symlink=False
        )

    def grub_reboot_to_standby(self) -> None:
        _standby_slot = self.boot_slots.standby_slot
        self._grub_reboot(_standby_slot, current_slot=self.boot_slots.current_slot)

    def finalize_update_switch_boot(self) -> Literal[True]:
        _current_slot = self.boot_slots.current_slot
        try:
            self._grub_set_default_atomic(_current_slot)
            return True
        except Exception as e:
            _err_msg = f"failed to finalize switch boot: {ota_errors.describe_exc(e)}"
            logger.exception(_err_msg)
            raise GrubBootControllerError(_err_msg) from e


class GrubBootController(BootControllerBase):
    def __init__(self) -> None:
        try:
            self._boot_control = boot_control = _GrubBootControl()

            self._boot_slots = boot_slots = boot_control.boot_slots
            self._current_slot = current_slot = boot_slots.current_slot
            self._standby_slot = standby_slot = boot_slots.standby_slot

            self._mp_control = SlotMountHelper(
                standby_slot_dev=boot_control.get_slot_info(standby_slot).dev,
                standby_slot_mount_point=cfg.STANDBY_SLOT_MNT,
                active_rootfs=cfg.ACTIVE_ROOT,
                active_slot_mount_point=cfg.ACTIVE_SLOT_MNT,
            )
            # NOTE: boot slot dir stores both boot files and OTA status files.
            self._ota_status_control = OTAStatusFilesControl(
                active_slot=current_slot,
                standby_slot=standby_slot,
                current_ota_status_dir=boot_control.get_boot_slot_dir(current_slot),
                standby_ota_status_dir=boot_control.get_boot_slot_dir(standby_slot),
                finalize_switching_boot=self._boot_control.finalize_update_switch_boot,
                # NOTE(20230904): if boot control is initialized(i.e., migrate from non-ota booted system),
                #                 force initialize the ota_status files.
                force_initialize=self._boot_control.resetup_requested,
            )

            # NOTE(20260511): ensure the legacy compat folder for the active
            #                 slot exists so a Group B old controller's
            #                 bootstrap predicate (is_file vmlinuz-<uname-r>)
            #                 passes. Run AFTER OTAStatusFilesControl as OTAstatusFilesControl
            #                 might change the status file.
            boot_control._ensure_legacy_compat_for_current_slot()
            logger.info("grub boot control start up finished")
        except Exception as e:
            logger.error(f"failed on start grub boot controller: {e!r}")
            raise ota_errors.BootControlStartupFailed(
                f"grub: {ota_errors.describe_exc(e)}", module=__name__
            ) from e

    def _install_new_ota_config_files_and_switch_boot(
        self, ota_config_files: OTAConfigFiles
    ) -> None:
        """Install new OTA config files to the shared boot partition, and configure
        grub-reboot to the standby slot.

        As /boot/ota is shared by both slots, the new OTA config files are installed
            right before grub-reboot, and the current ones are restored if either fails,
            so that the current slot is not left with the new ones.

        NOTE: the old slot still uses the new OTA config files if it is booted again
            after the switch, e.g., grub falls back to it when the new slot fails to boot.
        """
        _ota_dpath = Path(cfg.OTA_DPATH)
        _backup = backup_ota_config_files(_ota_dpath, ota_config_files)
        try:
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlBootConfigUpdateFailed,
                "installing the OTA config files to the boot partition",
                module=__name__,
            ):
                install_ota_config_files(ota_config_files, dst_ota_dpath=_ota_dpath)

            logger.info(
                f"configure grub-reboot to standby slot({self._standby_slot}) ..."
            )
            with ota_errors.raise_as_ota_error(
                ota_errors.BootControlSwitchBootFailed,
                "configuring grub-reboot",
                module=__name__,
            ):
                self._boot_control.grub_reboot_to_standby()
        except Exception:
            if _backup:
                logger.warning("restore the OTA config files at the boot partition ...")
                restore_ota_config_files(_ota_dpath, _backup)
            raise

    # API

    @property
    def bootloader_type(self) -> str:
        return boot_cfg.BOOTLOADER

    def _pre_update_prepare_standby(self, *, erase_standby: bool) -> None:
        """
        Override the base's `_pre_update_prepare_standby`.
        """
        _standby_slot_info = self._boot_control.get_slot_info(self._standby_slot)
        self._mp_control.prepare_standby_dev(
            erase_standby=erase_standby,
            fsuuid=_standby_slot_info.uuid,
        )

    def _pre_update_platform_specific(
        self, *, standby_as_ref: bool, erase_standby: bool
    ) -> None:
        """GRUB-specific pre-update: cleanup standby slot boot dir and boot cfg."""
        _boot_slot_dir = self._boot_control.get_boot_slot_dir(self._standby_slot)
        remove_file(_boot_slot_dir)
        # NOTE: a dummy `grub` is required for grub-mkconfig to work properly!
        (_boot_slot_dir / "grub").mkdir(exist_ok=True, parents=True)
        remove_file(self._boot_control.get_boot_cfg_fpath(self._standby_slot))

        # NOTE(20260521): backward compat fix when otaclient update to new otaclient
        #                 from old otaclient and then OTA failed, hands over the control
        #                 back to the old otaclient, need to also set the legacy boot
        #                 folder's OTA status file.
        _legacy_boot_compat_dir = self._boot_control._legacy_compat_dir_for_slot(
            self._boot_slots.current_slot
        )
        try:
            if _legacy_boot_compat_dir.is_dir():
                write_str_to_file_atomic(
                    _legacy_boot_compat_dir / cfg.OTA_STATUS_FNAME,
                    OTAStatus.FAILURE,
                )
        except Exception as e:
            logger.warning(
                f"pre_update: failed to also write legacy boot slot's OTA status file: {e!r}"
            )

    def _post_update_platform_specific(
        self, *, update_version: str, ota_config_files: OTAConfigFiles
    ) -> None:
        """GRUB-specific post-update: update fstab, copy boot files, and reboot to standby."""
        _kernel_ver = self._boot_control.detect_slot_kernel_ver(
            self._mp_control.standby_slot_mount_point
        )
        _active_kernel_ver = cmdhelper.get_kernel_version_via_uname()
        if not _active_kernel_ver:
            raise GrubBootControllerError(
                "failed to detect active kernel version via uname"
            )

        logger.info(
            f"found kernel installation on updated standby slot: {_kernel_ver=}"
        )

        logger.info("cleanup old kernel/initrd files from /boot root ...")
        self._boot_control.cleanup_old_boot_root_files(
            active_kernel_ver=_active_kernel_ver, standby_kernel_ver=_kernel_ver
        )

        _standby_slot_mp = self._mp_control.standby_slot_mount_point
        _standby_slot_info = self._boot_control.get_slot_info(self._standby_slot)
        _standby_slot_id = self._boot_slots.standby_slot

        # NOTE: order of function calls matters!
        with ota_errors.raise_as_ota_error(
            ota_errors.BootControlBootConfigUpdateFailed, module=__name__
        ):
            logger.info(
                f"setup boot slot dir for standby slot({_standby_slot_id=}) ..."
            )
            self._boot_control.setup_boot_slot_dir(
                _kernel_ver, slot_id=_standby_slot_id, slot_mp=_standby_slot_mp
            )

            # NOTE(20260507): wipe the legacy compat folder for the just-populated
            #                 (standby) slot. This is for handling the case of
            #                 the new image carries a Group B old otaclient.
            #                 The backward compat implemented here doesn't fully implement
            #                 the old grub boot control, so we must let the old controller
            #                 bootstraps and rebuilds its boot control setup.
            self._boot_control._wipe_legacy_compat_for_slot(_standby_slot_id)

            logger.info(
                f"setup standby slot({_standby_slot_id=}) rootfs for OTA boot ..."
            )
            self._boot_control.setup_slot_rootfs_for_ota_boot(
                slot_fsuuid=_standby_slot_info.uuid,
                slot_mp=_standby_slot_mp,
                reference_fstab=read_str_from_file(
                    replace_root(
                        boot_cfg.FSTAB_FILE_PATH,
                        cfg.CANONICAL_ROOT,
                        self._mp_control.active_slot_mount_point,
                    )
                ),
            )
            logger.info(f"setup boot cfg for standby slot({_standby_slot_id=}) ...")
            self._boot_control.setup_ota_boot_cfg_for_slot(
                _kernel_ver, slot_id=_standby_slot_id, slot_mp=_standby_slot_mp
            )

        self._install_new_ota_config_files_and_switch_boot(ota_config_files)

    def finalizing_update(self, *, chroot: str | None = None) -> NoReturn:
        cmdhelper.reboot(chroot=chroot)
