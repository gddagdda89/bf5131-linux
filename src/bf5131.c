// SPDX-License-Identifier: LGPL-2.1-or-later
#define FP_COMPONENT "bf5131"

#include "drivers_api.h"

enum
{
  WIDTH = 64,
  HEIGHT = 72,
  PIXELS = WIDTH * HEIGHT,
  FRAME_SIZE = PIXELS * 3 / 2,
  BACKGROUND_SIZE = 6935,
  TIMEOUT_MS = 1000,
};

struct _FpiDeviceBf5131
{
  FpImageDevice parent;
  GSource *poll;
  gboolean awaiting_release;
  guint16 background[PIXELS];
};

G_DECLARE_FINAL_TYPE (FpiDeviceBf5131, fpi_device_bf5131, FPI, DEVICE_BF5131, FpImageDevice)
G_DEFINE_TYPE (FpiDeviceBf5131, fpi_device_bf5131, FP_TYPE_IMAGE_DEVICE)

static const FpIdEntry ids[] = {
  { .vid = 0x2f50, .pid = 0x0101 },
  { .vid = 0, .pid = 0 },
};

static gboolean
transfer (FpDevice *dev, guint8 endpoint, guint8 *buffer, gsize length, GError **error)
{
  gsize actual = 0;

  if (!g_usb_device_bulk_transfer (fpi_device_get_usb_device (dev), endpoint, buffer,
                                  length, &actual, TIMEOUT_MS,
                                  fpi_device_get_cancellable (dev), error))
    return FALSE;
  if (actual == length)
    return TRUE;

  *error = fpi_device_error_new_msg (FP_DEVICE_ERROR_PROTO, "Short BF5131 USB transfer");
  return FALSE;
}

static gboolean
request (FpDevice *dev, guint8 command, guint8 *mode,
         guint8 *response, gsize capacity, guint *length, GError **error)
{
  guint8 packet[] = { 0xef, 0x01, command, 0, mode != NULL, 0 };
  guint8 header[4];

  if (!transfer (dev, 0x01, packet, sizeof (packet), error) ||
      (mode && !transfer (dev, 0x01, mode, 1, error)) ||
      !transfer (dev, 0x81, header, sizeof (header), error))
    return FALSE;

  *length = header[2] | (header[3] << 8);
  if (*length > capacity)
    {
      *error = fpi_device_error_new_msg (FP_DEVICE_ERROR_PROTO, "Oversized BF5131 response");
      return FALSE;
    }

  if (*length && !transfer (dev, 0x81, response, *length, error))
    return FALSE;

  if (header[0] == command && header[1] == 0)
    return TRUE;

  *error = fpi_device_error_new_msg (FP_DEVICE_ERROR_PROTO, "Unexpected BF5131 reply header");
  return FALSE;
}

static void
unpack (const guint8 *packed, guint16 *pixels)
{
  for (guint i = 0, j = 0; j < PIXELS; i += 3, j += 2)
    {
      pixels[j] = (packed[i] << 4) | (packed[i + 1] >> 4);
      pixels[j + 1] = ((packed[i + 1] & 0xf) << 8) | packed[i + 2];
    }
}

static FpImage *
make_image (FpiDeviceBf5131 *self, const guint8 *response)
{
  guint16 pixels[PIXELS];
  gint corrected[PIXELS];

  unpack (response, pixels);
  /* Each row arrives in eight interleaved banks of eight samples. */
  for (guint y = 0; y < HEIGHT; y++)
    for (guint x = 0; x < WIDTH; x++)
      {
        guint source = y * WIDTH + (x % 8) * 8 + x / 8;
        corrected[y * WIDTH + x] = self->background[source] - pixels[source];
      }

  /* Replace the first two samples in each bank on the sensor's top row. */
  corrected[0] = corrected[WIDTH];
  for (guint x = 8; x < WIDTH; x += 8)
    corrected[x] = (corrected[x - 1] + corrected[WIDTH + x]) / 2;
  for (guint x = 1; x < WIDTH; x += 8)
    corrected[x] = (corrected[x + 1] + corrected[WIDTH + x]) / 2;

  gint low = G_MAXINT, high = G_MININT;
  for (guint i = 0; i < PIXELS; i++)
    {
      low = MIN (low, corrected[i]);
      high = MAX (high, corrected[i]);
    }

  if (low == high)
    return NULL;

  FpImage *image = fp_image_new (WIDTH, HEIGHT);
  for (guint i = 0; i < PIXELS; i++)
    image->data[i] = (corrected[i] - low) * 255 / (high - low);

  return image;
}

