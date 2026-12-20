"""imagekit: identify product images and upload them to a gallery.

    from imagekit import ImageKit, CmsGallery, UploadStore
    kit = ImageKit(CmsGallery(), UploadStore())
    result = kit.process("OPPO Reno 11", [("1", data1), ("2", data2)], colours=["Red", "Black"])
    result.main, result.best_per_colour, [i.gallery_id for i in result.images]

Setup: a vision AI (IMAGE_AI_* or AI_* env) and a gallery (IMAGEKIT_GALLERY_URL +
IMAGEKIT_GALLERY_TOKEN, or API_BASE_URL + API_TOKEN, the same URL and token the pipeline uses).
"""
from imagekit.gallery import CmsGallery, Gallery, GalleryError, GalleryImage, GalleryNotConfigured
from imagekit.identify import Colour, Identification, Identified, Identifier, VIEWS, norm_hex
from imagekit.kit import ImageKit, KitResult, ProcessedImage, pick_main, pick_per_colour, slugify
from imagekit.store import UploadStore

__all__ = [
    "ImageKit", "KitResult", "ProcessedImage", "Identifier", "Identification", "Identified",
    "Colour", "VIEWS", "CmsGallery", "Gallery", "GalleryImage", "GalleryError",
    "GalleryNotConfigured", "UploadStore", "norm_hex", "pick_main", "pick_per_colour", "slugify",
]
