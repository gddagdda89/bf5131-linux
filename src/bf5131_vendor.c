// SPDX-License-Identifier: LGPL-2.1-or-later
#define FP_COMPONENT "bf5131-vendor"

#include "drivers_api.h"
#include <unistd.h>

enum { ENROLL_STAGES = 5, TEMPLATE_SIZE = 640000, MATCH_THRESHOLD = 60 };

struct _FpiDeviceBf5131Vendor
{
  FpDevice parent;
};

G_DECLARE_FINAL_TYPE (FpiDeviceBf5131Vendor, fpi_device_bf5131_vendor,
                      FPI, DEVICE_BF5131_VENDOR, FpDevice)
G_DEFINE_TYPE (FpiDeviceBf5131Vendor, fpi_device_bf5131_vendor, FP_TYPE_DEVICE)

static const FpIdEntry ids[] = {
  { .vid = 0x2f50, .pid = 0x0101 },
  { .vid = 0, .pid = 0 },
};

typedef struct
{
  FpDevice *device;
  GSubprocess *process;
  GSocketConnection *connection;
  GDataInputStream *output;
  gchar *input;
  GVariant *print_data;
  gboolean enroll;
  guint stages;
  guint score;
} Operation;

static void
operation_free (Operation *op)
{
  if (op->input)
    explicit_bzero (op->input, strlen (op->input));
  g_free (op->input);
  g_clear_pointer (&op->print_data, g_variant_unref);
  g_clear_object (&op->output);
  g_clear_object (&op->connection);
  g_clear_object (&op->process);
  g_clear_object (&op->device);
  g_free (op);
}

static void
fail (Operation *op, GError *error)
{
  if (op->process)
    g_subprocess_force_exit (op->process);
  fpi_device_report_finger_status (op->device, FP_FINGER_STATUS_NONE);
  fpi_device_action_error (op->device, error);
  operation_free (op);
}

static void
on_worker_finished (GObject *source, GAsyncResult *result, gpointer data)
{
  Operation *op = data;
  GError *error = NULL;

  if (op->process && !g_subprocess_wait_check_finish (G_SUBPROCESS (source), result, &error))
    {
      fail (op, error);
      return;
    }

  FpDevice *device = op->device;
  fpi_device_report_finger_status (device, FP_FINGER_STATUS_NONE);
  if (op->enroll)
    {
      FpPrint *print = NULL;
      fpi_device_get_enroll_data (device, &print);
      fpi_print_set_type (print, FPI_PRINT_RAW);
      g_object_set (print, "fpi-data", op->print_data, NULL);
      fpi_device_enroll_complete (device, g_object_ref (print), NULL);
    }
  else
    {
      fpi_device_verify_report (device,
                                op->score >= MATCH_THRESHOLD ? FPI_MATCH_SUCCESS : FPI_MATCH_FAIL,
                                NULL, NULL);
      fpi_device_verify_complete (device, NULL);
    }

  operation_free (op);
}

static void read_worker (Operation *op);

static void
on_worker_line (GObject *source, GAsyncResult *result, gpointer data)
{
  Operation *op = data;
  FpDevice *device = op->device;
  g_autoptr(GError) error = NULL;
  guint64 score;
  g_autofree gchar *line = g_data_input_stream_read_line_finish (G_DATA_INPUT_STREAM (source),
                                                               result, NULL, &error);
  if (!line)
    {
      fail (op, error ? g_steal_pointer (&error) :
            fpi_device_error_new_msg (FP_DEVICE_ERROR_GENERAL, "BF5131 helper ended early"));
      return;
    }

  if (g_str_equal (line, "N"))
    fpi_device_report_finger_status (device, FP_FINGER_STATUS_NEEDED);
  else if (g_str_equal (line, "P"))
    fpi_device_report_finger_status (device, FP_FINGER_STATUS_PRESENT);
  else if (op->enroll && g_str_equal (line, "R"))
    fpi_device_enroll_progress (device, op->stages, NULL,
                                fpi_device_retry_new (FP_DEVICE_RETRY_GENERAL));
  else if (op->enroll && line[0] == 'E' && line[1] == ' ' &&
           op->stages < ENROLL_STAGES && line[2] == '1' + op->stages && line[3] == 0)
    {
      op->stages++;
      fpi_device_enroll_progress (device, op->stages, NULL, NULL);
    }
  else if (op->enroll && op->stages == ENROLL_STAGES && g_str_has_prefix (line, "T "))
    {
      gsize size = 0;
      guint8 *decoded = g_base64_decode (line + 2, &size);
      explicit_bzero (line + 2, strlen (line + 2));
      if (size != TEMPLATE_SIZE)
        {
          g_free (decoded);
          fail (op, fpi_device_error_new (FP_DEVICE_ERROR_DATA_INVALID));
          return;
        }

      g_autoptr(GBytes) bytes = g_bytes_new_take (decoded, size);
      op->print_data = g_variant_ref_sink (g_variant_new_from_bytes (G_VARIANT_TYPE ("ay"),
                                                                   bytes, TRUE));
      if (op->process)
        g_subprocess_wait_check_async (op->process, fpi_device_get_cancellable (device),
                                       on_worker_finished, op);
      else
        on_worker_finished (NULL, NULL, op);
      return;
    }
  else if (!op->enroll && g_str_has_prefix (line, "V ") &&
           g_ascii_string_to_unsigned (line + 2, 10, 0, 100, &score, NULL))
    {
      op->score = (guint) score;
      fp_dbg ("BF5131 vendor score %u/%u", op->score, MATCH_THRESHOLD);
      if (op->process)
        g_subprocess_wait_check_async (op->process, fpi_device_get_cancellable (device),
                                       on_worker_finished, op);
      else
        on_worker_finished (NULL, NULL, op);
      return;
    }
  else
    {
      fail (op, fpi_device_error_new_msg (FP_DEVICE_ERROR_PROTO, "Unexpected BF5131 helper output"));
      return;
    }

  read_worker (op);
}

