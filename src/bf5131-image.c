// SPDX-License-Identifier: LGPL-2.1-or-later
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#include "fpi-image.h"

typedef struct {
    GMainLoop *loop;
    unsigned count;
} Detection;

static void detected(GObject *source, GAsyncResult *result, gpointer data)
{
    Detection *detection = data;
    FpImage *image = FP_IMAGE(source);
    g_autoptr(GError) error = NULL;

    if (fp_image_detect_minutiae_finish(image, result, &error)) {
        GPtrArray *points = fp_image_get_minutiae(image);
        detection->count = points ? points->len : 0;
    }
    g_main_loop_quit(detection->loop);
}

static unsigned count_points(const double *pixels, unsigned width, unsigned height, double zoom,
                             gboolean invert, double crop_low, double crop_high)
{
    unsigned scaled_width = (unsigned)(width * zoom);
    unsigned scaled_height = (unsigned)(height * zoom);
    g_autoptr(FpImage) image = fp_image_new(scaled_width, scaled_height);

    if (crop_low == crop_high)
        return 0;

    for (unsigned y = 0; y < scaled_height; y++) {
        for (unsigned x = 0; x < scaled_width; x++) {
            double fy = MIN(y / zoom, height - 1);
            double fx = MIN(x / zoom, width - 1);
            unsigned x0 = (unsigned)fx, y0 = (unsigned)fy;
            unsigned x1 = MIN(x0 + 1, width - 1), y1 = MIN(y0 + 1, height - 1);
            double dx = fx - x0, dy = fy - y0;
            double top = pixels[y0 * width + x0] * (1 - dx) + pixels[y0 * width + x1] * dx;
            double bottom = pixels[y1 * width + x0] * (1 - dx) + pixels[y1 * width + x1] * dx;
            double sample = top * (1 - dy) + bottom * dy;
            unsigned gray = CLAMP((sample - crop_low) * 255 / (crop_high - crop_low), 0, 255);
            image->data[y * scaled_width + x] = invert ? 255 - gray : gray;
        }
    }

    g_autoptr(GMainLoop) loop = g_main_loop_new(NULL, FALSE);
    Detection detection = { .loop = loop };
    fp_image_detect_minutiae(image, NULL, detected, &detection);
    g_main_loop_run(loop);
    return detection.count;
}

static int compare_double(const void *a, const void *b)
{
    double lhs = *(const double *)a, rhs = *(const double *)b;
    return (lhs > rhs) - (lhs < rhs);
}

static void measure(const char *label, const double *pixels, unsigned width, unsigned height,
                    gboolean trim)
{
    unsigned size = width * height;
    g_autofree double *sorted = g_memdup2(pixels, size * sizeof(*pixels));
    qsort(sorted, size, sizeof(*sorted), compare_double);
    unsigned edge = trim ? size / 50 : 0;
    const double zooms[] = { 1.0, 1.5, 2.0, 3.0 };

    for (unsigned i = 0; i < G_N_ELEMENTS(zooms); i++) {
        unsigned normal = count_points(pixels, width, height, zooms[i], FALSE,
                                       sorted[edge], sorted[size - 1 - edge]);
        unsigned inverse = count_points(pixels, width, height, zooms[i], TRUE,
                                        sorted[edge], sorted[size - 1 - edge]);
        printf("%s，%.1f 倍，常规 %u 点，反色 %u 点\n", label, zooms[i], normal, inverse);
    }
}

void bf5131_inspect_image(const uint16_t *background, const uint16_t *scan,
                          unsigned width, unsigned height)
{
    unsigned size = width * height;
    g_autofree double *raw = g_new(double, size);
    g_autofree double *corrected = g_new(double, size);
    g_autofree double *local = g_new(double, size);

    for (unsigned y = 0; y < height; y++) {
        for (unsigned x = 0; x < width; x++) {
            unsigned source = y * width + (x % 8) * (width / 8) + x / 8;
            raw[y * width + x] = scan[source];
            corrected[y * width + x] = background[source] - scan[source];
        }
    }

    corrected[0] = corrected[width];
    for (unsigned x = 8; x < width; x += 8)
        corrected[x] = (corrected[x - 1] + corrected[width + x]) / 2;
    for (unsigned x = 1; x < width; x += 8)
        corrected[x] = (corrected[x + 1] + corrected[width + x]) / 2;

    for (int y = 0; y < (int)height; y++) {
        for (int x = 0; x < (int)width; x++) {
            double sum = 0, squares = 0;
            unsigned count = 0;
            for (int row = MAX(0, y - 7); row <= MIN((int)height - 1, y + 7); row++) {
                for (int col = MAX(0, x - 7); col <= MIN((int)width - 1, x + 7); col++) {
                    double value = corrected[row * width + col];
                    sum += value;
                    squares += value * value;
                    count++;
                }
            }
            double mean = sum / count;
            double variance = squares / count - mean * mean;
            local[y * width + x] = (corrected[y * width + x] - mean) / sqrt(MAX(variance, 100));
        }
    }

    measure("原始图像", raw, width, height, TRUE);
    measure("背景校正", corrected, width, height, FALSE);
    measure("背景校正并截断极值", corrected, width, height, TRUE);
    measure("局部对比度校正", local, width, height, TRUE);
}
