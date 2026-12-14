import copy
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from worker import Worker, configure_encoder


class EncoderConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "ffmpeg_options": {
                "mode": "Pipe",
                "libraries_path": "nvidia-libs",
                "ffmpeg_executable": "ffmpeg",
                "video_encoder": "h264_nvenc",
                "video_encoder_preset": "p7",
                "video_quality": 26,
                "video_encoder_bitrate": "100M",
                "video_rate_control": "ConstantQuantizer",
            },
            "output_options": {"pixel_format": "YUV420"},
        }

    def test_amd_uses_native_vaapi_cqp_without_bitrate_limits(self):
        with patch.dict(os.environ, {"AMD_VIDEO_QUALITY": "26"}):
            result = configure_encoder(self.config, "amd")
        options = result["ffmpeg_options"]
        self.assertEqual(options["mode"], "Vaapi")
        self.assertEqual(options["video_encoder"], "h264_vaapi")
        self.assertEqual(options["ffmpeg_executable"], "ffmpeg")
        self.assertEqual(options["libraries_path"], "")
        self.assertEqual(options["video_rate_control"], "ConstantQuantizer")
        self.assertEqual(options["video_quality"], 26)
        for key in (
            "video_encoder_bitrate",
            "video_encoder_max_bitrate",
            "video_encoder_buffer_size",
        ):
            self.assertIsNone(options[key])
        self.assertFalse(options["use_cuda_if_possible"])
        self.assertEqual(options["video_encoder_preset"], "")
        self.assertEqual(result["output_options"]["pixel_format"], "NV12")

    def test_amd_quality_override_and_native_bounds(self):
        for quality in (1, 26, 51):
            with patch.dict(os.environ, {"AMD_VIDEO_QUALITY": str(quality)}):
                result = configure_encoder(copy.deepcopy(self.config), "amd")
                self.assertEqual(result["ffmpeg_options"]["video_quality"], quality)
        for invalid in ("0", "-1", "52", "invalid", "26.5"):
            with (
                self.subTest(quality=invalid),
                patch.dict(os.environ, {"AMD_VIDEO_QUALITY": invalid}),
            ):
                with self.assertRaisesRegex(ValueError, "AMD_VIDEO_QUALITY"):
                    configure_encoder(copy.deepcopy(self.config), "amd")
                with self.assertRaisesRegex(ValueError, "AMD_VIDEO_QUALITY"):
                    Worker("http://localhost:9732", "secret", backend="amd")

    def test_nvidia_config_is_preserved(self):
        original = copy.deepcopy(self.config)
        self.assertEqual(configure_encoder(self.config, "nvidia"), original)

    def test_invalid_parallel_is_rejected_before_claiming_a_job(self):
        for invalid in (0, 5, -1, "invalid", "2.5"):
            with (
                self.subTest(parallel=invalid),
                self.assertRaisesRegex(ValueError, "ORV_PARALLEL"),
            ):
                Worker("http://localhost:9732", "secret", parallel=invalid)
        self.assertEqual(
            Worker("http://localhost:9732", "secret", parallel="2").parallel, 2
        )


if __name__ == "__main__":
    unittest.main()