static void
read_worker (Operation *op)
{
  g_data_input_stream_read_line_async (op->output, G_PRIORITY_DEFAULT,
                                       fpi_device_get_cancellable (op->device),
                                       on_worker_line, op);
}

static void
on_input_written (GObject *source, GAsyncResult *result, gpointer data)
{
  Operation *op = data;
  GError *error = NULL;

  if (!g_output_stream_write_all_finish (G_OUTPUT_STREAM (source), result, NULL, &error))
    fail (op, error);
  else
    read_worker (op);
}

static void
start (FpDevice *device, gboolean enroll)
{
  const gchar *root = g_getenv ("BF5131_TEST_ROOT");
  const gchar *socket_path = g_getenv ("BF5131_SOCKET");
  g_autoptr(GError) error = NULL;
  Operation *op = g_new0 (Operation, 1);
  op->device = g_object_ref (device);
  op->enroll = enroll;

  if (socket_path && g_path_is_absolute (socket_path))
    {
      g_autoptr(GSocketClient) client = g_socket_client_new ();
      g_autoptr(GSocketAddress) address = g_unix_socket_address_new (socket_path);
      op->connection = g_socket_client_connect (client, G_SOCKET_CONNECTABLE (address),
                                                 fpi_device_get_cancellable (device), &error);
      if (!op->connection)
        {
          fail (op, g_steal_pointer (&error));
          return;
        }
      GOutputStream *stream = g_io_stream_get_output_stream (G_IO_STREAM (op->connection));
      const gchar *mode = enroll ? "E\n" : "V\n";
      if (!g_output_stream_write_all (stream, mode, 2, NULL, NULL, &error))
        {
          fail (op, g_steal_pointer (&error));
          return;
        }
      op->output = g_data_input_stream_new (g_io_stream_get_input_stream (G_IO_STREAM (op->connection)));
    }
  else if (geteuid () != 0 && root && g_path_is_absolute (root))
    {
      g_autofree gchar *python = g_build_filename (root, ".venv", "bin", "python", NULL);
      g_autofree gchar *runner = g_build_filename (root, "src", "bf5131-vendor-test.py", NULL);
      op->process = g_subprocess_new (G_SUBPROCESS_FLAGS_STDIN_PIPE |
                                      G_SUBPROCESS_FLAGS_STDOUT_PIPE |
                                      G_SUBPROCESS_FLAGS_STDERR_SILENCE, &error,
                                      python, runner, enroll ? "--driver-enroll" : "--driver-verify", NULL);
      if (!op->process)
        {
          fail (op, g_steal_pointer (&error));
          return;
        }
      op->output = g_data_input_stream_new (g_subprocess_get_stdout_pipe (op->process));
    }
  else
    {
      fail (op, fpi_device_error_new_msg (FP_DEVICE_ERROR_NOT_SUPPORTED,
                                          "BF5131 helper is not configured"));
      return;
    }
  if (enroll)
    {
      read_worker (op);
      return;
    }

  FpPrint *print = NULL;
  g_autoptr(GVariant) print_data = NULL;
  fpi_device_get_verify_data (device, &print);
  g_object_get (print, "fpi-data", &print_data, NULL);
  if (!print_data || !g_variant_is_of_type (print_data, G_VARIANT_TYPE ("ay")) ||
      g_variant_get_size (print_data) != TEMPLATE_SIZE)
    {
      fail (op, fpi_device_error_new (FP_DEVICE_ERROR_DATA_INVALID));
      return;
    }
  g_autofree gchar *encoded = g_base64_encode (g_variant_get_data (print_data), TEMPLATE_SIZE);
  op->input = g_strconcat (encoded, "\n", NULL);
  explicit_bzero (encoded, strlen (encoded));
  g_output_stream_write_all_async ((op->process ? g_subprocess_get_stdin_pipe (op->process) :
                                    g_io_stream_get_output_stream (G_IO_STREAM (op->connection))),
                                   op->input, strlen (op->input), G_PRIORITY_DEFAULT,
                                   fpi_device_get_cancellable (device), on_input_written, op);
}

static void
bf5131_vendor_enroll (FpDevice *device)
{
  start (device, TRUE);
}

static void
bf5131_vendor_verify (FpDevice *device)
{
  start (device, FALSE);
}

static void
bf5131_vendor_open (FpDevice *device)
{
  fpi_device_open_complete (device, NULL);
}

static void
bf5131_vendor_close (FpDevice *device)
{
  fpi_device_close_complete (device, NULL);
}

static void
fpi_device_bf5131_vendor_init (FpiDeviceBf5131Vendor *self)
{
}

static void
fpi_device_bf5131_vendor_class_init (FpiDeviceBf5131VendorClass *klass)
{
  FpDeviceClass *device = FP_DEVICE_CLASS (klass);
  device->id = "bf5131_vendor";
  device->full_name = "SynoData BF5131 (vendor matcher prototype)";
  device->type = FP_DEVICE_TYPE_USB;
  device->id_table = ids;
  device->scan_type = FP_SCAN_TYPE_PRESS;
  device->nr_enroll_stages = ENROLL_STAGES;
  device->open = bf5131_vendor_open;
  device->close = bf5131_vendor_close;
  device->enroll = bf5131_vendor_enroll;
  device->verify = bf5131_vendor_verify;
  fpi_device_class_auto_initialize_features (device);
}
