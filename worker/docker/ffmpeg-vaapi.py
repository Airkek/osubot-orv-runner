#!/opt/venv/bin/python
import os
import sys


def vaapi_arguments(arguments, device, quality=26):
    arguments = list(arguments)
    if (
        "-c:v" not in arguments
        or arguments[arguments.index("-c:v") + 1] != "h264_vaapi"
    ):
        return arguments
    quality = int(quality)
    if not 0 <= quality <= 51:
        raise ValueError("AMD_VIDEO_QUALITY must be an integer from 0 to 51")
    arguments = ["-vaapi_device", device, *arguments]
    arguments[-1:-1] = ["-rc_mode", "CQP", "-qp", str(quality)]
    if "-vf" in arguments:
        index = arguments.index("-vf") + 1
        arguments[index] += ",format=nv12,hwupload"
    else:
        arguments[-1:-1] = ["-vf", "format=nv12,hwupload"]
    # Keep the raw input format and select hardware surfaces only for the output
    indices = [
        index for index, value in enumerate(arguments[:-1]) if value == "-pix_fmt"
    ]
    if indices:
        arguments[indices[-1] + 1] = "vaapi"
    return arguments


if __name__ == "__main__":
    args = vaapi_arguments(
        sys.argv[1:],
        os.getenv("VAAPI_DEVICE", "/dev/dri/renderD128"),
        os.getenv("AMD_VIDEO_QUALITY", "26"),
    )
    os.execv("/usr/bin/ffmpeg", ["ffmpeg", *args])
