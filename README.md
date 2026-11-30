# SynoData BF5131 on Linux

Experimental Linux support for the SynoData BF5131 USB fingerprint sensor, **VID:PID `2f50:0101`**. The prototype captures fingerprint images over USB and uses the matching engine shipped with the SynoData Windows driver, hosted in an unprivileged Wine process. A local libfprint build exposes enrollment and verification through the standard libfprint API.

[中文快速开始](docs/quickstart-zh-CN.md) · [Driver and validation notes](docs/implementation.md)

## Hardware validation

| Test | Result on a MECHREVO Z2 Air (GK5CM6X), running CachyOS |
| --- | --- |
| USB device information and image capture | Passed. Captured 64 × 72 pixels with 12 bits per sample. |
| Standalone vendor matcher | Five enrollment scans accepted. Two same-finger checks scored 100/100 and two different-finger checks scored 0/100. |
| Local libfprint with a serialized and restored template | Same-finger check scored 100/100 and different-finger check scored 0/100. Enrollment and verification ran in separate matcher processes. |

The acceptance threshold in these tests was **60**, as used in the examined vendor adapter. These observations cover one physical sensor and a small number of scans. System integration with fprintd, PAM, and desktop login remains experimental work.

## Build

Use x86-64 Linux. The following packages provide the build and runtime dependencies on Arch Linux and CachyOS.

```sh
sudo pacman -S --needed base-devel acl usbutils git python clang lld llvm curl libarchive libusb glib2-devel libgusb cairo wine
./scripts/build.sh
./scripts/prepare-vendor.sh
```

`build.sh` creates a project-local Python virtual environment, checks out [the pinned libfprint revision](https://github.com/Zeanon/libfprint/tree/a7f5a43826462b1043c8b3704e11e17d031b0ee6), and builds two independent libraries under `.build/`. Use `./scripts/build.sh --probe-only` to build just the libusb probe. `prepare-vendor.sh` downloads the exact driver CAB from Microsoft Update Catalog and verifies its SHA-256 before extracting the two DLLs used by the matcher. The Windows worker uses offsets specific to that version, and the Python runner verifies both DLLs before loading them. [Microsoft Update Catalog entry](https://www.catalog.update.microsoft.com/ScopedViewInline.aspx?updateid=e98723e6-977f-42a3-adf8-6ec9ed5d1070)

## Test a device

Confirm the VID:PID and note the USB bus and device numbers.

```sh
lsusb -d 2f50:0101
.build/bin/bf5131-probe --info
```

If opening the device returns `LIBUSB_ERROR_ACCESS`, grant your account temporary access to the current USB node. For example, if `lsusb` says bus 001 and device 006, use the command below. Update both numbers if the device is enumerated again.

```sh
sudo setfacl -m "u:$USER:rw" /dev/bus/usb/001/006
```

Run the matcher self-test, then run enrollment and verification as your normal user.

```sh
.venv/bin/python src/bf5131-vendor-test.py --self-test
BF5131_TEST_ROOT="$PWD" .build/bin/check-vendor --enroll-verify
```

The test prompts are in Chinese. Start with the sensor uncovered. Use one finger for enrollment and the first verification, then a different finger for the final verification. Hold contact until the program asks you to lift. Templates and samples are kept in process memory for this test. Wine uses a project-local prefix. Set `BF5131_WINE` to a Wine executable path to select a different installation.

The optional image diagnostic compares feature counts from one contact frame.

```sh
.build/bin/bf5131-image-check --compare
```

Start uncovered, then hold your finger on the sensor while pressing Enter with your other hand. The report contains feature counts and image statistics.

## License

Project code is licensed under LGPL-2.1-or-later. The vendor driver and matching DLLs are obtained separately from Microsoft Update Catalog. [License text](LICENSE)
