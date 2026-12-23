"""性質測試（property-based tests）共用的 Hypothesis 設定。

這個目錄只測純邏輯的不變量，不碰資料庫、Redis、PVE。由修過的 bug 轉成的
性質，在測試的 docstring 以「Regression:」註明當初修它的 commit。

- 不設單筆時限：CI runner 與 Windows 的計時器粒度都不穩，逾時交給 pytest。
- CI 上固定亂數種子，同一份程式碼每次跑的案例相同，紅燈才重現得出來；
  本機維持隨機，多跑幾次能多找一些案例。
- 要加大案例數：``HYPOTHESIS_PROFILE=skylab-thorough``。
"""

import os

from hypothesis import settings

settings.register_profile("skylab", deadline=None, print_blob=True)
settings.register_profile(
    "skylab-ci", deadline=None, print_blob=True, derandomize=True
)
settings.register_profile(
    "skylab-thorough", deadline=None, print_blob=True, max_examples=2000
)
settings.load_profile(
    os.environ.get("HYPOTHESIS_PROFILE")
    or ("skylab-ci" if os.environ.get("CI") else "skylab")
)
