"""
媒体文件处理模块

负责修改文件哈希以绑过去重/风控机制
"""

import hashlib
import random
import struct
import zlib


class MediaProcessor:
    """媒体文件处理（哈希修改）"""

    @staticmethod
    def modify_hash(data: bytes) -> bytes:
        """
        修改文件的哈希值（在末尾添加随机字节）
        这样可以绑过聊天软件的去重机制

        参数:
            data: 原始文件数据

        返回:
            修改后的文件数据
        """
        # 在文件末尾添加随机字节
        random_bytes = random.randbytes(8)
        return data + random_bytes

    @staticmethod
    def modify_hash_for_image(data: bytes) -> bytes:
        """
        针对图片的哈希修改
        在 JPEG/PNG 文件中插入不影响显示的数据

        参数:
            data: 原始图片数据

        返回:
            修改后的图片数据
        """
        if len(data) < 8:
            return MediaProcessor.modify_hash(data)

        # JPEG 格式
        if data[:2] == b"\xff\xd8":
            return MediaProcessor._modify_jpeg(data)
        # PNG 格式
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            return MediaProcessor._modify_png(data)
        # GIF 格式
        elif data[:6] in (b"GIF87a", b"GIF89a"):
            return MediaProcessor._modify_gif(data)
        else:
            # 其他格式：末尾添加随机字节
            return MediaProcessor.modify_hash(data)

    @staticmethod
    def _modify_jpeg(data: bytes) -> bytes:
        """
        修改 JPEG 文件
        在 EOI 标记前插入 COM（注释）段
        """
        # 找到 EOI 标记 (0xFFD9)
        eoi_pos = data.rfind(b"\xff\xd9")
        if eoi_pos == -1:
            return MediaProcessor.modify_hash(data)

        # 创建注释段
        comment = f"id:{random.randint(0, 999999999):09d}".encode()
        # COM 段格式: FF FE [长度2字节] [内容]
        # 长度包含自身2字节
        comment_length = len(comment) + 2
        com_segment = b"\xff\xfe" + struct.pack(">H", comment_length) + comment

        # 在 EOI 前插入注释段
        return data[:eoi_pos] + com_segment + data[eoi_pos:]

    @staticmethod
    def _modify_png(data: bytes) -> bytes:
        """
        修改 PNG 文件
        在 IEND 块前插入 tEXt 块
        """
        # 找到 IEND 块（PNG 文件末尾）
        iend_pos = data.rfind(b"IEND")
        if iend_pos == -1 or iend_pos < 4:
            return MediaProcessor.modify_hash(data)

        # IEND 块开始位置（长度字段开始）
        iend_start = iend_pos - 4

        # 创建 tEXt 块
        # 格式: [长度4字节][类型4字节][数据][CRC4字节]
        keyword = b"Comment"
        null_separator = b"\x00"
        text_content = f"{random.randint(0, 999999999):09d}".encode()
        chunk_data = keyword + null_separator + text_content

        chunk_type = b"tEXt"
        chunk_length = struct.pack(">I", len(chunk_data))
        crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        chunk_crc = struct.pack(">I", crc)

        text_chunk = chunk_length + chunk_type + chunk_data + chunk_crc

        # 在 IEND 前插入 tEXt 块
        return data[:iend_start] + text_chunk + data[iend_start:]

    @staticmethod
    def _modify_gif(data: bytes) -> bytes:
        """
        修改 GIF 文件
        在文件末尾 trailer (0x3B) 前插入注释扩展块
        """
        # 找到 GIF trailer
        trailer_pos = data.rfind(b"\x3b")
        if trailer_pos == -1:
            return MediaProcessor.modify_hash(data)

        # 创建注释扩展块
        # 格式: 21 FE [块大小] [数据...] 00
        comment = f"{random.randint(0, 999999999):09d}".encode()
        comment_block = b"\x21\xfe" + bytes([len(comment)]) + comment + b"\x00"

        # 在 trailer 前插入注释块
        return data[:trailer_pos] + comment_block + data[trailer_pos:]

    @staticmethod
    def get_hash(data: bytes) -> str:
        """
        计算文件 MD5 哈希

        参数:
            data: 文件数据

        返回:
            MD5 哈希字符串
        """
        return hashlib.md5(data).hexdigest()
