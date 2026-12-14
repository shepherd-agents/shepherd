"""Bounded filesystem image records and explicit host capture; no code loading."""

from vcs_core._file_image import FILE_IMAGE_SCHEMA, FileImageManifest, FileImageRef, combine_file_images
from vcs_core._file_image_capture import CapturedFileImage, capture_file_image, file_image_content, remove_host_tree

__all__ = [
    "FILE_IMAGE_SCHEMA",
    "CapturedFileImage",
    "FileImageManifest",
    "FileImageRef",
    "capture_file_image",
    "combine_file_images",
    "file_image_content",
    "remove_host_tree",
]
