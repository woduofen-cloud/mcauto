"""mcauto — Minecraft 整合包/服务端自动化工具.

把 Modrinth 上的整合包变成一台能跑在 VPS 上的服务器：

    mcauto search 优化              # 找包
    mcauto install cobblemon-fabric # 装包（自动选加载器、下 Java、写 eula）
    mcauto start cobblemon-fabric   # 起服
    mcauto web                      # 网页面板

设计原则：
  * 核心只用标准库（urllib/zipfile/threading），网页面板才需要 FastAPI。
  * 下载全部带哈希校验、断点续传、失败重试、镜像回退。
  * 服务端目录就是标准服务端目录，去掉本工具也能手动 java -jar 启动。
"""

__version__ = "1.23.0rc1"
__all__ = ["__version__"]
