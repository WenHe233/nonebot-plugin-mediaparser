"""只从发起消息的正文识别操作。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class MessageIntent:
    translate_text: bool = False
    translate_images: bool = False
    stitch_images: bool = False

    @classmethod
    def from_text(cls, text: str) -> "MessageIntent":
        return cls(
            translate_text="翻译" in text.replace("翻译图片", ""),
            translate_images="翻译图片" in text,
            stitch_images="横向拼图" in text,
        )
