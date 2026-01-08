"""
Nonebot 机器人入口文件
"""

import nonebot
from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter

# 初始化 Nonebot
nonebot.init()

# 注册适配器
driver = nonebot.get_driver()
driver.register_adapter(OneBotV11Adapter)

# 加载插件
nonebot.load_plugin("nonebot_plugin_media_parser")

if __name__ == "__main__":
    nonebot.run()
