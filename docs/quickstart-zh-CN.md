# BF5131 Linux 快速开始

本项目针对 USB ID 为 `2f50:0101` 的 SynoData BF5131。已在一台运行 CachyOS 的机械革命 Z2 Air 上完成采集、录入和验证。当前可运行独立测试，系统级 fprintd、登录和 sudo 集成仍待实现。

## 构建

```sh
sudo pacman -S --needed base-devel acl usbutils git python clang lld llvm curl libarchive libusb glib2-devel libgusb cairo wine
./scripts/build.sh
./scripts/prepare-vendor.sh
```

构建产物在 `.build/`，Python 工具使用仓库自己的 `.venv`。厂商 DLL 从微软目录下载，并在运行前校验哈希。

## 实机测试

```sh
lsusb -d 2f50:0101
.build/bin/bf5131-probe --info
```

如果看到 `LIBUSB_ERROR_ACCESS`，按 `lsusb` 的实际总线号和设备号替换以下示例中的 `001/006`。

```sh
sudo setfacl -m "u:$USER:rw" /dev/bus/usb/001/006
```

以普通用户运行测试。

```sh
.venv/bin/python src/bf5131-vendor-test.py --self-test
BF5131_TEST_ROOT="$PWD" .build/bin/check-vendor --enroll-verify
```

先放开传感器，看到「请按下」再按住，看到「请松开」就松开。录入和第二步用同一根手指，第三步才换另一根。模板会在测试进程内序列化并重新载入，验证会启动独立的匹配进程。

[实测范围和实现细节](implementation.md)
