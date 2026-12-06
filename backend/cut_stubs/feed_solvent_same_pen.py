"""投料湿重与溶剂减重须同笔对齐（inkgrind-14 / R14）。

旧空桩只看客户端自带的 ``same_pen`` 布尔位，于是
``wet_weight_g=100, solvent_reduction_g=0, same_pen_aligned=true``
这类「湿重已记、溶剂减重缺失」的两本账缺口也能被写成正式行。

本模块现在提供真正的同笔对齐口径：同一笔（pen_key）下湿重分录与
溶剂减重分录的金额差额必须为 0（克，浮点容差 1e-6）。差额不为零
（溶剂缺失、少一克、多记一克）即未对齐：

- 甲路径（严格事务）：抛出 :class:`SamePenAlignError`，整笔不写；
- 乙路径（影子对账袋）：由 ``backend.pen_alignment`` 把整对收进
  ``shadow_pen_bag``，补齐至差额为 0 后原子升正。

两条路径共用本文件的差额口径，正确性标准不得混用。
"""

from __future__ import annotations

from typing import Any

# 克级对齐容差：0.1g 步进的浮点误差远小于 1e-6，而真实的 1g 缺口必然被抓到。
PEN_DELTA_TOLERANCE_G = 1e-6


class SamePenAlignError(RuntimeError):
    """同笔湿重/溶剂未对齐（差额不为零或单边缺失）。"""


def pen_reconcile_delta(wet_weight_g: float, solvent_reduction_g: float) -> float:
    """同一笔两边的对齐差额：湿重增加额 − 溶剂减重扣减额。"""
    return round(float(wet_weight_g) - float(solvent_reduction_g), 6)


def is_pen_aligned(
    wet_weight_g: float,
    solvent_reduction_g: float,
    *,
    tolerance: float = PEN_DELTA_TOLERANCE_G,
) -> bool:
    if wet_weight_g <= 0 or solvent_reduction_g < 0:
        return False
    return abs(pen_reconcile_delta(wet_weight_g, solvent_reduction_g)) <= tolerance


def assert_wet_and_solvent_same_pen(
    wet_weight_g: float,
    solvent_reduction_g: float,
    same_pen: bool = True,
    *,
    tolerance: float = PEN_DELTA_TOLERANCE_G,
) -> None:
    """甲路径严格校验：标志位必须为真，且两边金额差额必须为零。"""
    if wet_weight_g <= 0:
        raise SamePenAlignError("投料湿重须大于零")
    if solvent_reduction_g < 0:
        raise SamePenAlignError("溶剂减重不可为负")
    if not same_pen:
        raise SamePenAlignError("投料湿重与溶剂减重须同笔登记")
    delta = pen_reconcile_delta(wet_weight_g, solvent_reduction_g)
    if abs(delta) > tolerance:
        raise SamePenAlignError(
            f"投料湿重与溶剂减重同笔对齐差额为 {delta:g}g（湿重 {wet_weight_g:g}g / "
            f"溶剂减重 {solvent_reduction_g:g}g），差额未清零前正式两边分录一律不增"
        )


def feed_tuple(wet: float, solvent: float) -> dict[str, float]:
    return {
        "wet_weight_g": wet,
        "solvent_reduction_g": solvent,
        "reconcile_delta_g": pen_reconcile_delta(wet, solvent),
        "same_pen_aligned": is_pen_aligned(wet, solvent),
        "net_solids_hint": wet - solvent,
    }