static void
poll_sensor (FpDevice *dev, gpointer user_data)
{
  FpiDeviceBf5131 *self = FPI_DEVICE_BF5131 (dev);
  FpImageDevice *image_dev = FP_IMAGE_DEVICE (dev);
  guint8 response[BACKGROUND_SIZE];
  guint8 mode = 0x01;
  guint length;
  g_autoptr(GError) error = NULL;

  self->poll = NULL;
  if (!request (dev, 0xfe, &mode, response, sizeof (response), &length, &error))
    {
      fpi_image_device_session_error (image_dev, g_steal_pointer (&error));
      return;
    }

  gboolean absent = length == 1 && response[0] == 1;
  gboolean frame = length == FRAME_SIZE + 1 && response[FRAME_SIZE] == 0;
  if (!absent && !frame)
    {
      fpi_image_device_session_error (image_dev, fpi_device_error_new_msg (
                                       FP_DEVICE_ERROR_PROTO, "Unexpected BF5131 scan response"));
      return;
    }

  if (self->awaiting_release && absent)
    fpi_image_device_report_finger_status (image_dev, FALSE);
  else if (!self->awaiting_release && frame)
    {
      FpImage *image = make_image (self, response);

      fpi_image_device_report_finger_status (image_dev, TRUE);
      if (image)
        fpi_image_device_image_captured (image_dev, image);
      else
        fpi_image_device_retry_scan (image_dev, FP_DEVICE_RETRY_GENERAL);
    }
  else
    self->poll = fpi_device_add_timeout (dev, 100, poll_sensor, NULL, NULL);
}

static void
bf5131_open (FpImageDevice *dev)
{
  GError *error = NULL;
  g_usb_device_claim_interface (fpi_device_get_usb_device (FP_DEVICE (dev)), 0, 0, &error);
  fpi_image_device_open_complete (dev, error);
}

static void
bf5131_close (FpImageDevice *dev)
{
  GError *error = NULL;
  g_usb_device_release_interface (fpi_device_get_usb_device (FP_DEVICE (dev)), 0, 0, &error);
  fpi_image_device_close_complete (dev, error);
}

static void
bf5131_activate (FpImageDevice *dev)
{
  FpiDeviceBf5131 *self = FPI_DEVICE_BF5131 (dev);
  g_autoptr(GError) error = NULL;
  guint8 response[BACKGROUND_SIZE];
  guint8 mode = 0xf5;
  guint length;

  if (request (FP_DEVICE (dev), 0xfe, &mode, response, sizeof (response), &length, &error))
    {
      if (length == BACKGROUND_SIZE && response[length - 1] == 0)
        unpack (response, self->background);
      else if (length == 1 && response[0] == 2)
        {
          fpi_image_device_activate_complete (dev, fpi_device_retry_new (FP_DEVICE_RETRY_REMOVE_FINGER));
          return;
        }
      else
        error = fpi_device_error_new_msg (FP_DEVICE_ERROR_PROTO, "Unexpected BF5131 background response");
    }

  fpi_image_device_activate_complete (dev, g_steal_pointer (&error));
}

static void
bf5131_deactivate (FpImageDevice *dev)
{
  FpiDeviceBf5131 *self = FPI_DEVICE_BF5131 (dev);

  g_clear_pointer (&self->poll, g_source_destroy);
  fpi_image_device_deactivate_complete (dev, NULL);
}

static void
bf5131_change_state (FpImageDevice *dev, FpiImageDeviceState state)
{
  FpiDeviceBf5131 *self = FPI_DEVICE_BF5131 (dev);

  if (state == FPI_IMAGE_DEVICE_STATE_AWAIT_FINGER_ON ||
      state == FPI_IMAGE_DEVICE_STATE_AWAIT_FINGER_OFF)
    {
      self->awaiting_release = state == FPI_IMAGE_DEVICE_STATE_AWAIT_FINGER_OFF;
      self->poll = fpi_device_add_timeout (FP_DEVICE (dev), 100, poll_sensor, NULL, NULL);
    }
}

static void
fpi_device_bf5131_init (FpiDeviceBf5131 *self)
{
}

static void
fpi_device_bf5131_class_init (FpiDeviceBf5131Class *klass)
{
  FpDeviceClass *device = FP_DEVICE_CLASS (klass);
  FpImageDeviceClass *image = FP_IMAGE_DEVICE_CLASS (klass);

  device->id = "bf5131";
  device->full_name = "SynoData BF5131";
  device->type = FP_DEVICE_TYPE_USB;
  device->id_table = ids;
  device->scan_type = FP_SCAN_TYPE_PRESS;
  image->img_open = bf5131_open;
  image->img_close = bf5131_close;
  image->activate = bf5131_activate;
  image->deactivate = bf5131_deactivate;
  image->change_state = bf5131_change_state;
}
