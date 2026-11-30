// SPDX-License-Identifier: LGPL-2.1-or-later
#include <stdio.h>
#include <string.h>

#include <fprint.h>

typedef struct
{
  const char *touch_prompt;
  FpFingerStatusFlags previous;
} Prompts;

static gboolean
cancel_on_timeout (gpointer data)
{
  g_cancellable_cancel (G_CANCELLABLE (data));
  return G_SOURCE_CONTINUE;
}

static void
finger_status_changed (FpDevice *device, GParamSpec *property, gpointer data)
{
  (void) property;
  Prompts *prompts = data;
  FpFingerStatusFlags status = fp_device_get_finger_status (device);
  if ((status & FP_FINGER_STATUS_PRESENT) && !(prompts->previous & FP_FINGER_STATUS_PRESENT))
    puts ("已采集，请松开手指。");
  else if ((status & FP_FINGER_STATUS_NEEDED) && !(prompts->previous & FP_FINGER_STATUS_NEEDED))
    puts (prompts->touch_prompt);
  prompts->previous = status;
}

static void
enroll_progress (FpDevice *device, gint completed, FpPrint *partial,
                 gpointer data, GError *error)
{
  (void) partial;
  (void) data;

  if (error)
    printf ("第 %d 次扫描需要重试，请松开后按提示重试。\n", completed + 1);
  else
    printf ("录入进度：已通过 %d/%d 次扫描。\n",
            completed, fp_device_get_nr_enroll_stages (device));
}

static gboolean
verify (FpDevice *device, FpPrint *enrolled, GCancellable *cancel,
        gboolean *match, GError **error)
{
  for (unsigned attempt = 0; attempt < 3; attempt++)
    {
      if (fp_device_verify_sync (device, enrolled, cancel, NULL, NULL, match, NULL, error))
        return TRUE;
      if ((*error)->domain != FP_DEVICE_RETRY || attempt == 2)
        return FALSE;

      g_clear_error (error);
      puts ("这次图像特征不足，请松开手指，等下一条提示后再试。");
    }
  return FALSE;
}

static int
run_check (FpDevice *device, const char *mode, GCancellable *cancel,
           Prompts *prompts, GError **error)
{
  if (strcmp (mode, "--open") == 0)
    return 0;

  if (strcmp (mode, "--capture") == 0)
    {
      puts ("请先放开传感器，等到提示再按。");
      g_autoptr(FpImage) image = fp_device_capture_sync (device, TRUE, cancel, error);
      if (!image)
        return 1;

      GPtrArray *minutiae = fp_image_get_minutiae (image);
      printf ("图像：%d × %d，提取到 %u 个特征点。\n",
              fp_image_get_width (image), fp_image_get_height (image),
              minutiae ? minutiae->len : 0);
      return 0;
    }

  g_autoptr(FpPrint) blank = g_object_ref_sink (fp_print_new (device));

  puts ("第一步：录入。请先放开传感器，随后反复按下并松开同一根手指。");
  prompts->touch_prompt = "请按下你要录入的同一根手指。";
  g_autoptr(FpPrint) enrolled = fp_device_enroll_sync (device, blank, cancel,
                                                       enroll_progress, NULL, error);
  if (!enrolled)
    return 1;

  g_autofree guchar *serialized = NULL;
  gsize serialized_size;
  if (!fp_print_serialize (enrolled, &serialized, &serialized_size, error))
    return 1;
  g_autoptr(FpPrint) restored = fp_print_deserialize (serialized, serialized_size, error);
  if (!restored)
    return 1;
  puts ("已在内存中序列化并重新加载模板。");

  gboolean same = FALSE;
  gboolean other = FALSE;

  puts ("第二步：验证。继续用刚才录入的同一根手指。");
  prompts->touch_prompt = "请按下刚才录入的手指。";
  if (!verify (device, restored, cancel, &same, error))
    return 1;
  printf ("已录入手指：%s。\n", same ? "匹配成功" : "未匹配");

  puts ("第三步：换手指。请选一根和录入时不同的手指。");
  prompts->touch_prompt = "现在请按下另一根手指。";
  if (!verify (device, restored, cancel, &other, error))
    return 1;
  printf ("另一根手指：%s。\n", other ? "意外匹配" : "未匹配");

  return same && !other ? 0 : 1;
}

int
main (int argc, char **argv)
{
  if (argc != 2 || (strcmp (argv[1], "--open") && strcmp (argv[1], "--capture") &&
                    strcmp (argv[1], "--enroll-verify")))
    {
      fprintf (stderr, "Usage: %s --open|--capture|--enroll-verify\n", argv[0]);
      return 2;
    }

  setvbuf (stdout, NULL, _IOLBF, 0);
  g_autoptr(FpContext) context = fp_context_new ();
  GPtrArray *devices = fp_context_get_devices (context);
  FpDevice *device = NULL;
  for (guint i = 0; i < devices->len; i++)
    {
      FpDevice *candidate = g_ptr_array_index (devices, i);
      if (g_str_equal (fp_device_get_driver (candidate), "bf5131") ||
          g_str_equal (fp_device_get_driver (candidate), "bf5131_vendor"))
        {
          device = candidate;
          break;
        }
    }

  if (!device)
    {
      fputs ("这份 libfprint 构建没有找到 BF5131。\n", stderr);
      return 1;
    }

  g_autoptr(GError) error = NULL;
  if (!fp_device_open_sync (device, NULL, &error))
    {
      fprintf (stderr, "打开设备失败：%s\n", error->message);
      return 1;
    }
  puts ("本地 libfprint 已打开 BF5131。");
  Prompts prompts = { .touch_prompt = "请按下手指。" };
  g_signal_connect (device, "notify::finger-status", G_CALLBACK (finger_status_changed), &prompts);

  g_autoptr(GCancellable) cancel = g_cancellable_new ();
  guint watchdog = g_timeout_add_seconds (120, cancel_on_timeout, cancel);
  int result = run_check (device, argv[1], cancel, &prompts, &error);
  g_source_remove (watchdog);
  if (error)
    fprintf (stderr, "测试未完成：%s\n", error->message);

  g_clear_error (&error);
  if (!fp_device_close_sync (device, NULL, &error))
    {
      fprintf (stderr, "关闭设备失败：%s\n", error->message);
      return 1;
    }

  return result;
}
