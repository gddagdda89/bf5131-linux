// SPDX-License-Identifier: LGPL-2.1-or-later
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include <libusb.h>

enum {
    VENDOR = 0x2f50,
    PRODUCT = 0x0101,
    INTERFACE = 0,
    BULK_OUT = 0x01,
    BULK_IN = 0x81,
    TIMEOUT_MS = 2000,
    WIDTH = 64,
    HEIGHT = 72,
    PIXELS = WIDTH * HEIGHT,
    FRAME_SIZE = PIXELS * 3 / 2,
    MAX_RESPONSE = 0x4810,
};

#ifdef BF5131_IMAGE_CHECK
void bf5131_inspect_image(const uint16_t *background, const uint16_t *scan,
                          unsigned width, unsigned height);
#endif

static bool transfer_exact(libusb_device_handle *handle, unsigned char endpoint,
                           unsigned char *buffer, int length)
{
    int transferred = 0;
    int result = libusb_bulk_transfer(handle, endpoint, buffer, length,
                                      &transferred, TIMEOUT_MS);
    if (result < 0 || transferred != length) {
        fprintf(stderr, "Endpoint 0x%02x: %s, %d/%d bytes\n", endpoint,
                libusb_error_name(result), transferred, length);
        return false;
    }
    return true;
}

static bool exchange(libusb_device_handle *handle, unsigned char command,
                     unsigned char *argument, unsigned char *response,
                     uint16_t *length)
{
    unsigned char request[] = {0xef, 0x01, command, 0, argument != NULL, 0};
    unsigned char header[4];
    if (!transfer_exact(handle, BULK_OUT, request, sizeof(request)) ||
        (argument && !transfer_exact(handle, BULK_OUT, argument, 1)) ||
        !transfer_exact(handle, BULK_IN, header, sizeof(header))) {
        return false;
    }

    *length = (uint16_t)(header[2] | (header[3] << 8));
    printf("Command 0x%02x: header %02x %02x, %u payload bytes\n",
           command, header[0], header[1], (unsigned)*length);
    if (*length > MAX_RESPONSE) {
        fputs("Unexpected response length\n", stderr);
        return false;
    }
    if (*length && !transfer_exact(handle, BULK_IN, response, *length)) {
        return false;
    }
    return header[1] == 0;
}

static bool capture(libusb_device_handle *handle, unsigned char mode, uint16_t pixels[PIXELS])
{
    unsigned char response[MAX_RESPONSE];
    uint16_t length;
    if (!exchange(handle, 0xfe, &mode, response, &length)) {
        return false;
    }
    if (length <= FRAME_SIZE || response[length - 1] != 0) {
        if (length) {
            fprintf(stderr, "Device did not return a frame (status 0x%02x)\n",
                    response[length - 1]);
        } else {
            fputs("Device returned no capture payload\n", stderr);
        }
        return false;
    }

    // The vendor algorithm unpacks two big-endian 12-bit samples from three bytes.
    for (size_t i = 0, j = 0; i < FRAME_SIZE; i += 3, j += 2) {
        pixels[j] = (uint16_t)((response[i] << 4) | (response[i + 1] >> 4));
        pixels[j + 1] = (uint16_t)(((response[i + 1] & 0xf) << 8) | response[i + 2]);
    }

    unsigned min = pixels[0];
    unsigned max = pixels[0];
    for (size_t i = 1; i < PIXELS; i++) {
        if (pixels[i] < min) {
            min = pixels[i];
        }
        if (pixels[i] > max) {
            max = pixels[i];
        }
    }
    printf("Capture returned %u frame bytes, candidate %u × %u range %u–%u\n",
           (unsigned)FRAME_SIZE, WIDTH, HEIGHT, min, max);
    return max > min;
}

int main(int argc, char **argv)
{
    const bool request_capture = argc == 2 && strcmp(argv[1], "--capture") == 0;
    const bool compare = argc == 2 && strcmp(argv[1], "--compare") == 0;
    const bool background = argc == 2 && strcmp(argv[1], "--background") == 0;
    const bool device_info = argc == 2 && strcmp(argv[1], "--info") == 0;
    if (argc > 2 || (argc == 2 && !request_capture && !compare && !background && !device_info)) {
        fprintf(stderr, "Usage: %s [--info | --capture | --background | --compare]\n", argv[0]);
        return 2;
    }

    libusb_context *context;
    int result = libusb_init(&context);
    if (result < 0) {
        fprintf(stderr, "libusb_init: %s\n", libusb_error_name(result));
        return 1;
    }
    libusb_device **devices;
    ssize_t count = libusb_get_device_list(context, &devices);
    if (count < 0) {
        fprintf(stderr, "libusb_get_device_list: %s\n", libusb_error_name((int)count));
        libusb_exit(context);
        return 1;
    }

    libusb_device_handle *handle = NULL;
    bool found = false;
    for (ssize_t i = 0; i < count; i++) {
        struct libusb_device_descriptor descriptor;
        if (libusb_get_device_descriptor(devices[i], &descriptor) == 0 &&
            descriptor.idVendor == VENDOR && descriptor.idProduct == PRODUCT) {
            found = true;
            printf("Found %04x:%04x at /dev/bus/usb/%03u/%03u\n", VENDOR, PRODUCT,
                   libusb_get_bus_number(devices[i]), libusb_get_device_address(devices[i]));
            result = libusb_open(devices[i], &handle);
            break;
        }
    }
    libusb_free_device_list(devices, 1);

    bool success = false;
    if (!found) {
        fputs("USB device not found\n", stderr);
    } else if (result < 0) {
        fprintf(stderr, "libusb_open: %s\n", libusb_error_name(result));
    } else {
        result = libusb_claim_interface(handle, INTERFACE);
        if (result < 0) {
            fprintf(stderr, "libusb_claim_interface: %s\n", libusb_error_name(result));
        } else {
            puts("Opened USB interface 0");
            success = true;
            if (device_info || request_capture || compare || background) {
                unsigned char response[MAX_RESPONSE];
                uint16_t length;
                success = exchange(handle, 0x04, NULL, response, &length) && length > 0;
            }
            if (success && (request_capture || compare || background)) {
                uint16_t first[PIXELS];
                success = capture(handle, background || compare ? 0xf5 : 0x01, first);
                if (success && compare) {
                    fputs("请按住指纹仪，保持手指接触，同时用另一只手按回车。\n", stdout);
                    fflush(stdout);
                    uint16_t second[PIXELS];
                    success = getchar() != EOF && capture(handle, 0x01, second);
                    if (success) {
                        unsigned changed = 0;
                        for (size_t i = 0; i < PIXELS; i++) {
                            int delta = first[i] - second[i];
                            if (delta >= 32 || delta <= -32) {
                                changed++;
                            }
                        }
                        printf("Samples changed by at least 32: %u/%u\n", changed, PIXELS);
#ifdef BF5131_IMAGE_CHECK
                        puts("已采集，可以松开。正在比较图像处理方法。");
                        bf5131_inspect_image(first, second, WIDTH, HEIGHT);
#endif
                    }
                }
            }
            libusb_release_interface(handle, INTERFACE);
        }
        libusb_close(handle);
    }
    libusb_exit(context);
    return success ? 0 : 1;
}
