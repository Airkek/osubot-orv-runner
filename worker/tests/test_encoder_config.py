import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from worker import configure_encoder


class EncoderConfigTests(unittest.TestCase):
    def test_amd_uses_vaapi_without_cuda_or_nvenc_options(self):
        config = {
            "ffmpeg_options": {
                "video_encoder": "h264_nvenc",
                "video_encoder_preset": "p7",
                "video_quality": 26,
            },
            "output_options": {"pixel_format": "YUV420"},
        }
        result = configure_encoder(config, "amd")
        self.assertEqual(result["ffmpeg_options"]["video_encoder"], "h264_vaapi")
        self.assertEqual(result["output_options"]["pixel_format"], "NV12")
        self.assertIsNone(result["ffmpeg_options"]["video_quality"])
        self.assertIsNone(result["ffmpeg_options"]["video_rate_control"])
        self.assertIsNone(result["ffmpeg_options"]["video_encoder_bitrate"])
        self.assertFalse(result["ffmpeg_options"]["use_cuda_if_possible"])
        self.assertEqual(result["ffmpeg_options"]["video_encoder_preset"], "")

    def test_vaapi_wrapper_preserves_probe_and_raw_input(self):
        spec = importlib.util.spec_from_file_location(
            "ffmpeg_vaapi",
            Path(__file__).resolve().parents[1] / "docker/ffmpeg-vaapi.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        probe = ["-h", "encoder=h264_vaapi"]
        self.assertEqual(module.vaapi_arguments(probe, "/dev/dri/renderD129"), probe)
        args = module.vaapi_arguments(
            [
                "-pixel_format",
                "nv12",
                "-i",
                "pipe:0",
                "-c:v",
                "h264_vaapi",
                "-pix_fmt",
                "nv12",
                "out.mp4",
            ],
            "/dev/dri/renderD129",
        )
        self.assertEqual(args[:2], ["-vaapi_device", "/dev/dri/renderD129"])
        self.assertEqual(args[args.index("-pixel_format") + 1], "nv12")
        self.assertEqual(args[args.index("-pix_fmt") + 1], "vaapi")
        self.assertIn("format=nv12,hwupload", args)
        self.assertEqual(args[-1], "out.mp4")
        self.assertEqual(args[args.index("-rc_mode") + 1], "CQP")
        self.assertEqual(args[args.index("-qp") + 1], "26")

    def test_vaapi_quality_override_and_bounds(self):
        spec = importlib.util.spec_from_file_location(
            "ffmpeg_vaapi",
            Path(__file__).resolve().parents[1] / "docker/ffmpeg-vaapi.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for quality in (0, 26, 51):
            args = module.vaapi_arguments(
                ["-c:v", "h264_vaapi", "out.mp4"], "/dev/dri/renderD128", quality
            )
            self.assertEqual(args[args.index("-qp") + 1], str(quality))
        for invalid in (-1, 52, "invalid"):
            with self.subTest(quality=invalid), self.assertRaises(ValueError):
                module.vaapi_arguments(
                    ["-c:v", "h264_vaapi", "out.mp4"], "/dev/dri/renderD128", invalid
                )


if __name__ == "__main__":
    unittest.main()
