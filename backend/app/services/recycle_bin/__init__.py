"""資源回收桶。

刻意不在這裡匯入任何子模組：各功能的 service 會匯入 ``recycle_bin.core`` 的
小工具，而 ``recycle_bin.handlers`` 又會匯入那些 service，套件層先載入就成了循環。
"""
