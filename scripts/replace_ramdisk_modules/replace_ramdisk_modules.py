#!/usr/bin/env python3
#
# Copyright 2024, The Android Open Source Project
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

"""Repacks the ramdisk image to add kernel modules.

Unpacks a ramdisk image, extracts and replaces kernel modules from another
initramfs image, and repacks the ramdisk.
"""

import argparse
import enum
import itertools
import logging
import os
import pathlib
import shutil
import subprocess
import tempfile

logger = logging.getLogger(__name__)

_ANDROID_RAMDISK_DIR = "android_ramdisk"
_KERNEL_RAMDISK_DIR = "kernel_ramdisk"
# An arbitrary kernel version to pass to depmod.
_KERNEL_VERSION = "0.0"
# A path where depmod will search for modules to process.
_DEPMOD_SEARCH_PATH = os.path.join("lib/modules", _KERNEL_VERSION)
# The absolute path where Android looks for modules.
_ANDROID_MODULES_ABS_PATH = "/lib/modules"

_KNOWN_MODULES_FILES = [
    "modules.alias",
    "modules.dep",
    "modules.softdep",
    "modules.devname",
]


def _parse_args():
    """Parse command-line options."""
    parser = argparse.ArgumentParser(
        description="Repacks ramdisk image with modules from --kernel-ramdisk",
    )

    parser.add_argument("--depmod", help="path to the depmod binary", required=True)

    parser.add_argument(
        "--android-ramdisk", help="filename of input android ramdisk", required=True
    )
    parser.add_argument(
        "--kernel-ramdisk",
        help="filename of ramdisk to extract kernel modules from, "
        "or the path of an existing directory containing the modules",
        required=True,
    )
    parser.add_argument(
        "--output-ramdisk", help="filename of repacked ramdisk", required=True
    )
    parser.add_argument(
        "--override-modules-load",
        help="replace the modules.load file in ramdisk with an override",
        required=False,
    )
    parser.add_argument(
        "--optional-module",
        action="append",
        help="module to include in repacked ramdisk but not in modules.load",
        default=[],
        required=False,
    )
    parser.add_argument(
        "--use-ramdisk-nodelist",
        help="replace the modules.load file in ramdisk with an override",
        required=False,
        nargs="?",
        const="",
        default="",
    )

    return parser.parse_args()


class RamdiskFormat(enum.Enum):
    """Enum class for different ramdisk compression formats."""

    LZ4 = 1
    GZIP = 2


# Based on system/tools/mkbootimg/repack_bootimg.py
class RamdiskImage:
    """A class that supports packing/unpacking a ramdisk."""

    def __init__(self, ramdisk_img, directory, allow_dir):
        # The caller gave us a directory instead of an image
        # Assume it's already been extracted.
        if os.path.isdir(ramdisk_img):
            if not allow_dir:
                raise RuntimeError(f"Directory not allowed for image {ramdisk_img}")

            self._ramdisk_img = None
            self._ramdisk_format = None
            self._ramdisk_dir = ramdisk_img
            return

        self._ramdisk_img = ramdisk_img
        self._ramdisk_format = None
        self._ramdisk_dir = directory

        self._unpack()

    def _unpack(self):
        """Unpacks the ramdisk."""
        # The compression format might be in 'lz4' or 'gzip' format,
        # trying lz4 first.
        for compression_type, compression_util in [
            (RamdiskFormat.LZ4, "lz4"),
            (RamdiskFormat.GZIP, "gzip"),
        ]:

            # Command arguments:
            #   -d: decompression
            #   -c: write to stdout
            decompression_cmd = [compression_util, "-d", "-c", self._ramdisk_img]

            try:
                decompressed_result = subprocess.run(
                    decompression_cmd, check=False, capture_output=True
                )
            except FileNotFoundError:
                logger.warning(
                    "Could not find compression tool %s, skipping.", compression_util
                )
                continue

            if decompressed_result.returncode == 0:
                self._ramdisk_format = compression_type
                break

        if self._ramdisk_format is not None:
            # toybox cpio arguments:
            #   -i: extract files from stdin
            #   -d: create directories if needed
            #   -u: override existing files
            cpio_run = subprocess.run(
                ["toybox", "cpio", "-idu"],
                check=False,
                input=decompressed_result.stdout,
                cwd=self._ramdisk_dir,
                capture_output=True,
            )
            if (
                cpio_run.returncode != 0
                and b"Operation not permitted" not in cpio_run.stderr
            ):
                raise RuntimeError(f"cpio failed:\n{cpio_run.stderr}")

            print(
                f"=== Unpacked ramdisk: '{self._ramdisk_img}' at "
                f"'{self._ramdisk_dir}' ==="
            )
        else:
            raise RuntimeError("Failed to decompress ramdisk.")

    def repack(self, out_ramdisk_file, ramdisk_nodelist):
        """Repacks a ramdisk from self._ramdisk_dir.

        Args:
            out_ramdisk_file: the output ramdisk file to save.
        """
        compression_cmd = ["lz4", "-l", "-12", "--favor-decSpeed"]
        if self._ramdisk_format == RamdiskFormat.GZIP:
            compression_cmd = ["gzip"]

        print("Repacking ramdisk, which might take a few seconds ...")

        mkbootfs_cmd = ["mkbootfs", self._ramdisk_dir]

        if ramdisk_nodelist.strip():
            node_list_path = os.path.join(self._ramdisk_dir, ramdisk_nodelist)
            mkbootfs_cmd.append("-n")
            mkbootfs_cmd.append(node_list_path)

        mkbootfs_result = subprocess.run(
            mkbootfs_cmd, check=True, capture_output=True
        )

        with open(out_ramdisk_file, "wb") as output_fd:
            subprocess.run(
                compression_cmd,
                check=True,
                input=mkbootfs_result.stdout,
                stdout=output_fd,
            )

        print(f"=== Repacked ramdisk: '{out_ramdisk_file}' ===")

    @property
    def ramdisk_dir(self):
        """Returns the internal ramdisk dir."""
        return self._ramdisk_dir

    def get_modules(self, optional_modules: list[str] | None = None):
        """Returns the list of modules used in this ramdisk."""
        modules_file_path = os.path.join(self._ramdisk_dir, "lib/modules/modules.load")
        with open(modules_file_path, "r", encoding="utf-8") as modules_file:
            modules = [line.strip() for line in modules_file]

        if optional_modules:
            modules += optional_modules

        # dict.fromkeys() removes duplicates but preserves the order
        return list(dict.fromkeys(modules))


    def write_modules(self, modules, optional_modules: list[str] | None = None):
        """Writes the list of modules used in this ramdisk.
           Optional modules are kept out of modules.load.
        """
        modules_file_path = os.path.join(self._ramdisk_dir, "lib/modules/modules.load")
        with open(modules_file_path, "w", encoding="utf-8") as modules_file:
            for module in modules:
                if optional_modules and module in optional_modules:
                    continue
                modules_file.write(f"{module}\n")


