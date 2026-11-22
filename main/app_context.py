"""main.py が持つ実行時の設定（DBパス・テンプレート・保存先など）を、機能ごとのモジュールから参照するための窓口。

属性は参照のたびに main モジュールから取り出す。そのためテストが
`patch.object(main, "DATABASE_PATH", ...)` で差し替えても、分割後のモジュールに反映される。
"""
import sys


class _MainContext:
    def __getattr__(self, name):
        return getattr(sys.modules["main"], name)


ctx = _MainContext()
