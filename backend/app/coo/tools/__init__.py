"""Тулзы слоя COO: создание предложения улучшения (D13).

Слой тулзов COO работает поверх контракта `app/tools`: спека тулза живёт в каталоге
`app/tools/catalog.py`, а реализация — здесь (D1, D13).
"""

from app.coo.tools.imp_create import ImpCreateTool

__all__ = ["ImpCreateTool"]