def _replace_path(filename, old_path, new_path):
    with open(filename, "r") as file:
        content = file.read()

    content = content.replace(old_path, new_path)

    with open(filename, "w") as file:
        file.write(content)


def _replace_modules(
    depmod,
    dest_ramdisk,
    src_ramdisk,
    override_modules_load,
    optional_modules,
):
    # A temporary place to put modules. Written into the .dep file and rewritten later.
    temp_subpath = "temp_subpath"
    """Replace any modules in dest_ramdisk with modules from src_ramdisk"""
    src_dir = pathlib.Path(src_ramdisk.ramdisk_dir)
    with tempfile.TemporaryDirectory() as temp_dir:
        dest_mod_dir = os.path.join(dest_ramdisk.ramdisk_dir, "lib/modules")
        temp_mod_dir = os.path.join(temp_dir, _DEPMOD_SEARCH_PATH, temp_subpath)

        # Replace the modules.load file with a new one if the caller gave it
        if override_modules_load:
            dest_modules_load = os.path.join(
                dest_ramdisk.ramdisk_dir, "lib/modules", "modules.load"
            )
            shutil.copy(override_modules_load, dest_modules_load)

            # Check if there is already a modules.load file
            matches = list(src_dir.glob("**/modules.load"))
            if len(matches) > 1:
                raise RuntimeError("Unexpected modules.load in kernel build")

        updated_modules = []
        for module in dest_ramdisk.get_modules(optional_modules):
            matches = list(src_dir.glob(f"**/{module}"))
            if len(matches) > 1:
                raise RuntimeError(f"Found multiple candidates for module {module}")

            # Ramdisks produced by Android have all the modules under /lib/modules
            dest_base_module = os.path.join(dest_mod_dir, os.path.basename(module))
            if os.path.exists(dest_base_module):
                os.remove(dest_base_module)

            dest_module = os.path.join(dest_mod_dir, module)
            temp_module = os.path.join(temp_mod_dir, module)
            if len(matches) == 0:
                logger.warning(
                    "Could not find module %s, deleting this module.", module
                )
                if os.path.exists(dest_module):
                    os.remove(dest_module)
                continue

            os.makedirs(os.path.dirname(temp_module), exist_ok=True)

            # Copy for the destination ramdisk
            shutil.copy(matches[0], dest_module)
            # Copy for depmod to generate modules.dep
            shutil.copy(matches[0], temp_module)

            updated_modules.append(module)

        depmod_result = subprocess.run(
            [depmod, "--basedir", temp_dir, _KERNEL_VERSION],
            check=True,
            capture_output=True,
        )

        # Depmod emits `temp_subpath/foo.ko: temp_subpath/bar.ko`,
        # we rewrite it as `/lib/modules/foo.ko: /lib/modules/bar.ko`,
        # which is what Android expects.
        _replace_path(
            os.path.join(temp_dir, _DEPMOD_SEARCH_PATH, "modules.dep"),
            temp_subpath,
            _ANDROID_MODULES_ABS_PATH,
        )

        # Copy the depmod output files over to the destination ramdisk.
        for file in _KNOWN_MODULES_FILES:
            src_file = os.path.join(temp_dir, _DEPMOD_SEARCH_PATH, file)
            dest_file = os.path.join(dest_ramdisk.ramdisk_dir, "lib/modules", file)
            shutil.copy(src_file, dest_file)

        dest_ramdisk.write_modules(updated_modules, optional_modules)


def main():
    """Parse arguments and repack ramdisk image."""
    args = _parse_args()
    with tempfile.TemporaryDirectory() as temp_dir:
        android_ramdisk = os.path.join(temp_dir, _ANDROID_RAMDISK_DIR)
        os.mkdir(android_ramdisk)
        kernel_ramdisk = os.path.join(temp_dir, _KERNEL_RAMDISK_DIR)
        os.mkdir(kernel_ramdisk)
        android_ramdisk = RamdiskImage(
            args.android_ramdisk,
            android_ramdisk,
            allow_dir=False,
        )
        kernel_ramdisk = RamdiskImage(
            args.kernel_ramdisk,
            kernel_ramdisk,
            allow_dir=True,
        )
        _replace_modules(
            args.depmod,
            android_ramdisk,
            kernel_ramdisk,
            args.override_modules_load,
            args.optional_module,
        )
        android_ramdisk.repack(args.output_ramdisk, args.use_ramdisk_nodelist)


if __name__ == "__main__":
    main()
