# Implementation and validation

## Transport and image layout

The device exposes interface 0 with bulk OUT endpoint `0x01` and bulk IN endpoint `0x81`. A request starts with `ef 01`, a command byte, a reserved byte, and a two-byte little-endian argument length. If an argument is present, the host sends it in a second transfer. The four-byte response header echoes the command and carries a status byte and a little-endian payload length.

| Command | Argument | Observed response |
| --- | --- | --- |
| `04` | None | 32 bytes of device information |
| `fe` | `01` | 6,912 image bytes and a success byte when touched. A single `01` status byte when uncovered. |
| `fe` | `f5` | 6,935 bytes when uncovered, including the reference frame and status |

Two 12-bit samples are packed in every three bytes. The experimental image driver reorders each row's eight banks before background correction. On a 64 × 72 frame, the tested preprocessing variants yielded at most six NBIS minutiae, and the matching runs typically yielded one or two. This libfprint build's Bozorth3 matcher requires at least ten in each sample. [NIST NBIS overview](https://www.nist.gov/services-resources/software/nist-biometric-image-software-nbis)

## Vendor matching

The Windows engine recognizes the original packed capture and background frames. The worker runs the exact SynoData 1.0.0.6 engine under Wine in a separate unprivileged process. A bounded pipe protocol carries packed frames, return codes, and the test template. Two internal engine entry points are version-specific, so the runner requires both DLLs to match the known SHA-256 digests.

The `bf5131_vendor` driver calls this worker through the Python helper and stores its opaque template as a libfprint raw print. The libfprint test harness serializes and restores the print in memory. It then launches a new matcher process for each verification. The image-only driver and vendor-matcher driver use separate builds because both match the same VID:PID.

## What was exercised

- USB discovery and device information on CachyOS.
- Background and touch captures on one BF5131.
- Rejection of a synthetic blank frame by the vendor worker.
- Standalone enrollment and repeated same-finger and different-finger verification.
- Local libfprint enrollment and verification across matcher processes.

System packaging, D-Bus service integration, suspend/resume, and production authentication reliability need further validation. The local vendor driver requires an explicit test root and runs only as an unprivileged user.

## Experimental local socket bridge

The optional socket bridge separates the libfprint process from the process that opens the sensor and runs Wine. Start it as the same unprivileged user that runs the test. The socket is created with mode 0600, the server verifies the connecting UID, and operations are serialized. Stop the bridge with Ctrl+C.

```sh
.venv/bin/python src/bf5131-socket.py "$PWD/.build/test.sock"
```

In a second terminal, run the local libfprint harness.

```sh
BF5131_SOCKET="$PWD/.build/test.sock" .build/bin/check-vendor --enroll-verify
```

On the test machine, enrollment, same-finger verification, and different-finger rejection passed through the socket bridge. Several enrollment stages required retries. This bridge currently uses project-local paths and accepts the server's own UID. System fprintd integration needs an independently managed service account and a root-controlled endpoint, packaging, and service-level testing before installation.

## Native SIFT feasibility experiment

`src/bf5131-sift-experiment.py` uses OpenCV SIFT and a geometric consistency check on six fresh captures. Install the optional dependencies in the project virtual environment with `.venv/bin/python -m pip install opencv-python-headless`, then run the script as an unprivileged user. Samples and descriptors remain in memory.

On one BF5131, four impressions of the same finger produced 38, 21, and 5 geometrically consistent correspondences against the first impression. Two impressions of a second finger produced 0 and 2. This experiment is inspired by [SIGFM](https://github.com/goodix-fp-linux-dev/sigfm), and uses a different geometric estimator. It does not implement SIGFM's full algorithm.

These six captures do not establish an authentication threshold or false-accept rate. Further evaluation across fingers, positions, pressure, sessions, and devices is needed before connecting a native matcher to authentication.
